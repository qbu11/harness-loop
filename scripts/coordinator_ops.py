#!/usr/bin/env python3
"""Coordinator-level operational safeguards inspired by coordinator-dispatch:
1. Fast reverse-chunk context-size scanner (Claude Code + Codex) with 250k/400k rotation thresholds.
2. Coordinator self-handover packet generator (survives context rotation without losing background state).
3. Machine-wide Heavy-Work Slot FIFO queue with PID liveness & TTL dead-holder auto-reclaim.
4. Worker Git Policy hard guard & zero-dep Python Claude PreToolUse Bash Hook (exit 2 blocks).
5. Idempotent batch skeleton & per-worker black-box handoff page generator (never overwrites).
6. Structured wrap-up checker (allowlist boundary, secret/PII scan, slot cleanliness, rebase drift).

Pure Python 3.9+ standard library. Never uses shell `rm`.
"""

from __future__ import annotations

import contextlib
import datetime
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator, Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

import workflow_board as wb_mod
import workspace_ops as wops_mod


CHUNK_BYTES = 1 << 20  # 1 MiB reverse read chunk
DEFAULT_STAGE_ROTATE_TOKENS = 250_000
DEFAULT_HARD_ROTATE_TOKENS = 400_000
DEFAULT_PROTECTED_BRANCH_RE = r"^(main|master|develop|trunk|release/.*|production)$"
SLOTS_FILENAME = "slots.json"
SLOTS_LOCK_FILENAME = ".slots.lock"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

SECRET_SCAN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_or_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("inline_secret_assign", re.compile(r"(?i)\b(?:api[_-]?key|api[_-]?secret|access[_-]?token|bearer[_-]?token)\s*[:=]\s*['\"][A-Za-z0-9._-]{16,}['\"]")),
)


class CoordinatorOpsError(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".hl-cop-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


# ---------- 1. Fast Reverse-Read Context-Size Monitor (Claude + Codex) ----------


def _encode_claude_project_prefix(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _lines_backwards(fp: Any) -> Iterator[bytes]:
    fp.seek(0, os.SEEK_END)
    pos = fp.tell()
    rest = b""
    while pos > 0:
        step = min(CHUNK_BYTES, pos)
        pos -= step
        fp.seek(pos)
        buf = fp.read(step) + rest
        parts = buf.split(b"\n")
        rest = parts[0]
        for line in reversed(parts[1:]):
            if line.strip():
                yield line
    if rest.strip():
        yield rest


def _claude_last_context(path: Path) -> tuple[Optional[int], Optional[str]]:
    try:
        with open(path, "rb") as f:
            for raw in _lines_backwards(f):
                if b'"usage"' not in raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if d.get("type") != "assistant" or d.get("isSidechain"):
                    continue
                u = (d.get("message") or {}).get("usage")
                if not isinstance(u, dict):
                    continue
                total = sum(
                    int(u.get(k) or 0)
                    for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                )
                if total > 0:
                    return total, str(d.get("cwd") or "")
    except OSError:
        return None, None
    return None, None


def _codex_last_context(path: Path) -> tuple[Optional[int], Optional[str]]:
    """Extract latest token context size and cwd from Codex rollout JSONL."""
    ctx_tokens: Optional[int] = None
    cwd_found: Optional[str] = None
    try:
        with open(path, "rb") as f:
            for raw in _lines_backwards(f):
                if ctx_tokens is None and (b"token_count" in raw or b"input_tokens" in raw):
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    payload = d.get("payload") if isinstance(d.get("payload"), dict) else d
                    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                    last_u = info.get("last_token_usage") or payload.get("last_token_usage") or info.get("total_token_usage") or payload.get("usage")
                    if isinstance(last_u, dict):
                        val = int(last_u.get("total_tokens") or 0)
                        if val <= 0:
                            val = sum(
                                int(last_u.get(k) or 0)
                                for k in ("input_tokens", "cached_input_tokens", "cache_read_input_tokens")
                            )
                        if val > 0:
                            ctx_tokens = val
                if cwd_found is None and b'"cwd"' in raw:
                    try:
                        d2 = json.loads(raw)
                    except ValueError:
                        continue
                    p2 = d2.get("payload") if isinstance(d2.get("payload"), dict) else d2
                    if isinstance(p2, dict) and p2.get("cwd"):
                        cwd_found = str(p2["cwd"])
                if ctx_tokens is not None and cwd_found is not None:
                    break
    except OSError:
        return None, None
    return ctx_tokens, cwd_found


def _rotation_advice(tokens: int, stage_threshold: int, hard_threshold: int) -> str:
    if tokens >= hard_threshold:
        return "ROTATE_NOW"
    if tokens >= stage_threshold:
        return "ROTATE_AT_STAGE"
    return "OK"


def scan_context_sizes(
    project: Optional[Path] = None,
    *,
    hours: float = 3.0,
    over: Optional[int] = None,
    stage_threshold: int = DEFAULT_STAGE_ROTATE_TOKENS,
    hard_threshold: int = DEFAULT_HARD_ROTATE_TOKENS,
    claude_projects_dir: Optional[Path] = None,
    codex_sessions_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Scan recent Claude Code & Codex session logs backwards for live context size & rotation advice."""
    now = time.time() if now_ts is None else now_ts
    cutoff = now - max(0.0, float(hours)) * 3600.0
    proj_abs = str((project or Path.cwd()).expanduser().resolve()).rstrip("/")
    claude_prefix = _encode_claude_project_prefix(proj_abs)
    c_dir = claude_projects_dir or (Path.home() / ".claude" / "projects")
    x_dir = codex_sessions_dir or (Path.home() / ".codex" / "sessions")

    rows: list[dict[str, Any]] = []

    # 1. Scan Claude Code sessions (main repo + worktrees whose encoded dir starts with prefix)
    if c_dir.is_dir():
        for entry in sorted(c_dir.iterdir()):
            if not entry.is_dir() or not entry.name.startswith(claude_prefix):
                continue
            for fp in entry.iterdir():
                if fp.suffix != ".jsonl" or not fp.is_file():
                    continue
                try:
                    mtime = fp.stat().st_mtime
                except OSError:
                    continue
                if mtime < cutoff:
                    continue
                ctx, cwd = _claude_last_context(fp)
                if ctx is None or (over is not None and ctx < over):
                    continue
                where = Path(cwd).name if cwd else (entry.name[len(claude_prefix):].lstrip("-") or "(main)")
                rows.append(
                    {
                        "harness": "claude",
                        "session_id": fp.stem,
                        "session_short": fp.stem[:8],
                        "workdir": cwd or "",
                        "where": where,
                        "context_tokens": ctx,
                        "context_k": round(ctx / 1000.0, 1),
                        "advice": _rotation_advice(ctx, stage_threshold, hard_threshold),
                        "mtime": mtime,
                        "last_change": time.strftime("%m-%d %H:%M", time.localtime(mtime)),
                    }
                )

    # 2. Scan Codex rollout JSONL sessions matching project path prefix
    if x_dir.is_dir():
        for root, _, files in os.walk(x_dir):
            for fn in files:
                if not fn.endswith(".jsonl"):
                    continue
                fp = Path(root) / fn
                try:
                    mtime = fp.stat().st_mtime
                except OSError:
                    continue
                if mtime < cutoff:
                    continue
                ctx, cwd = _codex_last_context(fp)
                if ctx is None:
                    continue
                if cwd:
                    cwd_norm = str(Path(cwd).expanduser().resolve()).rstrip("/") if os.path.exists(cwd) else cwd.rstrip("/")
                    if not (
                        cwd_norm == proj_abs
                        or cwd_norm.startswith(proj_abs + "/")
                        or cwd_norm.startswith(proj_abs + ".worktrees")
                        or cwd_norm.startswith(proj_abs + "-")
                    ):
                        continue
                if over is not None and ctx < over:
                    continue
                sid = fp.stem.split("-")[-1] if "-" in fp.stem else fp.stem
                rows.append(
                    {
                        "harness": "codex",
                        "session_id": fp.stem,
                        "session_short": sid[:8],
                        "workdir": cwd or "",
                        "where": Path(cwd).name if cwd else "(codex)",
                        "context_tokens": ctx,
                        "context_k": round(ctx / 1000.0, 1),
                        "advice": _rotation_advice(ctx, stage_threshold, hard_threshold),
                        "mtime": mtime,
                        "last_change": time.strftime("%m-%d %H:%M", time.localtime(mtime)),
                    }
                )

    rows.sort(key=lambda r: (-r["context_tokens"], r["session_short"]))
    rotate_now = [r for r in rows if r["advice"] == "ROTATE_NOW"]
    rotate_stage = [r for r in rows if r["advice"] == "ROTATE_AT_STAGE"]
    return {
        "ok": True,
        "project": proj_abs,
        "hours": hours,
        "thresholds": {"stage": stage_threshold, "hard": hard_threshold},
        "count": len(rows),
        "rotate_now_count": len(rotate_now),
        "rotate_stage_count": len(rotate_stage),
        "sessions": rows,
    }


# ---------- 2. Heavy-Work Resource Slot Queue (Machine-Wide Mutual Exclusion) ----------


@contextlib.contextmanager
def _slot_lock(repo: Path) -> Iterator[None]:
    lock_file = repo.resolve() / ".agent-loop" / SLOTS_LOCK_FILENAME
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+b") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _slots_path(repo: Path) -> Path:
    return repo.resolve() / ".agent-loop" / SLOTS_FILENAME


def _load_slots_unlocked(repo: Path) -> dict[str, Any]:
    path = _slots_path(repo)
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("capacity", 1)
                raw.setdefault("holders", [])
                raw.setdefault("queue", [])
                return raw
        except (OSError, ValueError):
            pass
    return {"schema": "harness-loop.slots.v1", "capacity": 1, "holders": [], "queue": [], "updated_at": _now_iso()}


def _prune_dead_holders_locked(state: dict[str, Any], now_ts: float) -> list[dict[str, Any]]:
    reclaimed: list[dict[str, Any]] = []
    alive_holders: list[dict[str, Any]] = []
    for h in state.get("holders") or []:
        ttl_at = float(h.get("expires_epoch") or 0.0)
        pid = int(h.get("pid") or 0)
        expired = ttl_at > 0 and now_ts >= ttl_at
        dead_pid = pid > 0 and not _pid_alive(pid)
        if expired or dead_pid:
            reason = "ttl_expired" if expired else f"pid_{pid}_dead"
            reclaimed.append({**h, "reclaim_reason": reason})
        else:
            alive_holders.append(h)
    state["holders"] = alive_holders
    return reclaimed


def _promote_queue_locked(state: dict[str, Any], now_ts: float) -> list[dict[str, Any]]:
    cap = max(1, int(state.get("capacity") or 1))
    promoted: list[dict[str, Any]] = []
    while len(state["holders"]) < cap and state["queue"]:
        nxt = state["queue"].pop(0)
        ttl = max(60, int(nxt.get("ttl_sec") or 1800))
        holder = {
            "owner": nxt["owner"],
            "command": nxt.get("command", ""),
            "pid": int(nxt.get("pid") or 0),
            "ttl_sec": ttl,
            "acquired_at": _now_iso(),
            "acquired_epoch": now_ts,
            "expires_epoch": now_ts + ttl,
        }
        state["holders"].append(holder)
        promoted.append(holder)
    return promoted


def slot_request(
    repo: Path,
    owner: str,
    *,
    command: str = "",
    pid: int = 0,
    ttl_sec: int = 1800,
    capacity: Optional[int] = None,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Request a heavy-work slot (e.g. cargo test / full build / e2e). Grants immediately or queues FIFO."""
    if not owner.strip():
        raise CoordinatorOpsError("slot owner cannot be empty", 1)
    now = time.time() if now_ts is None else now_ts
    with _slot_lock(repo):
        state = _load_slots_unlocked(repo)
        if capacity is not None and capacity >= 1:
            state["capacity"] = int(capacity)
        reclaimed = _prune_dead_holders_locked(state, now)
        _promote_queue_locked(state, now)

        # Already holding? Refresh TTL idempotently
        for h in state["holders"]:
            if h["owner"] == owner:
                h["command"] = command or h.get("command", "")
                if pid:
                    h["pid"] = int(pid)
                h["expires_epoch"] = now + max(60, int(ttl_sec))
                state["updated_at"] = _now_iso()
                _write_json_atomic(_slots_path(repo), state)
                return {"ok": True, "granted": True, "already_held": True, "holder": h, "reclaimed": reclaimed, "state": state}

        cap = max(1, int(state.get("capacity") or 1))
        if len(state["holders"]) < cap:
            ttl = max(60, int(ttl_sec))
            holder = {
                "owner": owner,
                "command": command,
                "pid": int(pid or 0),
                "ttl_sec": ttl,
                "acquired_at": _now_iso(),
                "acquired_epoch": now,
                "expires_epoch": now + ttl,
            }
            state["holders"].append(holder)
            state["queue"] = [q for q in state["queue"] if q["owner"] != owner]
            state["updated_at"] = _now_iso()
            _write_json_atomic(_slots_path(repo), state)
            return {"ok": True, "granted": True, "holder": holder, "reclaimed": reclaimed, "state": state}

        # Queue FIFO (idempotent if already queued)
        if not any(q["owner"] == owner for q in state["queue"]):
            state["queue"].append(
                {
                    "owner": owner,
                    "command": command,
                    "pid": int(pid or 0),
                    "ttl_sec": max(60, int(ttl_sec)),
                    "requested_at": _now_iso(),
                }
            )
        pos = next(i + 1 for i, q in enumerate(state["queue"]) if q["owner"] == owner)
        state["updated_at"] = _now_iso()
        _write_json_atomic(_slots_path(repo), state)
        return {
            "ok": True,
            "granted": False,
            "queued": True,
            "queue_position": pos,
            "holders": state["holders"],
            "reclaimed": reclaimed,
            "state": state,
        }


def slot_release(repo: Path, owner: str, *, result: str = "", now_ts: Optional[float] = None) -> dict[str, Any]:
    now = time.time() if now_ts is None else now_ts
    with _slot_lock(repo):
        state = _load_slots_unlocked(repo)
        before_cnt = len(state["holders"])
        state["holders"] = [h for h in state["holders"] if h["owner"] != owner]
        state["queue"] = [q for q in state["queue"] if q["owner"] != owner]
        released = len(state["holders"]) < before_cnt
        reclaimed = _prune_dead_holders_locked(state, now)
        promoted = _promote_queue_locked(state, now)
        state["updated_at"] = _now_iso()
        _write_json_atomic(_slots_path(repo), state)
        return {
            "ok": True,
            "released": released,
            "owner": owner,
            "result": result,
            "reclaimed": reclaimed,
            "promoted": promoted,
            "state": state,
        }


def slot_status(repo: Path, *, reclaim: bool = True, now_ts: Optional[float] = None) -> dict[str, Any]:
    now = time.time() if now_ts is None else now_ts
    with _slot_lock(repo):
        state = _load_slots_unlocked(repo)
        reclaimed: list[dict[str, Any]] = []
        promoted: list[dict[str, Any]] = []
        if reclaim:
            reclaimed = _prune_dead_holders_locked(state, now)
            promoted = _promote_queue_locked(state, now)
            if reclaimed or promoted:
                state["updated_at"] = _now_iso()
                _write_json_atomic(_slots_path(repo), state)
        return {"ok": True, "reclaimed": reclaimed, "promoted": promoted, "state": state}


# ---------- 3. Worker Git Policy Hard Guard & Claude PreToolUse Hook ----------


def check_git_policy(
    cmd: str,
    *,
    worker_branch: str = "",
    base_branch: str = "",
    protected_regex: str = "",
    allow_push_own_branch: bool = False,
    current_checked_out_branch: str = "",
) -> dict[str, Any]:
    """Deterministic worker git/shell guard (inspired by coordinator-dispatch/git-policy.ts).
    Returns {allowed: bool, reason: str}."""
    text = (cmd or "").strip()
    if not text:
        return {"allowed": True, "reason": ""}

    prot_pat = re.compile(protected_regex or DEFAULT_PROTECTED_BRANCH_RE)
    clean_base = re.sub(r"^origin/", "", (base_branch or "").strip())

    def is_protected(b: str) -> bool:
        return bool(prot_pat.match(b)) or (bool(clean_base) and b == clean_base)

    # 1. Global gh / destructive command blocks
    if re.search(r"\bgh\s+pr\s+merge\b", text):
        return {"allowed": False, "reason": "Merging PRs belongs exclusively to the coordinator."}
    if re.search(r"\bgh\s+(?:release|repo\s+(?:delete|edit|rename|archive))\b", text):
        return {"allowed": False, "reason": "Releases and repo settings belong exclusively to the coordinator."}

    # 2. Split compound shell commands (&&, ||, ;, |, newline)
    segments = re.split(r"&&|\|\||;|\||\n", text)
    saw_git = False
    for seg in segments:
        # Strip shell redirections (2>&1, >log, 2>/dev/null, <in)
        clean = re.sub(r"\d*>&\d+|\d*>>?\s*\S+|<\s*\S+", " ", seg).strip()
        if not clean:
            continue

        # Block raw `rm` command in worker runs (enforce Trash/git-worktree safety rule)
        if re.match(r"^(?:\w+=\S*\s+)*(?:/(?:usr/)?bin/)?rm\b", clean):
            return {"allowed": False, "reason": "Direct `rm` is prohibited; move obsolete files to ~/.Trash/ or use `git worktree remove`."}

        m = re.match(
            r"^(?:\w+=\S*\s+)*git\s+(?:(?:-C|-c)\s+\S+\s+|--[\w-]+(?:=\S+)?\s+)*([\w-]+)(.*)$",
            clean,
            re.S,
        )
        if not m:
            continue
        saw_git = True
        sub = m.group(1)
        rest = (m.group(2) or "").strip()
        args = rest.split() if rest else []
        flags = [a for a in args if a.startswith("-")]
        words = [a for a in args if not a.startswith("-")]

        if sub == "push":
            if not allow_push_own_branch:
                return {"allowed": False, "reason": "Workers must not `git push` without explicit coordinator/user authorization."}
            if any(f in ("-f", "--force") for f in flags) or any(w.startswith("+") for w in words):
                return {"allowed": False, "reason": "Plain force push is prohibited; use `--force-with-lease` on your own branch only."}
            if any(re.match(r"^(-d|--delete|--mirror|--all|--tags|--prune)$", f) for f in flags):
                return {"allowed": False, "reason": "Deleting remote refs or pushing --all/--tags/--mirror belongs to the coordinator."}
            for ref in words[1:]:
                if ref.startswith(":") or ref.endswith(":"):
                    return {"allowed": False, "reason": "Deleting remote branches belongs to the coordinator."}
                dst = ref.split(":")[-1] if ":" in ref else ref
                dst = re.sub(r"^refs/heads/", "", dst)
                if dst == "HEAD":
                    continue
                if is_protected(dst):
                    return {"allowed": False, "reason": f"Never push to protected branch `{dst}`."}
                if worker_branch and dst != worker_branch:
                    return {"allowed": False, "reason": f"Push only your own worker branch `{worker_branch}`, not `{dst}`."}

        if sub == "branch" and any(re.match(r"^(-d|-D|--delete|-m|-M|--move|-f|--force)$", f) for f in flags):
            return {"allowed": False, "reason": "Deleting, renaming, or force-moving branches belongs to the coordinator."}
        if sub == "tag" and (words or any(re.match(r"^(-d|-a|-s|-f)$", f) for f in flags)):
            return {"allowed": False, "reason": "Creating or deleting tags belongs to the coordinator."}
        if sub == "config" and not any(re.match(r"^(--get|--get-all|--list|-l|--show-origin)$", f) for f in flags):
            return {"allowed": False, "reason": "Workers must not modify git config."}
        if sub == "worktree" and (not words or words[0] != "list"):
            return {"allowed": False, "reason": "Creating or removing worktrees belongs to the coordinator."}
        if sub in ("filter-branch", "filter-repo", "replace"):
            return {"allowed": False, "reason": "Git history rewriting tools are prohibited."}
        if sub in ("switch", "checkout") and "--" not in args and any(is_protected(w) for w in words):
            return {"allowed": False, "reason": f"Stay on your own branch `{worker_branch or 'w/<name>'}`; inspect other branches via `git show/diff/log`."}

    # 3. Pinned-branch drift guard: if already off worker_branch, allow ONLY switching back or read-only git
    if saw_git and worker_branch and current_checked_out_branch and current_checked_out_branch != worker_branch:
        going_back = bool(re.search(rf"\bgit\s+(?:switch|checkout)\s+{re.escape(worker_branch)}(?:\s|$)", text))
        read_only = bool(re.match(r"^\s*git\s+(?:status|log|diff|show|branch|rev-parse|fetch)\b", text))
        if not going_back and not read_only:
            return {
                "allowed": False,
                "reason": f"You drifted onto `{current_checked_out_branch}`; switch back first: `git switch {worker_branch}`.",
            }

    return {"allowed": True, "reason": ""}


def run_claude_pretooluse_hook(stdin_text: str, *, env: Optional[dict[str, str]] = None) -> tuple[int, str]:
    """Zero-dep Python Claude Code PreToolUse Bash hook (exit 0=allow, exit 2=block)."""
    use_env = os.environ if env is None else env
    branch = (use_env.get("HL_WORKER_BRANCH") or use_env.get("CD_WORKER_BRANCH") or "").strip()
    if not branch:
        return 0, ""
    try:
        payload = json.loads(stdin_text or "{}")
    except ValueError:
        return 0, ""
    if payload.get("tool_name") != "Bash":
        return 0, ""
    cmd = str((payload.get("tool_input") or {}).get("command") or "")
    cwd = Path(str(payload.get("cwd") or os.getcwd()))
    cur_branch = ""
    if re.search(r"\bgit\b", cmd) and cwd.is_dir():
        rc, out, _ = wops_mod.run_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"])
        if rc == 0:
            cur_branch = out.strip()
    res = check_git_policy(
        cmd,
        worker_branch=branch,
        base_branch=use_env.get("HL_WORKER_BASE") or use_env.get("CD_WORKER_BASE") or "",
        protected_regex=use_env.get("HL_PROTECTED_BRANCHES") or "",
        allow_push_own_branch=(use_env.get("HL_ALLOW_PUSH_OWN_BRANCH") == "1"),
        current_checked_out_branch=cur_branch,
    )
    if not res["allowed"]:
        return 2, f"Git policy (worker branch {branch}): {res['reason']}\n"
    return 0, ""


def generate_git_guard_settings(loopctl_path: Path) -> dict[str, Any]:
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "timeout": 5,
                            "command": f'python3 -B "{loopctl_path}" git-guard hook',
                        }
                    ],
                }
            ]
        }
    }


# ---------- 4. Coordinator Self-Handover Packet ----------


def build_coordinator_handover(
    repo: Path,
    run_dir: Path,
    manifest: dict[str, Any],
    *,
    doing_now: str = "",
    from_window: str = "coordinator",
    background_notes: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Generate a durable Coordinator self-handover page before rotating the coordinator's own context."""
    board = wb_mod.list_board(run_dir)
    slots = slot_status(repo, reclaim=True)["state"]
    try:
        worktrees = wops_mod.list_worktrees(repo)["worktrees"]
    except wops_mod.WorkspaceError:
        worktrees = []
    try:
        checkpoints = wops_mod.list_checkpoints(repo, run_id=str(manifest.get("run_id") or ""))["checkpoints"][:8]
    except wops_mod.WorkspaceError:
        checkpoints = []

    jobs = manifest.get("jobs") or []
    active_jobs = [j for j in jobs if str(j.get("status") or "").upper() in ("RUNNING", "STARTING", "ACTIVE")]
    decisions = [d for d in (board.get("decisions") or []) if d.get("status") == "pending"]
    open_blocking = [f for f in (board.get("findings") or []) if f.get("status") == "open" and f.get("severity") == "BLOCKING"]

    lines = [
        f"# Coordinator Handover (`{manifest.get('slug', repo.name)}` · run `{manifest.get('run_id', '-')}`)",
        "",
        f"- **Generated At**: `{_now_iso()}` | **From**: `{from_window}` | **Phase**: `{manifest.get('phase', '-')}` | **Round**: `{manifest.get('round', 0)}/{manifest.get('max_rounds', 2)}`",
        f"- **Doing Now**: {doing_now.strip() or 'Coordinating active parallel wave and pending acceptance checks.'}",
        "",
        "## 1. Active & Recent Workstreams",
        "| Job ID | Harness | Wave | Status | Workdir |",
        "|---|---|---|---|---|",
    ]
    for j in jobs[-12:]:
        lines.append(
            f"| `{j.get('job_id', '-')}` | `{j.get('harness', '-')}` | `{j.get('wave', '-')}` | `{j.get('status', '-')}` | `{j.get('workdir', '-')}` |"
        )
    if not jobs:
        lines.append("| (none) | - | - | - | - |")

    lines += [
        "",
        "## 2. Heavy-Work Slots & Locks",
        f"- **Capacity**: `{slots.get('capacity', 1)}` | **Active Holders**: `{len(slots.get('holders') or [])}` | **Queued**: `{len(slots.get('queue') or [])}`",
    ]
    for h in slots.get("holders") or []:
        lines.append(f"  - Holder `{h['owner']}` (pid={h.get('pid', 0)}): `{h.get('command', '')}` since `{h.get('acquired_at', '')}`")
    for q in slots.get("queue") or []:
        lines.append(f"  - Queued `{q['owner']}`: `{q.get('command', '')}`")

    lines += [
        "",
        "## 3. Running Background Processes / Watchers",
    ]
    if background_notes:
        for bn in background_notes:
            lines.append(f"- {bn}")
    elif active_jobs:
        for aj in active_jobs:
            lines.append(f"- Active worker `{aj.get('job_id')}` ({aj.get('harness')}) — resume watch with `loopctl.py watch --repo \"{repo}\" --job-id {aj.get('job_id')} --json`")
    else:
        lines.append("- None running.")

    lines += [
        "",
        f"## 4. Pending Human Decisions ({len(decisions)})",
    ]
    if decisions:
        for dec in decisions:
            opts = "; ".join(dec.get("options") or [])
            lines.append(f"- `{dec['id']}` **{dec['question']}** (recommended: `{dec.get('recommended', '-')}` | options: {opts})")
    else:
        lines.append("- None.")

    lines += [
        "",
        f"## 5. Open Blocking Review Findings ({len(open_blocking)})",
    ]
    if open_blocking:
        for f in open_blocking:
            lines.append(f"- `{f['id']}` `{f['file']}:{f.get('line', 0)}` ({f.get('root_cause', '-')}) — {f['summary']}")
    else:
        lines.append("- None.")

    lines += [
        "",
        "## 6. Worktrees, Checkpoints & Red Lines (NO SECRETS COPIED HERE)",
        "- **Worktrees**: " + (", ".join(f"`{w['name']}` ({w.get('branch', 'detached')}, dirty={w.get('dirty_files')})" for w in worktrees) or "none"),
        "- **Recent Checkpoints**: " + (", ".join(f"`{c['ref']}`" for c in checkpoints[:5]) or "none"),
        "- **Read First**:",
        f"  1. `{repo / '.agent-loop' / 'LATEST.md'}`",
        f"  2. `{run_dir / 'board.json'}`",
        f"  3. `{repo / 'AGENTS.md'}` (never copy secret values into handover pages)",
    ]

    content = "\n".join(lines).strip() + "\n"
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    handover_file = run_dir / f"COORDINATOR-HANDOFF-{ts}.md"
    latest_link = run_dir / "COORDINATOR-HANDOFF.md"
    handover_file.write_text(content, encoding="utf-8")
    latest_link.write_text(content, encoding="utf-8")

    first_msg = (
        f"You are the successor coordinator for {manifest.get('slug', repo.name)}. "
        f"Read {latest_link} and {repo / '.agent-loop' / 'LATEST.md'}, cross-check active windows with "
        f"`loopctl.py tmux status --repo \"{repo}\"`, then confirm readiness to the user."
    )
    return {
        "ok": True,
        "handover_file": str(handover_file),
        "latest_handover_file": str(latest_link),
        "first_message": first_msg,
        "active_jobs": len(active_jobs),
        "pending_decisions": len(decisions),
        "open_blocking_findings": len(open_blocking),
    }


# ---------- 5. Idempotent Batch Skeleton & Per-Worker Black-Box Handoff Pages ----------


def scaffold_batch(
    batch_dir: Path,
    *,
    boss: str,
    workers: list[str],
    handoff_dir: Path,
    intent: str = "",
    date_str: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generate common.md, <worker>.md briefs, msg-<worker>.txt, and worker black-box handoff pages.
    Strictly idempotent: NEVER overwrites existing files."""
    cleaned = [w.strip() for w in workers if w.strip()]
    if not cleaned:
        raise CoordinatorOpsError("workers list cannot be empty", 1)
    if len(set(cleaned)) != len(cleaned):
        raise CoordinatorOpsError("workers list contains duplicates", 1)
    for w in cleaned:
        if not NAME_RE.fullmatch(w):
            raise CoordinatorOpsError(f"Invalid worker name: {w!r}", 1)

    today = date_str or datetime.date.today().isoformat()
    b_dir = batch_dir.resolve()
    h_dir = handoff_dir.resolve()
    written: list[str] = []
    skipped: list[str] = []

    def _create_new(path: Path, text: str) -> None:
        if path.exists():
            skipped.append(str(path))
            return
        if dry_run:
            written.append(f"[dry-run] {path}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as f:
            f.write(text)
        written.append(str(path))

    common_md = (
        f"# Batch Common Rules ({b_dir.name} · {today})\n\n"
        f"- **Coordinator**: `{boss}`\n"
        f"- **Peers**: {', '.join(f'`{w}`' for w in cleaned)}\n"
        f"- **Handoff Pages**: `{h_dir}/<worker>.md`\n\n"
        "## Hard Rules\n"
        "1. Stay strictly inside your assigned worktree and branch; never push to protected branches or run raw `rm`.\n"
        "2. Edit only files inside your brief's allowlist; ask coordinator before touching out-of-scope files.\n"
        "3. Request a heavy-work slot (`loopctl.py slot request`) before running full builds, full `cargo test`, or full E2E.\n"
        "4. Log progress lines immediately into your handoff page (`Where I am`, `Next`, `Log`); never paste secrets.\n"
        "5. Items needing human judgment go into Pending Decisions with options + recommendation.\n"
        "6. Read full target files/callers/tests before editing; fix root causes via a unified invariant across all sibling sites (zero band-aid patching); run the full relevant test suite to 0 failures and report ALL remaining issues/risks in one complete pass.\n"
    )
    _create_new(b_dir / "common.md", common_md)

    for w in cleaned:
        brief_path = b_dir / f"{w}.md"
        handoff_path = h_dir / f"{w}.md"
        brief_md = (
            f"# Worker Brief · `{w}` ({today})\n\n"
            f"> Read `{b_dir / 'common.md'}` first.\n\n"
            f"- **Worker**: `{w}` | **Coordinator**: `{boss}` | **Handoff Page**: `{handoff_path}`\n"
            f"- **Verbatim User Intent**: {intent.strip() or '<paste user intent verbatim>'}\n\n"
            "## Scope & File Allowlist\n"
            "- Allowed paths: `<fill glob/files>`\n"
            "- Do NOT modify: `<fill forbidden areas>`\n\n"
            "## Deliverables & Verification\n"
            "- Deliverables: `<fill>`\n"
            "- Verification commands: `<fill>`\n"
        )
        _create_new(brief_path, brief_md)

        first_msg = (
            f"You are worker `{w}`. Read `{b_dir / 'common.md'}` and `{brief_path}` in full, "
            f"maintain your live status in `{handoff_path}`, and report back to `{boss}` on completion or blockers.\n"
        )
        _create_new(b_dir / f"msg-{w}.txt", first_msg)

        handoff_md = (
            f"# Worker Handoff Page · `{w}` ({b_dir.name})\n\n"
            "- **Status**: dispatched\n"
            f"- **Brief**: `{brief_path}`\n"
            f"- **Where I am** ({today}): Dispatched, awaiting check-in.\n"
            "- **Next**: Read brief and run initial check-in.\n\n"
            "## Files Changed\n- (none yet)\n\n"
            "## Needs Human Decision\n- (none)\n\n"
            "## Out-of-Scope Hand-offs\n- (none)\n\n"
            "## Log (Append-Only)\n"
            f"- {datetime.datetime.now().strftime('%H:%M')} dispatched by {boss}\n"
        )
        _create_new(handoff_path, handoff_md)

    return {"ok": True, "batch_dir": str(b_dir), "handoff_dir": str(h_dir), "written": written, "skipped": skipped}


# ---------- 6. Structured Wrap-Up Checker (Allowlist + Secret Scan + Slots + Rebase) ----------


def scan_text_for_secrets(text: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for lineno, line in enumerate((text or "").splitlines(), start=1):
        for kind, pat in SECRET_SCAN_PATTERNS:
            if pat.search(line):
                hits.append({"kind": kind, "line": lineno, "preview": line.strip()[:80]})
    return hits


def run_wrapup_check(
    repo: Path,
    run_dir: Optional[Path] = None,
    *,
    workdir: Optional[Path] = None,
    base_ref: str = "",
    allowlist: Optional[list[str]] = None,
    handoff_file: Optional[Path] = None,
) -> dict[str, Any]:
    """Run coordinator wrap-up acceptance checks: allowlist boundary, secret scan,
    heavy-work slot cleanliness, base-branch drift, and open blocking findings."""
    target = (workdir or repo).resolve()
    blockers: list[str] = []
    warnings: list[str] = []

    # 1. Changed files vs base_ref (or working tree)
    changed_files: list[str] = []
    rc_base, _, _ = wops_mod.run_git(target, ["rev-parse", "--verify", base_ref]) if base_ref else (1, "", "")
    if base_ref and rc_base == 0:
        rc_cf, cf_out, _ = wops_mod.run_git(target, ["diff", "--name-only", f"{base_ref}...HEAD"])
        if rc_cf == 0:
            changed_files.extend(l.strip() for l in cf_out.splitlines() if l.strip())
    rc_st, st_out, _ = wops_mod.run_git(target, ["status", "--porcelain"])
    dirty_files: list[str] = []
    if rc_st == 0:
        for line in st_out.splitlines():
            if len(line) > 3:
                rel = line[3:].strip()
                if not rel.startswith(".agent-loop"):
                    dirty_files.append(rel)
                    if rel not in changed_files:
                        changed_files.append(rel)

    # 2. Allowlist enforcement
    out_of_bounds: list[str] = []
    patterns = [p.strip() for p in (allowlist or []) if p.strip()]
    if patterns:
        for f in changed_files:
            if not any(fnmatch.fnmatch(f, pat) or f.startswith(pat.rstrip("/") + "/") for pat in patterns):
                out_of_bounds.append(f)
        if out_of_bounds:
            blockers.append(f"Out-of-bounds files outside allowlist: {', '.join(out_of_bounds[:15])}")

    # 3. Secret scan across changed files + optional handoff file
    secret_hits: list[dict[str, Any]] = []
    files_to_scan = [target / f for f in changed_files]
    if handoff_file and handoff_file.is_file():
        files_to_scan.append(handoff_file)
    for fp in files_to_scan:
        if not fp.is_file():
            continue
        try:
            if fp.stat().st_size > 2_000_000:
                continue
            txt = fp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for h in scan_text_for_secrets(txt):
            secret_hits.append({"file": str(fp), **h})
    if secret_hits:
        blockers.append(f"Potential secret/key detected in {len(secret_hits)} location(s); strip and rotate immediately")

    # 4. Base-branch behind count (rebase freshness)
    behind_commits = 0
    if base_ref and rc_base == 0:
        rc_bh, bh_out, _ = wops_mod.run_git(target, ["rev-list", "--count", f"HEAD..{base_ref}"])
        if rc_bh == 0 and bh_out.strip().isdigit():
            behind_commits = int(bh_out.strip())
            if behind_commits > 0:
                warnings.append(f"Branch is {behind_commits} commit(s) behind {base_ref}; rebase recommended before merge")

    # 5. Heavy-work slot cleanliness
    slots = slot_status(repo, reclaim=True)["state"]
    active_holders = slots.get("holders") or []
    if active_holders:
        owners = ", ".join(h["owner"] for h in active_holders)
        warnings.append(f"Heavy-work slot still held by: {owners}")

    # 6. Board findings & pending decisions
    open_blocking = 0
    pending_decisions = 0
    if run_dir is not None and (run_dir / wb_mod.BOARD_FILENAME).exists():
        b = wb_mod.list_board(run_dir)
        open_blocking = int(b.get("open_blocking_findings") or 0)
        pending_decisions = len([d for d in (b.get("decisions") or []) if d.get("status") == "pending"])
        if open_blocking > 0:
            blockers.append(f"{open_blocking} open [BLOCKING] finding(s) remain on task board")

    return {
        "ok": len(blockers) == 0,
        "workdir": str(target),
        "changed_files": changed_files,
        "dirty_files": dirty_files,
        "out_of_bounds_files": out_of_bounds,
        "secret_hits": secret_hits,
        "behind_base_commits": behind_commits,
        "active_slot_holders": active_holders,
        "open_blocking_findings": open_blocking,
        "pending_decisions": pending_decisions,
        "blockers": blockers,
        "warnings": warnings,
    }
