#!/usr/bin/env python3
"""Cross-harness bridge and traceable dialogue ledger CLI for harness-loop.

Coordinates multiple AI coding harnesses — built-in Antigravity (agy), Claude Code
(claude), and Codex (codex, incl. GPT-6.2-Sol), extensible to future harnesses —
as interchangeable Architect / Executor / Verifier / Advisor roles, supporting
cross-harness read-only consultation (`consult`), write delegation (`delegate`),
live progress inspection (`inspect*`), and git-ignored traceable dialogue logs
(`<repo>/.agent-loop/LATEST.md`) using only the Python 3 stdlib.
"""

from __future__ import annotations

import argparse
import codecs
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import provider_failover as pf  # noqa: E402
import exit_policy as ep_mod  # noqa: E402
import acp_bridge as acp_mod  # noqa: E402
import harness_registry as hreg  # noqa: E402
import harness_adapters as hadapt  # noqa: E402
import perf_engine as perf_mod  # noqa: E402
import loopd as loopd_mod  # noqa: E402


SKILL_NAME = "harness-loop"
LOOP_DIR_NAME = ".agent-loop"
MANIFEST_LOCK_FILE = ".manifest.lock"
WRITERS_DIR_NAME = ".writers"
WRITERS_LOCK_FILE = ".writers.lock"
TMUX_SOCKET_ENV = "HARNESS_LOOP_TMUX_SOCKET"
TMUX_SESSION_PREFIX = "hl-"
EVENTS_FILE = "events.jsonl"
MANIFEST_FILE = "manifest.json"
DIALOGUE_FILE = "DIALOGUE.md"
LATEST_RUN_FILE = "latest_run.txt"
LATEST_MD_FILE = "LATEST.md"
JOBS_DIR = "jobs"

HARNESSES = ("agy", "claude", "codex")
BUILTIN_HARNESSES = tuple(s.id for s in hreg.BUILTIN_HARNESS_SPECS)
ROLES_WITH_USER = ("agy", "claude", "codex", "user")


def _validate_harness_arg_type(raw: str) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return ""
    if not hreg.is_valid_harness_id(val):
        raise argparse.ArgumentTypeError(
            f"Invalid harness id {raw!r}; expected lowercase [a-z0-9][a-z0-9_-]{{0,31}}"
        )
    return val


def _validate_harness_or_list_arg_type(raw: str) -> str:
    parts = [p.strip().lower() for p in str(raw or "").split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError("Expected at least one harness id")
    for p in parts:
        if not hreg.is_valid_harness_id(p):
            raise argparse.ArgumentTypeError(
                f"Invalid harness id {p!r}; expected lowercase [a-z0-9][a-z0-9_-]{{0,31}}"
            )
    return ",".join(parts)


def _validate_role_arg_type(raw: str) -> str:
    val = str(raw or "").strip().lower()
    if val == "user" or hreg.is_valid_harness_id(val):
        return val
    raise argparse.ArgumentTypeError(
        f"Invalid role {raw!r}; expected 'user' or valid harness id [a-z0-9][a-z0-9_-]{{0,31}}"
    )

CLAUDE_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
AGY_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"
AGY_CLI_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity-cli" / "brain"
CODEX_SESSIONS_ROOT = Path.home() / ".codex" / "sessions"
CODEX_INDEX_FILE = Path.home() / ".codex" / "session_index.jsonl"

DEFAULT_MAX_ROUNDS = 2
DEFAULT_MAX_FAILOVERS = 2
TERMINAL_PHASES = ("DONE", "ESCALATED", "ABORTED")
BLOCKED_DISPATCH_PHASES = ("DONE", "ESCALATED", "ABORTED", "ABORTING", "ABORT_FAILED")
CODEX_REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
RECOVERY_MODES = ("auto", "resume", "checkpoint")
TERMINAL_JOB_STATUSES = (
    "COMPLETED",
    "BLOCKED_OR_FAILED",
    "PROCESS_EXITED_FAILED",
    "STALLED",
    "STOPPED",
    "FAILOVER_SWITCHED",
    "TIMEOUT",
)
MONOTONIC_FINAL_JOB_STATUSES = frozenset({"COMPLETED", "FAILOVER_SWITCHED", "STOPPED", "CANCELLED"})
DELIVERY_GENERATION_EVENTS = (
    "delegate_task",
    "rework",
    "rework_to_cc",
    "handoff_to_cc",
    "failover",
    "delivery",
    "cc_delivery",
)


def _bump_delivery_generation(manifest: dict[str, Any], *, force: bool = False) -> int:
    """Atomically advance authoritative delivery generation and invalidate stale PASS/UX evidence.

    Invariant (#6/#9): once a run has entered a terminal/blocked phase (`DONE`/`ESCALATED`/`ABORTED`/
    `ABORTING`/`ABORT_FAILED`), non-force callers MUST NOT bump generation or wipe signed-off evidence.
    """
    cur_gen = int(manifest.get("delivery_generation") or 0)
    if not force and str(manifest.get("phase") or "") in BLOCKED_DISPATCH_PHASES:
        return cur_gen
    next_gen = cur_gen + 1
    manifest["delivery_generation"] = next_gen
    if str(manifest.get("verdict") or "") == "PASS":
        manifest["verdict"] = "PENDING"
        manifest["verdict_head"] = ""
        manifest["verdict_head_full"] = ""
        manifest["verdict_event"] = ""
        manifest["verdict_generation"] = -1
    manifest["ux_generation"] = -1
    manifest["ux_head_full"] = ""
    return next_gen

VALID_EVENTS = (
    "audit_summary",
    "doc_pack_ready",
    "handoff_to_cc",
    "cc_progress",
    "cc_delivery",
    "verifier_audit",
    "rework",
    "rework_to_cc",
    "ux_walkthrough",
    "signoff",
    "escalate",
    "abort",
    "roster_set",
    "cross_consult",
    "cross_feedback",
    "delegate_task",
    "delivery",
    "failover",
    "reaction",
    "contract_arm",
    "contract_verify",
)

EVENT_LABELS = {
    "audit_summary": "阶段1 · 项目与用户审查",
    "doc_pack_ready": "阶段2 · 四件套规格就绪",
    "handoff_to_cc": "阶段2/3 · 派发给 Claude Code",
    "cc_progress": "阶段3 · Claude Code 进度",
    "cc_delivery": "阶段3 · Claude Code 交卷",
    "verifier_audit": "阶段4 · Post-Verifier 独立终审",
    "rework": "阶段4 · 打回返工",
    "rework_to_cc": "阶段4 · 打回 Claude Code 返工",
    "ux_walkthrough": "阶段5 · 真实用户视角体验",
    "signoff": "阶段6 · 终审放行与结项汇报",
    "escalate": "异常停机 · 升级用户裁决",
    "abort": "用户中止 · 闭环取消",
    "roster_set": "角色编排 · 更新 Harness/模型分工",
    "cross_consult": "跨端咨询 · 发起只读评审/取经",
    "cross_feedback": "跨端反馈 · 收到只读建议",
    "delegate_task": "跨端派活 · 下达修改与执行任务",
    "delivery": "执行交卷 · 成果同步入账",
    "failover": "故障转移 · 切换上游与断点续传",
    "reaction": "反馈路由 · Reaction 指纹追踪与分级升级",
    "contract_arm": "验收合约 · 冻结机器检查清单",
    "contract_verify": "验收合约 · 机器背压验证",
}

MODEL_ALIASES: dict[str, dict[str, str]] = {
    "codex": {
        "codex gpt 6 2 sol": "gpt-6.2-sol",
        "gpt 6 2 solver": "gpt-6.2-sol",
        "gpt 6 2 sol": "gpt-6.2-sol",
        "6 2 solver": "gpt-6.2-sol",
        "6 2 sol": "gpt-6.2-sol",
        "gpt6 2 sol": "gpt-6.2-sol",
        "gpt 6 2 astra": "gpt-6.2-astra",
        "6 2 astra": "gpt-6.2-astra",
        "codex gpt 6 1 sol": "gpt-6.1-sol",
        "gpt 6 1 solver": "gpt-6.1-sol",
        "gpt 6 1 sol": "gpt-6.1-sol",
        "6 1 solver": "gpt-6.1-sol",
        "6 1 sol": "gpt-6.1-sol",
        "codex gpt 6 astra": "gpt-6-astra",
        "gpt 6 astra": "gpt-6-astra",
        "6 astra": "gpt-6-astra",
        "codex gpt 6 sol": "gpt-6-sol",
        "gpt 6 sol": "gpt-6-sol",
        "6 sol": "gpt-6-sol",
        "gpt 6 1 terra": "gpt-6.1-terra",
        "gpt 6 luna": "gpt-6-luna",
        "codex auto review": "codex-auto-review",
    },
    "agy": {
        "gemini 4 neon xhigh": "gemini-4-neon-xhigh",
        "neon xhigh": "gemini-4-neon-xhigh",
        "gemini 4 neon high": "gemini-4-neon-high",
        "neon high": "gemini-4-neon-high",
        "gemini 4 carbon high": "gemini-4-carbon-high",
        "carbon high": "gemini-4-carbon-high",
        "orchestrator neon": "gemini-pro-orchestrator-neon",
        "orchestrator carbon": "gemini-pro-orchestrator",
        "claude opus 5 5 high": "claude-opus-5-5-high",
        "opus 5 5 high": "claude-opus-5-5-high",
    },
    "claude": {},
}


def now_iso() -> str:
    """Return local ISO-8601 timestamp rounded to seconds."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_prefix(text: str, length: int = 12) -> str:
    """Return lowercase hex sha256 prefix for traceability."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:length]


def _locate_bin(fallback_name: str, *candidates: Path) -> str | None:
    """Prefer active PATH binary, then portable user/system fallback paths safely."""
    try:
        found = shutil.which(fallback_name)
    except OSError:
        found = None
    if found:
        return os.path.abspath(found)
    for candidate in candidates:
        if not candidate:
            continue
        try:
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


def claude_bin() -> str | None:
    """Locate the Claude Code CLI binary."""
    return _locate_bin(
        "claude",
        Path.home() / ".local" / "bin" / "claude",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
    )


def agy_bin() -> str | None:
    """Locate the Antigravity (`agy`) CLI binary."""
    return _locate_bin(
        "agy",
        Path.home() / ".local" / "bin" / "agy",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    )


def codex_bin() -> str | None:
    """Locate the Codex CLI binary."""
    nvm_bins = sorted(Path.home().glob(".nvm/versions/node/*/bin/codex"), reverse=True)
    return _locate_bin(
        "codex",
        *nvm_bins,
        Path.home() / ".local" / "bin" / "codex",
        Path.home() / ".volta" / "bin" / "codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
    )


def tmux_bin() -> str | None:
    """Locate the native tmux binary unless disabled via HARNESS_LOOP_NO_TMUX=1."""
    if os.environ.get("HARNESS_LOOP_NO_TMUX") == "1":
        return None
    return _locate_bin(
        "tmux",
        Path("/opt/homebrew/bin/tmux"),
        Path("/usr/local/bin/tmux"),
        Path("/usr/bin/tmux"),
    )


def harness_bin(
    harness: str,
    *,
    repo: Path | str | None = None,
    trust_repo: bool = False,
) -> str | None:
    """Locate identity-verified CLI binary for any built-in, ACP preset, or trusted configured harness."""
    h = str(harness or "").strip().lower()
    if h == "agy":
        return agy_bin()
    if h == "claude":
        return claude_bin()
    if h == "codex":
        return codex_bin()
    try:
        spec = hreg.resolve_harness_spec(h, repo=repo, trust_repo=trust_repo)
    except ValueError:
        return None
    return hreg.resolve_verified_executable(spec)


def normalize_model(harness: str, raw: str | None) -> str:
    """Normalize human model labels (e.g. 'Codex GPT 6.2 Sol' / 'GPT-6.2-Sol') to harness CLI slugs."""
    if not raw:
        return ""
    cleaned = raw.strip()
    key = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
    if not key or key in ("default", "inherit", "auto", "none"):
        return ""
    return MODEL_ALIASES.get(harness, {}).get(key, cleaned)


def parse_role_spec(
    spec: str,
    *,
    repo: Path | str | None = None,
    trust_repo: bool = False,
) -> dict[str, str]:
    """Parse '<harness>[:<model>]' spec into normalized harness + model dict."""
    raw = spec.strip()
    if ":" in raw:
        harness_raw, model_raw = raw.split(":", 1)
    else:
        harness_raw, model_raw = raw, ""
    harness = harness_raw.strip().lower()
    reg = hreg.load_harness_registry(repo=repo, trust_repo=trust_repo)
    if harness not in reg:
        raise ValueError(f"Unsupported harness {harness!r}; choose from {sorted(reg.keys())}")
    return {"harness": harness, "model": normalize_model(harness, model_raw)}


def parse_track_spec(
    spec: str,
    *,
    repo: Path | str | None = None,
    trust_repo: bool = False,
) -> tuple[str, dict[str, str]]:
    """Parse '<track>=<harness>[:<model>]' into (track_name, role_spec)."""
    raw = spec.strip()
    if "=" not in raw:
        raise ValueError(f"Invalid --track spec {spec!r}; expected '<track>=<harness>[:<model>]'")
    track_name, role_raw = raw.split("=", 1)
    track = track_name.strip()
    if not track:
        raise ValueError(f"Empty track name in {spec!r}")
    return track, parse_role_spec(role_raw, repo=repo, trust_repo=trust_repo)


def run_git(repo: Path, args: list[str], timeout: int = 10) -> tuple[int, str, str]:
    """Run read-only git command inside repo with GIT_OPTIONAL_LOCKS=0 (zero index writes)."""
    try:
        env = dict(os.environ)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def resolve_git_common_dir(path: Path) -> Path | None:
    """Resolve shared `.git` common dir for both main repo and linked worktrees."""
    try:
        target = path.resolve()
    except OSError:
        return None
    if not target.exists():
        return None
    rc, out, _ = run_git(target, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    if rc == 0 and out:
        p = Path(out).resolve()
        if p.exists():
            return p
    rc2, out2, _ = run_git(target, ["rev-parse", "--git-common-dir"])
    if rc2 == 0 and out2:
        p2 = Path(out2)
        if not p2.is_absolute():
            p2 = (target / p2).resolve()
        else:
            p2 = p2.resolve()
        if p2.exists():
            return p2
    return None


def git_head_short(repo: Path) -> str:
    """Return short HEAD SHA or 'NO_GIT'."""
    rc, out, _ = run_git(repo, ["rev-parse", "--short", "HEAD"])
    return out if rc == 0 and out else "NO_GIT"


def git_head_full(repo: Path) -> str:
    """Return full 40-char HEAD SHA or ''."""
    rc, out, _ = run_git(repo, ["rev-parse", "HEAD"])
    return out if rc == 0 and out else ""


def is_git_ancestor(repo: Path, ancestor_ref: str, descendant_ref: str = "HEAD") -> bool:
    """Return True if ancestor_ref is an ancestor of descendant_ref inside repo."""
    if not ancestor_ref or ancestor_ref in ("NO_GIT", "GIT_ERROR"):
        return False
    rc, _, _ = run_git(repo, ["merge-base", "--is-ancestor", ancestor_ref, descendant_ref])
    return rc == 0


def git_status_short_checked(repo: Path) -> tuple[bool, list[str], str]:
    """Return (ok, dirty_lines, error_detail) without swallowing git failures."""
    rc, out, err = run_git(repo, ["status", "--short"])
    if rc != 0:
        return False, [], (err or out or f"git status exited {rc}").strip()
    lines = [line for line in out.splitlines() if line.strip()]
    return True, lines, ""


def git_status_short(repo: Path) -> list[str]:
    """Return git status --short lines (best-effort for display)."""
    ok, lines, _ = git_status_short_checked(repo)
    return lines if ok else []


def resolve_worktree_branch(workdir: Path) -> str:
    """Return active branch name (or empty string on detached/non-git)."""
    rc, out, _ = run_git(workdir, ["rev-parse", "--abbrev-ref", "HEAD"])
    if rc != 0 or not out or out == "HEAD":
        return ""
    return out


def sanitize_tmux_name(raw: str, max_len: int = 24) -> str:
    """Normalize arbitrary slug/label into a safe tmux session or window name."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", (raw or "").strip()).strip("-_")
    if not cleaned:
        cleaned = "work"
    return cleaned[:max_len].rstrip("-_") or "work"


def default_tmux_session_name(manifest: dict[str, Any] | None, repo: Path) -> str:
    """Compute default tmux session name `hl-<slug-or-repo>` for this loop run."""
    if manifest and manifest.get("tmux_session"):
        return sanitize_tmux_name(str(manifest["tmux_session"]), max_len=36)
    base = (manifest.get("slug") if manifest else "") or repo.resolve().name or "loop"
    return f"{TMUX_SESSION_PREFIX}{sanitize_tmux_name(str(base), max_len=28)}"


def _tmux_argv(*args: str) -> list[str]:
    """Build tmux command argv honoring optional HARNESS_LOOP_TMUX_SOCKET."""
    binary = tmux_bin() or "tmux"
    sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
    if sock:
        return [binary, "-L", sock, *args]
    return [binary, *args]


def _should_use_tmux(explicit_flag: bool | None) -> bool:
    """Decide whether to launch inside tmux (default True when tmux is installed)."""
    if explicit_flag is False:
        return False
    if explicit_flag is True:
        if not tmux_bin():
            raise ValueError("Requested --tmux, but `tmux` binary was not found.")
        return True
    return bool(tmux_bin())


def _is_job_exit_recorded(job: dict[str, Any]) -> dict[str, Any] | None:
    """Read terminal exit_file metadata for a tmux/worker job if finalized."""
    if job.get("attach_bg_id"):
        return None
    ef = str(job.get("exit_file") or "").strip()
    if not ef:
        return None
    p = Path(ef)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) and "exit_code" in data else None
    except (OSError, json.JSONDecodeError):
        return None


def _exit_data_is_clean_completed(ex: dict[str, Any] | None) -> bool:
    """True ONLY when exit metadata proves rc=0, whole process group stopped, and no cancel/timeout/supervision error."""
    if not isinstance(ex, dict) or "exit_code" not in ex:
        return False
    try:
        rc = int(ex.get("exit_code", 1))
    except (TypeError, ValueError):
        return False
    if rc != 0:
        return False
    outcome = str(ex.get("outcome") or "").strip().upper()
    if outcome and outcome != "COMPLETED":
        return False
    if ex.get("group_stopped", True) is False:
        return False
    if ex.get("timed_out") or ex.get("signal") is not None:
        return False
    if str(ex.get("error") or "").strip():
        return False
    return True


def _exit_data_status(ex: dict[str, Any]) -> str:
    """Classify finalized exit_file record into normalized job status."""
    if _exit_data_is_clean_completed(ex):
        return "COMPLETED"
    outcome = str(ex.get("outcome") or "").strip().upper()
    if outcome == "TIMED_OUT" or ex.get("timed_out"):
        return "TIMEOUT"
    if outcome == "CANCELLED" or ex.get("signal") is not None:
        return "STOPPED"
    return "PROCESS_EXITED_FAILED"


def encode_claude_project_dir(repo_path: Path) -> Path:
    """Resolve ~/.claude/projects/<encoded-cwd> directory for repo_path."""
    resolved = str(repo_path.resolve())
    encoded = re.sub(r"[^A-Za-z0-9]", "-", resolved)
    candidate = CLAUDE_PROJECTS_ROOT / encoded
    if candidate.exists():
        return candidate
    if CLAUDE_PROJECTS_ROOT.exists():
        tail = encoded.split("-")[-1]
        matches = [
            p
            for p in CLAUDE_PROJECTS_ROOT.iterdir()
            if p.is_dir() and (p.name == encoded or (tail and p.name.endswith(f"-{tail}")))
        ]
        if len(matches) == 1:
            return matches[0]
        for p in matches:
            if encoded.lstrip("-") in p.name:
                return p
    return candidate


def _canonical_workdir_key(path: Path | str | None) -> str:
    """Return a physical identity key for a directory invariant across case-insensitive aliases & symlinks.

    Invariant (#1): on case-insensitive filesystems (e.g. macOS APFS), `harness-loop` and `HARNESS-LOOP`
    refer to the exact same physical directory (`st_dev`, `st_ino`) and MUST map to the exact same claim key.
    """
    raw = str(path or "").strip()
    if not raw:
        return ""
    p = Path(raw).expanduser()
    try:
        st = p.stat()
        return f"inode:{st.st_dev}:{st.st_ino}"
    except OSError:
        pass
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    tail_parts: list[str] = []
    cur = resolved
    while True:
        try:
            st = cur.stat()
            norm_tail = "/".join(os.path.normcase(part) for part in reversed(tail_parts))
            return f"inode:{st.st_dev}:{st.st_ino}/{norm_tail}" if norm_tail else f"inode:{st.st_dev}:{st.st_ino}"
        except OSError:
            if cur.parent == cur:
                return os.path.normcase(str(resolved))
            tail_parts.append(cur.name)
            cur = cur.parent


def _same_physical_dir(p1: Path | str | None, p2: Path | str | None) -> bool:
    """Return True iff `p1` and `p2` denote the exact same physical directory (case/symlink-invariant)."""
    if not p1 or not p2:
        return False
    k1 = _canonical_workdir_key(p1)
    k2 = _canonical_workdir_key(p2)
    return bool(k1 and k2 and k1 == k2)


def query_claude_agents_checked(repo: Path | None = None) -> tuple[bool, list[dict[str, Any]], str]:
    """Call `claude agents --all --json` returning (ok, matched_agents, error_detail).
    Distinguishes real empty list from timeout/CLI/JSON failure so callers stay conservative."""
    binary = claude_bin()
    if not binary:
        return False, [], "claude CLI not found"
    try:
        proc = subprocess.run(
            [binary, "agents", "--all", "--json"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return False, [], f"claude agents failed (rc={proc.returncode}): {pf.redact_secret_like_strings(err)}"
        if not proc.stdout.strip():
            return False, [], "claude agents returned empty stdout"
        data = json.loads(proc.stdout)
        if not isinstance(data, list):
            return False, [], f"claude agents returned non-list JSON ({type(data).__name__})"
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        return False, [], f"claude agents query error: {exc}"

    if repo is None:
        return True, [item for item in data if isinstance(item, dict)], ""

    matched: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        cwd = item.get("cwd")
        if not cwd:
            continue
        try:
            if _same_physical_dir(cwd, repo):
                matched.append(item)
        except OSError:
            continue
    return True, matched, ""


def query_claude_agents(repo: Path | None = None) -> list[dict[str, Any]]:
    """Best-effort wrapper over `query_claude_agents_checked` for display/read paths."""
    ok, agents, _ = query_claude_agents_checked(repo)
    return agents if ok else []


def ensure_loop_root(repo: Path) -> Path:
    """Ensure <repo>/.agent-loop exists and is self-ignored from git."""
    root = repo / LOOP_DIR_NAME
    root.mkdir(parents=True, exist_ok=True)
    gitignore = root / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("*\n", encoding="utf-8")
    return root


def resolve_run_dir(repo: Path, run_id: str | None) -> Path:
    """Resolve run directory from explicit run_id or latest_run.txt."""
    root = repo / LOOP_DIR_NAME
    if not run_id:
        latest_file = root / LATEST_RUN_FILE
        if not latest_file.exists():
            raise FileNotFoundError(f"No {LATEST_RUN_FILE} found under {root}; run `init` first.")
        run_id = latest_file.read_text(encoding="utf-8").strip()
    run_dir = root / run_id
    if not (run_dir / MANIFEST_FILE).exists():
        raise FileNotFoundError(f"Run manifest not found: {run_dir / MANIFEST_FILE}")
    return run_dir


def default_sessions_dict() -> dict[str, dict[str, Any]]:
    """Return canonical session slot structure for all three harnesses."""
    return {
        "agy": {"session_id": "", "model": "", "transcript_path": ""},
        "claude": {"session_id": "", "bg_id": "", "name": "", "kind": "", "model": "", "jsonl_path": ""},
        "codex": {"session_id": "", "name": "", "model": "", "rollout_path": "", "last_job_id": ""},
    }


_MANIFEST_LOCK_MUTEX = threading.Lock()
_MANIFEST_RLOCKS: dict[str, threading.RLock] = {}
_MANIFEST_FDS: dict[str, tuple[Any, int, bool]] = {}


@contextmanager
def _manifest_lock(run_dir: Path, *, readonly: bool = False) -> Iterator[None]:
    """Thread-safe, re-entrant cross-process lock serializing manifest/ledger updates.

    When `readonly=True` (used by `load_manifest`/`load_events`/`cmd_status`/`cmd_view`):
    - Acquires a shared read lock (`LOCK_SH`) blocking against concurrent write transactions (`LOCK_EX`),
      so no reader can observe uncommitted mid-signoff state.
    - Reuses any outer thread-held lock without downgrading `LOCK_EX` (and upgrades to `LOCK_EX` if an
      inner writer enters under an outer read-only lock).
    - Falls back cleanly to unlocked read on read-only directories where the lock file cannot be created/opened
      for write, preserving read-only `view` / `status` / `tmux status` inspection.
    """
    key = str(run_dir.resolve())
    with _MANIFEST_LOCK_MUTEX:
        rlock = _MANIFEST_RLOCKS.setdefault(key, threading.RLock())
    rlock.acquire()
    try:
        fh, depth, is_ex = _MANIFEST_FDS.get(key, (None, 0, False))
        lock_path = run_dir / MANIFEST_LOCK_FILE
        if fh is None:
            if readonly:
                try:
                    if lock_path.exists():
                        fh = lock_path.open("r", encoding="utf-8")
                    else:
                        fh = lock_path.open("a+", encoding="utf-8")
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
                    except BaseException:
                        fh.close()
                        raise
                    is_ex = False
                except (PermissionError, OSError):
                    # Read-only directory or uncreatable lock file: no concurrent local writer can mutate
                    # manifest here; fall back gracefully to direct read.
                    yield
                    return
            else:
                run_dir.mkdir(parents=True, exist_ok=True)
                fh = lock_path.open("a+", encoding="utf-8")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                except BaseException:
                    fh.close()
                    raise
                is_ex = True
        elif not readonly and not is_ex:
            # Suggestion 1: never open a second FD to call LOCK_EX while this process holds LOCK_SH (kernel self-deadlock!).
            raise RuntimeError("Cannot upgrade read-only _manifest_lock to exclusive inside the same thread")
        _MANIFEST_FDS[key] = (fh, depth + 1, is_ex)
        try:
            yield
        finally:
            cur_fh, cur_depth, cur_ex = _MANIFEST_FDS[key]
            if cur_depth <= 1:
                _MANIFEST_FDS.pop(key, None)
                try:
                    fcntl.flock(cur_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    cur_fh.close()
            else:
                _MANIFEST_FDS[key] = (cur_fh, cur_depth - 1, cur_ex)
    finally:
        rlock.release()


def ensure_manifest_v2(manifest: dict[str, Any]) -> dict[str, Any]:
    """Upgrade legacy v1 manifests in memory while preserving backward fields."""
    manifest.setdefault("complexity", "complex")
    roster = manifest.setdefault(
        "roster",
        {
            "architect": {"harness": "agy", "model": ""},
            "executor": {"harness": "claude", "model": ""},
            "verifier": {"harness": "agy", "model": ""},
            "tracks": {},
        },
    )
    if isinstance(roster, dict):
        for role_key, fallback_h in (("architect", "agy"), ("executor", "claude"), ("verifier", "agy")):
            roster.setdefault(role_key, {"harness": fallback_h, "model": ""})
        if not isinstance(roster.get("tracks"), dict):
            roster["tracks"] = {}

    sessions = manifest.setdefault("sessions", default_sessions_dict())
    for h, defaults in default_sessions_dict().items():
        slot = sessions.setdefault(h, dict(defaults))
        for k, v in defaults.items():
            slot.setdefault(k, v)

    if manifest.get("agy_conversation_id") and not sessions["agy"].get("session_id"):
        sessions["agy"]["session_id"] = manifest["agy_conversation_id"]
    if manifest.get("agy_transcript_path") and not sessions["agy"].get("transcript_path"):
        sessions["agy"]["transcript_path"] = manifest["agy_transcript_path"]
    if manifest.get("cc_session_id") and not sessions["claude"].get("session_id"):
        sessions["claude"]["session_id"] = manifest["cc_session_id"]
    if manifest.get("cc_bg_id") and not sessions["claude"].get("bg_id"):
        sessions["claude"]["bg_id"] = manifest["cc_bg_id"]
    if manifest.get("cc_session_name") and not sessions["claude"].get("name"):
        sessions["claude"]["name"] = manifest["cc_session_name"]
    if manifest.get("cc_kind") and not sessions["claude"].get("kind"):
        sessions["claude"]["kind"] = manifest["cc_kind"]
    if manifest.get("cc_jsonl_path") and not sessions["claude"].get("jsonl_path"):
        sessions["claude"]["jsonl_path"] = manifest["cc_jsonl_path"]

    manifest.setdefault("max_rounds", DEFAULT_MAX_ROUNDS)
    manifest.setdefault("terminal_reason", "")
    manifest.setdefault("failover", {})
    manifest.setdefault("jobs", [])
    manifest.setdefault("tmux_session", "")
    manifest.setdefault("synced_cc_assistant_ts", [])
    manifest.setdefault("synced_codex_ts", [])
    manifest.setdefault("synced_delivery_ts", [])
    ep_mod.ensure_exit_policy(manifest)
    return manifest


def load_manifest(run_dir: Path) -> dict[str, Any]:
    """Read manifest.json atomically under shared re-entrant `_manifest_lock(readonly=True)`.

    Invariant (#12): EVERY public status/view/dashboard/tmux/watch reader goes through `load_manifest`,
    ensuring zero readers can ever observe an unverified mid-commit signoff `DONE`, while preserving
    read-only inspection when `.agent-loop/<run>` is non-writable.
    """
    manifest_path = run_dir / MANIFEST_FILE
    if not run_dir.exists() or not manifest_path.exists():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    with _manifest_lock(run_dir, readonly=True):
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    return ensure_manifest_v2(raw)


def save_manifest(run_dir: Path, manifest: dict[str, Any]) -> None:
    """Persist manifest.json atomically and deterministically."""
    ensure_manifest_v2(manifest)
    manifest["updated_at"] = now_iso()
    target = run_dir / MANIFEST_FILE
    tmp = run_dir / f".{MANIFEST_FILE}.{os.getpid()}.tmp"
    tmp.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, target)


def _ensure_session_slot(manifest: dict[str, Any], harness: str) -> dict[str, Any]:
    """Ensure `manifest['sessions'][harness]` exists for any built-in or extended harness."""
    sessions = manifest.setdefault("sessions", {})
    if harness not in sessions or not isinstance(sessions.get(harness), dict):
        if harness == "agy":
            sessions[harness] = {"session_id": "", "transcript_path": "", "model": ""}
        elif harness == "claude":
            sessions[harness] = {"session_id": "", "bg_id": "", "name": "", "kind": "", "jsonl_path": "", "model": ""}
        elif harness == "codex":
            sessions[harness] = {"session_id": "", "name": "", "rollout_path": "", "model": ""}
        else:
            sessions[harness] = {"session_id": "", "model": "", "transcript_path": ""}
    return sessions[harness]


def sync_manifest_session(
    manifest: dict[str, Any],
    harness: str,
    *,
    session_id: str | None = None,
    model: str | None = None,
    path: str | None = None,
    bg_id: str | None = None,
    name: str | None = None,
    kind: str | None = None,
    last_job_id: str | None = None,
) -> None:
    """Update unified sessions[harness] and sync legacy top-level fields."""
    ensure_manifest_v2(manifest)
    slot = _ensure_session_slot(manifest, harness)
    if session_id:
        slot["session_id"] = session_id
    if model:
        slot["model"] = model
    if name:
        slot["name"] = name
    if harness == "agy":
        if session_id:
            manifest["agy_conversation_id"] = session_id
        if path:
            slot["transcript_path"] = path
            manifest["agy_transcript_path"] = path
    elif harness == "claude":
        if session_id:
            manifest["cc_session_id"] = session_id
        if bg_id:
            slot["bg_id"] = bg_id
            manifest["cc_bg_id"] = bg_id
        if name:
            manifest["cc_session_name"] = name
        if kind:
            slot["kind"] = kind
            manifest["cc_kind"] = kind
        if path:
            slot["jsonl_path"] = path
            manifest["cc_jsonl_path"] = path
    elif harness == "codex":
        if path:
            slot["rollout_path"] = path
        if last_job_id:
            slot["last_job_id"] = last_job_id
    else:
        if path:
            slot["log_path"] = path
        if last_job_id:
            slot["last_job_id"] = last_job_id


def _iter_jsonl_lines(text: str) -> list[str]:
    """Split JSONL strictly on LF (`\\n`), NEVER on Unicode U+2028/U+2029/U+0085 (unlike `str.splitlines()`)."""
    if not text:
        return []
    return [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]


def _fsync_fd(fd: int) -> None:
    """Sync descriptor to stable storage; propagate real I/O errors (EIO/ENOSPC), ignoring only non-fsyncable FDs."""
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)):
            raise


def _append_jsonl_line(events_path: Path, entry: dict[str, Any]) -> None:
    """Append one JSONL record durably, safe against prior torn lines and Unicode line separators (U+2028/U+2029).

    Invariants (#7/#8/#11):
    - Escapes U+2028/U+2029 so records stay single-line even for external readers;
    - Prepends `\\n` if the existing non-empty file does not end with `\\n`;
    - Propagates real `os.fsync` I/O failures (e.g. `EIO`, `ENOSPC`) instead of suppressing them, ignoring ONLY
      `EINVAL`/`ENOTSUP`/`EOPNOTSUPP` on non-fsyncable descriptors!
    """
    raw_json = json.dumps(entry, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    payload = (raw_json + "\n").encode("utf-8")
    needs_leading_nl = False
    if events_path.exists():
        try:
            st_size = events_path.stat().st_size
            if st_size > 0:
                with events_path.open("rb") as rfh:
                    rfh.seek(-1, os.SEEK_END)
                    if rfh.read(1) != b"\n":
                        needs_leading_nl = True
        except FileNotFoundError:
            needs_leading_nl = False
    data = (b"\n" + payload) if needs_leading_nl else payload
    with events_path.open("ab") as fh:
        fh.write(data)
        fh.flush()
        _fsync_fd(fh.fileno())


def _is_consult_job_or_session(
    run_dir: Path | None,
    manifest: dict[str, Any] | None,
    *,
    job: dict[str, Any] | None = None,
    job_id: str = "",
    sid: str = "",
) -> bool:
    """Return True if the job or session represents a read-only consultation (NEVER a write delivery!)."""
    if isinstance(job, dict):
        if str(job.get("mode") or "").strip().lower() == "consult":
            return True
        if str(job.get("job_id") or "").startswith("consult-"):
            return True
    jid = str(job_id or (job.get("job_id") if isinstance(job, dict) else "") or "").strip()
    if jid.startswith("consult-"):
        return True
    if jid and isinstance(manifest, dict):
        rec = _find_job_in_manifest(manifest, jid)
        if isinstance(rec, dict) and str(rec.get("mode") or "").strip().lower() == "consult":
            return True
    eff_sid = str(sid or (job.get("session_id") if isinstance(job, dict) else "") or "").strip()
    if eff_sid and _is_consult_session_id(run_dir, manifest or {}, eff_sid):
        return True
    return False


def _event_dedup_key(ev: dict[str, Any]) -> tuple[Any, ...]:
    """Stable deduplication key: unique per-event `event_id` when present, full attestation tuple for legacy events."""
    ev_id = str(ev.get("event_id") or "").strip()
    if ev_id:
        return ("id", ev_id)
    return (
        "legacy",
        ev.get("event"),
        ev.get("timestamp"),
        ev.get("role"),
        ev.get("git_head_full"),
        ev.get("signed_off_head_full"),
        ev.get("delivery_generation"),
        ev.get("body_sha256"),
        ev.get("summary"),
    )


def _collect_pending_committed_events(manifest: Any) -> list[dict[str, Any]]:
    """Collect all durably committed events awaiting flush to events.jsonl (backward-compatible with singular key)."""
    if not isinstance(manifest, dict):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    raw_list = manifest.get("pending_committed_events")
    if isinstance(raw_list, list):
        for item in raw_list:
            if isinstance(item, dict):
                k = _event_dedup_key(item)
                if k not in seen:
                    seen.add(k)
                    out.append(item)
    legacy_single = manifest.get("committed_signoff_event")
    if isinstance(legacy_single, dict):
        k = _event_dedup_key(legacy_single)
        if k not in seen:
            seen.add(k)
            out.append(legacy_single)
    return out


def _flush_pending_committed_events(events_path: Path, manifest: dict[str, Any]) -> bool:
    """Drain WAL `pending_committed_events` into `events.jsonl` in order; clear only after every append succeeds."""
    pending = _collect_pending_committed_events(manifest)
    if not pending:
        return False
    existing_keys: set[tuple[Any, ...]] = set()
    if events_path.exists():
        for line in _iter_jsonl_lines(events_path.read_text(encoding="utf-8", errors="replace")):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    existing_keys.add(_event_dedup_key(obj))
            except json.JSONDecodeError:
                continue
    wrote_any = False
    for pev in pending:
        k = _event_dedup_key(pev)
        if k not in existing_keys:
            _append_jsonl_line(events_path, pev)
            existing_keys.add(k)
            wrote_any = True
    # Invariant (#5): even if every pending entry was already visible in OS page cache from a prior attempt whose
    # `fsync` failed with EIO, we MUST positively `fsync(events_path)` BEFORE clearing `pending_committed_events`!
    if not wrote_any and events_path.exists():
        with events_path.open("ab") as fh_sync:
            fh_sync.flush()
            _fsync_fd(fh_sync.fileno())
    manifest.pop("pending_committed_events", None)
    manifest.pop("committed_signoff_event", None)
    return True


def load_events(run_dir: Path) -> list[dict[str, Any]]:
    """Load append-only events.jsonl entries consistently under shared re-entrant `_manifest_lock(readonly=True)`."""
    events_path = run_dir / EVENTS_FILE
    manifest_path = run_dir / MANIFEST_FILE
    if not run_dir.exists() or (not events_path.exists() and not manifest_path.exists()):
        return []
    raw_text = ""
    pending_evs: list[dict[str, Any]] = []
    with _manifest_lock(run_dir, readonly=True):
        if events_path.exists():
            raw_text = events_path.read_text(encoding="utf-8", errors="replace")
        if manifest_path.exists():
            try:
                m_obj = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace"))
                # Invariant (#8): replay ALL durably committed WAL events regardless of later phase changes
                # (e.g. `abort`, retry `signoff`, or `reopen`), until they have been flushed to `events.jsonl`!
                pending_evs = _collect_pending_committed_events(m_obj)
            except (OSError, json.JSONDecodeError):
                pass
    events: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for line in _iter_jsonl_lines(raw_text):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                events.append(obj)
                seen_keys.add(_event_dedup_key(obj))
        except json.JSONDecodeError:
            continue
    for pev in pending_evs:
        k = _event_dedup_key(pev)
        if k not in seen_keys:
            events.append(pev)
            seen_keys.add(k)
    return events


def format_cc_commands(manifest: dict[str, Any]) -> dict[str, str]:
    """Build exact user-copyable CLI commands for inspecting or resuming Claude Code."""
    sid = manifest.get("cc_session_id") or ""
    bg_id = manifest.get("cc_bg_id") or ""
    name = manifest.get("cc_session_name") or ""
    target = bg_id or (f'"{name}"' if " " in name else name)
    cmds: dict[str, str] = {}
    if target:
        cmds["attach"] = f"claude attach {target}"
        cmds["logs"] = f"claude logs {target}"
    if sid:
        cmds["resume"] = f"claude --resume {sid}"
    return cmds


def format_all_harness_commands(manifest: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Build native inspect/resume/tmux commands across AGY, Claude Code, and Codex."""
    ensure_manifest_v2(manifest)
    sessions = manifest["sessions"]
    agy_sid = sessions["agy"].get("session_id") or ""
    codex_sid = sessions["codex"].get("session_id") or ""
    cc_cmds = format_cc_commands(manifest)
    cc_ref = sessions["claude"].get("session_id") or sessions["claude"].get("bg_id") or ""
    if cc_ref:
        cc_cmds["terminal_view"] = (
            f"python3 -B ~/.agents/skills/{SKILL_NAME}/scripts/loopctl.py view --claude-id {cc_ref} --last 10"
        )
    repo_str = str(manifest.get("repo") or "").strip()

    agy_cmds: dict[str, str] = {}
    if agy_sid:
        agy_cmds["uri"] = f"conversation://{agy_sid}"
        if (AGY_CLI_BRAIN_ROOT / agy_sid).exists():
            agy_cmds["cli_resume"] = f"agy --conversation {agy_sid}"
        agy_cmds["terminal_view"] = (
            f"python3 -B ~/.agents/skills/{SKILL_NAME}/scripts/loopctl.py view --agy-id {agy_sid} --last 10"
        )

    codex_cmds: dict[str, str] = {}
    if codex_sid:
        if repo_str:
            codex_cmds["resume"] = f'cd "{repo_str}" && codex resume {codex_sid}'
            codex_cmds["terminal_view"] = (
                f'python3 -B ~/.agents/skills/{SKILL_NAME}/scripts/loopctl.py view --repo "{repo_str}" --target codex'
            )
        else:
            codex_cmds["resume"] = f"codex resume {codex_sid}"

    out: dict[str, dict[str, str]] = {
        "agy": agy_cmds,
        "claude": cc_cmds,
        "codex": codex_cmds,
    }
    for h_key, h_slot in sessions.items():
        if h_key in ("agy", "claude", "codex") or not isinstance(h_slot, dict):
            continue
        h_sid = str(h_slot.get("session_id") or "").strip()
        if not h_sid:
            continue
        h_cmds: dict[str, str] = {}
        try:
            spec = hreg.resolve_harness_spec(h_key, repo=repo_str or None)
            rcmd = hadapt.build_native_resume_command(spec, Path(repo_str) if repo_str else Path("."), h_sid)
            if rcmd:
                h_cmds["resume"] = rcmd
        except ValueError:
            pass
        if repo_str:
            h_cmds["inspect"] = (
                f"python3 ~/.agents/skills/{SKILL_NAME}/scripts/loopctl.py inspect "
                f"--harness {shlex.quote(h_key)} --repo {shlex.quote(repo_str)} --json"
            )
        if h_cmds:
            out[h_key] = h_cmds
    tmux_sess = str(manifest.get("tmux_session") or "").strip()
    if not tmux_sess and manifest.get("jobs") and repo_str:
        tmux_sess = default_tmux_session_name(manifest, Path(repo_str))
    if tmux_sess:
        sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
        sock_flag = f"-L {sock} " if sock else ""
        tmux_cmds: dict[str, str] = {"session": tmux_sess, "attach": f"tmux {sock_flag}attach -t {tmux_sess}"}
        if repo_str:
            tmux_cmds["status"] = f'python3 -B ~/.agents/skills/{SKILL_NAME}/scripts/loopctl.py tmux status --repo "{repo_str}"'
        out["tmux"] = tmux_cmds
    return out


def apply_ultracode_prefix(prompt_text: str, enabled: bool) -> str:
    """Prepend `ultracode` keyword when enabled unless already present."""
    if not enabled or re.search(r"\bultracode\b", prompt_text, re.IGNORECASE):
        return prompt_text
    return f"ultracode\n\n{prompt_text.lstrip()}"


def resolve_harness_model(
    manifest: dict[str, Any],
    harness: str,
    explicit_model: str | None,
    *,
    role_name: str | None = None,
    track: str | None = None,
) -> str:
    """Resolve model slug: explicit flag > roster.tracks[track] > role > harness fallback."""
    if explicit_model is not None and explicit_model != "":
        return normalize_model(harness, explicit_model)
    roster = manifest.get("roster") or {}
    tracks = roster.get("tracks") if isinstance(roster.get("tracks"), dict) else {}
    if track and isinstance(tracks.get(track), dict):
        t_spec = tracks[track]
        if t_spec.get("harness") == harness:
            return str(t_spec.get("model") or "")
    if role_name and isinstance(roster.get(role_name), dict):
        spec = roster[role_name]
        if spec.get("harness") == harness and spec.get("model"):
            return str(spec["model"])
    for key in ("advisor", "executor", "verifier", "architect"):
        spec = roster.get(key)
        if isinstance(spec, dict) and spec.get("harness") == harness and spec.get("model"):
            return str(spec["model"])
    return ""


@contextmanager
def _path_advisory_lock(path: Path) -> Iterator[None]:
    """Acquire an advisory flock for `path` in a user-private temp dir (never pollutes target repo worktree)."""
    lock_root = Path(tempfile.gettempdir()) / f"hl-locks-{os.getuid()}"
    if lock_root.is_symlink():
        raise RuntimeError(f"Refusing symlink lock directory: {lock_root}")
    lock_root.mkdir(parents=True, exist_ok=True)
    os.chmod(lock_root, 0o700)
    try:
        key = str(path.resolve())
    except OSError:
        key = str(path)
    lock_file = lock_root / f"path-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}.lock"
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _atomic_write_text(
    path: Path,
    text: str,
    *,
    sync: bool = False,
    exclusive: bool = False,
    expected_stat: os.stat_result | None = None,
    expected_bytes: bytes | None = None,
) -> None:
    """Write text atomically via unique sibling temp file + optional fsync + os.replace.

    - `exclusive=True`: creates `path` via `O_CREAT | O_EXCL` so a concurrently created file is never overwritten.
    - Preserves original file permissions AT temp-file creation time (via `O_CREAT | O_EXCL` + `fchmod`) and
      propagates permission errors BEFORE `os.replace`.
    - When `expected_stat` / `expected_bytes` is supplied, verifies right before `os.replace` that `path` has not
      been modified concurrently; refuses to overwrite and cleans up temp file on mismatch.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = text.encode("utf-8")
    if exclusive:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags, 0o644)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                if sync:
                    _fsync_fd(fh.fileno())
        except BaseException:
            try:
                if os.path.lexists(str(path)):
                    os.unlink(str(path))
            except OSError:
                pass
            raise
        return

    target_mode: int | None = None
    if expected_stat is not None:
        target_mode = expected_stat.st_mode & 0o777
    else:
        try:
            if path.exists() and not path.is_symlink():
                target_mode = path.stat().st_mode & 0o777
        except OSError:
            target_mode = None
    create_mode = target_mode if target_mode is not None else 0o644
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), create_mode)
        try:
            if target_mode is not None:
                os.fchmod(fd, target_mode)
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                if sync:
                    _fsync_fd(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        if expected_stat is not None or expected_bytes is not None:
            # Check content first, then verify `os.fstat(rfd)` AND `os.stat(path)` (incl. `st_mode`)
            # IMMEDIATELY before `os.replace` so concurrent `chmod` during read_bytes is ALWAYS caught!
            try:
                rfd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except FileNotFoundError as exc:
                raise RuntimeError(f"Concurrent removal detected on {path}; refusing to overwrite") from exc
            try:
                if expected_bytes is not None:
                    chunks: list[bytes] = []
                    while True:
                        chunk = os.read(rfd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    if b"".join(chunks) != expected_bytes:
                        raise RuntimeError(f"Concurrent content change detected on {path}; refusing to overwrite")
                st_fd = os.fstat(rfd)
            finally:
                os.close(rfd)
            try:
                st_now = os.stat(str(path))
            except FileNotFoundError as exc:
                raise RuntimeError(f"Concurrent removal detected on {path}; refusing to overwrite") from exc
            if expected_stat is not None:
                for st_chk in (st_fd, st_now):
                    if (
                        st_chk.st_ino != expected_stat.st_ino
                        or st_chk.st_size != expected_stat.st_size
                        or st_chk.st_mtime_ns != expected_stat.st_mtime_ns
                        or (st_chk.st_mode & 0o7777) != (expected_stat.st_mode & 0o7777)
                        or st_chk.st_uid != expected_stat.st_uid
                        or st_chk.st_gid != expected_stat.st_gid
                    ):
                        raise RuntimeError(f"Concurrent modification detected on {path}; refusing to overwrite")
        os.replace(tmp, path)
    except BaseException:
        try:
            if os.path.lexists(str(tmp)):
                os.unlink(str(tmp))
        except OSError:
            pass
        raise


def _summarize_job_status(job: dict[str, Any]) -> str:
    """Compute concise status label for a recorded job without slow CLI calls."""
    recorded = str(job.get("status") or "").strip()
    if recorded in TERMINAL_JOB_STATUSES:
        return recorded
    ex = _is_job_exit_recorded(job)
    if ex is not None:
        return _exit_data_status(ex)
    pid = int(job.get("pid") or 0)
    if pid > 0 and is_pid_alive(pid):
        return "RUNNING"
    if job.get("attach_bg_id"):
        return recorded or "BACKGROUND"
    return recorded or "UNKNOWN"


def render_dialogue(repo: Path, run_dir: Path) -> Path:
    """Render DIALOGUE.md and mirror it to <repo>/.agent-loop/LATEST.md (dirty-checked)."""
    manifest = load_manifest(run_dir)
    current_head = perf_mod.fast_git_head_short(repo, fallback_fn=git_head_short)
    dialogue_path = run_dir / DIALOGUE_FILE
    latest_md_path = repo / LOOP_DIR_NAME / LATEST_MD_FILE
    latest_run_file = repo / LOOP_DIR_NAME / LATEST_RUN_FILE
    is_latest = True
    if latest_run_file.exists():
        try:
            cur_latest = latest_run_file.read_text(encoding="utf-8", errors="replace").strip()
            if cur_latest and cur_latest != run_dir.name:
                is_latest = False
        except OSError:
            pass

    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
    job_status_sigs = [f"{j.get('job_id') or ''}:{_summarize_job_status(j)}" for j in jobs[-20:]]
    extra_sig = [
        f"latest={int(is_latest)}",
        f"tmux={os.environ.get(TMUX_SOCKET_ENV, '').strip()}",
        *job_status_sigs,
    ]
    dialogue_sig = perf_mod.compute_dialogue_inputs_sig(
        repo, run_dir, manifest, run_dir / EVENTS_FILE, extra_sig_parts=extra_sig
    )
    if perf_mod.dialogue_is_clean(run_dir, dialogue_path, latest_md_path, dialogue_sig, require_latest=is_latest):
        return dialogue_path

    events = load_events(run_dir)
    base_commit = manifest.get("base_commit") or current_head

    sessions = manifest["sessions"]
    agy_id = sessions["agy"].get("session_id") or ""
    agy_link = f"[{agy_id}](conversation://{agy_id})" if agy_id else "未绑定"
    agy_log = sessions["agy"].get("transcript_path") or "—"

    cc_sid = sessions["claude"].get("session_id") or "未绑定"
    cc_kind = sessions["claude"].get("kind") or "—"
    cc_jsonl = sessions["claude"].get("jsonl_path") or "—"

    codex_sid = sessions["codex"].get("session_id") or "未绑定"
    codex_rollout = sessions["codex"].get("rollout_path") or "—"

    all_cmds = format_all_harness_commands(manifest)
    tmux_sess = default_tmux_session_name(manifest, repo) if manifest.get("tmux_session") or manifest.get("jobs") else ""
    complexity = manifest.get("complexity") or "complex"
    mode_label = "complex (ultracode)" if complexity == "complex" else "simple"

    term_reason = str(manifest.get("terminal_reason") or "").strip()
    term_part = f" · **终止原因**：`{term_reason}`" if term_reason else ""
    ep_state = ep_mod.ensure_exit_policy(manifest)
    cb_state = str((ep_state.get("circuit_breaker") or {}).get("state") or ep_mod.CIRCUIT_CLOSED)
    exit_code = str(ep_state.get("exit_reason_code") or "").strip()
    cb_part = f" · **熔断器**：`{cb_state}`"
    if exit_code:
        cb_part += f" (`{exit_code}`)"
    if ep_state.get("contract_sha256"):
        lv = ep_state.get("last_verification") or {}
        c_tag = "ALL_GREEN" if lv.get("all_green") else "PENDING"
        cb_part += f" · **合约**：`{c_tag}`"
    lines: list[str] = [
        f"# 多 Harness 闭环对话台账 · {manifest.get('slug', '')}",
        "",
        f"> **Run ID**：`{manifest.get('run_id')}` · **复杂度/模式**：`{mode_label}` · **当前阶段**：`{manifest.get('phase')}` · **终审结论**：`{manifest.get('verdict')}` · **返工轮次**：`{manifest.get('round', 0)}/{manifest.get('max_rounds', DEFAULT_MAX_ROUNDS)}`{cb_part}{term_part} · **更新**：`{manifest.get('updated_at')}`",
        "",
        "## 当前角色花名册（Role Roster）",
        "",
        "| 角色 / 赛道 | Harness | 模型 |",
        "|---|---|---|",
    ]
    roster = manifest.get("roster") or {}
    for role_key in ("architect", "executor", "verifier", "advisor"):
        spec = roster.get(role_key)
        if isinstance(spec, dict) and spec.get("harness"):
            model_disp = f"`{spec['model']}`" if spec.get("model") else "_继承全局默认_"
            lines.append(f"| **{role_key}** | `{spec['harness']}` | {model_disp} |")
    tracks = roster.get("tracks") if isinstance(roster.get("tracks"), dict) else {}
    for t_name, t_spec in tracks.items():
        if isinstance(t_spec, dict) and t_spec.get("harness"):
            model_disp = f"`{t_spec['model']}`" if t_spec.get("model") else "_继承全局默认_"
            lines.append(f"| `track:{t_name}` | `{t_spec['harness']}` | {model_disp} |")

    failover_cfg = manifest.get("failover") if isinstance(manifest.get("failover"), dict) else {}
    if failover_cfg:
        lines.extend([
            "",
            "## 上游故障转移链路（CC Switch）",
            "",
            "| Harness | 首选上游 | 备用队列（按序尝试） | 恢复策略 | 上限 |",
            "|---|---|---|---|---|",
        ])
        for h_key, policy in sorted(failover_cfg.items()):
            if not isinstance(policy, dict):
                continue
            prim = policy.get("primary") or {}
            prim_disp = f"`{prim.get('name') or prim.get('id')}`" if isinstance(prim, dict) and (prim.get("name") or prim.get("id")) else "_继承全局_"
            fbs = policy.get("fallback_providers") or []
            fb_disp = " → ".join(
                f"`{fb.get('name') or fb.get('id')}`" for fb in fbs if isinstance(fb, dict) and (fb.get("name") or fb.get("id"))
            ) or "_未设置_"
            rmode = str(policy.get("recovery_mode") or "auto")
            mfail = int(policy.get("max_failovers") or DEFAULT_MAX_FAILOVERS)
            lines.append(f"| `{h_key}` | {prim_disp} | {fb_disp} | `{rmode}` | {mfail} |")

    lines.extend([
        "",
        "## 多端会话与 Tmux 实时导航",
        "",
        "| 维度 | 标识 / 路径 | 快速查看 / 接入 |",
        "|---|---|---|",
    ])
    if tmux_sess:
        sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
        sock_flag = f"-L {sock} " if sock else ""
        lines.append(f"| **Tmux 总览实时看进度** | `tmux {sock_flag}attach -t {tmux_sess}` | Window 0 为全波总览看板（`Ctrl-b w` 选窗，`Ctrl-b d` 脱离） |")
    lines.extend([
        f"| **Antigravity (agy)** | {agy_link} | 日志：`{agy_log}` |",
        f"| **Claude Code (claude)** | `{cc_sid}` (`{cc_kind}`) | 日志：`{cc_jsonl}` |",
        f"| **Codex (codex)** | `{codex_sid}` | 日志：`{codex_rollout}` |",
        f"| **Git 基线 → 当前** | `{base_commit}` → `{current_head}` | 仓库：`{manifest.get('repo')}` |",
    ])
    for h_key, label in (("agy", "接入 AGY"), ("claude", "实时看/接管 CC"), ("codex", "接入 Codex")):
        cmds = all_cmds.get(h_key) or {}
        if cmds:
            cmd_parts = [f"`{v}`" for v in cmds.values()]
            lines.append(f"| **{label}** | {' · '.join(cmd_parts)} | 本地终端 / IDE |")
    for h_key, cmds in all_cmds.items():
        if h_key in ("agy", "claude", "codex", "tmux") or not cmds:
            continue
        cmd_parts = [f"`{v}`" for v in cmds.values()]
        lines.append(f"| **接入 {h_key}** | {' · '.join(cmd_parts)} | 本地终端 / ACP |")

    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
    if jobs:
        lines.extend([
            "",
            "## 执行任务清单（Jobs / Worktree / Tmux 窗口）",
            "",
            "| Job ID | Wave | Harness (模型) | 工作目录 / 分支 | Tmux 窗口 | 状态 |",
            "|---|---|---|---|---|---|",
        ])
        for j in jobs[-20:]:
            jid = j.get("job_id") or "-"
            wave = j.get("wave") or "-"
            h_disp = j.get("harness") or "-"
            if j.get("model"):
                h_disp = f"{h_disp}:`{j['model']}`"
            if j.get("provider_name"):
                h_disp = f"{h_disp} ({j['provider_name']})"
            wd = j.get("workdir") or str(repo)
            br = j.get("branch") or ""
            wd_disp = f"`{Path(wd).name}`" + (f" (`{br}`)" if br else "")
            t_target = j.get("tmux_target") or "-"
            st = _summarize_job_status(j)
            lines.append(f"| `{jid}` | `{wave}` | {h_disp} | {wd_disp} | `{t_target}` | `{st}` |")

    docs = manifest.get("docs") or []
    if docs:
        lines.extend(["", "## 规格与交接文档", ""])
        for doc in docs:
            doc_path = repo / doc if not Path(doc).is_absolute() else Path(doc)
            lines.append(f"- [{doc}](file://{doc_path})")

    lines.extend(["", "## 双向交接与审查时间线", ""])
    if not events:
        lines.append("_暂无事件记录。_")
    else:
        for idx, ev in enumerate(events, 1):
            label = EVENT_LABELS.get(ev.get("event", ""), ev.get("event", "event"))
            role = ev.get("role", "unknown").upper()
            ts = ev.get("timestamp", "")
            head = ev.get("git_head", "")
            summary = ev.get("summary", "")
            body_hash = ev.get("body_sha256", "")
            commits = ev.get("commits") or ""
            verdict = ev.get("verdict") or ""
            target = ev.get("target") or ""
            model_used = ev.get("model") or ""
            lines.append(f"### {idx}. [{role}] {label}（{ts}）")
            meta_bits = [f"事件：`{ev.get('event')}`", f"HEAD：`{head}`", f"摘要哈希：`{body_hash}`"]
            if target:
                meta_bits.append(f"目标：`{target}`")
            if model_used:
                meta_bits.append(f"模型：`{model_used}`")
            if verdict:
                meta_bits.append(f"裁决：`{verdict}`")
            if commits:
                meta_bits.append(f"提交：`{commits}`")
            lines.append("- " + " · ".join(meta_bits))
            if summary:
                lines.append(f"- **摘要**：{summary}")
            body = (ev.get("body") or "").rstrip()
            if body:
                lines.extend(["", "<details>", "<summary>展开完整内容</summary>", "", body, "", "</details>"])
            lines.append("")

    content = "\n".join(lines).rstrip() + "\n"
    _atomic_write_text(dialogue_path, content)
    if is_latest:
        _atomic_write_text(latest_md_path, content)
    perf_mod.write_dialogue_sig(run_dir, dialogue_sig, dialogue_path, latest_md_path, require_latest=is_latest)
    return dialogue_path


def _redact_obj(val: Any) -> Any:
    """Recursively redact secret-named fields and secret-like tokens before ledger persistence."""
    return pf.redact_secrets_in_obj(val)


def append_event(
    repo: Path,
    run_dir: Path,
    *,
    role: str,
    event: str,
    summary: str,
    body: str,
    phase: str | None = None,
    verdict: str | None = None,
    terminal_reason: str | None = None,
    commits: str | None = None,
    extra: dict[str, Any] | None = None,
    force_phase: bool = False,
    skip_round_increment: bool = False,
    pinned_head_full: str = "",
    expected_live_head_full: str = "",
    post_event_manifest_fn: Callable[[dict[str, Any]], None] | None = None,
    skip_delivery_gen_bump: bool = False,
) -> dict[str, Any]:
    """Append one structured event to events.jsonl, update manifest monotonically, and re-render DIALOGUE.md."""
    safe_summary = pf.redact_secret_like_strings(summary)
    safe_body = pf.redact_secret_like_strings(body)
    safe_extra = _redact_obj(extra) if extra else None
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        pre_commit_manifest = json.loads(json.dumps(manifest)) if expected_live_head_full else None
        if expected_live_head_full:
            live_head_check = git_head_full(repo)
            if live_head_check != expected_live_head_full:
                raise RuntimeError(
                    f"HEAD moved before event commit ({expected_live_head_full[:12]} -> {live_head_check[:12]})"
                )
        if pinned_head_full:
            cur_head_full = pinned_head_full
            cur_head_short = pinned_head_full[:7]
        else:
            cur_head_short = git_head_short(repo)
            cur_head_full = git_head_full(repo)
        cur_phase = str(manifest.get("phase") or "")
        effective_phase = phase
        if phase:
            # Monotonic terminal phase guard: late watch/delegate/failover events MUST NOT regress
            # ANY terminal/blocked phase (DONE / ESCALATED / ABORTED / ABORT_FAILED / ABORTING)!
            if not force_phase:
                if cur_phase in ("DONE", "ESCALATED", "ABORTED", "ABORT_FAILED") and phase != cur_phase:
                    effective_phase = None
                elif cur_phase == "ABORTING" and phase not in ("ABORTING", "ABORTED", "ABORT_FAILED"):
                    effective_phase = None
        is_late_after_terminal = (
            (not force_phase)
            and (cur_phase in BLOCKED_DISPATCH_PHASES)
            and not (cur_phase == "ABORTING" and effective_phase in ("ABORTED", "ABORT_FAILED"))
        )
        # R34 #1: Atomically check INSIDE `_manifest_lock` across ALL dispatch paths (`delegate`, `failover`,
        # `dispatch-cc`, `send-cc`) whether the dispatched job ALREADY reached a terminal status before this
        # delayed dispatch event ran. If so, record audit log ONLY without regressing phase/verdict/generation!
        is_late_dispatch_after_job_terminal = False
        if event in ("delegate_task", "rework", "rework_to_cc", "handoff_to_cc", "failover") and isinstance(safe_extra, dict):
            disp_jid = str(safe_extra.get("job_id") or "").strip()
            if disp_jid:
                disp_j = _find_job_in_manifest(manifest, disp_jid)
                if disp_j is not None:
                    disp_st = str(disp_j.get("status") or "").strip().upper()
                    wal_deliv_ev, _ = _find_recorded_delivery_event(run_dir, job_id=disp_jid, manifest=manifest)
                    if bool(disp_j.get("delivery_synced")) or wal_deliv_ev is not None or disp_st in (
                        "COMPLETED", "FAILED", "PROCESS_EXITED_FAILED", "BLOCKED_OR_FAILED",
                        "TIMEOUT", "STOPPED", "CANCELLED", "ABORTED", "FAILOVER_SWITCHED",
                    ):
                        is_late_dispatch_after_job_terminal = True
        skip_manifest_mutation = is_late_after_terminal or is_late_dispatch_after_job_terminal
        # Invariant (#6/#9): a late event after terminal run OR after its own job finished MUST NOT mutate
        # manifest phase, delivery_generation, verdict*, ux_*, round, or terminal_reason!
        if not skip_manifest_mutation:
            if effective_phase:
                manifest["phase"] = effective_phase
            if event in DELIVERY_GENERATION_EVENTS and not skip_delivery_gen_bump:
                _bump_delivery_generation(manifest, force=force_phase)
        cur_gen = int(manifest.get("delivery_generation") or 0)

        if not skip_manifest_mutation:
            if verdict:
                if verdict == "PASS" and event != "verifier_audit":
                    raise ValueError("Only `--event verifier_audit` may set `--verdict PASS`")
                manifest["verdict"] = verdict
                if verdict == "PASS":
                    manifest["verdict_head"] = cur_head_short
                    manifest["verdict_head_full"] = cur_head_full
                    manifest["verdict_event"] = "verifier_audit"
                    manifest["verdict_generation"] = cur_gen
                elif verdict in ("PENDING", "NEEDS_FIX"):
                    manifest["verdict_head"] = ""
                    manifest["verdict_head_full"] = ""
                    manifest["verdict_event"] = ""
                    manifest["verdict_generation"] = -1
            if event == "ux_walkthrough":
                manifest["ux_generation"] = cur_gen
                manifest["ux_head_full"] = cur_head_full
            if event == "signoff" and cur_head_full:
                manifest["signed_off_head_full"] = cur_head_full
            if terminal_reason is not None:
                if (
                    force_phase
                    or cur_phase not in BLOCKED_DISPATCH_PHASES
                    or effective_phase in ("ABORTED", "ABORT_FAILED", "DONE", "ESCALATED")
                ):
                    manifest["terminal_reason"] = pf.redact_secret_like_strings(terminal_reason)
            if event in ("rework_to_cc", "rework") and not skip_round_increment:
                manifest["round"] = int(manifest.get("round", 0)) + 1

        entry: dict[str, Any] = {
            "event_id": secrets.token_hex(8),
            "timestamp": now_iso(),
            "logged_epoch": round(time.time(), 6),
            "role": role,
            "event": event,
            "summary": safe_summary,
            "body": safe_body,
            "body_sha256": sha256_prefix(safe_body or safe_summary),
            "git_head": cur_head_short,
            "git_head_full": cur_head_full,
            "delivery_generation": cur_gen,
        }
        if is_late_after_terminal:
            entry["late_after_terminal"] = True
        if is_late_dispatch_after_job_terminal:
            entry["late_dispatch_log"] = True
        if effective_phase and not skip_manifest_mutation:
            entry["phase"] = effective_phase
        if verdict and not skip_manifest_mutation:
            entry["verdict"] = verdict
        if commits:
            entry["commits"] = commits
        if safe_extra:
            entry.update(safe_extra)

        events_path = run_dir / EVENTS_FILE

        if expected_live_head_full:
            # Invariant (#11/#12, True Zero-Split 2PC Prepare -> Verify -> Single Atomic Commit Point):
            # 1. Prepare: persist ONLY manifest.json with phase="SIGNING_OFF", signoff_verified=False
            #    (NO signed_off_head_full, NO committed_signoff_event, ZERO writes to events.jsonl!).
            # 2. Final Verify: re-check live HEAD == expected_live_head_full BEFORE committing DONE.
            #    If drifted, restore pre_commit_manifest and append ONLY `signoff_reverted` (events.jsonl never
            #    received an unverified `signoff` row!).
            # 3. Single Atomic Commit Point: ONE POSIX os.replace flipping manifest.json to phase="DONE",
            #    signoff_verified=True, embedding `committed_signoff_event` (already verified in Step 2!),
            #    followed by torn-line-safe `_append_jsonl_line` and cleanup of the embedded copy.
            live_head_pre_write = git_head_full(repo)
            if live_head_pre_write != expected_live_head_full:
                raise RuntimeError(
                    f"HEAD moved before event commit ({expected_live_head_full[:12]} -> {live_head_pre_write[:12]})"
                )
            prepared_manifest = json.loads(json.dumps(manifest))
            prior_pending = _collect_pending_committed_events(prepared_manifest)
            prepared_manifest["phase"] = "SIGNING_OFF"
            prepared_manifest["signoff_verified"] = False
            prepared_manifest["pending_signoff_head_full"] = expected_live_head_full
            prepared_manifest.pop("signed_off_head_full", None)
            prepared_manifest.pop("committed_signoff_event", None)
            # Invariant (#8): NEVER drop prior unflushed committed events during Prepare!
            if prior_pending:
                prepared_manifest["pending_committed_events"] = prior_pending
            save_manifest(run_dir, prepared_manifest)

            verified_head = git_head_full(repo)
            if verified_head != expected_live_head_full:
                restored_m = pre_commit_manifest if pre_commit_manifest is not None else prepared_manifest
                if pre_commit_manifest is not None:
                    save_manifest(run_dir, pre_commit_manifest)
                if _flush_pending_committed_events(events_path, restored_m):
                    save_manifest(run_dir, restored_m)
                revert_entry = {
                    "timestamp": now_iso(),
                    "role": role,
                    "event": f"{event}_reverted",
                    "summary": f"HEAD 在提交边界变化 ({expected_live_head_full[:12]} -> {verified_head[:12]})，已自动回滚",
                    "body": "",
                    "git_head": verified_head[:7] if verified_head else "",
                    "git_head_full": verified_head,
                    "expected_head_full": expected_live_head_full,
                }
                _append_jsonl_line(events_path, revert_entry)
                render_dialogue(repo, run_dir)
                raise RuntimeError(
                    f"HEAD moved at signoff commit boundary ({expected_live_head_full[:12]} -> {verified_head[:12]}); signoff rolled back"
                )

            manifest["signoff_verified"] = True
            manifest.pop("pending_signoff_head_full", None)
            # Invariant (#8): collect ALL prior pending events (including legacy `committed_signoff_event`)
            # BEFORE removing the legacy key so an unflushed R13 signoff is NEVER dropped on retry!
            pending_list = _collect_pending_committed_events(manifest)
            manifest.pop("committed_signoff_event", None)
            if not any(_event_dedup_key(e) == _event_dedup_key(entry) for e in pending_list):
                pending_list.append(entry)
            manifest["pending_committed_events"] = pending_list
            save_manifest(run_dir, manifest)
            _flush_pending_committed_events(events_path, manifest)
            save_manifest(run_dir, manifest)
        else:
            # Invariant (#8 / R33 #3): flush any prior WAL committed events BEFORE appending any new event,
            # then apply any atomic post-event manifest update (e.g. synced_*_ts + delivery_synced) BEFORE
            # the single atomic `save_manifest`, eliminating Window-B dual-write drift completely!
            _flush_pending_committed_events(events_path, manifest)
            _append_jsonl_line(events_path, entry)
            if post_event_manifest_fn is not None:
                post_event_manifest_fn(manifest)
            save_manifest(run_dir, manifest)

        dialogue_path = render_dialogue(repo, run_dir)
        entry["dialogue_md"] = str(dialogue_path)
        return entry


def read_prompt_or_body(text_arg: str | None, file_arg: str | None) -> str:
    """Resolve content from --body/--prompt or --body-file/--prompt-file."""
    if file_arg:
        return Path(file_arg).read_text(encoding="utf-8")
    return text_arg or ""


def find_agy_transcript(agy_id: str) -> Path | None:
    """Locate AGY transcript.jsonl across both desktop and CLI brain directories."""
    for root in (AGY_BRAIN_ROOT, AGY_CLI_BRAIN_ROOT):
        candidate = root / agy_id / ".system_generated" / "logs" / "transcript.jsonl"
        if candidate.exists():
            return candidate
    return None


def list_recent_agy_sessions(limit: int = 8) -> list[dict[str, str]]:
    """List recent AGY conversation directories from desktop and CLI roots."""
    entries: list[tuple[float, dict[str, str]]] = []
    for source, root in (("desktop", AGY_BRAIN_ROOT), ("cli", AGY_CLI_BRAIN_ROOT)):
        if not root.exists():
            continue
        for d in root.iterdir():
            t = d / ".system_generated" / "logs" / "transcript.jsonl"
            if d.is_dir() and t.exists():
                entries.append(
                    (t.stat().st_mtime, {"agy_id": d.name, "source": source, "transcript": str(t)})
                )
    entries.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in entries[:limit]]


def find_cc_jsonl_global(claude_id: str) -> Path | None:
    """Locate a Claude Code JSONL globally by full UUID or 8-char bg_id prefix."""
    cid = (claude_id or "").strip()
    if not cid or not CLAUDE_PROJECTS_ROOT.exists():
        return None
    direct_matches = sorted(
        CLAUDE_PROJECTS_ROOT.glob(f"*/{cid}.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if direct_matches:
        return direct_matches[0]
    prefix_matches = sorted(
        CLAUDE_PROJECTS_ROOT.glob(f"*/{cid}-*.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if prefix_matches:
        return prefix_matches[0]
    for agent in query_claude_agents(None):
        if agent.get("id") == cid or agent.get("sessionId") == cid:
            full_sid = str(agent.get("sessionId") or "")
            if full_sid:
                hits = list(CLAUDE_PROJECTS_ROOT.glob(f"*/{full_sid}.jsonl"))
                if hits:
                    return hits[0]
    return None


def find_cc_jsonl(repo: Path, session_id: str | None) -> Path | None:
    """Locate the JSONL transcript file for a Claude Code session.

    When session_id is explicitly provided, never fall back to another session's log.
    """
    proj_dir = encode_claude_project_dir(repo)
    if session_id:
        direct = proj_dir / f"{session_id}.jsonl"
        if direct.exists():
            return direct
        if len(session_id) < 36 and proj_dir.exists():
            pref = sorted(
                (p for p in proj_dir.glob(f"{session_id}-*.jsonl") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if pref:
                return pref[0]
        global_hit = find_cc_jsonl_global(session_id)
        if global_hit:
            return global_hit
        return None
    if proj_dir.exists():
        candidates = sorted(
            (p for p in proj_dir.glob("*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return candidates[0]
    return None


def _open_safe_readonly(path: Path) -> io.BufferedReader:
    """Open a validated non-symlink file for reading via `O_NOFOLLOW` (shared boundary across all log/artifact readers)."""
    ok_p, reason_p = _validate_public_reply_path(path)
    if not ok_p:
        raise RuntimeError(f"Refusing to read untrusted/symlinked path ({reason_p}): {path}")
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _open_safe_job_log_writer(path: Path) -> io.TextIOWrapper:
    """Create/truncate a job log file safely without ever following or truncating symlinks (`O_NOFOLLOW`)."""
    ok_p, reason_p = _validate_public_reply_path(path)
    if not ok_p:
        raise RuntimeError(f"Refusing to write untrusted/symlinked job log path ({reason_p}): {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    ok_p2, reason_p2 = _validate_public_reply_path(path)
    if not ok_p2:
        raise RuntimeError(f"Refusing to write untrusted/symlinked job log path ({reason_p2}): {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        return os.fdopen(fd, "w", encoding="utf-8", buffering=1)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _safe_job_artifact_path(path: Path | str | None) -> Path | None:
    """Return `Path` iff it exists and passes the shared non-symlink artifact boundary; else `None`."""
    if not path:
        return None
    p = Path(str(path))
    ok_p, _ = _validate_public_reply_path(p)
    if not ok_p or not p.exists():
        return None
    return p


def read_cc_session_meta(path: Path) -> dict[str, str]:
    """Extract sessionId, cwd, and gitBranch from the head of a Claude JSONL file (refusing symlinks via O_NOFOLLOW)."""
    meta = {"session_id": "", "cwd": "", "git_branch": ""}
    try:
        with _open_safe_readonly(path) as raw_fh:
            for _ in range(30):
                bline = raw_fh.readline()
                if not bline:
                    break
                line = bline.decode("utf-8", errors="replace")
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("sessionId") and not meta["session_id"]:
                    meta["session_id"] = str(rec["sessionId"])
                if rec.get("cwd") and not meta["cwd"]:
                    meta["cwd"] = str(rec["cwd"])
                if rec.get("gitBranch") and not meta["git_branch"]:
                    meta["git_branch"] = str(rec["gitBranch"])
                if meta["cwd"] and meta["session_id"]:
                    break
    except (OSError, RuntimeError):
        return meta
    if not meta["session_id"]:
        meta["session_id"] = path.stem
    return meta


def _read_tail_lines_with_size(
    path: Path,
    max_bytes: int = 4 * 1024 * 1024,
    *,
    min_offset: int = 0,
    max_offset: int | None = None,
) -> tuple[list[str], int]:
    """Read tail lines via single `O_NOFOLLOW` descriptor + `os.fstat` (zero TOCTOU, rejects symlinks)."""
    try:
        with _open_safe_readonly(path) as fh:
            size = int(os.fstat(fh.fileno()).st_size)
            end = min(size, max_offset) if (max_offset is not None and max_offset >= 0) else size
            if min_offset > 0 and end <= min_offset:
                return [], size
            if end <= 0:
                return [], size
            start = max(0, min_offset)
            if end - start > max_bytes:
                start = end - max_bytes
            to_read = max(0, end - start)
            if start > 0:
                fh.seek(start)
                raw = fh.read(to_read).decode("utf-8", errors="replace")
                if min_offset > 0 and start == min_offset:
                    return _iter_jsonl_lines(raw), size
                lines = _iter_jsonl_lines(raw)
                return (lines[1:] if len(lines) > 1 else lines), size
            return _iter_jsonl_lines(fh.read(to_read).decode("utf-8", errors="replace")), size
    except (OSError, RuntimeError):
        return [], 0


def _read_tail_lines(path: Path, max_bytes: int = 4 * 1024 * 1024, *, min_offset: int = 0) -> list[str]:
    """Read tail lines efficiently without loading huge logs, honoring optional min_offset (rejecting symlinks)."""
    lines, _ = _read_tail_lines_with_size(path, max_bytes=max_bytes, min_offset=min_offset)
    return lines


def _extract_claude_content_summary(content: Any) -> tuple[str, list[str]]:
    """Extract readable text and tool names from a Claude message content field."""
    if isinstance(content, str):
        text = content.strip()
        if text.startswith("<task-notification>"):
            first = text.splitlines()[1] if len(text.splitlines()) > 1 else text
            return f"[task-notification] {first[:140]}", []
        return text, []
    if not isinstance(content, list):
        return "", []
    texts: list[str] = []
    tools: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif btype == "tool_use":
            name = block.get("name") or "tool"
            tools.append(str(name))
        elif btype == "tool_result":
            tools.append("tool_result")
    return "\n".join(texts).strip(), tools


def _parse_iso_age_seconds(ts: str | None) -> float | None:
    """Return seconds elapsed since an ISO-8601 timestamp, or None on parse error."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
    except ValueError:
        return None


def parse_cc_jsonl_tail(
    path: Path,
    tail_turns: int,
    *,
    include_full_text: bool = False,
    min_offset: int = 0,
    max_offset: int | None = None,
    max_ts_incl: float = 0.0,
    max_ts_excl: float = 0.0,
) -> dict[str, Any]:
    """Parse recent turns and latest assistant/user telemetry from a Claude JSONL log."""
    lines, file_size = _read_tail_lines_with_size(path, min_offset=min_offset, max_offset=max_offset)
    turns: list[dict[str, Any]] = []
    last_record_type: str | None = None
    last_record_ts: str | None = None
    last_stop_reason: str | None = None
    last_assistant_text_msg: dict[str, Any] | None = None
    has_stop_failure = False

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        ts = rec.get("timestamp")
        if ts and (max_ts_incl > 0.0 or max_ts_excl > 0.0):
            ts_ep = parse_iso_epoch(str(ts))
            if ts_ep > 0.0:
                if max_ts_excl > 0.0 and ts_ep >= max_ts_excl:
                    break
                if max_ts_incl > 0.0 and ts_ep > max_ts_incl:
                    break
        if rtype:
            last_record_type = rtype
        if ts:
            last_record_ts = ts
        if rtype == "StopFailure":
            has_stop_failure = True

        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        if rtype not in ("user", "assistant") or not msg:
            continue

        text, tools = _extract_claude_content_summary(msg.get("content"))
        if text:
            text = pf.redact_secret_like_strings(text)
        sr = msg.get("stop_reason")
        if rtype == "assistant" and sr:
            last_stop_reason = sr
            has_stop_failure = False

        if rtype == "user" and not text and tools == ["tool_result"]:
            continue

        turn = {
            "role": rtype,
            "timestamp": ts,
            "stop_reason": sr,
            "tools": tools,
            "text": text,
        }
        turns.append(turn)
        if rtype == "assistant" and text:
            last_assistant_text_msg = turn

    recent = turns[-tail_turns:] if tail_turns > 0 else turns
    for item in recent:
        item["text_preview"] = (
            item["text"][:1200] + "\n...[truncated]"
            if len(item["text"]) > 1200
            else item["text"]
        )

    return {
        "jsonl_path": str(path),
        "file_size_bytes": file_size,
        "last_record_type": last_record_type,
        "last_record_ts": last_record_ts,
        "last_record_age_sec": round(_parse_iso_age_seconds(last_record_ts) or -1, 1),
        "last_stop_reason": last_stop_reason,
        "has_stop_failure": has_stop_failure,
        "last_assistant_message": last_assistant_text_msg,
        "recent_turns": [
            (dict(t) if include_full_text else {k: v for k, v in t.items() if k != "text"})
            for t in recent
        ],
    }


def classify_cc_state(agent_entry: dict[str, Any] | None, jsonl_info: dict[str, Any] | None) -> str:
    """Normalize Claude Code live state into RUNNING, IDLE_COMPLETED, BLOCKED_OR_FAILED, or UNKNOWN."""
    if agent_entry:
        status = agent_entry.get("status")
        state = agent_entry.get("state")
        if status == "busy" or state == "running":
            return "RUNNING"
        if state in ("blocked", "failed"):
            return "BLOCKED_OR_FAILED"
        if status == "idle" or state == "done":
            if jsonl_info and jsonl_info.get("has_stop_failure"):
                return "BLOCKED_OR_FAILED"
            return "IDLE_COMPLETED"

    if jsonl_info:
        if jsonl_info.get("has_stop_failure"):
            return "BLOCKED_OR_FAILED"
        age = jsonl_info.get("last_record_age_sec", -1)
        if jsonl_info.get("last_stop_reason") == "end_turn" and jsonl_info.get("last_assistant_message"):
            return "IDLE_COMPLETED"
        if 0 <= age < 180 and jsonl_info.get("last_stop_reason") == "tool_use":
            return "RUNNING"
        if jsonl_info.get("last_assistant_message"):
            return "IDLE_COMPLETED"
    return "UNKNOWN"


def lookup_codex_thread_names() -> dict[str, str]:
    """Read thread_name mapping from ~/.codex/session_index.jsonl."""
    names: dict[str, str] = {}
    try:
        if not CODEX_INDEX_FILE.exists():
            return names
        content = CODEX_INDEX_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return names
    for raw in _iter_jsonl_lines(content):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("id") and obj.get("thread_name"):
            names[str(obj["id"])] = str(obj["thread_name"])
    return names


def read_codex_session_meta(path: Path) -> dict[str, Any]:
    """Read the leading session_meta payload from a Codex rollout JSONL (refusing symlinks via O_NOFOLLOW)."""
    try:
        with _open_safe_readonly(path) as raw_fh:
            for _ in range(10):
                bline = raw_fh.readline()
                if not bline:
                    break
                line = bline.decode("utf-8", errors="replace")
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("type") == "session_meta":
                    pl = rec.get("payload")
                    return pl if isinstance(pl, dict) else {}
    except (OSError, RuntimeError):
        return {}
    return {}


def find_codex_rollout(repo: Path, session_id: str | None) -> Path | None:
    """Locate Codex rollout-*.jsonl matching session_id or repo cwd."""
    if not CODEX_SESSIONS_ROOT.exists():
        return None
    if session_id:
        matches = sorted(
            CODEX_SESSIONS_ROOT.rglob(f"*{session_id}.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if matches:
            return matches[0]
        return None

    repo_resolved = repo.resolve()
    candidates = sorted(
        CODEX_SESSIONS_ROOT.rglob("rollout-*.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for p in candidates[:60]:
        meta = read_codex_session_meta(p)
        cwd = meta.get("cwd")
        if not cwd:
            continue
        try:
            if _same_physical_dir(cwd, repo):
                return p
        except OSError:
            continue
    return None


def _extract_codex_message_text(content: Any) -> str:
    """Extract text from Codex response_item content list."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts).strip()


def parse_codex_rollout_tail(
    path: Path,
    tail_turns: int,
    *,
    include_full_text: bool = False,
    min_offset: int = 0,
    max_offset: int | None = None,
    max_ts_incl: float = 0.0,
    max_ts_excl: float = 0.0,
) -> dict[str, Any]:
    """Parse session_meta, recent turns, and task_complete from a Codex rollout JSONL."""
    meta = read_codex_session_meta(path)
    lines, file_size = _read_tail_lines_with_size(path, min_offset=min_offset, max_offset=max_offset)
    turns: list[dict[str, Any]] = []
    last_event_type: str | None = None
    last_event_ts: str | None = None
    last_task_complete: dict[str, Any] | None = None
    last_assistant_msg: dict[str, Any] | None = None
    has_aborted = False

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        ts = rec.get("timestamp")
        if ts and (max_ts_incl > 0.0 or max_ts_excl > 0.0):
            ts_ep = parse_iso_epoch(str(ts))
            if ts_ep > 0.0:
                if max_ts_excl > 0.0 and ts_ep >= max_ts_excl:
                    break
                if max_ts_incl > 0.0 and ts_ep > max_ts_incl:
                    break
        pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        ptype = pl.get("type")

        if ts:
            last_event_ts = ts
        if rtype:
            last_event_type = f"{rtype}/{ptype}" if ptype else str(rtype)

        if rtype == "turn_context" or (rtype == "event_msg" and ptype in ("task_started", "user_message")):
            last_task_complete = None
            last_assistant_msg = None
            has_aborted = False
        elif rtype == "event_msg" and ptype == "turn_aborted":
            has_aborted = True
        elif rtype == "event_msg" and ptype == "task_complete":
            has_aborted = False
            msg_text = pf.redact_secret_like_strings(str(pl.get("last_agent_message") or "").strip())
            if msg_text or last_task_complete is None:
                last_task_complete = {
                    "timestamp": ts,
                    "text": msg_text,
                    "error": pf.redact_secrets_in_obj(pl.get("error")),
                }
        elif rtype == "response_item" and ptype == "message":
            role = pl.get("role")
            if role not in ("user", "assistant"):
                continue
            text = _extract_codex_message_text(pl.get("content"))
            if not text:
                continue
            text = pf.redact_secret_like_strings(text)
            if role == "user" and (
                text.startswith("# AGENTS.md instructions")
                or text.startswith("<environment_context>")
                or text.startswith("<permissions instructions>")
                or text.startswith("<collaboration_mode>")
            ):
                continue
            if role == "user":
                last_task_complete = None
                last_assistant_msg = None
                has_aborted = False
            turn = {"role": role, "timestamp": ts, "text": text}
            turns.append(turn)
            if role == "assistant":
                last_assistant_msg = turn

    final_msg = None
    if last_task_complete and last_task_complete.get("text"):
        final_msg = {"role": "codex", "timestamp": last_task_complete["timestamp"], "text": last_task_complete["text"]}
    elif last_assistant_msg:
        final_msg = last_assistant_msg

    recent = turns[-tail_turns:] if tail_turns > 0 else turns
    for item in recent:
        item["text_preview"] = (
            item["text"][:1200] + "\n...[truncated]"
            if len(item["text"]) > 1200
            else item["text"]
        )

    return {
        "rollout_path": str(path),
        "session_id": meta.get("id") or "",
        "cwd": meta.get("cwd") or "",
        "originator": meta.get("originator") or "",
        "file_size_bytes": file_size,
        "last_event_type": last_event_type,
        "last_event_ts": last_event_ts,
        "last_event_age_sec": round(_parse_iso_age_seconds(last_event_ts) or -1, 1),
        "has_task_complete": last_task_complete is not None,
        "task_complete_ts": last_task_complete["timestamp"] if last_task_complete else None,
        "has_aborted": has_aborted,
        "last_assistant_message": final_msg,
        "recent_turns": [
            (dict(t) if include_full_text else {k: v for k, v in t.items() if k != "text"})
            for t in recent
        ],
    }


def _pid_exists_syscall(pid: int | None) -> bool:
    """Instant O(1) POSIX check whether pid exists (zero subprocesses)."""
    if not pid or pid <= 0:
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


def _pgid_exists_syscall(pgid: int | None) -> bool:
    """Instant O(1) POSIX check whether ANY process in process group `pgid` exists."""
    if not pgid or pgid <= 0:
        return False
    try:
        os.kill(-pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def is_pid_alive(pid: int | None) -> bool:
    """Return True if a local OS process with pid is currently alive (and not a zombie)."""
    if not _pid_exists_syscall(pid):
        return False
    try:
        ps = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        stat = ps.stdout.strip()
        if ps.returncode == 0 and stat.startswith("Z"):
            return False
    except (OSError, subprocess.SubprocessError):
        pass
    return True


def _probe_process_group_state(
    pid: int | None, pgid: int | None, *, exclude_pids: set[int] | frozenset[int] = frozenset()
) -> tuple[str, str]:
    """3-state process/group liveness check: returns ('STOPPED'|'ALIVE'|'UNKNOWN', detail)."""
    p = int(pid or 0)
    g = int(pgid or 0)
    excl = {str(x) for x in exclude_pids if x}
    if g > 1:
        if not _pgid_exists_syscall(g):
            # Whole process group is positively gone; double-check standalone pid if different
            if p > 0 and p != g and str(p) not in excl and _pid_exists_syscall(p):
                try:
                    actual_g = os.getpgid(p)
                except ProcessLookupError:
                    return "STOPPED", ""
                except OSError as exc:
                    return "UNKNOWN", f"getpgid({p}) failed: {exc}"
                if actual_g != g:
                    return "UNKNOWN", f"pid={p} pgid mismatch (actual={actual_g}, expected={g})"
                return ("ALIVE", f"pid={p} still alive") if is_pid_alive(p) else ("STOPPED", "")
            return "STOPPED", ""
        # Group exists in kernel; check if any non-zombie member remains
        try:
            ps = subprocess.run(
                ["ps", "-o", "pid=,stat=", "-g", str(g)],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
                start_new_session=True,
            )
            if ps.returncode == 0:
                live_members: list[str] = []
                for line in ps.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and not parts[1].startswith("Z") and parts[0] not in excl:
                        live_members.append(parts[0])
                if not live_members:
                    return "STOPPED", ""
                return "ALIVE", f"pgid={g} live members={','.join(live_members[:6])}"
            return "ALIVE", f"pgid={g} exists (ps rc={ps.returncode})"
        except (OSError, subprocess.SubprocessError) as exc:
            return "UNKNOWN", f"pgid={g} exists and ps failed: {exc}"

    if p > 0 and str(p) not in excl:
        if not _pid_exists_syscall(p):
            return "STOPPED", ""
        return ("ALIVE", f"pid={p} alive") if is_pid_alive(p) else ("STOPPED", "")
    return "STOPPED", ""


def _is_claude_agent_active(agent: dict[str, Any]) -> bool:
    """Return True if a Claude agent is actively running OR blocked awaiting approval (runtime & claim protected)."""
    return agent.get("status") == "busy" or agent.get("state") in ("running", "blocked")


def _probe_cmux_session_state(
    workdir: Path,
    *,
    session_id: str = "",
    agents_checked: tuple[bool, list[dict[str, Any]], str] | None = None,
) -> tuple[str, str]:
    """3-state conservative liveness check for a `cmux` interactive delivery.

    Invariant (#2/#3): `cmux agent message` queues a prompt into an interactive Claude session with NO
    cancel/drain API; an `idle` snapshot CANNOT prove a queued message won't execute. Treat the delivery
    as ALIVE whenever the interactive session is still open (any state), UNKNOWN if unverifiable, and
    STOPPED ONLY when `claude agents` succeeds and confirms the interactive session has exited.
    """
    sid = (session_id or "").strip()
    if not sid:
        return "UNKNOWN", "cmux interactive delivery without session_id cannot be confirmed drained"
    ok_q, agents, err_q = agents_checked if agents_checked is not None else query_claude_agents_checked(workdir)
    if not ok_q:
        return "UNKNOWN", f"unable to inspect interactive claude session for cmux sid={sid}: {err_q}"
    hit = next((a for a in agents if a.get("sessionId") == sid), None)
    if hit is not None:
        return (
            "ALIVE",
            f"cmux interactive session {sid} is still open (state={hit.get('state')}/{hit.get('status')}); queued prompt cannot be confirmed drained",
        )
    return "STOPPED", ""


def _probe_claude_bg_state(
    workdir: Path,
    *,
    bg_id: str = "",
    session_id: str = "",
    agent_name: str = "",
    agents_checked: tuple[bool, list[dict[str, Any]], str] | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """3-state Claude background liveness check: ('STOPPED'|'ALIVE'|'UNKNOWN', detail, matched_agent).

    Invariant (#2): when multiple agents share a `session_id`/`bg_id`/`name`, ALWAYS inspect ALL matches and
    return `ALIVE` if ANY matching agent is active (never stop at an earlier idle entry!).
    """
    ok_q, agents, err_q = agents_checked if agents_checked is not None else query_claude_agents_checked(workdir)
    if not ok_q:
        return "UNKNOWN", err_q or "claude agents query failed", None
    matches: list[dict[str, Any]] = []
    if bg_id:
        matches = [a for a in agents if a.get("id") == bg_id]
    if not matches and session_id:
        matches = [a for a in agents if a.get("sessionId") == session_id]
    if not matches and agent_name and not bg_id and not session_id:
        matches = [a for a in agents if a.get("name") == agent_name]
    if not matches:
        return "STOPPED", "", None
    active_hit = next((a for a in matches if _is_claude_agent_active(a)), None)
    if active_hit is not None:
        return (
            "ALIVE",
            f"claude agent {active_hit.get('id') or session_id} state={active_hit.get('state')}/{active_hit.get('status')}",
            active_hit,
        )
    return "STOPPED", "", matches[0]


def _read_pid_file_meta(job: dict[str, Any]) -> tuple[int, int, int]:
    """Return (child_pid, child_pgid, wrapper_pid) combining job/claim fields and late pid_file."""
    pid = int(job.get("pid") or 0)
    pgid = int(job.get("child_pgid") or job.get("pgid") or 0)
    wpid = int(job.get("wrapper_pid") or 0)
    pf_str = str(job.get("pid_file") or "").strip()
    if pf_str:
        pf_path = Path(pf_str)
        if pf_path.exists():
            try:
                pdata = json.loads(pf_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pdata, dict):
                    cp = int(pdata.get("child_pid") or 0)
                    cg = int(pdata.get("child_pgid") or 0)
                    wp = int(pdata.get("wrapper_pid") or 0)
                    if cp > 0:
                        pid = cp
                    if cg > 0:
                        pgid = cg
                    if wp > 0:
                        wpid = wp
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    # Invariant (#4): baseline 92f44f0 `--no-tmux` jobs launched with `start_new_session=True` recorded ONLY
    # leader `pid` (no `child_pgid`/`pid_file`). If `pid` is a group leader OR already exited (leaving same-group
    # children alive under PGID `pid`), expose `pgid = pid` so both liveness probes and stop paths cover the group!
    if pgid <= 0 and pid > 1 and not pf_str:
        b = str(job.get("backend") or "").strip().lower()
        if b not in ("claude_bg", "cmux") and pid != os.getpid() and pid != os.getpgrp():
            try:
                if os.getpgid(pid) == pid:
                    pgid = pid
            except ProcessLookupError:
                pgid = pid
            except OSError:
                pgid = pid
    return pid, pgid, wpid


def _read_pid_lstart(pid: int) -> tuple[bool, str]:
    """Read OS process start timestamp (`ps -o lstart=`) in C locale for PID-reuse detection."""
    if not pid or pid <= 0:
        return False, ""
    try:
        env_c = dict(os.environ, LC_ALL="C")
        r = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            env=env_c,
            timeout=2,
            check=False,
        )
        if r.returncode != 0:
            return False, ""
        val = (r.stdout or "").strip()
        return bool(val), val
    except (OSError, subprocess.SubprocessError):
        return False, ""


def _parse_lstart_epoch(lstart: str) -> float:
    """Parse `LC_ALL=C` `ps -o lstart=` string into local epoch seconds (0.0 on failure)."""
    s = " ".join((lstart or "").split())
    if not s:
        return 0.0
    try:
        return datetime.strptime(s, "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError:
        return 0.0


def _read_pid_command(pid: int) -> tuple[bool, str]:
    """Read OS process command line (`ps -o command=`) for ownership verification."""
    if not pid or pid <= 0:
        return False, ""
    try:
        r = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if r.returncode != 0:
            return False, ""
        val = (r.stdout or "").strip()
        return bool(val), val
    except (OSError, subprocess.SubprocessError):
        return False, ""


def _list_pgid_members_checked(pgid: int) -> tuple[bool, list[tuple[int, str, str]]]:
    """List live `(pid, lstart, command)` members of process group `pgid` in C locale."""
    if not pgid or pgid <= 1:
        return True, []
    try:
        env_c = dict(os.environ, LC_ALL="C")
        r = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,lstart=,command="],
            capture_output=True,
            text=True,
            env=env_c,
            timeout=3,
            check=False,
        )
        if r.returncode != 0:
            return False, []
        members: list[tuple[int, str, str]] = []
        for raw_line in (r.stdout or "").splitlines():
            parts = raw_line.strip().split(None, 7)
            if len(parts) < 8:
                continue
            try:
                m_pid = int(parts[0])
                m_pgid = int(parts[1])
            except ValueError:
                continue
            if m_pgid == pgid:
                members.append((m_pid, " ".join(parts[2:7]), parts[7]))
        return True, members
    except (OSError, subprocess.SubprocessError):
        return False, []


def _pid_has_job_env_marker(pid: int, *, spawn_token: str = "", rt_dir: str = "") -> bool:
    """Return True iff live OS process `pid` carries exact per-job env binding (`HARNESS_LOOP_JOB_TOKEN`,
    `CODEX_HOME`, or `CLAUDE_CONFIG_DIR`) — never matching arbitrary path substrings in unrelated tools like `less`."""
    if not pid or pid <= 0 or (not spawn_token and not rt_dir):
        return False
    needles: list[str] = []
    if spawn_token:
        needles.append(f"HARNESS_LOOP_JOB_TOKEN={spawn_token}")
    rt_clean = rt_dir.strip()
    if rt_clean:
        needles.append(f"CODEX_HOME={rt_clean}")
        needles.append(f"CLAUDE_CONFIG_DIR={rt_clean}")
        try:
            rt_res = str(Path(rt_clean).resolve())
            if rt_res != rt_clean:
                needles.append(f"CODEX_HOME={rt_res}")
                needles.append(f"CLAUDE_CONFIG_DIR={rt_res}")
        except OSError:
            pass
    # Linux /proc/<pid>/environ fast path
    proc_env_path = Path(f"/proc/{pid}/environ")
    if proc_env_path.exists():
        try:
            raw_env = proc_env_path.read_bytes()
            for entry in raw_env.split(b"\x00"):
                s = entry.decode("utf-8", errors="replace")
                if any(s == nd or (nd.startswith(("CODEX_HOME=", "CLAUDE_CONFIG_DIR=")) and s.startswith(nd + "/")) for nd in needles):
                    return True
            return False
        except OSError:
            pass
    # macOS / BSD `ps eww` environment inspection for same-UID processes
    try:
        r = subprocess.run(
            ["ps", "eww", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if r.returncode != 0 or not r.stdout:
            return False
        for nd in needles:
            if nd.startswith("HARNESS_LOOP_JOB_TOKEN="):
                if re.search(rf"(?:^|\s){re.escape(nd)}(?:\s|$)", r.stdout):
                    return True
            else:
                if re.search(rf"(?:^|\s){re.escape(nd)}(?:/[^\s]*)?(?:\s|$)", r.stdout):
                    return True
        return False
    except (OSError, subprocess.SubprocessError):
        return False


def _verify_job_entities_identity(
    job: dict[str, Any], *, pid: int, pgid: int, wrapper_pid: int
) -> dict[str, tuple[str, str]]:
    """Independently verify OS identity for `wrapper`, `child`, and `pgid`.

    Returns `{"wrapper": (state, detail), "child": (state, detail), "pgid": (state, detail)}` where `state` is:
      - `'ABSENT'`: not configured, equals current process, or not alive in OS process table
      - `'MATCH'`: verified to belong to this job (or legacy active job with no `lstart` recorded)
      - `'RECYCLED'`: positively belongs to a different/reused OS process (MUST NOT be signaled AND MUST NOT hide
        still-live original sibling entities such as `wrapper` or `pgid`!)
      - `'UNKNOWN'`: OS identity query failed/timed out (MUST fail closed: block signaling AND block claim release!)
    """
    status = str(job.get("status") or "").upper()
    job_id = str(job.get("job_id") or "").strip()
    harness = str(job.get("harness") or "").strip().lower()
    rt_dir = str(job.get("runtime_dir") or "").strip()
    wd_str = str(job.get("workdir") or "").strip()
    self_pid = os.getpid()
    self_pgid = os.getpgrp()

    rec_wlstart = str(job.get("wrapper_lstart") or "").strip()
    rec_clstart = str(job.get("child_lstart") or "").strip()
    pf_str = str(job.get("pid_file") or "").strip()
    if pf_str and (not rec_wlstart or not rec_clstart):
        pf_p = Path(pf_str)
        if pf_p.exists():
            try:
                pdata = json.loads(pf_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pdata, dict):
                    rec_wlstart = rec_wlstart or str(pdata.get("wrapper_lstart") or "").strip()
                    rec_clstart = rec_clstart or str(pdata.get("child_lstart") or "").strip()
            except (OSError, json.JSONDecodeError):
                pass

    ex_rec = _is_job_exit_recorded(job)
    group_stopped = bool(
        status in ("COMPLETED", "STOPPED", "CANCELLED", "PROCESS_EXITED_FAILED")
        and isinstance(ex_rec, dict)
        and ex_rec.get("group_stopped") is True
    )
    fin_ep = parse_iso_epoch(str(job.get("finished_at") or ""))
    start_ep = parse_iso_epoch(str(job.get("started_at") or ""))
    spawn_tok = str(job.get("spawn_token") or "").strip()
    if pf_str and not spawn_tok:
        pf_p2 = Path(pf_str)
        if pf_p2.exists():
            try:
                pd2 = json.loads(pf_p2.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pd2, dict):
                    spawn_tok = str(pd2.get("spawn_token") or "").strip()
            except (OSError, json.JSONDecodeError):
                pass

    def _cmd_uniquely_identifies_job(cmd_s: str) -> bool:
        """Return True ONLY when command is literally our managed `loopctl.py _run-job --spec .../<job_id>.spec.json`
        wrapper — NEVER matching arbitrary viewers like `less <job_id>.jsonl` or bare `rt_dir` substrings!"""
        return bool(job_id and _is_managed_run_job_cmd(cmd_s, job_id))

    def _cmd_looks_like_job(cmd_s: str) -> bool:
        cmd_l = cmd_s.lower()
        return bool(
            _cmd_uniquely_identifies_job(cmd_s)
            or (harness and harness in cmd_l)
            or (wd_str and wd_str in cmd_s)
        )

    # 1. Independently verify `wrapper_pid`
    wrapper_res: tuple[str, str] = ("ABSENT", "")
    if wrapper_pid > 0 and wrapper_pid != self_pid and _pid_exists_syscall(wrapper_pid):
        if rec_wlstart:
            ok_wl, cur_wl = _read_pid_lstart(wrapper_pid)
            if not ok_wl or not cur_wl:
                if not _pid_exists_syscall(wrapper_pid):
                    wrapper_res = ("ABSENT", "")
                else:
                    wrapper_res = ("UNKNOWN", f"cannot verify wrapper_pid={wrapper_pid} lstart (query failed)")
            elif cur_wl != rec_wlstart:
                wrapper_res = ("RECYCLED", f"wrapper_pid={wrapper_pid} lstart changed ({rec_wlstart} -> {cur_wl})")
            else:
                wrapper_res = ("MATCH", "")
        elif group_stopped:
            ok_cw, cmd_w = _read_pid_command(wrapper_pid)
            if not ok_cw or not cmd_w:
                if not _pid_exists_syscall(wrapper_pid):
                    wrapper_res = ("ABSENT", "")
                else:
                    wrapper_res = ("UNKNOWN", f"cannot verify wrapper_pid={wrapper_pid} command after group_stopped=True")
            elif job_id and _is_managed_run_job_cmd(cmd_w, job_id):
                wrapper_res = ("MATCH", "")
            else:
                wrapper_res = ("RECYCLED", f"job {job_id} exit_file confirmed group_stopped=True and wrapper_pid={wrapper_pid} is unrelated")
        elif status in ("COMPLETED", "STOPPED", "CANCELLED"):
            decided_w = False
            if fin_ep > 0 or start_ep > 0:
                ok_ls, ls_s = _read_pid_lstart(wrapper_pid)
                if not ok_ls or not ls_s:
                    if not _pid_exists_syscall(wrapper_pid):
                        wrapper_res = ("ABSENT", "")
                    else:
                        wrapper_res = ("UNKNOWN", f"cannot verify completed job {job_id} wrapper_pid={wrapper_pid} lstart")
                    decided_w = True
                else:
                    cp_ep = _parse_lstart_epoch(ls_s)
                    if cp_ep > 0 and fin_ep > 0 and cp_ep > fin_ep + 2.0:
                        wrapper_res = ("RECYCLED", f"wrapper_pid={wrapper_pid} started at {ls_s} after finished_at={job.get('finished_at')}")
                        decided_w = True
                    elif cp_ep > 0 and start_ep > 0 and cp_ep < start_ep - 2.0:
                        wrapper_res = ("RECYCLED", f"wrapper_pid={wrapper_pid} started at {ls_s} before started_at={job.get('started_at')}")
                        decided_w = True
            if not decided_w:
                ok_cw, cmd_w = _read_pid_command(wrapper_pid)
                if not ok_cw or not cmd_w:
                    if not _pid_exists_syscall(wrapper_pid):
                        wrapper_res = ("ABSENT", "")
                    else:
                        wrapper_res = ("UNKNOWN", f"cannot verify process ownership for completed job {job_id} wrapper_pid={wrapper_pid}")
                elif job_id and not _is_managed_run_job_cmd(cmd_w, job_id):
                    wrapper_res = ("RECYCLED", f"completed job {job_id} wrapper_pid={wrapper_pid} belongs to unrelated command: {cmd_w[:80]}")
                else:
                    wrapper_res = ("MATCH", "")
        else:
            # Active job WITHOUT recorded `wrapper_lstart`: if the job carries instance identity metadata
            # (`started_at`, `spawn_token`, or `rt_dir`), positively verify instance ownership instead of blindly
            # signaling a potentially recycled PID!
            if start_ep > 0 or spawn_tok or rt_dir:
                decided_wa = False
                if start_ep > 0:
                    ok_ls, ls_s = _read_pid_lstart(wrapper_pid)
                    if not ok_ls or not ls_s:
                        if not _pid_exists_syscall(wrapper_pid):
                            wrapper_res = ("ABSENT", "")
                        else:
                            wrapper_res = ("UNKNOWN", f"cannot verify active job {job_id} wrapper_pid={wrapper_pid} lstart")
                        decided_wa = True
                    else:
                        cp_ep = _parse_lstart_epoch(ls_s)
                        if cp_ep > 0 and cp_ep < start_ep - 2.0:
                            wrapper_res = ("RECYCLED", f"wrapper_pid={wrapper_pid} started at {ls_s} before started_at={job.get('started_at')}")
                            decided_wa = True
                if not decided_wa:
                    has_w_env = bool(spawn_tok or rt_dir) and _pid_has_job_env_marker(wrapper_pid, spawn_token=spawn_tok, rt_dir=rt_dir)
                    ok_cw, cmd_w = _read_pid_command(wrapper_pid)
                    if not ok_cw and not has_w_env:
                        if not _pid_exists_syscall(wrapper_pid):
                            wrapper_res = ("ABSENT", "")
                        else:
                            wrapper_res = ("UNKNOWN", f"cannot verify active job {job_id} wrapper_pid={wrapper_pid} command")
                    elif has_w_env or (ok_cw and _cmd_uniquely_identifies_job(cmd_w)):
                        wrapper_res = ("MATCH", "")
                    else:
                        wrapper_res = ("UNKNOWN", f"cannot positively verify ownership of legacy active wrapper_pid={wrapper_pid} without lstart")
            else:
                wrapper_res = ("MATCH", "")

    # 2. Independently verify `child_pid` (`pid`)
    child_res: tuple[str, str] = ("ABSENT", "")
    if pid > 0 and pid != self_pid:
        if pid == wrapper_pid:
            child_res = wrapper_res
        elif _pid_exists_syscall(pid):
            if rec_clstart:
                ok_cl, cur_cl = _read_pid_lstart(pid)
                if not ok_cl or not cur_cl:
                    if not _pid_exists_syscall(pid):
                        child_res = ("ABSENT", "")
                    else:
                        child_res = ("UNKNOWN", f"cannot verify pid={pid} lstart (query failed)")
                elif cur_cl != rec_clstart:
                    child_res = ("RECYCLED", f"pid={pid} lstart changed ({rec_clstart} -> {cur_cl})")
                else:
                    child_res = ("MATCH", "")
            elif group_stopped:
                if wrapper_res[0] == "MATCH":
                    child_res = ("MATCH", "")
                elif wrapper_res[0] == "UNKNOWN":
                    child_res = ("UNKNOWN", wrapper_res[1])
                else:
                    child_res = ("RECYCLED", f"job {job_id} exit_file already confirmed group_stopped=True")
            elif status in ("COMPLETED", "STOPPED", "CANCELLED"):
                decided_c = False
                if fin_ep > 0 or start_ep > 0:
                    ok_ls, ls_s = _read_pid_lstart(pid)
                    if not ok_ls or not ls_s:
                        if not _pid_exists_syscall(pid):
                            child_res = ("ABSENT", "")
                        else:
                            child_res = ("UNKNOWN", f"cannot verify completed job {job_id} pid={pid} lstart")
                        decided_c = True
                    else:
                        cp_ep = _parse_lstart_epoch(ls_s)
                        if cp_ep > 0 and fin_ep > 0 and cp_ep > fin_ep + 2.0:
                            child_res = ("RECYCLED", f"pid={pid} started at {ls_s} after finished_at={job.get('finished_at')}")
                            decided_c = True
                        elif cp_ep > 0 and start_ep > 0 and cp_ep < start_ep - 2.0:
                            child_res = ("RECYCLED", f"pid={pid} started at {ls_s} before started_at={job.get('started_at')}")
                            decided_c = True
                if not decided_c:
                    if harness or rt_dir or wrapper_pid > 0 or fin_ep > 0 or start_ep > 0:
                        ok_cp, cmd_p = _read_pid_command(pid)
                        if not ok_cp or not cmd_p:
                            if not _pid_exists_syscall(pid):
                                child_res = ("ABSENT", "")
                            else:
                                child_res = ("UNKNOWN", f"cannot verify process ownership for completed job {job_id} pid={pid}")
                        elif not _cmd_looks_like_job(cmd_p):
                            child_res = ("RECYCLED", f"completed job {job_id} pid={pid} belongs to unrelated command: {cmd_p[:80]}")
                        else:
                            child_res = ("MATCH", "")
                    else:
                        child_res = ("MATCH", "")
            else:
                # Active job WITHOUT recorded `child_lstart`: if the job carries instance metadata (`started_at`,
                # `spawn_token`, or `rt_dir`), require positive instance proof (env token/runtime or managed wrapper)
                # rather than blindly signaling a potentially recycled PID!
                if start_ep > 0 or spawn_tok or rt_dir:
                    decided_ca = False
                    if start_ep > 0:
                        ok_ls, ls_s = _read_pid_lstart(pid)
                        if not ok_ls or not ls_s:
                            if not _pid_exists_syscall(pid):
                                child_res = ("ABSENT", "")
                            else:
                                child_res = ("UNKNOWN", f"cannot verify active job {job_id} pid={pid} lstart")
                            decided_ca = True
                        else:
                            cp_ep = _parse_lstart_epoch(ls_s)
                            if cp_ep > 0 and cp_ep < start_ep - 2.0:
                                child_res = ("RECYCLED", f"pid={pid} started at {ls_s} before started_at={job.get('started_at')}")
                                decided_ca = True
                    if not decided_ca:
                        has_c_env = bool(spawn_tok or rt_dir) and _pid_has_job_env_marker(pid, spawn_token=spawn_tok, rt_dir=rt_dir)
                        ok_cp, cmd_p = _read_pid_command(pid)
                        if not ok_cp and not has_c_env:
                            if not _pid_exists_syscall(pid):
                                child_res = ("ABSENT", "")
                            else:
                                child_res = ("UNKNOWN", f"cannot verify active job {job_id} pid={pid} command")
                        elif has_c_env or (ok_cp and _cmd_uniquely_identifies_job(cmd_p)):
                            child_res = ("MATCH", "")
                        else:
                            child_res = ("UNKNOWN", f"cannot positively verify ownership of legacy active pid={pid} without lstart")
                else:
                    child_res = ("MATCH", "")

    # 3. Independently verify `child_pgid` (`pgid`): a recycled `child_pid` (especially when recycled into a
    #    DIFFERENT process group!) MUST NEVER hide a still-alive original `wrapper` or surviving `pgid` members,
    #    and an `UNKNOWN` identity on a process inside `pgid` MUST propagate `UNKNOWN` to `pgid` (fail closed)!
    pgid_res: tuple[str, str] = ("ABSENT", "")
    if pgid > 1 and pgid != self_pgid and _pgid_exists_syscall(pgid):
        decided_pg = False
        if wrapper_res[0] != "ABSENT":
            w_pg_st, _ = _verify_pid_pgid_match(wrapper_pid, pgid)
            if wrapper_res[0] == "MATCH" and w_pg_st == "MATCH":
                pgid_res = ("MATCH", "")
                decided_pg = True
            elif wrapper_res[0] == "UNKNOWN" and (w_pg_st in ("MATCH", "UNKNOWN") or wrapper_pid == pgid):
                pgid_res = ("UNKNOWN", wrapper_res[1])
                decided_pg = True
            elif wrapper_res[0] == "RECYCLED" and w_pg_st == "MATCH":
                pgid_res = ("RECYCLED", wrapper_res[1])
                decided_pg = True

        if not decided_pg and child_res[0] != "ABSENT":
            c_pg_st, _ = _verify_pid_pgid_match(pid, pgid)
            if child_res[0] == "MATCH" and c_pg_st == "MATCH":
                pgid_res = ("MATCH", "")
                decided_pg = True
            elif child_res[0] == "UNKNOWN" and (c_pg_st in ("MATCH", "UNKNOWN") or pid == pgid):
                pgid_res = ("UNKNOWN", child_res[1])
                decided_pg = True
            elif child_res[0] == "RECYCLED" and c_pg_st == "MATCH":
                pgid_res = ("RECYCLED", child_res[1])
                decided_pg = True

        if not decided_pg:
            if group_stopped:
                pgid_res = ("RECYCLED", f"job {job_id} exit_file already confirmed group_stopped=True")
            elif status in ("COMPLETED", "STOPPED", "CANCELLED"):
                ok_m, members = _list_pgid_members_checked(pgid)
                if not ok_m:
                    if not _pgid_exists_syscall(pgid):
                        pgid_res = ("ABSENT", "")
                    else:
                        pgid_res = ("UNKNOWN", f"cannot verify process group ownership for completed job {job_id} pgid={pgid}")
                elif not members:
                    pgid_res = ("ABSENT", "")
                else:
                    eps = [_parse_lstart_epoch(ls) for _, ls, _ in members]
                    if fin_ep > 0 and eps and all(e > 0 and e > fin_ep + 2.0 for e in eps):
                        pgid_res = ("RECYCLED", f"completed job {job_id} pgid={pgid} members all started after finished_at")
                    elif start_ep > 0 and eps and all(e > 0 and e < start_ep - 2.0 for e in eps):
                        pgid_res = ("RECYCLED", f"completed job {job_id} pgid={pgid} members all started before started_at")
                    elif not (
                        (bool(spawn_tok or rt_dir) and any(_pid_has_job_env_marker(mp, spawn_token=spawn_tok, rt_dir=rt_dir) for mp, _, _ in members))
                        or any(_cmd_uniquely_identifies_job(cmd_m) for _, _, cmd_m in members)
                    ):
                        pgid_res = ("RECYCLED", f"completed job {job_id} pgid={pgid} belongs to unrelated process(es)")
                    else:
                        pgid_res = ("MATCH", "")
            else:
                # Active/non-completed job whose recorded leader exited (or was recycled into a DIFFERENT PGID!)
                # while `pgid` still has surviving members: positively verify THIS-job-unique ownership
                # (`HARNESS_LOOP_JOB_TOKEN`, per-job `runtime_dir`, or `job_id` in argv — NEVER shared `workdir`
                # or generic `harness`!) so an unrelated process in the same repo is NEVER killed!
                ok_m, members = _list_pgid_members_checked(pgid)
                if not ok_m:
                    if not _pgid_exists_syscall(pgid):
                        pgid_res = ("ABSENT", "")
                    else:
                        pgid_res = ("UNKNOWN", f"cannot verify surviving members of pgid={pgid}")
                elif not members:
                    pgid_res = ("ABSENT", "")
                else:
                    min_job_ep = min(
                        (e for e in (_parse_lstart_epoch(rec_wlstart), _parse_lstart_epoch(rec_clstart), start_ep) if e > 0),
                        default=0.0,
                    )
                    eps = [_parse_lstart_epoch(ls) for _, ls, _ in members]
                    if min_job_ep > 0 and eps and all(e > 0 and e < min_job_ep - 2.0 for e in eps):
                        pgid_res = ("RECYCLED", f"pgid={pgid} surviving members all started before job start")
                    elif job_id or spawn_tok or rec_wlstart or rec_clstart or start_ep > 0 or rt_dir:
                        has_env = bool(spawn_tok or rt_dir) and any(
                            _pid_has_job_env_marker(mp, spawn_token=spawn_tok, rt_dir=rt_dir) for mp, _, _ in members
                        )
                        has_unique_cmd = any(_cmd_uniquely_identifies_job(cmd_m) for _, _, cmd_m in members)
                        if has_env or has_unique_cmd:
                            pgid_res = ("MATCH", "")
                        else:
                            pgid_res = (
                                "UNKNOWN",
                                f"cannot positively verify ownership of leaderless pgid={pgid} for job {job_id or '(unnamed)'}",
                            )
                    else:
                        pgid_res = ("MATCH", "")

    return {"wrapper": wrapper_res, "child": child_res, "pgid": pgid_res}


def _verify_job_process_identity(
    job: dict[str, Any], *, pid: int, pgid: int, wrapper_pid: int
) -> tuple[str, str]:
    """Compatibility summary wrapper over per-entity `_verify_job_entities_identity`."""
    ent = _verify_job_entities_identity(job, pid=pid, pgid=pgid, wrapper_pid=wrapper_pid)
    states = [ent["pgid"], ent["child"], ent["wrapper"]]
    for st, det in states:
        if st == "UNKNOWN":
            return "UNKNOWN", det
    for st, _ in states:
        if st == "MATCH":
            return "MATCH", ""
    for st, det in states:
        if st == "RECYCLED":
            return "RECYCLED", det
    return "MATCH", ""


def _verified_claude_bg_id(job: dict[str, Any] | None) -> str:
    """Return a verified Claude background agent ID (NEVER mistaking a legacy session UUID in `attach_bg_id` for a `bg_id`)."""
    if not isinstance(job, dict):
        return ""
    bg = str(job.get("bg_id") or "").strip()
    if bg:
        return bg
    if job.get("launch_identity_unverified"):
        return ""
    att = str(job.get("attach_bg_id") or "").strip()
    sid = str(job.get("session_id") or "").strip()
    if att and att != sid and re.fullmatch(r"[0-9a-f]{8}", att):
        return att
    return ""


def _job_log_min_offset(job: dict[str, Any] | None, path: Path | None) -> int:
    """Return byte offset floor for `path` when it matches `job['baseline_log_path']` (covers both resumed & cmux jobs)."""
    if not isinstance(job, dict) or path is None:
        return 0
    base_off = int(job.get("baseline_log_offset") or 0)
    base_path = str(job.get("baseline_log_path") or "").strip()
    if base_off <= 0 or not base_path:
        return 0
    try:
        if path.resolve() == Path(base_path).resolve():
            return base_off
    except OSError:
        if str(path) == base_path:
            return base_off
    return 0


def _job_effective_since(job: dict[str, Any] | None) -> float:
    """Compute exact dispatch timestamp floor for a job (ZERO negative grace for cmux or any resumed/failover dispatch)."""
    if not isinstance(job, dict):
        return 0.0
    if job.get("dispatch_ts") and (
        str(job.get("backend") or "").strip().lower() == "cmux"
        or int(job.get("baseline_log_offset") or 0) > 0
        or job.get("session_id")
        or job.get("resumed_from_job_id")
        or job.get("failover_from")
    ):
        return float(job["dispatch_ts"])
    if job.get("dispatch_ts"):
        return float(job["dispatch_ts"])
    started_ep = parse_iso_epoch(str(job.get("started_at") or ""))
    if started_ep > 0:
        return started_ep - 2.0
    return 0.0


def _paths_match_resolved(p1: Path | str | None, p2: Path | str | None) -> bool:
    if not p1 or not p2:
        return False
    try:
        return Path(str(p1)).resolve() == Path(str(p2)).resolve()
    except OSError:
        return str(p1) == str(p2)


def _job_log_upper_bounds(
    manifest: dict[str, Any] | None,
    job: dict[str, Any] | None,
    path: Path | None,
) -> tuple[int | None, float, float]:
    """Compute (max_offset, max_ts_incl, max_ts_excl) upper bounds for `job` on shared session log `path`.

    Invariant (#3): a completed or historical job sharing a session log (e.g., cmux or resumed session)
    MUST NEVER read or attribute turns belonging to a subsequent job dispatched on the same session/log!
    """
    if not isinstance(job, dict):
        return None, 0.0, 0.0
    max_offset: int | None = None
    max_ts_incl = 0.0
    max_ts_excl = 0.0

    comp_off = int(job.get("completed_log_offset") or 0)
    comp_path = str(job.get("completed_log_path") or "").strip()
    if comp_off > 0 and path is not None and (not comp_path or _paths_match_resolved(path, comp_path)):
        max_offset = comp_off

    comp_raw = str(job.get("completed_reply_ts") or "").strip()
    comp_ts = parse_iso_epoch(comp_raw)
    if comp_ts > 0.0:
        # Whole-second `completed_reply_ts` (e.g. from sync `finished_at`) must cover fractional-ms replies in the same second (R36 #2)!
        max_ts_incl = (comp_ts + 0.999999) if "." not in comp_raw else comp_ts
    elif str(job.get("status") or "").strip().upper() in MONOTONIC_FINAL_JOB_STATUSES:
        fin_raw = str(job.get("finished_at") or "").strip()
        fin_ts = parse_iso_epoch(fin_raw)
        if fin_ts > 0.0:
            # Whole-second `finished_at` (e.g. `...T12:00:05+00:00`) must cover fractional-ms replies in the same second!
            max_ts_incl = (fin_ts + 0.999999) if "." not in fin_raw else fin_ts

    if isinstance(manifest, dict):
        jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
        jid = str(job.get("job_id") or "")
        job_h = str(job.get("harness") or "").strip().lower()
        job_sid = str(job.get("session_id") or "").strip()
        job_since = _job_effective_since(job)
        job_idx = next((i for i, j in enumerate(jobs) if j.get("job_id") == jid), -1) if jid else -1
        for i, other in enumerate(jobs):
            o_jid = str(other.get("job_id") or "")
            if jid and o_jid == jid:
                continue
            if job_idx >= 0 and i <= job_idx:
                continue
            o_h = str(other.get("harness") or "").strip().lower()
            if job_h and o_h and o_h != job_h:
                continue
            o_sid = str(other.get("session_id") or "").strip()
            o_base_path = str(other.get("baseline_log_path") or "").strip()
            same_log = bool(path is not None and o_base_path and _paths_match_resolved(path, o_base_path))
            j_wd_u = str(job.get("workdir") or "").strip()
            o_wd_u = str(other.get("workdir") or "").strip()
            same_wd_u = (not j_wd_u) or (not o_wd_u) or _same_physical_dir(Path(j_wd_u).resolve(), Path(o_wd_u).resolve())
            same_sid = bool(job_sid and o_sid and o_sid == job_sid and same_wd_u)
            if not (same_log or same_sid):
                continue
            o_since = _job_effective_since(other)
            if job_idx < 0 and job_since > 0.0 and (o_since <= 0.0 or o_since < job_since):
                continue
            if same_log:
                o_base_off = int(other.get("baseline_log_offset") or 0)
                if o_base_off > 0:
                    max_offset = o_base_off if max_offset is None else min(max_offset, o_base_off)
            if o_since > 0.0 and (job_since <= 0.0 or o_since >= job_since):
                max_ts_excl = o_since if max_ts_excl <= 0.0 else min(max_ts_excl, o_since)

    return max_offset, max_ts_incl, max_ts_excl


_DELIVERY_SYNC_BLOCKED_STATUSES = frozenset({
    "STARTING",
    "PROCESS_EXITED_FAILED",
    "BLOCKED_OR_FAILED",
    "STOPPED",
    "CANCELLED",
    "STOP_FAILED",
    "TIMEOUT",
    "STALLED",
    "FAILOVER_SWITCHED",
})


def _stable_artifact_reply_ts(job: dict[str, Any] | None, *paths: Path | None) -> str:
    """Deterministic timestamp for fallback/stdout reply artifacts so re-reads NEVER drift past `completed_reply_ts`
    or fall sub-second below `dispatch_ts` when a job completes within the same calendar second (R28 #3)."""
    if isinstance(job, dict) and str(job.get("completed_reply_ts") or "").strip():
        return str(job["completed_reply_ts"]).strip()
    disp_ts = float(job.get("dispatch_ts") or 0.0) if isinstance(job, dict) else 0.0
    cand_raw = ""
    if isinstance(job, dict):
        if str(job.get("exit_file") or "").strip():
            ex = _is_job_exit_recorded(job)
            if isinstance(ex, dict) and str(ex.get("finished_at") or "").strip():
                cand_raw = str(ex["finished_at"]).strip()
        if not cand_raw and str(job.get("finished_at") or "").strip():
            cand_raw = str(job["finished_at"]).strip()
    if cand_raw:
        cand_ep = parse_iso_epoch(cand_raw)
        # If whole-second ISO finished_at landed in the exact same second as fractional dispatch_ts,
        # promote deterministically to ceil-microsecond dispatch_ts so ISO float round-trip NEVER falls below dispatch_ts!
        if disp_ts > 0.0 and cand_ep > 0.0 and "." not in cand_raw and cand_ep < disp_ts < cand_ep + 1.0:
            ceil_us = (int(disp_ts * 1_000_000) + 1) / 1_000_000.0
            return datetime.fromtimestamp(ceil_us, tz=timezone.utc).isoformat()
        return cand_raw
    for p in paths:
        if p is None:
            continue
        try:
            st = os.lstat(str(p))
            if st.st_mtime > 0:
                eff_mt = (
                    (int(disp_ts * 1_000_000) + 1) / 1_000_000.0
                    if (disp_ts > 0.0 and st.st_mtime < disp_ts < st.st_mtime + 1.0)
                    else st.st_mtime
                )
                return datetime.fromtimestamp(eff_mt, tz=timezone.utc).isoformat()
        except OSError:
            continue
    if disp_ts > 0.0:
        ceil_us = (int(disp_ts * 1_000_000) + 1) / 1_000_000.0
        return datetime.fromtimestamp(ceil_us, tz=timezone.utc).isoformat()
    return now_iso()


def _has_unbound_starting_job(manifest: dict[str, Any] | None, *, harness: str, workdir: Path | None = None) -> bool:
    """Return True if manifest has any STARTING (or unbound non-terminal) job for `(harness, workdir)` without `session_id`.

    Invariant (R28 #1): while a supervised job on `(harness, workdir)` is `STARTING` and hasn't persisted its
    `session_id` yet, an unmatched `--session-id` inspection MUST NOT bypass supervised `exit_file` gating!
    """
    if not isinstance(manifest, dict):
        return False
    for j in manifest.get("jobs") or []:
        if not isinstance(j, dict):
            continue
        if str(j.get("harness") or "").strip().lower() != harness:
            continue
        if str(j.get("session_id") or "").strip():
            continue
        st = str(j.get("status") or "").strip().upper()
        if st != "STARTING":
            continue
        j_wd = str(j.get("workdir") or "").strip()
        if workdir is None or not j_wd or _same_physical_dir(Path(j_wd).resolve(), workdir.resolve()):
            return True
    return False


def _find_matching_manifest_job(
    manifest: dict[str, Any] | None,
    *,
    harness: str,
    sid: str = "",
    workdir: Path | None = None,
    log_path: Path | None = None,
    allow_workdir_fallback: bool = False,
) -> dict[str, Any] | None:
    """Resolve the authoritative manifest job owning `(harness, sid, log_path, workdir)`.

    Invariant (#1): even when `--job-id` is omitted OR a brand-new job's SID only appeared in `stdout_jsonl`
    before manifest sync, bind to the owning manifest job so STOPPED/failed/missing-exit_file/consult gates
    can NEVER be bypassed by omitting or varying selectors!
    """
    if not isinstance(manifest, dict):
        return None
    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and str(j.get("harness") or "").strip().lower() == harness]
    if not jobs:
        return None
    req_sid = (sid or "").strip()
    def _sid_matches(job_sid: str, target_sid: str) -> bool:
        if not job_sid or not target_sid:
            return False
        if job_sid == target_sid:
            return True
        # Match prefix (`find_cc_jsonl` `{sid}-*.jsonl`) AND suffix (`find_codex_rollout` `*{sid}.jsonl`)!
        if len(target_sid) >= 4 and (job_sid.startswith(target_sid) or job_sid.endswith(target_sid)):
            return True
        if len(job_sid) >= 4 and (target_sid.startswith(job_sid) or target_sid.endswith(job_sid)):
            return True
        return False

    # 1. Exact, prefix, suffix `session_id` match OR Claude `bg_id` match (latest)
    if req_sid:
        for j in reversed(jobs):
            if _sid_matches(str(j.get("session_id") or "").strip(), req_sid):
                return j
            if harness == "claude" and req_sid in (str(j.get("bg_id") or "").strip(), str(j.get("attach_bg_id") or "").strip()):
                return j
    # 2. Exact log_path match against recorded stdout_jsonl / completed_log_path / last_msg_file
    if log_path is not None:
        for j in reversed(jobs):
            for k in ("stdout_jsonl", "completed_log_path", "last_msg_file"):
                if j.get(k) and _paths_match_resolved(j.get(k), log_path):
                    return j
    # 3. Unbound job whose `stdout_jsonl` already contains `req_sid` before manifest updated `session_id`
    if req_sid:
        for j in reversed(jobs):
            if str(j.get("session_id") or "").strip():
                continue
            jl_raw = str(j.get("stdout_jsonl") or "").strip()
            if not jl_raw:
                continue
            jl_p = _safe_job_artifact_path(jl_raw)
            if jl_p is None:
                continue
            try:
                _, ext_sid = extract_reply_and_session(harness, _read_public_reply_text(jl_p))
            except (OSError, RuntimeError):
                ext_sid = ""
            if ext_sid and _sid_matches(ext_sid, req_sid):
                return j
    # 4. Optional workdir fallback when no explicit sid/job_id was given (never cross-bind a different non-empty SID!)
    if allow_workdir_fallback and workdir is not None:
        for j in reversed(jobs):
            j_wd = str(j.get("workdir") or "").strip()
            j_sid = str(j.get("session_id") or "").strip()
            if j_wd and _same_physical_dir(Path(j_wd).resolve(), workdir.resolve()):
                if not req_sid or not j_sid or j_sid == req_sid:
                    return j
    return None


def _find_recorded_delivery_event(
    run_dir: Path | None,
    *,
    job_id: str = "",
    sid: str = "",
    body: str = "",
    msg_ts: str = "",
    manifest: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Return `(matching_event, is_latest_event)` from `events.jsonl` WAL under `_manifest_lock`.

    Prevents duplicate delivery events across crashes between WAL append and manifest save, while
    preserving distinct turns that happen to share identical body text:
    - Modern events carry `job_id` or `reply_ts` and match deterministically.
    - Legacy WAL events lacking both `job_id` and `reply_ts` ONLY match when the event is genuinely
      uncommitted ahead of `manifest` (`ev_gen > cur_manifest_gen`, Window-A crash recovery), NEVER
      after `manifest` has already committed `ev_gen` (preventing same-second new turns with identical
      body text from ever being swallowed!).
    """
    if run_dir is None:
        return None, False
    events = load_events(run_dir)
    if not events:
        return None, False
    safe_body = pf.redact_secret_like_strings(body) if body else ""
    req_mts = (msg_ts or "").strip()
    cur_manifest_gen: int | None = None
    if manifest is not None:
        cur_manifest_gen = int(manifest.get("delivery_generation") or 0)
    else:
        try:
            cur_manifest_gen = int(load_manifest(run_dir).get("delivery_generation") or 0)
        except (OSError, ValueError):
            cur_manifest_gen = None
    _PHASE_SUPERSEDING_EVENTS = frozenset({
        "rework", "rework_to_cc", "delegate_task", "handoff_to_cc", "failover", "signoff", "abort", "escalate",
    })

    def _is_latest_phase_event(ev_idx: int) -> bool:
        """True iff no subsequent non-audit-only event after `ev_idx` sets a phase or advances lifecycle (R34 #4 / R35 #1)."""
        for later_ev in events[ev_idx + 1 :]:
            if not isinstance(later_ev, dict):
                continue
            if later_ev.get("late_dispatch_log") or later_ev.get("late_after_terminal"):
                continue
            if str(later_ev.get("phase") or "").strip():
                return False
            if str(later_ev.get("event") or "").strip() in _PHASE_SUPERSEDING_EVENTS:
                return False
        return True

    last_idx = len(events) - 1
    for idx in range(last_idx, -1, -1):
        ev = events[idx]
        if not isinstance(ev, dict):
            continue
        if ev.get("event") not in ("delivery", "cc_delivery"):
            continue
        ex = ev.get("extra") if isinstance(ev.get("extra"), dict) else {}
        ev_jid = str(ev.get("job_id") or ex.get("job_id") or "").strip()
        ev_sid = str(ev.get("session_id") or ex.get("session_id") or "").strip()
        ev_rts = str(ev.get("reply_ts") or ex.get("reply_ts") or "").strip()
        if job_id and ev_jid == job_id:
            return ev, _is_latest_phase_event(idx)
        if not job_id and safe_body and str(ev.get("body") or "") == safe_body:
            if sid and ev_sid and ev_sid != sid:
                continue
            if req_mts:
                if ev_rts:
                    if ev_rts != req_mts:
                        continue
                else:
                    # Legacy/manual WAL event lacking `reply_ts` (R33 #3 / R34 #3): ONLY match an uncommitted
                    # Window-A WAL entry strictly ahead of `manifest.delivery_generation`, using microsecond
                    # `logged_epoch` when present (handles same-second `.200Z` vs `.800Z` cleanly!) or `ev_ep`.
                    ev_gen = int(ev.get("delivery_generation") or 0)
                    if cur_manifest_gen is not None and ev_gen <= cur_manifest_gen:
                        continue
                    req_ep = parse_iso_epoch(req_mts)
                    raw_logged_ep = ev.get("logged_epoch")
                    try:
                        logged_ep = float(raw_logged_ep) if raw_logged_ep is not None else 0.0
                    except (TypeError, ValueError):
                        logged_ep = 0.0
                    ev_ep = logged_ep if logged_ep > 0.0 else parse_iso_epoch(str(ev.get("timestamp") or ""))
                    if req_ep > 0.0 and ev_ep > 0.0 and req_ep > ev_ep:
                        continue
            if (sid and ev_sid == sid) or (not sid and not ev_sid):
                return ev, _is_latest_phase_event(idx)
    return None, False


def _reconcile_manifest_from_recorded_delivery(
    manifest: dict[str, Any],
    ev: dict[str, Any],
    *,
    job_id: str = "",
    ts_key: str = "",
    dedup_key: str = "",
    sid_key: str = "",
    is_latest_event: bool = False,
) -> None:
    """Heal manifest forward from an already-committed delivery event in `events.jsonl` (R28 #2 / R30).

    - Never mutates `delivery_generation`, `verdict`, `ux_generation`, or `phase` when the run has already
      reached a terminal/blocked phase (e.g. `ESCALATED`, `DONE`, `ABORTED`).
    - Only updates `phase` when `manifest` actually lagged behind `ev` AND `ev` is still the latest event
      (never regresses `phase` past a subsequent `rework` event!).
    """
    is_terminal_run = str(manifest.get("phase") or "") in BLOCKED_DISPATCH_PHASES
    if not is_terminal_run:
        ev_gen = int(ev.get("delivery_generation") or 0)
        cur_gen = int(manifest.get("delivery_generation") or 0)
        lagged = ev_gen > cur_gen
        if lagged:
            manifest["delivery_generation"] = ev_gen
        eff_gen = int(manifest.get("delivery_generation") or 0)
        if str(manifest.get("verdict") or "") == "PASS" and int(manifest.get("verdict_generation") or -1) < eff_gen:
            manifest["verdict"] = "PENDING"
            manifest["verdict_head"] = ""
            manifest["verdict_head_full"] = ""
            manifest["verdict_event"] = ""
            manifest["verdict_generation"] = -1
        if int(manifest.get("ux_generation") or -1) >= 0 and int(manifest.get("ux_generation") or -1) < eff_gen:
            manifest["ux_generation"] = -1
            manifest["ux_head_full"] = ""
        ev_phase = str(ev.get("phase") or "").strip()
        if lagged and is_latest_event and ev_phase:
            manifest["phase"] = ev_phase
    if ts_key:
        recorded = manifest.setdefault(ts_key, [])
        if dedup_key and dedup_key not in recorded:
            recorded.append(dedup_key)
        if sid_key and sid_key != dedup_key and sid_key not in recorded:
            recorded.append(sid_key)
    if job_id:
        j_heal = _find_job_in_manifest(manifest, job_id)
        if j_heal is not None:
            j_heal["delivery_synced"] = True


def _job_allows_delivery_sync(job: dict[str, Any] | None, *, require_completed: bool = False) -> tuple[bool, str]:
    """Authoritative delivery-sync eligibility check shared by `watch`, `inspect-cc`, `inspect-codex`, and sync `delegate`.

    Invariant (#2): a supervised job (`exit_file` set) MUST ALWAYS have a present, clean-completed `exit_file`
    regardless of its manifest status, and no failed/stopped/cancelled/switched job may ever emit a delivery event.
    """
    if job is None:
        return True, ""
    st = str(job.get("status") or "").strip().upper()
    if st in _DELIVERY_SYNC_BLOCKED_STATUSES:
        return False, f"job_status_{st}"
    if require_completed and st != "COMPLETED":
        return False, f"job_status_{st or 'UNKNOWN'}"
    if bool(str(job.get("exit_file") or "").strip()):
        ex = _is_job_exit_recorded(job)
        if ex is None:
            return False, "supervised_exit_file_missing"
        if not _exit_data_is_clean_completed(ex):
            return False, "supervised_exit_file_not_clean_completed"
    return True, ""


def _probe_job_liveness(
    job: dict[str, Any],
    *,
    repo: Path | None = None,
    claude_agents_checked: tuple[bool, list[dict[str, Any]], str] | None = None,
) -> tuple[str, str]:
    """3-state conservative liveness check for a job record: ('STOPPED'|'ALIVE'|'UNKNOWN', detail)."""
    if not isinstance(job, dict):
        return "STOPPED", ""
    harness = str(job.get("harness") or "")
    workdir = Path(str(job.get("workdir") or repo or ".")).resolve()
    status = str(job.get("status") or "").upper()
    launcher_pid = int(job.get("launcher_pid") or 0)

    if status == "STARTING" and launcher_pid > 0 and _pid_exists_syscall(launcher_pid) and is_pid_alive(launcher_pid):
        return "ALIVE", f"launcher pid={launcher_pid} still starting"

    pid, pgid, wpid = _read_pid_file_meta(job)
    if pgid > 1 or pid > 0 or (wpid > 0 and wpid != os.getpid()):
        ent = _verify_job_entities_identity(job, pid=pid, pgid=pgid, wrapper_pid=wpid)
        pg_st, pg_det = ent["pgid"]
        ch_st, ch_det = ent["child"]
        wr_st, wr_det = ent["wrapper"]
        probe_pid = pid if ch_st == "MATCH" else 0
        probe_pgid = pgid if pg_st == "MATCH" else 0
        if probe_pgid > 1 or probe_pid > 0:
            st_p, det_p = _probe_process_group_state(probe_pid, probe_pgid)
            if st_p != "STOPPED":
                return st_p, det_p
        if wr_st == "MATCH" and wpid > 0 and wpid != probe_pid and wpid != os.getpid():
            st_w, det_w = _probe_process_group_state(wpid, 0)
            if st_w != "STOPPED":
                return st_w, f"wrapper {det_w}"
        for st_u, det_u in ((pg_st, pg_det), (ch_st, ch_det), (wr_st, wr_det)):
            if st_u == "UNKNOWN":
                return "UNKNOWN", det_u

    bg_id = _verified_claude_bg_id(job)
    sid = str(job.get("session_id") or "").strip()
    # Explicit backend invariant: ONLY treat Claude as a local supervised wrapper when backend == "wrapper"
    # (never infer wrapper from predicted pid_file/exit_file paths on an async claude_bg STARTING slot!).
    job_backend = str(job.get("backend") or "").strip().lower()
    is_supervised_wrapper = job_backend == "wrapper"
    if harness == "claude" and not is_supervised_wrapper:
        if job_backend == "cmux":
            # Invariant (#2): only positively confirmed done statuses (`COMPLETED`/`CANCELLED`/`STOPPED`/
            # `FAILOVER_SWITCHED`) release a cmux job; `TIMEOUT`/`STALLED`/`BLOCKED_OR_FAILED` stay live while open!
            if status in ("COMPLETED", "CANCELLED", "STOPPED", "FAILOVER_SWITCHED"):
                return "STOPPED", ""
            return _probe_cmux_session_state(
                workdir, session_id=sid, agents_checked=claude_agents_checked
            )
        unverified_cc = bool(job.get("launch_identity_unverified")) and not bg_id
        if unverified_cc:
            # Invariant (#2): an unverified `claude_bg` dispatch without a confirmed `bg_id` MUST NEVER use an
            # old resumed `session_id` to prove STOPPED!
            ok_q, agents, err_q = (
                claude_agents_checked if claude_agents_checked is not None else query_claude_agents_checked(workdir)
            )
            if not ok_q:
                return "UNKNOWN", f"claude agents query failed for unverified claude_bg job: {err_q}"
            for a in agents:
                if _is_claude_agent_active(a):
                    return "ALIVE", f"active claude agent {a.get('id') or a.get('sessionId')} while launch identity unverified"
            return "UNKNOWN", "unverified claude_bg launch without confirmed bg_id cannot be proven stopped via resumed session_id"
        if bg_id or sid:
            st_c, det_c, _ = _probe_claude_bg_state(
                workdir,
                bg_id=bg_id,
                session_id=sid,
                agents_checked=claude_agents_checked,
            )
            if st_c != "STOPPED":
                return st_c, det_c
        elif status in ("STARTING", "RUNNING", "STOPPING", "STOP_FAILED", "BACKGROUND"):
            ok_q, agents, err_q = (
                claude_agents_checked if claude_agents_checked is not None else query_claude_agents_checked(workdir)
            )
            if not ok_q:
                return "UNKNOWN", f"claude agents query failed for unindexed job: {err_q}"
            for a in agents:
                if _is_claude_agent_active(a):
                    return "ALIVE", f"claude agent {a.get('id') or a.get('sessionId')} state={a.get('state')}/{a.get('status')}"
            # Invariant (#6): an unindexed claude_bg job (no bg_id/session_id) has no Dekker guarantee with
            # the external daemon; an empty lookup cannot positively prove a delayed worker won't appear!
            return "UNKNOWN", "unindexed claude_bg job without bg_id/session_id cannot be proven stopped via empty agents list"
    return "STOPPED", ""


def classify_codex_state(job_alive: bool, rollout_info: dict[str, Any] | None) -> str:
    """Normalize Codex state into RUNNING, IDLE_COMPLETED, BLOCKED_OR_FAILED, or UNKNOWN."""
    if job_alive:
        return "RUNNING"
    if rollout_info:
        if rollout_info.get("has_aborted") and not rollout_info.get("has_task_complete"):
            return "BLOCKED_OR_FAILED"
        if rollout_info.get("has_task_complete") or rollout_info.get("last_assistant_message"):
            return "IDLE_COMPLETED"
        age = rollout_info.get("last_event_age_sec", -1)
        if 0 <= age < 180:
            return "RUNNING"
    return "UNKNOWN"


def clean_agy_user_text(raw: str) -> str:
    """Extract clean user prompt text from AGY USER_INPUT step content."""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.DOTALL)
    if m:
        return m.group(1).strip()
    return raw.strip()


def check_recursion_depth(allow_nested: bool) -> tuple[bool, int, dict[str, str]]:
    """Enforce HARNESS_LOOP_DEPTH < 2 guardrail (with AGY_LOOP_DEPTH fallback)."""
    depth = 0
    for var_name in ("HARNESS_LOOP_DEPTH", "AGY_LOOP_DEPTH"):
        try:
            depth = max(depth, int(os.environ.get(var_name, "0")))
        except ValueError:
            continue
    if depth >= 2 and not allow_nested:
        return False, depth, dict(os.environ)
    next_env = dict(os.environ)
    next_depth = str(depth + 1)
    next_env["HARNESS_LOOP_DEPTH"] = next_depth
    next_env["AGY_LOOP_DEPTH"] = next_depth
    return True, depth, next_env


_WRITERS_THREAD_LOCKS: dict[str, threading.RLock] = {}
_WRITERS_THREAD_LOCKS_GUARD = threading.Lock()


def _writers_dir_for_workdir(repo: Path, workdir: Path) -> Path:
    """Single permanent lock namespace per physical workdir — immune to `git init` transitions & runtime dir overrides!"""
    return pf.get_writers_root()


def _claim_cas_key(claim: dict[str, Any] | None) -> tuple[str, int, str] | None:
    """Versioned CAS key covering spawn_token, monotonic version, and state transitions."""
    if not isinstance(claim, dict):
        return None
    return (
        str(claim.get("spawn_token") or ""),
        int(claim.get("version") or 0),
        str(claim.get("state") or ""),
    )


_WRITERS_FDS: dict[str, tuple[Any, int]] = {}


@contextmanager
def _writers_lock(repo: Path, workdir: Path | None = None) -> Iterator[None]:
    """Process + thread safe re-entrant short lock guarding cross-run/cross-worktree workdir write claims.

    Global lock hierarchy: `_writers_lock` is ALWAYS acquired OUTSIDE `_manifest_lock` (or standalone);
    never acquire `_writers_lock` while holding `_manifest_lock`.
    """
    writers_dir = _writers_dir_for_workdir(repo, workdir or repo)
    writers_dir.mkdir(parents=True, exist_ok=True)
    lock_key = str(writers_dir.resolve())
    with _WRITERS_THREAD_LOCKS_GUARD:
        rlock = _WRITERS_THREAD_LOCKS.setdefault(lock_key, threading.RLock())
    rlock.acquire()
    try:
        fh, depth = _WRITERS_FDS.get(lock_key, (None, 0))
        if fh is None:
            lock_file = writers_dir / WRITERS_LOCK_FILE
            fh = lock_file.open("a+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except BaseException:
                fh.close()
                raise
        _WRITERS_FDS[lock_key] = (fh, depth + 1)
        try:
            yield
        finally:
            cur_fh, cur_depth = _WRITERS_FDS[lock_key]
            if cur_depth <= 1:
                _WRITERS_FDS.pop(lock_key, None)
                try:
                    fcntl.flock(cur_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    cur_fh.close()
            else:
                _WRITERS_FDS[lock_key] = (cur_fh, cur_depth - 1)
    finally:
        rlock.release()


def _job_holds_writer_claim(repo: Path | None, job: dict[str, Any]) -> bool:
    """Return True if the workdir's current writer claim file on disk is still held by `job`."""
    if not isinstance(job, dict):
        return False
    jid = str(job.get("job_id") or "").strip()
    wd_raw = str(job.get("workdir") or "").strip()
    if not jid or not wd_raw:
        return False
    try:
        wd = Path(wd_raw).resolve()
        cpath = _writer_claim_path(repo or wd, wd)
        if not cpath.exists():
            return False
        data = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
        return isinstance(data, dict) and str(data.get("job_id") or "").strip() == jid
    except (OSError, json.JSONDecodeError):
        return False


def _is_cmux_claim_manifest_completed(repo: Path, claim: dict[str, Any]) -> bool:
    """Return True iff `claim` is a `cmux` write claim whose manifest job already reached `COMPLETED`."""
    if not isinstance(claim, dict) or str(claim.get("backend") or "").strip().lower() != "cmux":
        return False
    run_id = str(claim.get("run_id") or "").strip()
    jid = str(claim.get("job_id") or "").strip()
    if not run_id or not jid:
        return False
    for cand_repo in (repo, Path(str(claim.get("workdir") or repo))):
        try:
            rd = cand_repo.resolve() / LOOP_DIR_NAME / run_id
            mpath = rd / MANIFEST_FILE
            if not mpath.exists():
                continue
            m = json.loads(mpath.read_text(encoding="utf-8", errors="replace"))
            if isinstance(m, dict):
                for j in m.get("jobs") or []:
                    if isinstance(j, dict) and str(j.get("job_id") or "") == jid:
                        return str(j.get("status") or "").upper() == "COMPLETED"
        except (OSError, json.JSONDecodeError):
            continue
    return False


def _writer_claim_path(repo: Path, workdir: Path) -> Path:
    key = sha256_prefix(_canonical_workdir_key(workdir), length=16)
    return _writers_dir_for_workdir(repo, workdir) / f"{key}.json"


def _probe_writer_claim_state(
    claim: dict[str, Any],
    *,
    claude_agents_checked: tuple[bool, list[dict[str, Any]], str] | None = None,
) -> tuple[str, str]:
    """Conservative 3-state claim probe OUTSIDE locks: returns ('STOPPED'|'ALIVE'|'UNKNOWN', detail)."""
    if not isinstance(claim, dict):
        return "STOPPED", ""
    # If this is a failover handoff claim protecting a previous worker until stop confirmation,
    # probe the embedded previous_holder even if the failover process itself exited mid-handoff!
    prev_holder = claim.get("previous_holder")
    if isinstance(prev_holder, dict) and prev_holder:
        st_prev, det_prev = _probe_writer_claim_state(prev_holder, claude_agents_checked=claude_agents_checked)
        if st_prev != "STOPPED":
            return st_prev, f"handoff previous_holder active ({det_prev})"

    state = str(claim.get("state") or "").upper()
    harness = str(claim.get("harness") or "")
    backend = str(claim.get("backend") or "")
    workdir = Path(str(claim.get("workdir") or ".")).resolve()

    # Check pre-published pid_file FIRST (even in STARTING after launcher exit!)
    pf_str = str(claim.get("pid_file") or "").strip()
    if pf_str and Path(pf_str).exists():
        try:
            pdata = json.loads(Path(pf_str).read_text(encoding="utf-8", errors="replace"))
            if not isinstance(pdata, dict):
                return "UNKNOWN", f"invalid pid_file {pf_str}"
        except (OSError, json.JSONDecodeError) as exc:
            return "UNKNOWN", f"unreadable pid_file {pf_str}: {exc}"

    pid, pgid, wpid = _read_pid_file_meta(claim)
    if pgid > 1 or pid > 0:
        st_p, det_p = _probe_process_group_state(pid, pgid)
        if st_p != "STOPPED":
            return st_p, det_p
    if wpid > 0 and wpid != pid and wpid != os.getpid():
        st_w, det_w = _probe_process_group_state(wpid, 0)
        if st_w != "STOPPED":
            return st_w, f"wrapper {det_w}"

    ef = str(claim.get("exit_file") or "").strip()
    exit_data: dict[str, Any] | None = None
    if ef:
        p = Path(ef)
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict) and "exit_code" in data:
                    exit_data = data
            except (OSError, json.JSONDecodeError):
                pass
    exit_group_stopped = bool(exit_data is not None and exit_data.get("group_stopped", True) is not False)

    if state == "STARTING":
        owner_pid = int(claim.get("owner_pid") or 0)
        # Never reclaim a STARTING claim while its launcher process is still alive (no arbitrary age cutoff!)
        if owner_pid > 0 and _pid_exists_syscall(owner_pid):
            if is_pid_alive(owner_pid):
                return "ALIVE", f"launcher pid={owner_pid} still starting"
        # Launcher died mid-start: for claude (detached daemon or cmux), verify positively via claude agents!
        if backend == "cmux":
            st_cm, det_cm = _probe_cmux_session_state(
                workdir,
                session_id=str(claim.get("session_id") or "").strip(),
                agents_checked=claude_agents_checked,
            )
            if st_cm != "STOPPED":
                return st_cm, f"launcher exited during STARTING; {det_cm}"
            return "STOPPED", ""
        if backend == "claude_bg" or (harness == "claude" and backend not in ("wrapper", "cmux")):
            st_bg = str(claim.get("bg_id") or "").strip()
            st_sid = str(claim.get("session_id") or "").strip()
            # Invariant (#2): a STARTING `claude_bg` claim without a confirmed fresh `bg_id` (or explicitly flagged
            # `launch_identity_unverified`) MUST NEVER use a pre-existing resumed `session_id` to prove STOPPED!
            if st_bg and not claim.get("launch_identity_unverified"):
                st_c, det_c, _ = _probe_claude_bg_state(
                    workdir,
                    bg_id=st_bg,
                    session_id=st_sid,
                    agents_checked=claude_agents_checked,
                )
                if st_c != "STOPPED":
                    return st_c, f"launcher exited during STARTING; {det_c}"
                return "STOPPED", ""
            ok_q, agents, err_q = (
                claude_agents_checked if claude_agents_checked is not None else query_claude_agents_checked(workdir)
            )
            if not ok_q:
                return "UNKNOWN", f"launcher exited during STARTING and claude agents query failed: {err_q}"
            for a in agents:
                if _is_claude_agent_active(a):
                    return "ALIVE", f"claude agent {a.get('id')} state={a.get('state')}/{a.get('status')} after launcher exit"
            return "UNKNOWN", "unresolved claude_bg STARTING claim without confirmed bg_id cannot be proven stopped via empty agents list or old session_id"
        return "STOPPED", ""

    if backend == "cmux":
        return _probe_cmux_session_state(
            workdir,
            session_id=str(claim.get("session_id") or "").strip(),
            agents_checked=claude_agents_checked,
        )

    if backend == "claude_bg" or (harness == "claude" and backend not in ("wrapper", "cmux")):
        bg_id = str(claim.get("bg_id") or "").strip()
        sid = str(claim.get("session_id") or "").strip()
        if bg_id and not claim.get("launch_identity_unverified"):
            st_c, det_c, _ = _probe_claude_bg_state(
                workdir,
                bg_id=bg_id,
                session_id=sid,
                agents_checked=claude_agents_checked,
            )
            if st_c != "STOPPED":
                return st_c, det_c
            return "STOPPED", ""
        # Missing bg_id/session_id OR unverified launch without confirmed bg_id: NEVER assume STOPPED!
        ok_q, agents, err_q = (
            claude_agents_checked if claude_agents_checked is not None else query_claude_agents_checked(workdir)
        )
        if not ok_q:
            return "UNKNOWN", f"unindexed/unverified claude claim and agents query failed: {err_q}"
        for a in agents:
            if _is_claude_agent_active(a):
                return "ALIVE", f"claude agent {a.get('id') or a.get('sessionId')} state={a.get('state')}/{a.get('status')}"
        return "UNKNOWN", "unindexed/unverified claude_bg claim without confirmed bg_id cannot be proven stopped via empty agents list or old session_id"

    if exit_data is not None and not exit_group_stopped:
        return "UNKNOWN", "exit_file recorded group_stopped=False"
    return "STOPPED", ""


def _acquire_workdir_writer_claim(
    repo: Path,
    workdir: Path,
    *,
    run_id: str,
    job_id: str,
    harness: str,
    backend: str = "wrapper",
    session_name: str = "",
    pid_file: str = "",
    exit_file: str = "",
    claude_agents_checked: tuple[bool, list[dict[str, Any]], str] | None = None,
    ignore_job_ids: set[str] | tuple[str, ...] = (),
    ignore_claude_ids: set[str] | tuple[str, ...] = (),
    handoff_token: str = "",
    previous_holder: dict[str, Any] | None = None,
    force: bool = False,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Atomically reserve workdir write claim with conservative version-checked CAS outside locks."""
    scope_dir = workdir.resolve()
    ignored = {str(x) for x in ignore_job_ids if str(x)}
    ignored_claude = {str(x) for x in ignore_claude_ids if str(x)}
    token = secrets.token_hex(8)
    claim_path = _writer_claim_path(repo, scope_dir)

    for _attempt in range(5):
        with _writers_lock(repo, scope_dir):
            existing_snap: dict[str, Any] | None = None
            if claim_path.exists():
                try:
                    loaded = json.loads(claim_path.read_text(encoding="utf-8", errors="replace"))
                    existing_snap = loaded if isinstance(loaded, dict) else None
                except (OSError, json.JSONDecodeError):
                    existing_snap = None

        conflicts: list[dict[str, Any]] = []
        if claude_agents_checked is not None:
            ok_q, agents, err_q = claude_agents_checked
            if ok_q:
                for a in agents:
                    if _is_claude_agent_active(a):
                        a_id = str(a.get("id") or "")
                        a_sid = str(a.get("sessionId") or "")
                        if (a_id and a_id in ignored_claude) or (a_sid and a_sid in ignored_claude):
                            continue
                        conflicts.append(
                            {
                                "harness": "claude",
                                "workdir": str(scope_dir),
                                "session_id": a_sid,
                                "bg_id": a_id,
                                "detail": a,
                            }
                        )
            elif harness == "claude" and not force:
                if existing_snap and (existing_snap.get("harness") == "claude" or existing_snap.get("backend") in ("claude_bg", "cmux")):
                    if str(existing_snap.get("job_id") or "") not in ignored:
                        conflicts.append(
                            {
                                "harness": "claude",
                                "workdir": str(scope_dir),
                                "reason": "claude_agents_query_failed",
                                "error": err_q,
                            }
                        )

        snap_cas_key = _claim_cas_key(existing_snap)
        if existing_snap is not None:
            ex_jid = str(existing_snap.get("job_id") or "")
            ex_tok = str(existing_snap.get("spawn_token") or "")
            is_handoff = bool(handoff_token and ex_tok and ex_tok == handoff_token)
            if ex_jid not in ignored and not is_handoff:
                if _is_cmux_claim_manifest_completed(repo, existing_snap):
                    # Invariant (#3): if a prior `cmux` turn already reached `COMPLETED` (e.g., process crashed
                    # between manifest commit and claim unlink), check whether the interactive session is now
                    # idle (`_probe_claude_bg_state == STOPPED`) so rework is never permanently wedged!
                    liveness, detail, _ = _probe_claude_bg_state(
                        scope_dir,
                        session_id=str(existing_snap.get("session_id") or "").strip(),
                        agents_checked=claude_agents_checked,
                    )
                else:
                    liveness, detail = _probe_writer_claim_state(
                        existing_snap, claude_agents_checked=claude_agents_checked
                    )
                if liveness in ("ALIVE", "UNKNOWN"):
                    conflicts.append(
                        {
                            "harness": existing_snap.get("harness") or "",
                            "workdir": str(scope_dir),
                            "run_id": existing_snap.get("run_id") or "",
                            "job_id": ex_jid,
                            "pid": int(existing_snap.get("pid") or 0),
                            "pgid": int(existing_snap.get("pgid") or 0),
                            "state": existing_snap.get("state") or "RUNNING",
                            "liveness": liveness,
                            "detail": detail,
                        }
                    )

        if conflicts and not force:
            return False, conflicts, ""

        with _writers_lock(repo, scope_dir):
            cur_existing: dict[str, Any] | None = None
            if claim_path.exists():
                try:
                    loaded2 = json.loads(claim_path.read_text(encoding="utf-8", errors="replace"))
                    cur_existing = loaded2 if isinstance(loaded2, dict) else None
                except (OSError, json.JSONDecodeError):
                    cur_existing = None
            if not force:
                cur_cas_key = _claim_cas_key(cur_existing)
                # Full CAS check: ANY change in existence, spawn_token, version, or state invalidates stale probe!
                if cur_cas_key != snap_cas_key:
                    continue

            payload = {
                "run_id": run_id,
                "job_id": job_id,
                "harness": harness,
                "backend": backend,
                "session_name": session_name,
                "workdir": str(scope_dir),
                "state": "STARTING",
                "version": 1,
                "owner_pid": os.getpid(),
                "pid": 0,
                "pgid": 0,
                "wrapper_pid": 0,
                "bg_id": "",
                "session_id": "",
                "pid_file": str(pid_file or ""),
                "exit_file": str(exit_file or ""),
                "spawn_token": token,
                "previous_holder": dict(previous_holder) if isinstance(previous_holder, dict) and previous_holder else None,
                "created_epoch": round(time.time(), 3),
                "updated_at": now_iso(),
            }
            _atomic_write_text(claim_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            return True, [], token

    return False, [{"workdir": str(scope_dir), "reason": "concurrent_claim_contention"}], ""


def _read_writer_claim_snapshot(repo: Path, workdir: Path) -> dict[str, Any] | None:
    """Read current writer claim JSON snapshot under lock, or None if absent."""
    scope_dir = workdir.resolve()
    claim_path = _writer_claim_path(repo, scope_dir)
    with _writers_lock(repo, scope_dir):
        if not claim_path.exists():
            return None
        try:
            loaded = json.loads(claim_path.read_text(encoding="utf-8", errors="replace"))
            return loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            return None


def _writer_claim_matches(
    repo: Path,
    workdir: Path,
    *,
    job_id: str,
    spawn_token: str = "",
) -> bool:
    """Verify under lock that the workdir writer claim is STILL owned by (job_id, spawn_token)."""
    snap = _read_writer_claim_snapshot(repo, workdir)
    if not isinstance(snap, dict):
        return False
    if snap.get("job_id") != job_id:
        return False
    if spawn_token and snap.get("spawn_token") and snap.get("spawn_token") != spawn_token:
        return False
    return True


def _read_head_if_claim_owned(
    repo: Path,
    workdir: Path,
    *,
    job_id: str,
    spawn_token: str = "",
) -> str:
    """Atomically verify writer claim ownership AND read git HEAD while holding `_writers_lock`.

    Invariant (#10): No rival job can acquire the workdir claim and commit between claim check and HEAD read!
    """
    scope_dir = workdir.resolve()
    claim_path = _writer_claim_path(repo, scope_dir)
    with _writers_lock(repo, scope_dir):
        if not claim_path.exists():
            return ""
        try:
            snap = json.loads(claim_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return ""
        if not isinstance(snap, dict) or snap.get("job_id") != job_id:
            return ""
        if spawn_token and snap.get("spawn_token") and snap.get("spawn_token") != spawn_token:
            return ""
        return git_head_full(scope_dir) if scope_dir.exists() else ""


def _update_workdir_writer_claim(
    repo: Path,
    workdir: Path,
    *,
    job_id: str,
    spawn_token: str = "",
    state: str = "RUNNING",
    pid: int = 0,
    pgid: int = 0,
    wrapper_pid: int = 0,
    bg_id: str = "",
    session_id: str = "",
    pid_file: str = "",
    exit_file: str = "",
    new_job_id: str = "",
    new_spawn_token: str = "",
    harness: str = "",
    backend: str = "",
    owner_pid: int | None = None,
    clear_previous_holder: bool = False,
    launch_identity_unverified: bool | None = None,
) -> bool:
    """Atomically promote or hand off an existing workdir writer claim verified by job_id/token."""
    scope_dir = workdir.resolve()
    claim_path = _writer_claim_path(repo, scope_dir)
    with _writers_lock(repo, scope_dir):
        if not claim_path.exists():
            return False
        try:
            existing = json.loads(claim_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(existing, dict) or existing.get("job_id") != job_id:
            return False
        if spawn_token and existing.get("spawn_token") and existing.get("spawn_token") != spawn_token:
            return False
        if new_job_id:
            existing["job_id"] = new_job_id
        if new_spawn_token:
            existing["spawn_token"] = new_spawn_token
        if harness:
            existing["harness"] = harness
        if backend:
            existing["backend"] = backend
        if clear_previous_holder:
            existing["previous_holder"] = None
        existing["state"] = state
        existing["version"] = int(existing.get("version") or 1) + 1
        if state == "STARTING":
            existing["owner_pid"] = int(owner_pid) if owner_pid is not None else os.getpid()
            existing["pid"] = 0
            existing["pgid"] = 0
            existing["wrapper_pid"] = 0
            existing["bg_id"] = ""
            existing["pid_file"] = str(pid_file or "")
            existing["exit_file"] = str(exit_file or "")
        elif owner_pid is not None:
            existing["owner_pid"] = int(owner_pid)
        if pid > 0:
            existing["pid"] = pid
        if pgid > 0:
            existing["pgid"] = pgid
        if wrapper_pid > 0:
            existing["wrapper_pid"] = wrapper_pid
        if bg_id:
            existing["bg_id"] = bg_id
            if launch_identity_unverified is None:
                existing["launch_identity_unverified"] = False
        if launch_identity_unverified is not None:
            existing["launch_identity_unverified"] = bool(launch_identity_unverified)
        if session_id:
            existing["session_id"] = session_id
        if pid_file:
            existing["pid_file"] = pid_file
        if exit_file:
            existing["exit_file"] = exit_file
        existing["updated_at"] = now_iso()
        _atomic_write_text(claim_path, json.dumps(existing, ensure_ascii=False, indent=2) + "\n")
        return True


def _release_workdir_writer_claim(
    repo: Path,
    workdir: Path,
    *,
    job_id: str,
    spawn_token: str = "",
) -> None:
    """Release workdir writer claim only if owned by job_id (and optional spawn_token)."""
    scope_dir = workdir.resolve()
    claim_path = _writer_claim_path(repo, scope_dir)
    with _writers_lock(repo, scope_dir):
        if not claim_path.exists():
            return
        try:
            existing = json.loads(claim_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            existing = None
        if not isinstance(existing, dict):
            try:
                claim_path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        if existing.get("job_id") != job_id:
            return
        if spawn_token and existing.get("spawn_token") and existing.get("spawn_token") != spawn_token:
            return
        try:
            claim_path.unlink(missing_ok=True)
        except OSError:
            pass


def find_active_write_conflicts(
    repo: Path,
    manifest: dict[str, Any],
    target_workdir: Path | None = None,
    *,
    claude_agents: list[dict[str, Any]] | None = None,
    claude_agents_checked: tuple[bool, list[dict[str, Any]], str] | None = None,
    ignore_job_ids: set[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Detect active Claude, cross-run writer claims, or live background write jobs targeting the same workdir."""
    scope_dir = (target_workdir or repo).resolve()
    ignored = {str(x) for x in ignore_job_ids if str(x)}
    conflicts: list[dict[str, Any]] = []
    seen_job_ids: set[str] = set()

    if claude_agents_checked is None:
        if claude_agents is not None:
            claude_agents_checked = (True, claude_agents, "")
        else:
            claude_agents_checked = query_claude_agents_checked(scope_dir)
    ok_q, agents, _ = claude_agents_checked
    if ok_q:
        for a in agents:
            if _is_claude_agent_active(a):
                sid = str(a.get("sessionId") or "")
                bg = str(a.get("id") or "")
                conflicts.append(
                    {"harness": "claude", "workdir": str(scope_dir), "session_id": sid, "bg_id": bg, "detail": a}
                )

    claim_path = _writer_claim_path(repo, scope_dir)
    if claim_path.exists():
        try:
            claim = json.loads(claim_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            claim = None
        if isinstance(claim, dict):
            cjid = str(claim.get("job_id") or "")
            if cjid not in ignored:
                liveness, detail = _probe_writer_claim_state(
                    claim, claude_agents_checked=claude_agents_checked
                )
                if liveness in ("ALIVE", "UNKNOWN"):
                    seen_job_ids.add(cjid)
                    conflicts.append(
                        {
                            "harness": claim.get("harness"),
                            "workdir": str(scope_dir),
                            "run_id": claim.get("run_id") or "",
                            "job_id": cjid,
                            "pid": int(claim.get("pid") or 0),
                            "pgid": int(claim.get("pgid") or 0),
                            "state": claim.get("state") or "RUNNING",
                            "liveness": liveness,
                            "detail": detail,
                        }
                    )

    for job in manifest.get("jobs") or []:
        if not isinstance(job, dict) or job.get("mode") != "write":
            continue
        jid = str(job.get("job_id") or "")
        if jid in ignored or jid in seen_job_ids:
            continue
        try:
            job_wd = Path(str(job.get("workdir") or repo)).resolve()
        except OSError:
            continue
        if not _same_physical_dir(job_wd, scope_dir):
            continue
        status = str(job.get("status") or "")
        if status in ("FAILOVER_SWITCHED", "CANCELLED"):
            continue
        liveness, detail = _probe_job_liveness(
            job, repo=repo, claude_agents_checked=claude_agents_checked
        )
        if liveness in ("ALIVE", "UNKNOWN"):
            conflicts.append(
                {
                    "harness": job.get("harness"),
                    "workdir": str(job_wd),
                    "job_id": jid,
                    "pid": int(job.get("pid") or 0),
                    "pgid": int(job.get("child_pgid") or 0),
                    "status": status,
                    "liveness": liveness,
                    "detail": detail,
                }
            )
    return conflicts


def _tmux_run(args: list[str], *, timeout: int = 8) -> tuple[int, str, str]:
    """Execute a tmux command honoring HARNESS_LOOP_TMUX_SOCKET."""
    try:
        proc = subprocess.run(
            _tmux_argv(*args),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _tmux_session_exists(sess: str) -> bool:
    rc, _, _ = _tmux_run(["has-session", "-t", f"={sess}"])
    return rc == 0


def _tmux_list_windows_checked(sess: str) -> tuple[bool, list[dict[str, Any]], str]:
    """List windows in a tmux session, distinguishing real empty/missing from tmux server failure."""
    fmt = "#{window_index}|#{window_id}|#{window_name}|#{pane_id}|#{pane_pid}|#{pane_dead}|#{@hl_run_id}|#{@hl_job_id}|#{@hl_spawn_token}|#{pane_start_command}"
    rc, out, err = _tmux_run(["list-windows", "-t", f"={sess}", "-F", fmt])
    if rc != 0:
        err_l = (err or "").lower()
        if "can't find" in err_l or "no server" in err_l:
            return True, [], ""
        return False, [], err or f"tmux list-windows failed (rc={rc})"
    windows: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("|", 9)
        if len(parts) < 6:
            continue
        try:
            win_idx = int(parts[0])
        except ValueError:
            win_idx = -1
        try:
            pane_pid = int(parts[4])
        except ValueError:
            pane_pid = 0
        windows.append(
            {
                "window_index": win_idx,
                "window_id": parts[1],
                "window_name": parts[2],
                "pane_id": parts[3],
                "pane_pid": pane_pid,
                "pane_dead": parts[5] == "1",
                "hl_run_id": parts[6] if len(parts) > 6 else "",
                "hl_job_id": parts[7] if len(parts) > 7 else "",
                "hl_spawn_token": parts[8] if len(parts) > 8 else "",
                "pane_start_command": parts[9] if len(parts) > 9 else "",
            }
        )
    return True, windows, ""


def _tmux_list_panes_in_window_checked(window_target: str) -> tuple[bool, list[dict[str, Any]]]:
    """Return `(ok, panes)` for `window_target`; fails closed `(False, [])` on tmux error/timeout."""
    if not window_target or not tmux_bin():
        return False, []
    fmt = "#{pane_id}|#{window_id}|#{window_name}|#{@hl_run_id}|#{@hl_job_id}|#{@hl_spawn_token}|#{pane_start_command}"
    rc, out, err = _tmux_run(["list-panes", "-t", window_target, "-F", fmt])
    if rc != 0:
        err_l = (err or "").lower()
        if "can't find" in err_l or "no server" in err_l:
            return True, []
        return False, []
    if not out.strip():
        return False, []
    panes: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("|", 6)
        if len(parts) < 7:
            continue
        panes.append(
            {
                "pane_id": parts[0].strip(),
                "window_id": parts[1].strip(),
                "window_name": parts[2].strip(),
                "hl_run_id": parts[3].strip(),
                "hl_job_id": parts[4].strip(),
                "hl_spawn_token": parts[5].strip(),
                "pane_start_command": parts[6],
            }
        )
    if not panes:
        return False, []
    return True, panes


def _tmux_list_panes_in_window(window_target: str) -> list[dict[str, Any]]:
    """Return every live pane in `window_target` with window tags and per-pane `pane_start_command`."""
    ok, panes = _tmux_list_panes_in_window_checked(window_target)
    return panes if ok else []


_PYTHON_WRAPPER_FLAGS = frozenset({"-B", "-u", "-s", "-S", "-E", "-I", "-O", "-OO"})
_SHELL_CONTROL_OPERATORS = frozenset(
    {";", "&", "&&", "|", "||", "(", ")", "\n", ";;", ";&", ";;&", ">", ">>", "<", "<<", "<<<"}
)


def _tokenize_command_line(cmd: str) -> list[str]:
    """Tokenize a single simple command line into argv tokens safely (rejects shell chaining like `&&`, `;`, `|`)."""
    s = (cmd or "").strip()
    if not s:
        return []
    try:
        lex = shlex.shlex(s, posix=True, punctuation_chars=True)
        # Invariant (#3): disable `#` comment-stripping so mid-token `#` (e.g. `/tmp/J.spec.json#backup; exec vim`)
        # is NEVER truncated into a fake match for `/tmp/J.spec.json`!
        lex.commenters = ""
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    if not tokens or any(tok in _SHELL_CONTROL_OPERATORS for tok in tokens):
        return []
    if tokens[0] == "exec" and len(tokens) > 1:
        tokens = tokens[1:]
    if len(tokens) == 3 and Path(tokens[0]).name in ("sh", "bash", "zsh", "dash") and tokens[1] == "-c":
        return _tokenize_command_line(tokens[2])
    if Path(tokens[0]).name in ("sh", "bash", "zsh", "dash") and "-c" in tokens:
        return []
    return tokens


def _parse_managed_run_job_spec_job_id(cmd: str) -> str:
    """Strictly parse `python* [flags] .../loopctl.py _run-job --spec .../<job_id>.spec.json` and return `job_id`.

    Invariants (#5/#6):
    - Rejects editors (`vim ...`) and shell-chained commands (`sh -c '<wrapper> && exec vim ...'`);
    - Requires EXACTLY `--spec <path>` (or `--spec=<path>`) with ZERO unexpected trailing arguments!
    """
    tokens = _tokenize_command_line(cmd)
    if len(tokens) < 4:
        return ""
    exe_name = Path(tokens[0]).name.lower()
    if not (exe_name.startswith("python") or exe_name in ("pypy", "pypy3")):
        return ""
    idx = 1
    while idx < len(tokens) and tokens[idx] in _PYTHON_WRAPPER_FLAGS:
        idx += 1
    if idx + 2 >= len(tokens):
        return ""
    if Path(tokens[idx]).name != "loopctl.py":
        return ""
    if tokens[idx + 1] != "_run-job":
        return ""
    rest = tokens[idx + 2 :]
    spec_val = ""
    if len(rest) == 2 and rest[0] == "--spec":
        spec_val = rest[1]
    elif len(rest) == 1 and rest[0].startswith("--spec="):
        spec_val = rest[0][len("--spec=") :]
    else:
        return ""
    if not spec_val:
        return ""
    spec_name = Path(spec_val).name
    if not spec_name.endswith(".spec.json"):
        return ""
    return spec_name[: -len(".spec.json")]


def _is_managed_run_job_cmd(cmd: str, job_id: str) -> bool:
    """Return True ONLY if `cmd` actually executes `python* .../loopctl.py _run-job --spec .../<job_id>.spec.json`."""
    if not cmd or not job_id:
        return False
    return _parse_managed_run_job_spec_job_id(cmd) == job_id


def _is_managed_claude_attach_cmd(cmd: str, bg_id: str) -> bool:
    """Return True ONLY if `cmd` actually executes `claude attach <bg_id>` with no trailing commands."""
    if not cmd or not bg_id:
        return False
    tokens = _tokenize_command_line(cmd)
    if len(tokens) != 3:
        return False
    if Path(tokens[0]).name.lower() != "claude":
        return False
    return tokens[1] == "attach" and tokens[2] == bg_id


def _is_managed_dashboard_cmd(cmd: str, *, run_id: str, repo: Path) -> bool:
    """Return True ONLY if `cmd` actually executes `python* .../loopctl.py tmux dashboard` for this run."""
    tokens = _tokenize_command_line(cmd)
    if len(tokens) < 4:
        return False
    exe_name = Path(tokens[0]).name.lower()
    if not (exe_name.startswith("python") or exe_name in ("pypy", "pypy3")):
        return False
    idx = 1
    while idx < len(tokens) and tokens[idx] in _PYTHON_WRAPPER_FLAGS:
        idx += 1
    if idx + 2 >= len(tokens):
        return False
    if Path(tokens[idx]).name != "loopctl.py" or tokens[idx + 1] != "tmux" or tokens[idx + 2] != "dashboard":
        return False
    rest = tokens[idx + 3 :]
    has_run_id_flag = "--run-id" in rest or any(t.startswith("--run-id=") for t in rest)
    if run_id:
        for j, tok in enumerate(rest):
            if tok == "--run-id" and j + 1 < len(rest) and rest[j + 1] == run_id:
                return True
            if tok == f"--run-id={run_id}":
                return True
    if not has_run_id_flag:
        repo_s = str(repo)
        for j, tok in enumerate(rest):
            if tok == "--repo" and j + 1 < len(rest) and rest[j + 1] == repo_s:
                return True
            if tok == f"--repo={repo_s}":
                return True
    return False


def _tmux_pane_matches_job(pane: dict[str, Any], job: dict[str, Any]) -> bool:
    """Verify a single live pane was launched by and still runs THIS exact job (rejects respawned shells & editors)."""
    hl_jid = str(pane.get("hl_job_id") or "").strip()
    hl_tok = str(pane.get("hl_spawn_token") or "").strip()
    start_cmd = str(pane.get("pane_start_command") or "")
    job_id = str(job.get("job_id") or "").strip()
    spawn_tok = str(job.get("spawn_token") or "").strip()
    if hl_jid:
        if not job_id or hl_jid != job_id:
            return False
        if spawn_tok and hl_tok and hl_tok != spawn_tok:
            return False
    if _is_managed_run_job_cmd(start_cmd, job_id):
        return True
    attach_bg = str(job.get("attach_bg_id") or job.get("bg_id") or "").strip()
    if attach_bg and _is_managed_claude_attach_cmd(start_cmd, attach_bg):
        return True
    return False


def _tmux_window_belongs_to_job(window_target: str, job: dict[str, Any]) -> bool:
    """Return True ONLY if EVERY live pane in `window_target` belongs to THIS exact job (safe for `kill-window`)."""
    ok_p, panes = _tmux_list_panes_in_window_checked(window_target)
    if not ok_p or not panes:
        return False
    return all(_tmux_pane_matches_job(p, job) for p in panes)


def _tmux_pane_belongs_to_run(
    pane: dict[str, Any],
    *,
    run_id: str,
    run_job_ids: set[str],
    repo: Path,
    run_bg_ids: set[str] | tuple[str, ...] = (),
) -> bool:
    """Verify whether a single live pane was launched by and still runs this exact run's workload."""
    hl_rid = str(pane.get("hl_run_id") or "").strip()
    hl_jid = str(pane.get("hl_job_id") or "").strip()
    if hl_rid and (not run_id or hl_rid != run_id):
        return False
    if hl_jid and hl_jid not in run_job_ids:
        return False
    start_cmd = str(pane.get("pane_start_command") or "")
    parsed_jid = _parse_managed_run_job_spec_job_id(start_cmd)
    if parsed_jid and parsed_jid in run_job_ids:
        return True
    for bg in run_bg_ids:
        if bg and _is_managed_claude_attach_cmd(start_cmd, bg):
            return True
    if pane.get("window_name") == "dashboard" and _is_managed_dashboard_cmd(start_cmd, run_id=run_id, repo=repo):
        return True
    return False


def _tmux_window_belongs_to_run(
    w: dict[str, Any],
    *,
    run_id: str,
    run_job_ids: set[str],
    repo: Path,
    run_bg_ids: set[str] | tuple[str, ...] = (),
) -> bool:
    """Verify EVERY pane in live window `w` belongs to this exact run (fails closed when pane enumeration fails!)."""
    wid = str(w.get("window_id") or "").strip()
    if not wid or not tmux_bin():
        return False
    ok_p, panes = _tmux_list_panes_in_window_checked(wid)
    if not ok_p or not panes:
        return False
    return all(
        _tmux_pane_belongs_to_run(p, run_id=run_id, run_job_ids=run_job_ids, repo=repo, run_bg_ids=run_bg_ids)
        for p in panes
    )


def _tmux_list_windows(sess: str) -> list[dict[str, Any]]:
    """List windows in a tmux session with stable IDs and pane liveness."""
    ok, windows, _ = _tmux_list_windows_checked(sess)
    return windows if ok else []


def _apply_tmux_session_options(sess: str) -> None:
    """Configure mouse & remain-on-exit strictly scoped to this harness-loop tmux session."""
    for opts in (
        ["set-option", "-t", f"={sess}", "mouse", "on"],
        ["set-option", "-t", f"={sess}", "history-limit", "50000"],
        ["set-option", "-t", f"={sess}", "-w", "remain-on-exit", "on"],
        ["set-option", "-t", f"={sess}", "-w", "automatic-rename", "off"],
        ["set-option", "-t", f"={sess}", "-w", "allow-rename", "off"],
    ):
        _tmux_run(opts)


def ensure_tmux_session(sess: str, repo: Path, *, run_id: str = "") -> bool:
    """Ensure tmux session exists with Window 0 running `tmux dashboard` pinned to run_id."""
    if not tmux_bin():
        return False
    if _tmux_session_exists(sess):
        _apply_tmux_session_options(sess)
        return True
    dash_cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "tmux",
        "dashboard",
        "--repo",
        str(repo),
    ]
    if run_id:
        dash_cmd.extend(["--run-id", run_id])
    dash_cmd.extend(["--interval", "3"])
    sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
    argv = ["new-session", "-d", "-s", sess, "-n", "dashboard", "-c", str(repo)]
    if sock:
        argv.extend(["-e", f"{TMUX_SOCKET_ENV}={sock}"])
    argv.extend(dash_cmd)
    rc, _, err = _tmux_run(argv, timeout=10)
    if rc != 0 and not _tmux_session_exists(sess):
        raise RuntimeError(f"Failed to start tmux session {sess}: {err}")
    _apply_tmux_session_options(sess)
    if run_id:
        _tmux_run(["set-option", "-t", f"={sess}", "@hl_run_id", run_id])
        _tmux_run(["set-option", "-t", f"={sess}:0", "-w", "@hl_run_id", run_id])
    return True


def _launch_in_tmux(
    sess: str,
    repo: Path,
    *,
    spec_path: Path,
    win_name: str,
    workdir: Path,
    pid_file: Path | None = None,
    wait_for_child_pid: bool = True,
    run_id: str = "",
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Open a named tmux window executing `_run-job --spec <spec_path>` and return metadata."""
    if not ensure_tmux_session(sess, repo, run_id=run_id):
        raise RuntimeError("tmux binary unavailable")

    sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
    fmt = "#{window_index}|#{window_id}|#{pane_id}|#{pane_pid}"
    cmd = [
        "new-window",
        "-d",
        "-P",
        "-F",
        fmt,
        "-t",
        f"={sess}:",
        "-n",
        win_name,
        "-c",
        str(workdir),
    ]
    if sock:
        cmd.extend(["-e", f"{TMUX_SOCKET_ENV}={sock}"])
    cmd.extend([sys.executable, "-B", str(Path(__file__).resolve()), "_run-job", "--spec", str(spec_path)])
    rc, out, err = _tmux_run(cmd, timeout=10)
    if rc != 0 or "|" not in out:
        raise RuntimeError(f"tmux new-window failed in {sess}: {err or out}")

    parts = out.splitlines()[-1].split("|")
    win_idx = int(parts[0])
    win_id = parts[1]
    pane_id = parts[2]
    pane_pid = int(parts[3]) if parts[3].isdigit() else 0

    spec_jid = ""
    spec_tok = ""
    spec_rid = run_id
    try:
        spec_obj = json.loads(spec_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(spec_obj, dict):
            spec_jid = str(spec_obj.get("job_id") or "")
            spec_tok = str(spec_obj.get("spawn_token") or "")
            if not spec_rid and spec_obj.get("run_dir"):
                spec_rid = Path(str(spec_obj["run_dir"])).name
    except (OSError, json.JSONDecodeError):
        pass

    for opts in (
        ["set-option", "-t", win_id, "-w", "remain-on-exit", "on"],
        ["set-option", "-t", win_id, "-w", "automatic-rename", "off"],
        ["set-option", "-t", win_id, "-w", "allow-rename", "off"],
    ):
        _tmux_run(opts)
    if spec_rid:
        _tmux_run(["set-option", "-t", win_id, "-w", "@hl_run_id", spec_rid])
    if spec_jid:
        _tmux_run(["set-option", "-t", win_id, "-w", "@hl_job_id", spec_jid])
    if spec_tok:
        _tmux_run(["set-option", "-t", win_id, "-w", "@hl_spawn_token", spec_tok])

    child_pid = 0
    child_pgid = 0
    if pid_file and wait_for_child_pid:
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if cancel_check is not None and cancel_check():
                break
            if pid_file.exists():
                try:
                    pdata = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
                    child_pid = int(pdata.get("child_pid") or 0)
                    child_pgid = int(pdata.get("child_pgid") or 0)
                    if child_pid > 0:
                        break
                except (OSError, json.JSONDecodeError, ValueError):
                    pass
            time.sleep(0.05)

    return {
        "tmux_session": sess,
        "tmux_window_index": win_idx,
        "tmux_window_id": win_id,
        "tmux_window_name": win_name,
        "tmux_pane_id": pane_id,
        "tmux_pane_pid": pane_pid,
        "tmux_target": f"{sess}:{win_idx}",
        "child_pid": child_pid,
        "child_pgid": child_pgid,
    }


def _format_live_stream_line(harness: str, raw_line: str) -> str:
    """Render raw CLI stream/JSON lines into concise timestamped progress text for tmux."""
    stripped = raw_line.strip()
    if not stripped:
        return ""
    hhmmss = datetime.now().strftime("%H:%M:%S")
    if harness == "codex" and stripped.startswith("{"):
        try:
            ev = json.loads(stripped)
        except json.JSONDecodeError:
            return f"[{hhmmss}] {stripped}"
        if isinstance(ev, dict):
            etype = ev.get("type")
            if etype == "thread.started":
                return f"[{hhmmss}] [SESSION] thread_id={ev.get('thread_id') or '-'}"
            if etype == "turn.started":
                return f"[{hhmmss}] [TURN] started"
            if etype == "turn.completed":
                usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                return (
                    f"[{hhmmss}] [USAGE] input={usage.get('input_tokens', '-')} "
                    f"cached={usage.get('cached_input_tokens', '-')} output={usage.get('output_tokens', '-')}"
                )
            if etype in ("item.started", "item.completed"):
                item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                itype = item.get("type")
                if itype == "command_execution":
                    cmd_lines = str(item.get("command") or "").strip().splitlines()
                    cmd_txt = (cmd_lines[0] if cmd_lines else "")[:140]
                    if etype == "item.started":
                        return f"[{hhmmss}] [CMD] $ {cmd_txt}"
                    code = item.get("exit_code")
                    return f"[{hhmmss}] [CMD exit={code}] $ {cmd_txt}"
                if itype == "reasoning" and etype == "item.completed":
                    txt = " ".join(str(item.get("text") or "").split())[:180]
                    return f"[{hhmmss}] [THINK] {txt}" if txt else ""
                if itype == "file_change" and etype == "item.completed":
                    changes = item.get("changes") or []
                    if isinstance(changes, list):
                        summary = ", ".join(
                            f"{c.get('kind', '?')}:{c.get('path', '?')}"
                            for c in changes[:8]
                            if isinstance(c, dict)
                        )
                        return f"[{hhmmss}] [FILES] {summary}" if summary else ""
                if itype == "agent_message" and etype == "item.completed":
                    msg_txt = str(item.get("text") or "").strip()
                    return f"\n[{hhmmss}] [CODEX REPLY]\n{msg_txt}\n" if msg_txt else ""
                if itype == "error":
                    return f"[{hhmmss}] [ERROR] {item.get('message') or item}"
            if etype == "error":
                return f"[{hhmmss}] [ERROR] {ev.get('message') or ev}"
            return ""
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                etype = str(obj.get("type") or "")
                # Claude / AGY stream-json structured events
                if etype == "system" and obj.get("subtype") == "init":
                    sid_val = obj.get("session_id") or obj.get("conversation_id") or "-"
                    return f"[{hhmmss}] [SESSION] id={sid_val}"
                if etype == "assistant":
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    content = msg.get("content")
                    text_s, tools_s = _extract_claude_content_summary(content)
                    if tools_s and not text_s:
                        return f"[{hhmmss}] [TOOL] {', '.join(tools_s[:6])}"
                    if text_s:
                        return f"[{hhmmss}] [{harness.upper()}] {text_s[:240]}"
                    return ""
                if etype == "result":
                    txt = str(obj.get("result") or obj.get("text") or "").strip()
                    if txt:
                        return f"\n[{hhmmss}] [{harness.upper()} RESULT]\n{txt}\n"
                    return ""
                if etype in ("tool_use", "tool_call"):
                    tname = obj.get("name") or obj.get("tool") or "tool"
                    return f"[{hhmmss}] [TOOL] {tname}"
                if etype in ("content_block_delta", "message_delta", "user"):
                    return ""
                txt = str(obj.get("result") or obj.get("response") or obj.get("text") or obj.get("content") or "").strip()
                if txt:
                    return f"\n[{hhmmss}] [{harness.upper()}]\n{txt}\n"
                ext_line = hadapt.format_extended_live_stream_line(harness, stripped)
                if ext_line:
                    return f"[{hhmmss}] {ext_line}"
                return ""
        except json.JSONDecodeError:
            pass
    return f"[{hhmmss}] {raw_line.rstrip()}"


def _apply_provider_env(
    base_env: dict[str, str],
    *,
    env_unset: list[str] | tuple[str, ...] = (),
    env_unset_prefixes: list[str] | tuple[str, ...] = (),
    env_overrides: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build sanitized subprocess env removing conflicting parent/tmux vars at final exec boundary."""
    env = dict(base_env)
    prefixes_up = tuple(str(p).upper() for p in env_unset_prefixes if str(p))
    if prefixes_up:
        for k in list(env.keys()):
            if k.upper().startswith(prefixes_up):
                env.pop(k, None)
    for k in env_unset:
        env.pop(str(k), None)
    for k, v in (env_overrides or {}).items():
        env[str(k)] = str(v)
    return env


def _validate_public_reply_path(public_reply_file: Path | None) -> tuple[bool, str]:
    """Validate a public reply file path before reading/writing: reject symlink leaves or non-OS symlink parents."""
    if public_reply_file is None:
        return True, ""
    if public_reply_file.is_symlink():
        return False, "symlink_leaf"
    if pf._parent_has_non_os_symlink(public_reply_file.parent):
        return False, "symlink_ancestor"
    return True, ""


def _read_public_reply_text(public_reply_file: Path) -> str:
    """Safely read a validated public reply file via `O_NOFOLLOW`."""
    ok_pub, reason_pub = _validate_public_reply_path(public_reply_file)
    if not ok_pub:
        raise RuntimeError(f"Refusing to read untrusted/symlinked public reply path ({reason_pub}): {public_reply_file}")
    fd = os.open(str(public_reply_file), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        fh = os.fdopen(fd, "rb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with fh:
        return fh.read().decode("utf-8", errors="replace")


def _safe_read_job_artifact_text(path: Path | str | None) -> tuple[bool, str]:
    """Read a job artifact (`stdout_jsonl`, `last_msg_file`, `.stderr.log`) through the shared symlink boundary + `O_NOFOLLOW`."""
    if not path:
        return False, ""
    p = Path(str(path))
    ok_p, _ = _validate_public_reply_path(p)
    if not ok_p or not p.exists():
        return False, ""
    try:
        return True, _read_public_reply_text(p)
    except (OSError, RuntimeError):
        return False, ""


def _safe_read_job_artifact_strict(path: Path | str | None) -> tuple[bool, str, str]:
    """Strict job artifact reader for sync callers (`consult` / `delegate --sync`):
    returns `(True, "", "")` if absent, `(True, text, "")` if valid regular file, or `(False, "", err)` if symlink/untrusted."""
    if not path:
        return True, "", ""
    p = Path(str(path))
    ok_p, reason_p = _validate_public_reply_path(p)
    if not ok_p:
        return False, "", f"refusing untrusted/symlinked job artifact path ({reason_p}): {p}"
    if not os.path.lexists(str(p)):
        return True, "", ""
    try:
        return True, _read_public_reply_text(p), ""
    except (OSError, RuntimeError) as exc:
        return False, "", f"refusing unreadable/symlinked job artifact path ({exc}): {p}"


def _publish_redacted_reply_file(raw_reply_file: Path | None, public_reply_file: Path | None) -> tuple[bool, str]:
    """Publish native CLI `-o` reply through a single redaction boundary and wipe private raw file ONLY after write succeeds.

    Invariants (#3/#4/#6/#13):
    - Enforce `pf.validate_private_reply_path` + `O_NOFOLLOW` BEFORE ANY open, read, atomic redaction, or cleanup
      so a symlinked `raw_reply_file` or symlinked ancestor can NEVER exfiltrate or overwrite external files!
    - Enforce `_validate_public_reply_path` + `O_NOFOLLOW` on `public_reply_file` as well.
    - If publishing `public_reply_file` fails, NEVER wipe or truncate `raw_reply_file`! Preserve it (best-effort
      atomically redacted via `pf.write_private_reply_text`) and return `(False, err)`.
    """
    ok_pub, reason_pub = _validate_public_reply_path(public_reply_file)
    if not ok_pub:
        return False, f"refusing untrusted/symlinked public reply path ({reason_pub}): {public_reply_file}"
    if raw_reply_file is not None:
        ok_v, _, reason_v = pf.validate_private_reply_path(raw_reply_file)
        if not ok_v:
            return False, f"refusing untrusted/symlinked raw reply path ({reason_v}): {raw_reply_file}"
        if raw_reply_file.exists():
            try:
                raw_txt = pf.read_private_reply_text(raw_reply_file)
            except (OSError, RuntimeError) as exc:
                return False, f"failed to read raw reply file {raw_reply_file}: {exc}"
            if raw_txt:
                safe_txt = pf.redact_secret_like_strings(raw_txt)
                if public_reply_file is not None:
                    try:
                        public_reply_file.parent.mkdir(parents=True, exist_ok=True)
                        _atomic_write_text(public_reply_file, safe_txt)
                    except OSError as exc:
                        # Best-effort atomic redaction preserving original file intact on any write failure
                        if safe_txt != raw_txt:
                            try:
                                pf.write_private_reply_text(raw_reply_file, safe_txt)
                            except (OSError, RuntimeError):
                                pass
                        return False, f"failed to publish reply to {public_reply_file}: {exc}"
            pf.cleanup_private_reply_path(raw_reply_file)
            return True, ""
        pf.cleanup_private_reply_path(raw_reply_file)
    if public_reply_file is not None and public_reply_file.exists():
        try:
            raw_pub = _read_public_reply_text(public_reply_file)
            safe_pub = pf.redact_secret_like_strings(raw_pub)
            if safe_pub != raw_pub:
                _atomic_write_text(public_reply_file, safe_pub)
        except (OSError, RuntimeError) as exc:
            return False, f"failed to redact public reply file {public_reply_file}: {exc}"
    return True, ""


def _run_supervised_process(
    argv: list[str],
    *,
    workdir: Path,
    env: dict[str, str],
    harness: str = "",
    stdout_log: Path | None = None,
    stderr_log: Path | None = None,
    pid_file: Path | None = None,
    exit_file: Path | None = None,
    raw_reply_file: Path | None = None,
    public_reply_file: Path | None = None,
    spawn_token: str = "",
    quiet_console: bool = False,
    prompt_stdin_file: str = "",
    timeout_sec: float = 0.0,
    grace_sec: float | None = None,
    on_spawn: Any = None,
    share_wrapper_pgid: bool = False,
) -> dict[str, Any]:
    """Unified deadline-driven process-group supervisor shared by `_run-job` and sync `--no-tmux`.

    Guarantees:
    - When `share_wrapper_pgid=True` (independent `_run-job` wrapper that is already process group leader),
      the child inherits the wrapper's PGID so external `killpg(wrapper_pgid)` atomically terminates both
      the wrapper and any child/descendant even if SIGKILL arrives before `child_pid` is persisted!
    - SIGTERM/SIGINT escalation to SIGKILL on the entire child process group runs on a monotonic
      deadline independent of stdout/stderr EOF (even if child ignores SIGTERM and holds stdout open).
    - Missing binary, pid_file failure, log IO failure, BrokenPipe, and invalid UTF-8 bytes all
      terminate cleanly and emit a deterministic exit_file JSON when requested.
    """
    if grace_sec is None:
        try:
            grace_sec = max(float(os.environ.get("HARNESS_LOOP_KILL_GRACE_SEC", "3.0")), 0.2)
        except ValueError:
            grace_sec = 3.0

    start_ts = time.monotonic()
    rc = 1
    child_pid = 0
    child_pgid = os.getpgrp() if share_wrapper_pgid else 0
    timed_out = False
    supervision_failed = False
    group_stopped = True
    outcome = "FAILED"
    error_detail = ""
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    terminated_by_signal: list[int] = []
    sig_deadline: list[float] = []
    proc_ref: list[subprocess.Popen[bytes] | None] = [None]
    pgid_ref: list[int] = [child_pgid]
    killed_hard = False

    def _send_group_signal(sig: int) -> None:
        pg = pgid_ref[0]
        pr = proc_ref[0]
        self_p = os.getpid()
        if pg > 1 and pg != os.getpgrp():
            try:
                os.killpg(pg, sig)
                return
            except OSError:
                pass
        elif pg > 1 and pg == os.getpgrp():
            # Shared wrapper PGID: signal EVERY group member except our own wrapper PID so we never SIGKILL ourselves!
            signalled_any = False
            try:
                ps = subprocess.run(
                    ["ps", "-o", "pid=", "-g", str(pg)],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                    start_new_session=True,
                )
                if ps.returncode == 0:
                    for raw_ln in ps.stdout.splitlines():
                        s_pid = raw_ln.strip()
                        if s_pid.isdigit():
                            mp = int(s_pid)
                            if mp > 0 and mp != self_p:
                                try:
                                    os.kill(mp, sig)
                                    signalled_any = True
                                except OSError:
                                    pass
            except (OSError, subprocess.SubprocessError):
                pass
            if signalled_any:
                return
        if pr is not None:
            try:
                pr.send_signal(sig)
            except OSError:
                pass

    def _handle_signal(signum: int, _frame: Any) -> None:
        terminated_by_signal.append(signum)
        if not sig_deadline:
            sig_deadline.append(time.monotonic() + float(grace_sec))
        _send_group_signal(signal.SIGTERM)

    can_install_signals = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal) if can_install_signals else None
    prev_sigint = signal.signal(signal.SIGINT, _handle_signal) if can_install_signals else None

    out_fh = None
    err_fh = None
    out_failed = False
    err_failed = False
    out_err_msg = ""
    err_err_msg = ""

    def _safe_write_log(fh: Any, text: str, is_err: bool) -> None:
        nonlocal out_failed, err_failed, out_err_msg, err_err_msg
        if fh is None:
            return
        if (is_err and err_failed) or (not is_err and out_failed):
            return
        try:
            fh.write(text)
            fh.flush()
        except OSError as exc:
            if is_err:
                err_failed = True
                if not err_err_msg:
                    err_err_msg = f"stderr_log write/flush failed: {exc}"
            else:
                out_failed = True
                if not out_err_msg:
                    out_err_msg = f"stdout_log write/flush failed: {exc}"

    def _safe_console_print(msg: str) -> None:
        if quiet_console or not msg:
            return
        try:
            print(msg, flush=True)
        except OSError:
            pass

    try:
        if stdout_log is not None and stdout_log.name:
            try:
                out_fh = _open_safe_job_log_writer(stdout_log)
            except (OSError, RuntimeError) as exc:
                out_failed = True
                error_detail = f"stdout_log open failed: {exc}"
                if isinstance(exc, RuntimeError) or getattr(exc, "errno", None) == errno.ELOOP:
                    raise RuntimeError(error_detail) from exc
        if stderr_log is not None and stderr_log.name:
            try:
                err_fh = _open_safe_job_log_writer(stderr_log)
            except (OSError, RuntimeError) as exc:
                err_failed = True
                if not error_detail:
                    error_detail = f"stderr_log open failed: {exc}"
                if isinstance(exc, RuntimeError) or getattr(exc, "errno", None) == errno.ELOOP:
                    raise RuntimeError(error_detail) from exc

        stdin_mode = subprocess.PIPE if prompt_stdin_file else subprocess.DEVNULL
        proc = subprocess.Popen(
            argv,
            cwd=str(workdir),
            env=env,
            stdin=stdin_mode,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=not share_wrapper_pgid,
        )
        proc_ref[0] = proc
        child_pid = proc.pid
        child_pgid = os.getpgrp() if share_wrapper_pgid else proc.pid
        pgid_ref[0] = child_pgid

        if pid_file is not None:
            try:
                _, w_lstart = _read_pid_lstart(os.getpid())
                _, c_lstart = _read_pid_lstart(child_pid)
                _atomic_write_text(
                    pid_file,
                    json.dumps(
                        {
                            "wrapper_pid": os.getpid(),
                            "child_pid": child_pid,
                            "child_pgid": child_pgid,
                            "wrapper_lstart": w_lstart,
                            "child_lstart": c_lstart,
                            "spawn_token": spawn_token,
                            "started_at": now_iso(),
                        },
                        ensure_ascii=False,
                    ),
                )
            except OSError as exc:
                error_detail = f"pid_file write failed: {exc}"
                supervision_failed = True

        if not supervision_failed and on_spawn is not None:
            try:
                on_spawn(child_pid, child_pgid)
            except Exception as exc:
                if not error_detail:
                    error_detail = f"on_spawn error: {exc}"
                supervision_failed = True

        if supervision_failed:
            if not sig_deadline:
                sig_deadline.append(time.monotonic() + min(float(grace_sec), 1.0))
            _send_group_signal(signal.SIGTERM)
            raise RuntimeError(error_detail or "supervision setup failed")

        if prompt_stdin_file and proc.stdin:
            try:
                stdin_bytes = Path(prompt_stdin_file).read_bytes()
                proc.stdin.write(stdin_bytes)
                proc.stdin.flush()
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        # If a signal arrived between handler install and Popen, forward it immediately
        if terminated_by_signal:
            _send_group_signal(signal.SIGTERM)

        out_fd = proc.stdout.fileno() if proc.stdout else -1
        err_fd = proc.stderr.fileno() if proc.stderr else -1
        for fd in (out_fd, err_fd):
            if fd >= 0:
                try:
                    os.set_blocking(fd, False)
                except OSError:
                    pass

        out_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        err_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        out_buf = ""
        err_buf = ""
        open_fds: set[int] = {fd for fd in (out_fd, err_fd) if fd >= 0}
        overall_deadline = (start_ts + float(timeout_sec)) if (timeout_sec and timeout_sec > 0) else 0.0

        def _flush_lines(buf: str, is_err: bool, *, final: bool = False) -> str:
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                safe_line = pf.redact_json_or_text_line(line) + "\n"
                if is_err:
                    stderr_chunks.append(safe_line)
                    _safe_write_log(err_fh, safe_line, True)
                    clean_err = safe_line.rstrip()
                    if clean_err:
                        _safe_console_print(f"[stderr] {clean_err}")
                else:
                    stdout_chunks.append(safe_line)
                    _safe_write_log(out_fh, safe_line, False)
                    try:
                        rendered = _format_live_stream_line(harness, safe_line)
                    except Exception:
                        rendered = ""
                    if rendered:
                        _safe_console_print(rendered)
            if final and buf:
                safe_line = pf.redact_json_or_text_line(buf)
                if is_err:
                    stderr_chunks.append(safe_line)
                    _safe_write_log(err_fh, safe_line, True)
                    if safe_line.strip():
                        _safe_console_print(f"[stderr] {safe_line.rstrip()}")
                else:
                    stdout_chunks.append(safe_line)
                    _safe_write_log(out_fh, safe_line, False)
                    try:
                        rendered = _format_live_stream_line(harness, safe_line)
                    except Exception:
                        rendered = ""
                    if rendered:
                        _safe_console_print(rendered)
                return ""
            return buf

        while open_fds or proc.poll() is None:
            now_m = time.monotonic()
            # 1. Timeout deadline check (independent of stdout EOF!)
            if overall_deadline and not timed_out and now_m >= overall_deadline:
                timed_out = True
                if not sig_deadline:
                    sig_deadline.append(now_m + float(grace_sec))
                _send_group_signal(signal.SIGTERM)
            # 2. Signal/timeout escalation to SIGKILL (independent of stdout EOF!)
            if sig_deadline and not killed_hard and now_m >= sig_deadline[0]:
                killed_hard = True
                _send_group_signal(signal.SIGKILL)
                # Once group is SIGKILLed, wait briefly for reap and break even if an inherited fd lingers
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    pass
                break

            if open_fds:
                try:
                    rlist, _, _ = select.select(list(open_fds), [], [], 0.1)
                except InterruptedError:
                    continue
                except (OSError, ValueError):
                    break
                for fd in rlist:
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        open_fds.discard(fd)
                        continue
                    if not chunk:
                        open_fds.discard(fd)
                        continue
                    if fd == out_fd:
                        out_buf += out_dec.decode(chunk, final=False)
                        out_buf = _flush_lines(out_buf, False)
                    elif fd == err_fd:
                        err_buf += err_dec.decode(chunk, final=False)
                        err_buf = _flush_lines(err_buf, True)
            else:
                time.sleep(0.05)

            # Reap check: if child exited and all pipes drained, exit loop promptly
            if proc.poll() is not None and not open_fds:
                break

        out_buf += out_dec.decode(b"", final=True)
        err_buf += err_dec.decode(b"", final=True)
        _flush_lines(out_buf, False, final=True)
        _flush_lines(err_buf, True, final=True)

    except Exception as exc:
        if not error_detail:
            error_detail = f"{type(exc).__name__}: {exc}"
        rc = 127 if isinstance(exc, FileNotFoundError) else 1
    finally:
        proc_obj = proc_ref[0]
        if proc_obj is not None:
            if (terminated_by_signal or timed_out or supervision_failed or error_detail) and proc_obj.poll() is None:
                _send_group_signal(signal.SIGTERM)
                try:
                    proc_obj.wait(timeout=min(float(grace_sec), 1.5))
                except subprocess.TimeoutExpired:
                    _send_group_signal(signal.SIGKILL)
                    killed_hard = True
            try:
                rc = proc_obj.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                _send_group_signal(signal.SIGKILL)
                killed_hard = True
                try:
                    rc = proc_obj.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    rc = 137

            # Invariant: leader exiting & closing pipes does NOT prove worker process group stopped!
            # Always verify the ENTIRE child_pgid has terminated before declaring completion or releasing leases.
            need_pg_check = (child_pgid > 1 and child_pgid != os.getpgrp()) or (share_wrapper_pgid and child_pgid > 1)
            if need_pg_check:
                def _probe_group() -> tuple[str, str]:
                    if share_wrapper_pgid and child_pgid == os.getpgrp():
                        return _probe_process_group_state(child_pid, child_pgid, exclude_pids={os.getpid()})
                    return _probe_process_group_state(child_pid, child_pgid)

                pg_st, pg_det = _probe_group()
                if pg_st != "STOPPED":
                    if not (terminated_by_signal or timed_out or supervision_failed):
                        # Brief settle for natural teardown, then cleanly terminate lingering descendants
                        settle_dl = time.monotonic() + 0.35
                        while time.monotonic() < settle_dl:
                            pg_st, pg_det = _probe_group()
                            if pg_st == "STOPPED":
                                break
                            time.sleep(0.05)
                    if pg_st != "STOPPED":
                        if not (terminated_by_signal or timed_out or supervision_failed):
                            _send_group_signal(signal.SIGTERM)
                            term_dl = time.monotonic() + min(float(grace_sec), 1.5)
                            while time.monotonic() < term_dl:
                                pg_st, pg_det = _probe_group()
                                if pg_st == "STOPPED":
                                    break
                                time.sleep(0.08)
                        if pg_st != "STOPPED":
                            _send_group_signal(signal.SIGKILL)
                            killed_hard = True
                            kill_dl = time.monotonic() + 1.5
                            while time.monotonic() < kill_dl:
                                pg_st, pg_det = _probe_group()
                                if pg_st == "STOPPED":
                                    break
                                time.sleep(0.08)
                group_stopped = (pg_st == "STOPPED")
                if not group_stopped:
                    msg_pg = f"worker process group pgid={child_pgid} still active after exit ({pg_st}: {pg_det})"
                    error_detail = f"{error_detail}; {msg_pg}" if error_detail else msg_pg
            for stream in (proc_obj.stdout, proc_obj.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        # Flush & close log streams BEFORE finalizing outcome/rc so mid-run or close-time write/flush OSErrors
        # (e.g. ENOSPC / EIO) ALWAYS propagate into `error_detail` and NEVER report rc=0 COMPLETED!
        if out_fh is not None:
            try:
                out_fh.flush()
                out_fh.close()
            except OSError as exc:
                out_failed = True
                if not out_err_msg:
                    out_err_msg = f"stdout_log flush/close failed: {exc}"
        if err_fh is not None:
            try:
                err_fh.flush()
                err_fh.close()
            except OSError as exc:
                err_failed = True
                if not err_err_msg:
                    err_err_msg = f"stderr_log flush/close failed: {exc}"
        if out_failed:
            msg_o = out_err_msg or "stdout_log write/flush failed"
            if msg_o not in error_detail:
                error_detail = f"{error_detail}; {msg_o}" if error_detail else msg_o
        if err_failed:
            msg_e = err_err_msg or "stderr_log write/flush failed"
            if msg_e not in error_detail:
                error_detail = f"{error_detail}; {msg_e}" if error_detail else msg_e

        # Invariant (#3/#13): ONLY publish & wipe private `raw_reply_file` when worker process group is positively
        # confirmed STOPPED (preserving private reply path/dir while a live worker could still write `-o`)!
        if group_stopped:
            pub_ok, pub_err = _publish_redacted_reply_file(raw_reply_file, public_reply_file)
            if not pub_ok:
                error_detail = f"{error_detail}; {pub_err}" if error_detail else pub_err

        # Normalize outcome & exit_code so cancelled/timed_out/supervision-failed/log-failed/publish-failed NEVER report rc=0 COMPLETED
        if not group_stopped or supervision_failed:
            outcome = "SUPERVISION_FAILED"
            if rc == 0:
                rc = 1
        elif timed_out:
            outcome = "TIMED_OUT"
            if rc == 0:
                rc = 124
        elif terminated_by_signal:
            outcome = "CANCELLED"
            if rc == 0:
                rc = 128 + int(terminated_by_signal[-1])
        elif rc == 0 and not error_detail:
            outcome = "COMPLETED"
        else:
            outcome = "FAILED"
            if rc == 0:
                rc = 1
        if can_install_signals:
            try:
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
            except (OSError, ValueError):
                pass
        # Capture git HEAD while this job still holds its workdir write claim (BEFORE exit_file allows claim release!)
        head_commit_full = git_head_full(workdir) if workdir.exists() else ""
        elapsed = round(time.monotonic() - start_ts, 2)
        if exit_file is not None:
            try:
                _atomic_write_text(
                    exit_file,
                    json.dumps(
                        {
                            "exit_code": rc,
                            "outcome": outcome,
                            "group_stopped": group_stopped,
                            "child_pid": child_pid,
                            "child_pgid": child_pgid,
                            "wrapper_pid": os.getpid(),
                            "head_commit_full": head_commit_full,
                            "signal": terminated_by_signal[-1] if terminated_by_signal else None,
                            "timed_out": timed_out,
                            "killed_hard": killed_hard,
                            "error": pf.redact_secret_like_strings(error_detail) if error_detail else "",
                            "elapsed_sec": elapsed,
                            "finished_at": now_iso(),
                        },
                        ensure_ascii=False,
                    ),
                )
            except OSError:
                pass

    return {
        "exit_code": rc,
        "outcome": outcome,
        "group_stopped": group_stopped,
        "child_pid": child_pid,
        "child_pgid": child_pgid,
        "head_commit_full": head_commit_full,
        "signal": terminated_by_signal[-1] if terminated_by_signal else None,
        "timed_out": timed_out,
        "killed_hard": killed_hard,
        "error": pf.redact_secret_like_strings(error_detail) if error_detail else "",
        "elapsed_sec": elapsed,
        "stdout": "".join(stdout_chunks),
        "stderr": "".join(stderr_chunks),
    }


def cmd__run_job(args: argparse.Namespace) -> int:
    """Internal pane/background runner preserving streams, process group, PID, and exit code."""
    spec_path = Path(args.spec).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    job_id = str(spec.get("job_id") or "")
    wave = str(spec.get("wave") or "-")
    harness = str(spec.get("harness") or "")
    model = str(spec.get("model") or "") or "全局默认"
    provider_name = str(spec.get("provider_name") or "")
    workdir = Path(str(spec.get("workdir") or ".")).resolve()
    branch = str(spec.get("branch") or "")
    attach_bg_id = str(spec.get("attach_bg_id") or "")
    resume_hint = str(spec.get("resume_hint") or "")
    prompt_file = str(spec.get("prompt_file") or "")
    quiet_console = bool(spec.get("quiet_console", False))

    if not quiet_console:
        print("=" * 72)
        prov_part = f" · {provider_name}" if provider_name else ""
        print(f"[harness-loop] Job: {job_id} | Wave: {wave} | Harness: {harness} ({model}{prov_part})")
        print(f"Workdir: {workdir}" + (f" [branch: {branch}]" if branch else ""))
        if prompt_file:
            print(f"Prompt : {prompt_file}")
        if resume_hint:
            print(f"Resume : {resume_hint}")
        print("Tmux   : 鼠标点底栏切窗 | Ctrl-b w 选窗 | Ctrl-b 0 回看板 | Ctrl-b d 后台离开(不中断任务)")
        print("=" * 72, flush=True)

    # Strip provider env prefixes from THIS process's actual runtime env (incl. tmux server inherited vars)
    env = _apply_provider_env(
        os.environ,
        env_unset=spec.get("env_unset") or (),
        env_unset_prefixes=spec.get("env_unset_prefixes") or (),
        env_overrides=spec.get("env_overrides") or {},
    )

    if attach_bg_id:
        binary = harness_bin("claude") or "claude"
        proc = subprocess.run([binary, "attach", attach_bg_id], cwd=str(workdir), env=env, check=False)
        if not quiet_console:
            print("\n" + "-" * 72)
            print(f"[harness-loop] 已退出 attach 视图 (exit={proc.returncode})。")
            print(f"后台若仍在执行，可随时运行: claude logs {attach_bg_id}  或回到 Window 0 查看实时状态。")
            if resume_hint:
                print(f"恢复/接管命令: {resume_hint}")
            print("-" * 72, flush=True)
        return 0

    argv = [str(x) for x in (spec.get("argv") or [])]
    stdout_log = Path(str(spec.get("stdout_jsonl") or "")) if spec.get("stdout_jsonl") else None
    stderr_log = stdout_log.with_suffix(".stderr.log") if (stdout_log and stdout_log.name) else None
    pid_file = Path(str(spec["pid_file"])) if spec.get("pid_file") else None
    exit_file = Path(str(spec["exit_file"])) if spec.get("exit_file") else None
    raw_reply_file = Path(str(spec["raw_reply_file"])) if spec.get("raw_reply_file") else None
    public_reply_file = Path(str(spec["last_msg_file"])) if spec.get("last_msg_file") else None
    spawn_token = str(spec.get("spawn_token") or "")
    prompt_stdin_file = str(spec.get("prompt_stdin_file") or "")
    runtime_dir_str = str(spec.get("runtime_dir") or "")
    run_dir_str = str(spec.get("run_dir") or "")
    repo_str = str(spec.get("repo") or "")
    spec_mode = str(spec.get("mode") or "").strip().lower()
    spec_force = bool(spec.get("force", False))
    require_active_slot = bool(spec.get("require_active_slot", False))
    if spawn_token:
        env["HARNESS_LOOP_JOB_TOKEN"] = spawn_token

    # Invariant (#3): when running as a dedicated `_run-job` wrapper process, establish ourselves as
    # process group leader BEFORE writing early pid_file so child_pgid == wrapper_pid is immutable from
    # the very first line and external `killpg(child_pgid)` atomically kills both wrapper & any spawned child!
    is_dedicated_run_job = bool(
        os.environ.get("HARNESS_LOOP_RUN_JOB_SUBPROC") == "1"
        or (len(sys.argv) >= 2 and sys.argv[1] == "_run-job")
    )
    if is_dedicated_run_job and os.getpgrp() != os.getpid():
        try:
            os.setsid()
        except OSError:
            try:
                os.setpgid(0, 0)
            except OSError:
                pass
    share_wrapper_pgid = bool(is_dedicated_run_job and os.getpgrp() == os.getpid())
    early_pgid = os.getpgrp() if share_wrapper_pgid else 0

    # Dekker step 1: publish wrapper pid_file (including immutable wrapper PGID) BEFORE checking cancel/claim gate!
    if pid_file is not None and not pid_file.exists():
        try:
            _atomic_write_text(
                pid_file,
                json.dumps(
                    {
                        "wrapper_pid": os.getpid(),
                        "child_pid": 0,
                        "child_pgid": early_pgid,
                        "spawn_token": spawn_token,
                        "started_at": now_iso(),
                    },
                    ensure_ascii=False,
                ),
            )
        except OSError:
            pass

    def _is_runner_lease_valid() -> tuple[bool, str]:
        if not require_active_slot:
            return True, ""
        if not run_dir_str or not job_id:
            return False, "missing run_dir or job_id for active slot check"
        rd_check = Path(run_dir_str)
        if not rd_check.exists():
            return False, "run_dir missing"
        if _is_dispatch_slot_cancelled(
            rd_check,
            job_id=job_id,
            spawn_token=spawn_token,
            force=spec_force,
            require_existing=True,
        ):
            return False, "dispatch slot cancelled, terminal, or missing"
        if spec_mode == "write" and repo_str:
            if not _writer_claim_matches(Path(repo_str), workdir, job_id=job_id, spawn_token=spawn_token):
                return False, "workdir writer claim no longer owned by this job"
        return True, ""

    # Dekker step 2 (Lease-Before-Exec gate + atomic versioned claim & runtime lease promotion):
    # Verify slot, bump writer claim version AND bump runtime lease version BEFORE Popen!
    lease_ok, lease_err = _is_runner_lease_valid()
    if lease_ok and runtime_dir_str:
        rt_ok = pf.update_runtime_lease(
            runtime_dir_str,
            expected_job_id=job_id,
            require_unreleased=True,
            state="RUNNING",
            wrapper_pid=os.getpid(),
            worker_pgid=early_pgid,
            pid_file=str(pid_file) if pid_file else "",
        )
        if not rt_ok:
            lease_ok = False
            lease_err = "runtime lease missing, released, or revoked before exec"
    if lease_ok and require_active_slot and spec_mode == "write" and repo_str:
        promoted_pre = _update_workdir_writer_claim(
            Path(repo_str),
            workdir,
            job_id=job_id,
            spawn_token=spawn_token,
            state="RUNNING",
            pgid=early_pgid,
            wrapper_pid=os.getpid(),
            pid_file=str(pid_file) if pid_file else "",
            exit_file=str(exit_file) if exit_file else "",
        )
        if not promoted_pre:
            lease_ok = False
            lease_err = "workdir writer claim lost before exec"
    if not lease_ok:
        if raw_reply_file is not None:
            pf.cleanup_private_reply_path(raw_reply_file)
        if runtime_dir_str:
            pf.release_runtime_lease(runtime_dir_str, job_id=job_id)
        if exit_file is not None:
            try:
                _atomic_write_text(
                    exit_file,
                    json.dumps(
                        {
                            "exit_code": 143,
                            "outcome": "CANCELLED",
                            "group_stopped": True,
                            "child_pid": 0,
                            "child_pgid": 0,
                            "wrapper_pid": os.getpid(),
                            "signal": int(signal.SIGTERM),
                            "timed_out": False,
                            "killed_hard": False,
                            "error": f"dispatch slot cancelled before worker exec ({lease_err})",
                            "elapsed_sec": 0.0,
                            "finished_at": now_iso(),
                        },
                        ensure_ascii=False,
                    ),
                )
            except OSError:
                pass
        return 143

    def _on_spawn_update_lease(cpid: int, cpgid: int) -> None:
        if runtime_dir_str:
            if not pf.update_runtime_lease(
                runtime_dir_str,
                expected_job_id=job_id,
                require_unreleased=True,
                state="RUNNING",
                worker_pid=cpid,
                worker_pgid=cpgid,
                wrapper_pid=os.getpid(),
            ):
                raise RuntimeError("runtime lease lost during spawn")
        if require_active_slot and spec_mode == "write" and repo_str:
            promoted_post = _update_workdir_writer_claim(
                Path(repo_str),
                workdir,
                job_id=job_id,
                spawn_token=spawn_token,
                state="RUNNING",
                pid=cpid,
                pgid=cpgid,
                wrapper_pid=os.getpid(),
                pid_file=str(pid_file) if pid_file else "",
                exit_file=str(exit_file) if exit_file else "",
            )
            if not promoted_post:
                raise RuntimeError("workdir writer claim lost during spawn")
        # Post-spawn TOCTOU barrier: if slot or writer claim was revoked between pre-exec check and Popen,
        # raising here forces `_run_supervised_process` to immediately terminate the entire new process group!
        ok_post, err_post = _is_runner_lease_valid()
        if not ok_post:
            raise RuntimeError(f"dispatch lease revoked during spawn: {err_post}")

    res = _run_supervised_process(
        argv,
        workdir=workdir,
        env=env,
        harness=harness,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        pid_file=pid_file,
        exit_file=exit_file,
        raw_reply_file=raw_reply_file,
        public_reply_file=public_reply_file,
        spawn_token=spawn_token,
        quiet_console=quiet_console,
        prompt_stdin_file=prompt_stdin_file,
        on_spawn=_on_spawn_update_lease,
        share_wrapper_pgid=share_wrapper_pgid,
    )
    if runtime_dir_str and res.get("group_stopped", False):
        pf.release_runtime_lease(runtime_dir_str, job_id=job_id)

    rc = int(res["exit_code"])
    elapsed = res["elapsed_sec"]
    if not quiet_console:
        print("\n" + "=" * 72)
        err_suffix = f" | error={res['error']}" if res.get("error") else ""
        print(f"[harness-loop] Job {job_id} 结束 | exit_code={rc} | elapsed={elapsed}s{err_suffix}")
        if resume_hint:
            print(f"继续/查看: {resume_hint}")
        print("=" * 72, flush=True)
    return rc


def _collect_job_live_row(repo: Path, job: dict[str, Any], win_by_id: dict[str, dict[str, Any]], win_by_idx: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Gather current live status row for one manifest job entry."""
    jid = str(job.get("job_id") or "")
    harness = str(job.get("harness") or "")
    workdir = Path(str(job.get("workdir") or repo)).resolve()
    branch = str(job.get("branch") or "")
    sid = str(job.get("session_id") or "")
    bg_id = _verified_claude_bg_id(job)
    log_file = str(job.get("stdout_jsonl") or "")
    model = str(job.get("model") or "")

    win_id = str(job.get("tmux_window_id") or "")
    win_idx = job.get("tmux_window_index")
    win_info = win_by_id.get(win_id) or (win_by_idx.get(win_idx) if isinstance(win_idx, int) else None)
    pane_dead = bool(win_info.get("pane_dead")) if win_info else None

    state = str(job.get("status") or "")
    ex = _is_job_exit_recorded(job)
    if state == "FAILOVER_SWITCHED":
        pass
    elif ex is not None:
        state = _exit_data_status(ex)
    elif state in TERMINAL_JOB_STATUSES:
        pass
    elif harness == "claude" and (bg_id or sid) and job.get("attach_bg_id"):
        agents = query_claude_agents(workdir)
        matched = next(
            (a for a in agents if (bg_id and a.get("id") == bg_id) or (sid and a.get("sessionId") == sid)),
            None,
        )
        if matched:
            st = matched.get("state")
            stat = matched.get("status")
            if stat == "busy" or st == "running":
                state = "RUNNING"
            elif st in ("blocked", "failed"):
                state = "BLOCKED_OR_FAILED"
            elif st == "done" or stat == "idle":
                state = "COMPLETED"
            if matched.get("sessionId") and not sid:
                sid = str(matched["sessionId"])
        else:
            cc_p = find_cc_jsonl(workdir, sid or None)
            if cc_p:
                info = parse_cc_jsonl_tail(cc_p, 2)
                norm = classify_cc_state(None, info)
                state = "COMPLETED" if norm == "IDLE_COMPLETED" else norm
            elif not state:
                state = "RUNNING"
    else:
        pid = int(job.get("pid") or 0)
        if pid > 0 and is_pid_alive(pid):
            state = "RUNNING"
        elif not state:
            state = "UNKNOWN"

    last_age_str = "-"
    candidate_log = Path(log_file) if log_file and Path(log_file).exists() else None
    if not candidate_log and harness == "codex" and sid:
        candidate_log = find_codex_rollout(workdir, sid)
    if not candidate_log and harness == "claude" and sid:
        candidate_log = find_cc_jsonl(workdir, sid)
    if candidate_log and candidate_log.exists():
        try:
            age_s = max(0, int(time.time() - candidate_log.stat().st_mtime))
            last_age_str = f"{age_s}s前" if age_s < 120 else f"{age_s // 60}m前"
        except OSError:
            pass

    elapsed_str = "-"
    if job.get("started_at"):
        st_ep = parse_iso_epoch(str(job["started_at"]))
        fin_ep = parse_iso_epoch(str(job.get("finished_at") or "")) or time.time()
        if st_ep > 0:
            sec = max(0, int(fin_ep - st_ep))
            elapsed_str = f"{sec}s" if sec < 120 else f"{sec // 60}m{sec % 60:02d}s"

    return {
        "job_id": jid,
        "wave": str(job.get("wave") or "-"),
        "label": str(job.get("label") or ""),
        "harness": harness,
        "model": model,
        "mode": str(job.get("mode") or "write"),
        "workdir": str(workdir),
        "branch": branch,
        "session_id": sid,
        "bg_id": bg_id,
        "tmux_target": str(job.get("tmux_target") or "-"),
        "tmux_window_index": win_idx,
        "tmux_window_id": win_id,
        "pane_dead": pane_dead,
        "state": state or "UNKNOWN",
        "elapsed": elapsed_str,
        "last_activity": last_age_str,
    }


def _render_tmux_status_table(repo: Path, manifest: dict[str, Any], as_lines: bool = False) -> tuple[dict[str, Any], str]:
    """Collect and render human-readable tmux dashboard/status view."""
    ensure_manifest_v2(manifest)
    sess = default_tmux_session_name(manifest, repo)
    sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
    sock_flag = f"-L {sock} " if sock else ""
    sess_alive = _tmux_session_exists(sess) if tmux_bin() else False
    windows = _tmux_list_windows(sess) if sess_alive else []
    win_by_id = {w["window_id"]: w for w in windows}
    win_by_idx = {w["window_index"]: w for w in windows}

    rows = [
        _collect_job_live_row(repo, j, win_by_id, win_by_idx)
        for j in (manifest.get("jobs") or [])
        if isinstance(j, dict)
    ]
    payload = {
        "ok": True,
        "run_id": manifest.get("run_id"),
        "slug": manifest.get("slug"),
        "phase": manifest.get("phase"),
        "verdict": manifest.get("verdict"),
        "tmux_session": sess,
        "tmux_session_alive": sess_alive,
        "tmux_attach_cmd": f"tmux {sock_flag}attach -t {sess}",
        "windows": windows,
        "jobs": rows,
    }

    lines = [
        f"=== harness-loop Tmux 总览 | {manifest.get('slug')} ({manifest.get('run_id')}) ===",
        f"阶段: {manifest.get('phase')} | 结论: {manifest.get('verdict')} | Tmux: {sess} ({'在线' if sess_alive else '未启动'}) | 时间: {datetime.now().strftime('%H:%M:%S')}",
        f"接入: tmux {sock_flag}attach -t {sess}",
        "",
        f"{'Win':<14} {'State':<20} {'Harness(Model)':<22} {'Wave':<10} {'Elapsed':<9} {'Activity':<9} {'Workdir / Job ID'}",
        "-" * 108,
    ]
    if not rows:
        lines.append("(暂无已派发任务；使用 `loopctl.py delegate ...` 启动任务后将自动出现在此看板)")
    else:
        for r in rows[-20:]:
            h_col = f"{r['harness']}({r['model']})" if r["model"] else f"{r['harness']}(default)"
            wd_name = Path(r["workdir"]).name
            br_tag = f" [{r['branch']}]" if r["branch"] else ""
            lines.append(
                f"{r['tmux_target']:<14} {r['state']:<20} {h_col:<22} {r['wave']:<10} {r['elapsed']:<9} {r['last_activity']:<9} {wd_name}{br_tag} · {r['job_id']}"
            )
    lines.extend([
        "",
        "快捷键: 鼠标点击底部状态栏切窗 | Ctrl-b w 选窗口 | Ctrl-b n/p 上下窗 | Ctrl-b d 后台脱离(任务继续跑)",
    ])
    return payload, "\n".join(lines)


def cmd_tmux_status(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    payload, table_text = _render_tmux_status_table(repo, manifest)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(table_text)
    return 0


def cmd_tmux_dashboard(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    interval = max(float(args.interval), 1.0)
    try:
        while True:
            try:
                run_dir = resolve_run_dir(repo, args.run_id)
                manifest = load_manifest(run_dir)
                _, text = _render_tmux_status_table(repo, manifest)
            except (FileNotFoundError, json.JSONDecodeError) as exc:
                text = f"等待闭环台账就绪 ({repo})...\n{exc}"
            if sys.stdout.isatty():
                sys.stdout.write("\033[H\033[2J" + text + "\n")
            else:
                sys.stdout.write(text + "\n\n")
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def cmd_tmux_attach(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    sess = default_tmux_session_name(manifest, repo)
    sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
    sock_flag = f"-L {sock} " if sock else ""

    target_win = ""
    if args.job_id:
        job = next((j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == args.job_id), None)
        if not job:
            raise ValueError(f"Job not found: {args.job_id}")
        target_win = str(job.get("tmux_window_id") or job.get("tmux_target") or "")

    attach_cmd = f"tmux {sock_flag}attach -t {sess}"
    if args.print_only:
        if args.json:
            print(json.dumps({"ok": True, "tmux_session": sess, "target_window": target_win, "attach_cmd": attach_cmd}, ensure_ascii=False, indent=2))
        else:
            print(attach_cmd)
        return 0

    if not tmux_bin():
        raise ValueError("tmux binary not found")
    ensure_tmux_session(sess, repo, run_id=str(manifest.get("run_id") or ""))
    if target_win:
        _tmux_run(["select-window", "-t", target_win])
    if os.environ.get("TMUX"):
        argv = _tmux_argv("switch-client", "-t", f"={sess}")
    else:
        argv = _tmux_argv("attach-session", "-t", f"={sess}")
    os.execvp(argv[0], argv)
    return 0


def cmd_tmux_tail(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
    job: dict[str, Any] | None = None
    if args.job_id:
        job = next((j for j in jobs if j.get("job_id") == args.job_id), None)
        if not job:
            raise ValueError(f"Job not found: {args.job_id}")
    elif jobs:
        job = jobs[-1]

    if job:
        target = str(job.get("tmux_pane_id") or job.get("tmux_window_id") or job.get("tmux_target") or "")
    else:
        target = f"={default_tmux_session_name(manifest, repo)}:dashboard"

    if not target:
        raise ValueError("Selected job has no tmux pane target")

    lines_n = max(int(args.lines), 1)
    rc, out, err = _tmux_run(["capture-pane", "-p", "-t", target, "-S", f"-{lines_n}"], timeout=8)
    if rc != 0:
        raise RuntimeError(f"tmux capture-pane failed for {target}: {err}")
    if args.json:
        print(json.dumps({"ok": True, "target": target, "job_id": job.get("job_id") if job else "", "output": out}, ensure_ascii=False, indent=2))
    else:
        print(out)
    return 0


def _request_cancel_and_stop_job(
    repo: Path,
    run_dir: Path,
    job_id: str,
    *,
    wait_launcher_sec: float = 2.0,
) -> tuple[bool, str]:
    """Unified cancel-request + fresh-snapshot stop protocol for `abort` and `tmux stop`.

    Invariant: a `STARTING` slot keeps its writer claim until the launcher acknowledges cancel
    (transitions out of `STARTING` or exits) AND the actual worker is positively confirmed STOPPED.
    """
    with _manifest_lock(run_dir):
        m0 = load_manifest(run_dir)
        snap0 = next((j for j in (m0.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
        if snap0 is None:
            return True, ""
        st0 = str(snap0.get("status") or "").upper()
        if st0 == "STARTING":
            snap0["cancel_requested"] = True
            snap0["cancel_token"] = str(snap0.get("cancel_token") or secrets.token_hex(6))
            save_manifest(run_dir, m0)
        job_snap = dict(snap0)

    if str(job_snap.get("status") or "").upper() == "STARTING":
        launcher_pid = int(job_snap.get("launcher_pid") or 0)
        wait_dl = time.monotonic() + max(float(wait_launcher_sec), 0.1)
        while time.monotonic() < wait_dl:
            with _manifest_lock(run_dir):
                m_poll = load_manifest(run_dir)
                cur_j = next((j for j in (m_poll.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
            if cur_j is None:
                return True, ""
            cur_st = str(cur_j.get("status") or "").upper()
            if cur_st != "STARTING":
                job_snap = dict(cur_j)
                break
            if launcher_pid <= 0 or launcher_pid == os.getpid() or not _pid_exists_syscall(launcher_pid) or not is_pid_alive(launcher_pid):
                job_snap = dict(cur_j)
                break
            time.sleep(0.08)

        with _manifest_lock(run_dir):
            m_after = load_manifest(run_dir)
            ref_j = next((j for j in (m_after.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
            if ref_j is not None:
                job_snap = dict(ref_j)
        if str(job_snap.get("status") or "").upper() == "STARTING":
            launcher_pid = int(job_snap.get("launcher_pid") or 0)
            if launcher_pid > 0 and launcher_pid != os.getpid() and _pid_exists_syscall(launcher_pid) and is_pid_alive(launcher_pid):
                return False, f"launcher pid={launcher_pid} still alive in STARTING without cancel ACK"

    # Reload latest snapshot (never act on stale job metadata)
    with _manifest_lock(run_dir):
        m_latest = load_manifest(run_dir)
        lat_j = next((j for j in (m_latest.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
        if lat_j is not None:
            job_snap = dict(lat_j)

    harness = str(job_snap.get("harness") or "")
    wd = Path(str(job_snap.get("workdir") or repo)).resolve()
    sid = str(job_snap.get("session_id") or "")
    # Collect cross-run & writer-claim Claude bg_id ownership OUTSIDE `_manifest_lock` (preserves lock hierarchy!).
    other_cc_bg_ids, other_unver_cc = _collect_other_claude_ownership_state(
        m_latest, exclude_job_id=job_id, repo=repo, workdir=wd
    )
    stop_ok, _, stop_detail = _stop_job_worker_checked(
        job_snap,
        harness,
        wd,
        sid,
        owned_other_bg_ids=other_cc_bg_ids,
        other_unverified_claude_jobs=other_unver_cc,
    )
    if not stop_ok:
        return False, stop_detail or "worker still alive after stop"

    if job_snap.get("mode", "write") == "write":
        _release_workdir_writer_claim(repo, wd, job_id=job_id)
    rt_dir = str(job_snap.get("runtime_dir") or "")
    if rt_dir:
        pf.release_runtime_lease(rt_dir, job_id=job_id)
        try:
            pf.cleanup_runtime_dir(rt_dir)
        except (OSError, ValueError):
            pass

    with _manifest_lock(run_dir):
        cur_m = load_manifest(run_dir)
        for mj in cur_m.get("jobs") or []:
            if isinstance(mj, dict) and mj.get("job_id") == job_id:
                if str(mj.get("status") or "") not in MONOTONIC_FINAL_JOB_STATUSES:
                    mj["status"] = "STOPPED"
                    mj["finished_at"] = mj.get("finished_at") or now_iso()
                rt_d = str(mj.get("runtime_dir") or "")
                if rt_d and not Path(rt_d).exists():
                    mj["runtime_dir"] = ""
                break
        save_manifest(run_dir, cur_m)
    return True, ""


def cmd_tmux_stop(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    sess = default_tmux_session_name(manifest, repo)
    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]

    targets: list[str] = []
    if args.all:
        # Include ALL jobs whose status is non-terminal OR whose OS process group / Claude agent is still alive
        # (including COMPLETED jobs with surviving child processes).
        target_jobs: list[dict[str, Any]] = []
        for j in jobs:
            st = str(j.get("status") or "")
            if st in ("FAILOVER_SWITCHED", "CANCELLED"):
                continue
            if st not in TERMINAL_JOB_STATUSES or _probe_job_liveness(j, repo=repo)[0] != "STOPPED":
                jid = str(j.get("job_id") or "")
                if jid:
                    target_jobs.append(j)
        # Invariant (#4): stop jobs with an explicit verified Claude bg_id BEFORE legacy SID-only jobs
        # on the same session (matching `record --event abort`)!
        target_jobs.sort(key=lambda wj: (0 if _verified_claude_bg_id(wj) else 1))
        targets = [str(j.get("job_id") or "") for j in target_jobs]
    elif args.job_id:
        job = next((j for j in jobs if j.get("job_id") == args.job_id), None)
        if not job:
            raise ValueError(f"Job not found: {args.job_id}")
        targets = [str(job.get("job_id") or "")]
    else:
        raise ValueError("Specify --job-id <id> or --all")

    stopped: list[str] = []
    failed_stops: list[dict[str, Any]] = []

    for jid in targets:
        stop_ok, stop_detail = _request_cancel_and_stop_job(repo, run_dir, jid)
        if stop_ok:
            stopped.append(jid)
        else:
            failed_stops.append({"job_id": jid, "error": stop_detail or "worker still alive after stop"})

    if args.all and not failed_stops and tmux_bin() and _tmux_session_exists(sess):
        # Invariant (#6/#9 / R28 #4): kill ONLY panes belonging to jobs that were ACTUALLY stopped or
        # already terminal in our initial snapshot — NEVER kill panes of a concurrent newly dispatched job
        # that arrived in manifest AFTER `targets` was snapshotted!
        cur_m = load_manifest(run_dir)
        cur_run_id = str(cur_m.get("run_id") or run_dir.name)
        stopped_set = set(stopped)
        initial_terminal_ids = {
            str(j.get("job_id") or "")
            for j in jobs
            if j.get("job_id") and str(j.get("status") or "") in TERMINAL_JOB_STATUSES
        }
        killable_job_ids = stopped_set | initial_terminal_ids
        cur_jobs = [j for j in (cur_m.get("jobs") or []) if isinstance(j, dict)]
        has_concurrent_new_jobs = any(
            str(j.get("job_id") or "")
            and str(j.get("job_id") or "") not in killable_job_ids
            and str(j.get("status") or "") not in TERMINAL_JOB_STATUSES
            for j in cur_jobs
        )
        killable_jobs = [j for j in cur_jobs if str(j.get("job_id") or "") in killable_job_ids]
        run_bg_ids = {
            str(x)
            for j in killable_jobs
            for x in (j.get("attach_bg_id"), j.get("bg_id"))
            if x
        }
        windows = _tmux_list_windows(sess)
        owned_worker_panes: list[str] = []
        owned_dashboard_panes: list[str] = []
        has_foreign = has_concurrent_new_jobs
        for w in windows:
            wid = str(w.get("window_id") or "").strip()
            if not wid:
                has_foreign = True
                continue
            ok_p, panes = _tmux_list_panes_in_window_checked(wid)
            if not ok_p or not panes:
                # Invariant (#6): fail CLOSED when `list-panes` fails/times out — never assume a single pane or kill window/session!
                has_foreign = True
                continue
            owned_p = [
                p for p in panes
                if _tmux_pane_belongs_to_run(p, run_id=cur_run_id, run_job_ids=killable_job_ids, repo=repo, run_bg_ids=run_bg_ids)
            ]
            if len(owned_p) != len(panes):
                has_foreign = True
            is_dash = w.get("window_name") == "dashboard"
            for p in owned_p:
                pid_t = str(p.get("pane_id") or "").strip()
                if not pid_t:
                    continue
                if is_dash:
                    # Only treat dashboard pane as killable when its `@hl_run_id` explicitly matches `cur_run_id`
                    if str(p.get("hl_run_id") or "").strip() == cur_run_id:
                        owned_dashboard_panes.append(pid_t)
                else:
                    owned_worker_panes.append(pid_t)
        # Invariant (#6): NEVER issue coarse `kill-session` or `kill-window` (TOCTOU can kill sibling runs'
        # newly created windows or split panes!). Kill ONLY each positively verified owned `pane_id`; tmux
        # natively reaps empty windows and empty sessions atomically without harming concurrent siblings!
        for pid_t in owned_worker_panes:
            _tmux_run(["kill-pane", "-t", pid_t])
        if not has_foreign and owned_dashboard_panes:
            # Serialize dashboard teardown with `_reserve_dispatch_slot` under `_manifest_lock(run_dir)` so a
            # concurrent `delegate` reserving a STARTING job in this run never loses its tmux session!
            with _manifest_lock(run_dir):
                cur_m_dash = load_manifest(run_dir)
                cur_jobs_dash = [j for j in (cur_m_dash.get("jobs") or []) if isinstance(j, dict)]
                new_active_arrived = any(
                    str(j.get("job_id") or "")
                    and str(j.get("job_id") or "") not in killable_job_ids
                    and str(j.get("status") or "") not in TERMINAL_JOB_STATUSES
                    for j in cur_jobs_dash
                )
                if not new_active_arrived:
                    for pid_t in owned_dashboard_panes:
                        _tmux_run(["kill-pane", "-t", pid_t])

    if stopped:
        with _manifest_lock(run_dir):
            render_dialogue(repo, run_dir)

    ok_all = len(failed_stops) == 0
    out = {
        "ok": ok_all,
        "tmux_session": sess,
        "stopped_jobs": stopped,
        "failed_stops": failed_stops,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"Stopped: {', '.join(stopped) or sess}")
    return 0 if ok_all else 1


def _build_codex_exec_argv(
    binary: str,
    repo: Path,
    prompt_text: str,
    *,
    sandbox: str,
    out_target: str,
    model: str = "",
    session_id: str = "",
    reasoning_effort: str = "",
) -> list[str]:
    """Construct `codex exec` or `codex exec ... resume` argv preserving workdir & sandbox mode."""
    effort = (reasoning_effort or "").strip().lower()
    if session_id:
        argv = [
            binary,
            "exec",
            "-C",
            str(repo),
            "-s",
            sandbox,
            "resume",
            "--json",
        ]
        if out_target:
            argv.extend(["-o", out_target])
        argv.extend([
            "-c",
            f'sandbox_mode="{sandbox}"',
        ])
        if model:
            argv.extend(["-m", model])
        if effort:
            argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if prompt_text.startswith("-") and prompt_text != "-":
            argv.append("--")
        argv.extend([session_id, prompt_text])
        return argv
    argv = [binary, "exec", "-C", str(repo), "-s", sandbox, "--json"]
    if out_target:
        argv.extend(["-o", out_target])
    if model:
        argv.extend(["-m", model])
    if effort:
        argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
    if prompt_text.startswith("-") and prompt_text != "-":
        argv.append("--")
    argv.append(prompt_text)
    return argv


def build_consult_argv(
    to_harness: str,
    repo: Path,
    prompt_text: str,
    *,
    model: str = "",
    session_id: str = "",
    reply_file: Path | None = None,
    reasoning_effort: str = "",
    claude_settings_file: str = "",
    timeout: int = 0,
    transport: str = "",
    repo_root: Path | None = None,
    trust_repo: bool = False,
    allow_cooperative_readonly: bool = False,
    extra_deny_write_paths: list[Path] | None = None,
    extra_deny_read_paths: list[Path] | None = None,
    omit_codex_reply_file: bool = False,
) -> list[str]:
    """Construct read-only consultation CLI or ACP argv for any registered harness."""
    h = str(to_harness or "").strip().lower()
    req_t = str(transport or "").strip().lower()
    if h not in ("agy", "claude", "codex") or req_t in ("acp", "acpx"):
        if h == "claude" and req_t in ("acp", "acpx") and claude_settings_file:
            raise ValueError("Claude CC Switch `--provider` isolation requires `--transport native_cli` (not acp/acpx)")
        spec = hreg.resolve_harness_spec(h, repo=repo_root or repo, trust_repo=trust_repo)
        binary = harness_bin(h, repo=repo_root or repo, trust_repo=trust_repo) or (spec.executables[0] if spec.executables else h)
        deny_w: list[Path] = list(extra_deny_write_paths or ())
        if repo_root is not None and os.path.realpath(str(repo_root)) != os.path.realpath(str(repo)):
            deny_w.append(repo_root)
        plan = hadapt.build_consult_invocation(
            spec,
            binary,
            repo,
            prompt_text,
            model=model,
            session_id=session_id,
            reasoning_effort=reasoning_effort,
            transport=req_t,
            timeout=int(timeout or 300),
            allow_cooperative_readonly=allow_cooperative_readonly,
            extra_deny_write_paths=deny_w or None,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        return plan.argv

    binary = harness_bin(h) or h
    if h == "agy":
        # Read-only consult strictly uses --mode plan --sandbox and NEVER passes --dangerously-skip-permissions
        # Note: agy CLI `-p`/`--print` consumes the next argument as the prompt value!
        argv = [binary, "--mode", "plan", "--sandbox", "--output-format", "stream-json"]
        if timeout and timeout > 0:
            argv.extend(["--print-timeout", f"{int(timeout)}s"])
        if model:
            argv.extend(["--model", model])
        if reasoning_effort:
            argv.extend(["--effort", reasoning_effort])
        if session_id:
            argv.extend(["--conversation", session_id])
        if prompt_text.startswith("-"):
            argv.append(f"--print={prompt_text}")
        else:
            argv.extend(["-p", prompt_text])
        return argv

    if to_harness == "claude":
        argv = [binary, "-p", "--permission-mode", "plan", "--output-format", "stream-json", "--verbose"]
        if model:
            argv.extend(["--model", model])
        if claude_settings_file:
            argv.extend(["--setting-sources", "project,local", "--settings", claude_settings_file])
        if session_id:
            argv.extend(["--resume", session_id])
        if prompt_text.startswith("-"):
            argv.append("--")
        argv.append(prompt_text)
        return argv

    # codex read-only (when omit_codex_reply_file=True in blind-in-memory fanout, stream exclusively via stdout pipe!)
    out_target = "" if omit_codex_reply_file else (
        str(reply_file) if reply_file else f"/tmp/codex-consult-reply-{os.getpid()}-{secrets.token_hex(4)}.md"
    )
    return _build_codex_exec_argv(
        binary,
        repo,
        prompt_text,
        sandbox="read-only",
        out_target=out_target,
        model=model,
        session_id=session_id,
        reasoning_effort=reasoning_effort,
    )


def build_delegate_argv(
    to_harness: str,
    repo: Path,
    prompt_text: str,
    *,
    model: str = "",
    session_id: str = "",
    session_name: str = "",
    sandbox: str = "workspace-write",
    last_msg_file: Path | None = None,
    sync: bool = False,
    reasoning_effort: str = "",
    claude_settings_file: str = "",
    fork_session: bool = False,
    timeout: int = 0,
    transport: str = "",
    repo_root: Path | None = None,
    trust_repo: bool = False,
) -> list[str]:
    """Construct execution/write CLI or ACP argv for any registered harness."""
    h = str(to_harness or "").strip().lower()
    req_t = str(transport or "").strip().lower()
    if h not in ("agy", "claude", "codex") or req_t in ("acp", "acpx"):
        if h == "claude" and req_t in ("acp", "acpx") and claude_settings_file:
            raise ValueError("Claude CC Switch `--provider` isolation requires `--transport native_cli` (not acp/acpx)")
        spec = hreg.resolve_harness_spec(h, repo=repo_root or repo, trust_repo=trust_repo)
        binary = harness_bin(h, repo=repo_root or repo, trust_repo=trust_repo) or (spec.executables[0] if spec.executables else h)
        plan = hadapt.build_delegate_invocation(
            spec,
            binary,
            repo,
            prompt_text,
            model=model,
            session_id=session_id,
            reasoning_effort=reasoning_effort,
            sandbox=sandbox,
            transport=req_t,
            timeout=int(timeout or 600),
        )
        return plan.argv

    binary = harness_bin(h) or h
    if h == "claude":
        if sync:
            argv = [binary, "-p", "--permission-mode", "acceptEdits", "--output-format", "stream-json", "--verbose"]
            if session_id:
                argv.extend(["--resume", session_id])
                if fork_session:
                    argv.append("--fork-session")
        else:
            argv = [binary, "--bg"]
            if session_id:
                argv.extend(["--resume", session_id])
                if fork_session:
                    argv.append("--fork-session")
            elif session_name:
                argv.extend(["-n", session_name])
        if model:
            argv.extend(["--model", model])
        if claude_settings_file:
            argv.extend(["--setting-sources", "project,local", "--settings", claude_settings_file])
        if prompt_text.startswith("-"):
            argv.append("--")
        argv.append(prompt_text)
        return argv

    if to_harness == "codex":
        out_target = str(last_msg_file) if last_msg_file else f"/tmp/codex-delegate-reply-{os.getpid()}-{secrets.token_hex(4)}.md"
        return _build_codex_exec_argv(
            binary,
            repo,
            prompt_text,
            sandbox=sandbox,
            out_target=out_target,
            model=model,
            session_id=session_id,
            reasoning_effort=reasoning_effort,
        )

    # agy non-interactive write execution requires --dangerously-skip-permissions to avoid tool approval hangs
    # Note: agy CLI `-p`/`--print` consumes the next argument as the prompt value!
    argv = [binary, "--mode", "accept-edits", "--dangerously-skip-permissions", "--output-format", "stream-json"]
    if timeout and timeout > 0:
        argv.extend(["--print-timeout", f"{int(timeout)}s"])
    if model:
        argv.extend(["--model", model])
    if reasoning_effort:
        argv.extend(["--effort", reasoning_effort])
    if session_id:
        argv.extend(["--conversation", session_id])
    if prompt_text.startswith("-"):
        argv.append(f"--print={prompt_text}")
    else:
        argv.extend(["-p", prompt_text])
    return argv


_ACP_STREAM_JSONL_RE = re.compile(r'"type"\s*:\s*"acp_(?:session|update|result)"')


def extract_reply_and_session(
    harness: str,
    stdout_text: str,
    reply_file: Path | None = None,
) -> tuple[str, str]:
    """Extract reply body and discovered session/thread ID from single-JSON or stream-JSON CLI output."""
    sid = ""
    reply = ""
    if harness not in ("agy", "claude", "codex") or bool(_ACP_STREAM_JSONL_RE.search(stdout_text or "")):
        ext_reply, ext_sid = hadapt.extract_extended_reply_and_session(harness, stdout_text, reply_file=reply_file)
        # Never fall through to raw stdout on malformed JSONL from extended/ACP harnesses!
        return pf.redact_secret_like_strings(ext_reply), ext_sid
    if harness == "codex":
        for line in _iter_jsonl_lines(stdout_text):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict):
                if ev.get("type") == "thread.started" and ev.get("thread_id"):
                    sid = str(ev["thread_id"])
                elif ev.get("type") == "item.completed":
                    item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                    if item.get("type") == "agent_message" and item.get("text"):
                        reply = str(item["text"]).strip()
        if reply_file is not None:
            ok_rf, _ = _validate_public_reply_path(reply_file)
            if ok_rf and reply_file.exists():
                try:
                    file_txt = _read_public_reply_text(reply_file).strip()
                    if file_txt:
                        reply = file_txt
                except (OSError, RuntimeError):
                    pass
        return pf.redact_secret_like_strings(reply or stdout_text.strip()), sid

    stripped = stdout_text.strip()
    if stripped:
        # 1. Try single JSON object first (legacy --output-format json or single-line AGY result event)
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                raw_res = obj.get("result")
                if isinstance(raw_res, dict):
                    sid = str(
                        raw_res.get("conversation_id")
                        or raw_res.get("session_id")
                        or obj.get("session_id")
                        or obj.get("conversation_id")
                        or obj.get("id")
                        or ""
                    )
                    reply = str(
                        raw_res.get("response")
                        or raw_res.get("text")
                        or raw_res.get("result")
                        or stripped
                    ).strip()
                else:
                    sid = str(obj.get("session_id") or obj.get("conversation_id") or obj.get("id") or "")
                    reply = str(
                        raw_res
                        or obj.get("response")
                        or obj.get("text")
                        or obj.get("content")
                        or stripped
                    ).strip()
                return pf.redact_secret_like_strings(reply), sid
        except json.JSONDecodeError:
            pass

        # 2. Parse NDJSON stream-json events (Claude / AGY --output-format stream-json)
        stream_reply = ""
        last_assistant_text = ""
        parsed_any = False
        for line in _iter_jsonl_lines(stripped):
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            parsed_any = True
            ev_sid = ev.get("session_id") or ev.get("conversation_id")
            if ev_sid:
                sid = str(ev_sid)
            etype = str(ev.get("type") or ev.get("event") or "")
            if etype == "result":
                raw_res = ev.get("result")
                if isinstance(raw_res, dict):
                    if raw_res.get("conversation_id") and not sid:
                        sid = str(raw_res["conversation_id"])
                    res_txt = str(raw_res.get("response") or raw_res.get("text") or raw_res.get("result") or "").strip()
                else:
                    res_txt = str(raw_res or ev.get("response") or ev.get("text") or "").strip()
                if res_txt:
                    stream_reply = res_txt
            elif etype == "assistant":
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                t_txt, _ = _extract_claude_content_summary(msg.get("content"))
                if t_txt:
                    last_assistant_text = t_txt
            elif ev.get("result") or ev.get("response") or ev.get("text"):
                raw_cand = ev.get("result")
                if isinstance(raw_cand, dict):
                    cand_txt = str(raw_cand.get("response") or raw_cand.get("text") or "").strip()
                else:
                    cand_txt = str(raw_cand or ev.get("response") or ev.get("text") or "").strip()
                if cand_txt:
                    last_assistant_text = cand_txt
        if parsed_any and (stream_reply or last_assistant_text):
            return pf.redact_secret_like_strings(stream_reply or last_assistant_text), sid
    return pf.redact_secret_like_strings(stripped), sid


def _validate_run_component_name(value: str, flag_name: str) -> str:
    """Validate that a run_id or slug is a single clean directory component (no edge whitespace, slashes, or traversal)."""
    if not value.strip() or value != value.strip():
        raise ValueError(f"Invalid {flag_name} {value!r}: must not be whitespace-only or have leading/trailing whitespace")
    if "/" in value or "\\" in value or value in (".", "..") or "\x00" in value:
        raise ValueError(f"Invalid {flag_name} {value!r}: must be a single flat directory name without path separators")
    return value


def cmd_init(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    ensure_loop_root(repo)
    slug = _validate_run_component_name(str(args.slug), "--slug")
    if args.run_id is not None and args.run_id != "":
        run_id = _validate_run_component_name(str(args.run_id), "--run-id")
    else:
        run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{slug}"
    run_dir = repo / LOOP_DIR_NAME / run_id
    if (run_dir / MANIFEST_FILE).exists():
        raise ValueError(f"Run ID already exists: {run_id}; choose a new --run-id or omit it")
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / JOBS_DIR).mkdir(parents=True, exist_ok=True)

    agy_id = args.agy_id or ""
    agy_log = str(find_agy_transcript(agy_id) or "") if agy_id else ""

    tracks: dict[str, dict[str, str]] = {}
    for raw_t in getattr(args, "track", None) or []:
        t_name, t_spec = parse_track_spec(raw_t, repo=repo)
        tracks[t_name] = t_spec

    roster: dict[str, Any] = {
        "architect": parse_role_spec(args.architect, repo=repo),
        "executor": parse_role_spec(args.executor, repo=repo),
        "verifier": parse_role_spec(args.verifier, repo=repo),
        "tracks": tracks,
    }
    if args.advisor:
        roster["advisor"] = parse_role_spec(args.advisor, repo=repo)

    docs = [d.strip() for d in (args.docs or "").split(",") if d.strip()]
    base_commit = args.base_commit or git_head_short(repo)
    base_commit_full = ""
    if args.base_commit:
        rc_b, out_b, _ = run_git(repo, ["rev-parse", args.base_commit])
        base_commit_full = out_b if rc_b == 0 else ""
    else:
        base_commit_full = git_head_full(repo)
    sessions = default_sessions_dict()
    if agy_id:
        sessions["agy"]["session_id"] = agy_id
        sessions["agy"]["transcript_path"] = agy_log
    for k_role in ("architect", "executor", "verifier", "advisor"):
        r_spec = roster.get(k_role)
        if isinstance(r_spec, dict) and r_spec.get("model"):
            h = r_spec["harness"]
            slot = sessions.setdefault(h, {"session_id": "", "model": "", "name": "", "log_path": "", "last_job_id": ""})
            if not slot.get("model"):
                slot["model"] = r_spec["model"]
    for t_spec in tracks.values():
        h = t_spec["harness"]
        slot = sessions.setdefault(h, {"session_id": "", "model": "", "name": "", "log_path": "", "last_job_id": ""})
        if t_spec.get("model") and not slot.get("model"):
            slot["model"] = t_spec["model"]

    tmux_sess = sanitize_tmux_name(args.tmux_session, max_len=36) if getattr(args, "tmux_session", "") else f"{TMUX_SESSION_PREFIX}{sanitize_tmux_name(args.slug or repo.name, max_len=28)}"

    manifest: dict[str, Any] = {
        "run_id": run_id,
        "slug": args.slug,
        "title": args.title or args.slug,
        "complexity": args.complexity,
        "repo": str(repo),
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "phase": "SPEC_AND_HANDOFF",
        "round": 0,
        "max_rounds": max(int(getattr(args, "max_rounds", DEFAULT_MAX_ROUNDS)), 0),
        "terminal_reason": "",
        "verdict": "PENDING",
        "verdict_head": "",
        "verdict_head_full": "",
        "base_commit": base_commit,
        "base_commit_full": base_commit_full,
        "tmux_session": tmux_sess,
        "roster": roster,
        "sessions": sessions,
        "jobs": [],
        "agy_conversation_id": agy_id,
        "agy_transcript_path": agy_log,
        "cc_session_id": "",
        "cc_bg_id": "",
        "cc_session_name": "",
        "cc_kind": "",
        "cc_jsonl_path": "",
        "docs": docs,
        "synced_cc_assistant_ts": [],
        "synced_codex_ts": [],
        "synced_delivery_ts": [],
        "exit_policy": ep_mod.default_exit_policy_dict(
            max_wall_seconds=getattr(args, "max_wall_seconds", None),
            no_progress_threshold=getattr(args, "no_progress_limit", None),
            same_root_cause_threshold=getattr(args, "same_error_limit", None),
            max_infra_retries=getattr(args, "max_infra_retries", None),
            dedup_window_sec=getattr(args, "dedup_window_sec", None),
            require_contract=bool(getattr(args, "require_contract", False)),
        ),
    }
    save_manifest(run_dir, manifest)
    (run_dir / EVENTS_FILE).touch(exist_ok=True)
    _atomic_write_text(repo / LOOP_DIR_NAME / LATEST_RUN_FILE, run_id + "\n")
    dialogue_path = render_dialogue(repo, run_dir)

    out = {"ok": True, "run_id": run_id, "run_dir": str(run_dir), "dialogue_md": str(dialogue_path), "manifest": manifest}
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else str(dialogue_path))
    return 0


def cmd_set_roster(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    changes: dict[str, Any] = {}
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        for role_key in ("architect", "executor", "verifier", "advisor"):
            val = getattr(args, role_key, "")
            if val:
                spec = parse_role_spec(val, repo=repo)
                manifest["roster"][role_key] = spec
                if spec["model"]:
                    slot = manifest["sessions"].setdefault(spec["harness"], {"session_id": "", "model": "", "name": "", "log_path": "", "last_job_id": ""})
                    slot["model"] = spec["model"]
                changes[role_key] = spec
        for raw_t in getattr(args, "track", None) or []:
            t_name, t_spec = parse_track_spec(raw_t, repo=repo)
            manifest["roster"].setdefault("tracks", {})[t_name] = t_spec
            if t_spec["model"]:
                slot = manifest["sessions"].setdefault(t_spec["harness"], {"session_id": "", "model": "", "name": "", "log_path": "", "last_job_id": ""})
                slot["model"] = t_spec["model"]
            changes[f"track:{t_name}"] = t_spec
        if not changes:
            print(json.dumps({"ok": False, "error": "no roster role or track flags provided"}, ensure_ascii=False), file=sys.stderr)
            return 1
        save_manifest(run_dir, manifest)
    summary = "更新角色分工：" + ", ".join(
        f"{k}={v['harness']}" + (f"({v['model']})" if v["model"] else "")
        for k, v in changes.items()
    )
    append_event(
        repo,
        run_dir,
        role=args.role,
        event="roster_set",
        summary=summary,
        body=json.dumps(manifest["roster"], ensure_ascii=False, indent=2),
    )
    out = {"ok": True, "run_id": manifest["run_id"], "roster": manifest["roster"], "dialogue_md": str(run_dir / DIALOGUE_FILE)}
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else summary)
    return 0


def select_repo_agent(
    agents: list[dict[str, Any]], session_id: str | None
) -> tuple[dict[str, Any] | None, str]:
    """Select matching Claude agent entry by session_id (preferring active agent) or prioritize active busy/running agent."""
    if session_id:
        matches = [a for a in agents if a.get("sessionId") == session_id]
        if not matches:
            return None, session_id
        active = next((a for a in matches if _is_claude_agent_active(a)), None)
        return (active or matches[0]), session_id
    if not agents:
        return None, ""
    entry = sorted(
        agents,
        key=lambda a: (
            1 if (a.get("status") == "busy" or a.get("state") == "running") else 0,
            int(a.get("startedAt") or 0),
        ),
        reverse=True,
    )[0]
    return entry, entry.get("sessionId") or ""


def _bind_harness_session(
    repo: Path,
    run_dir: Path,
    harness: str,
    *,
    session_id: str = "",
    model: str = "",
    bg_id: str = "",
    name: str = "",
    kind: str = "",
) -> dict[str, Any]:
    # Perform potentially slow external discovery outside manifest lock
    snap = load_manifest(run_dir)
    slot = _ensure_session_slot(snap, harness)
    sid = session_id or slot.get("session_id") or ""
    norm_model = normalize_model(harness, model) if model else ""
    path_str = ""

    if harness == "claude":
        agents = query_claude_agents(repo)
        matched, sid = select_repo_agent(agents, sid or None)
        jsonl_path = find_cc_jsonl(repo, sid or None)
        if not sid and jsonl_path:
            sid = read_cc_session_meta(jsonl_path).get("session_id") or jsonl_path.stem
        path_str = str(jsonl_path) if jsonl_path else ""
        bg_id = bg_id or (matched.get("id", "") if matched else "")
        name = name or (matched.get("name", "") if matched else "")
        kind = kind or (matched.get("kind", "") if matched else "")
    elif harness == "codex":
        rollout = find_codex_rollout(repo, sid or None)
        if rollout:
            path_str = str(rollout)
            if not sid:
                sid = str(read_codex_session_meta(rollout).get("id") or "")
        if sid and not name:
            name = lookup_codex_thread_names().get(sid, "")
    elif harness == "agy":
        if sid:
            t = find_agy_transcript(sid)
            if t:
                path_str = str(t)

    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        sync_manifest_session(
            manifest,
            harness,
            session_id=sid,
            model=norm_model,
            path=path_str,
            bg_id=bg_id,
            name=name,
            kind=kind,
        )
        # Invariant (#2): record explicitly bound native writer sessions so a subsequent `consult --session-id`
        # recognizes write-session provenance even before any write job has been dispatched in `manifest["jobs"]`!
        if sid and not _is_consult_session_id(run_dir, manifest, sid):
            bound_list = manifest.setdefault("bound_write_sessions", [])
            if isinstance(bound_list, list) and sid not in bound_list:
                bound_list.append(sid)
        save_manifest(run_dir, manifest)
        dialogue_path = render_dialogue(repo, run_dir)
        return {
            "ok": True,
            "run_id": manifest["run_id"],
            "harness": harness,
            "session_id": sid,
            "cc_session_id": manifest.get("cc_session_id"),
            "commands": format_all_harness_commands(manifest),
            "dialogue_md": str(dialogue_path),
        }


def cmd_bind_cc(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    out = _bind_harness_session(
        repo,
        run_dir,
        "claude",
        session_id=args.session_id,
        bg_id=args.bg_id,
        name=args.name,
        kind=args.kind,
    )
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else out["session_id"])
    return 0


def cmd_bind_session(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    out = _bind_harness_session(
        repo,
        run_dir,
        args.harness,
        session_id=args.session_id,
        model=args.model,
        bg_id=args.bg_id,
        name=args.name,
        kind=args.kind,
    )
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else out["session_id"])
    return 0


def _safe_resolve_path(raw: str) -> str:
    """Resolve a path string safely even if the target directory was deleted."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    try:
        return str(Path(cleaned).resolve())
    except OSError:
        return cleaned


def _job_has_completed_lineage(job_id: str, jobs_by_id: dict[str, dict[str, Any]], statuses_by_id: dict[str, str]) -> bool:
    """Follow failover/retry lineage edges from job_id to check if a successor reached COMPLETED."""
    children: dict[str, list[str]] = {}
    for jid, j in jobs_by_id.items():
        for parent_key in ("failover_from", "resumed_from_job_id", "supersedes_job_id"):
            parent = str(j.get(parent_key) or "").strip()
            if parent:
                children.setdefault(parent, []).append(jid)
        rep = str(j.get("replaced_by_job_id") or "").strip()
        if rep:
            children.setdefault(jid, []).append(rep)

    visited: set[str] = set()
    stack = list(children.get(job_id, ()))
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        if statuses_by_id.get(cur) == "COMPLETED":
            return True
        stack.extend(children.get(cur, ()))
    return False


def _is_job_unreconciled_or_active(job: dict[str, Any], *, repo: Path | None = None) -> bool:
    """Single source of truth for whether a job still requires watch reconciliation or has a live worker."""
    if not isinstance(job, dict):
        return False
    terminal_set = set(TERMINAL_JOB_STATUSES)
    recorded_st = str(job.get("status") or "").strip()
    if recorded_st == "CANCELLED":
        return False
    if str(job.get("failover_state") or "") == "IN_PROGRESS":
        return True
    mode_j = str(job.get("mode") or "write")
    if mode_j == "write" and recorded_st not in terminal_set:
        return True
    if _summarize_job_status(job) not in terminal_set:
        return True
    # Match signoff gate liveness: a write job marked TIMEOUT (or other terminal status) whose worker is still
    # alive — or a `cmux` write job whose writer claim is still unreleased on disk — MUST appear in `watch --all-active`!
    if mode_j == "write" and recorded_st != "FAILOVER_SWITCHED":
        live_st, _ = _probe_job_liveness(job, repo=repo)
        if live_st != "STOPPED":
            return True
        if str(job.get("backend") or "").strip().lower() == "cmux" and _job_holds_writer_claim(repo, job):
            return True
    return False


def _evaluate_signoff_gate(
    manifest: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    repo: Path | None = None,
    run_dir: Path | None = None,
    skip_ux: bool = False,
    allow_dirty: bool = False,
    allow_squashed: bool = False,
    audit_result: dict[str, Any] | None = None,
    pinned_head_full: str = "",
    strict_pinned_head: bool = False,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Enforce hard completion checks before recording signoff (DONE)."""
    blockers: list[str] = []

    cur_verdict = str(manifest.get("verdict") or "PENDING")
    if cur_verdict != "PASS":
        blockers.append(f"终审结论当前为 {cur_verdict}，需先通过 verifier_audit 并记录 --verdict PASS")

    if strict_pinned_head or pinned_head_full:
        cur_head_full = pinned_head_full.strip()
        cur_head_short = cur_head_full[:7]
    else:
        cur_head_full = git_head_full(repo) if repo else ""
        cur_head_short = git_head_short(repo) if repo else ""
    verdict_head_full = str(manifest.get("verdict_head_full") or "").strip()
    verdict_event = str(manifest.get("verdict_event") or "").strip()
    expects_git = bool(
        repo
        and (
            str(manifest.get("base_commit") or "").strip() not in ("", "NO_GIT")
            or bool(str(manifest.get("base_commit_full") or "").strip())
            or (repo / ".git").exists()
            or resolve_git_common_dir(repo) is not None
        )
    )
    if expects_git and not cur_head_full:
        blockers.append("无法读取主仓库当前 git HEAD，拒绝在 HEAD 不可读状态下放行结项")

    # Invariant (#6/#9 / R35 #1): audit-only late events (after terminal phase OR after job completion/delivery)
    # MUST NOT act as delivery boundaries or contribute valid PASS / UX evidence!
    effective_events = [
        ev for ev in events
        if isinstance(ev, dict) and not ev.get("late_after_terminal") and not ev.get("late_dispatch_log")
    ]
    last_dispatch_idx = -1
    for idx, ev in enumerate(effective_events):
        if ev.get("event") in DELIVERY_GENERATION_EVENTS:
            last_dispatch_idx = idx
    gen_events = effective_events[last_dispatch_idx + 1 :]

    def _is_strict_int(val: Any) -> bool:
        return isinstance(val, int) and not isinstance(val, bool)

    raw_cur_gen = manifest.get("delivery_generation", 0)
    if not _is_strict_int(raw_cur_gen) or raw_cur_gen < 0:
        blockers.append(f"manifest.delivery_generation 非合法非负整数 ({raw_cur_gen!r})，拒绝放行结项")
        cur_gen: int | None = None
    else:
        cur_gen = raw_cur_gen
    verdict_gen_raw = manifest.get("verdict_generation")

    def _ev_matches_head(ev: dict[str, Any]) -> bool:
        if not cur_head_full:
            return True
        # Strict invariant: in git repos, every signoff evidence event MUST carry an exact 40-char full HEAD SHA!
        ev_full = str(ev.get("git_head_full") or "").strip()
        return bool(len(ev_full) == 40 and ev_full == cur_head_full)

    def _ev_matches_gen(ev: dict[str, Any]) -> bool:
        # Strict invariant: every signoff evidence event MUST explicitly carry strict integer delivery_generation == cur_gen!
        if cur_gen is None:
            return False
        ev_gen = ev.get("delivery_generation")
        return _is_strict_int(ev_gen) and ev_gen == cur_gen

    # Verify PASS genuinely originated from a `verifier_audit` event bound to CURRENT delivery_generation AND full HEAD
    has_verifier_pass_event = any(
        isinstance(ev, dict)
        and ev.get("event") == "verifier_audit"
        and ev.get("verdict") == "PASS"
        and _ev_matches_head(ev)
        and _ev_matches_gen(ev)
        for ev in gen_events
    )
    if cur_verdict == "PASS":
        if verdict_event and verdict_event != "verifier_audit":
            blockers.append(f"当前 PASS 结论来源为 {verdict_event} 而非 verifier_audit，拒绝放行")
        elif verdict_gen_raw is not None and (not _is_strict_int(verdict_gen_raw) or cur_gen is None or verdict_gen_raw != cur_gen):
            blockers.append(
                f"当前 PASS 对应旧或非整数交付代次 (gen={verdict_gen_raw!r} != cur={cur_gen!r})，请针对最新交付重新执行 verifier_audit"
            )
        elif not has_verifier_pass_event:
            blockers.append("缺少当前交付轮次针对当前提交的 verifier_audit PASS 审计事件（交付前或旧提交结论不可复用）")
        if repo and cur_head_full:
            if not verdict_head_full:
                blockers.append("终审 PASS 缺少完整 40 位 HEAD 提交哈希，请针对当前 HEAD 重新执行 verifier_audit")
            elif verdict_head_full != cur_head_full:
                blockers.append(
                    f"当前 HEAD ({cur_head_short}) 与终审 PASS 时的提交 ({verdict_head_full[:7]}) 不一致，请重新终审"
                )

    dirty_files: list[str] = []
    if repo and cur_head_full and not allow_dirty:
        ok_st, dirty_files, err_st = git_status_short_checked(repo)
        if not ok_st:
            blockers.append(f"主仓库 git status 检查失败: {err_st}")
        elif dirty_files:
            blockers.append(f"主仓库工作区存在未提交改动 ({len(dirty_files)} 项)，请提交/清理或显式传 --allow-dirty")

    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
    terminal_set = set(TERMINAL_JOB_STATUSES)
    completed_idx_by_workdir: dict[str, int] = {}
    job_statuses: list[str] = []
    jobs_by_id: dict[str, dict[str, Any]] = {}
    statuses_by_id: dict[str, str] = {}

    for idx, j in enumerate(jobs):
        recorded_st = str(j.get("status") or "").strip()
        mode_j = str(j.get("mode") or "write")
        # Invariant (#9): NEVER let an un-reconciled wrapper exit_file synthesize COMPLETED for a write job
        # before watch/delegate has reconciled manifest and atomically advanced delivery_generation!
        if mode_j == "write" and recorded_st not in terminal_set:
            st = recorded_st or "RUNNING"
        else:
            st = _summarize_job_status(j)
        job_statuses.append(st)
        jid = str(j.get("job_id") or f"idx-{idx}")
        jobs_by_id[jid] = j
        statuses_by_id[jid] = st
        if st == "COMPLETED" and mode_j == "write":
            wd_k = _canonical_workdir_key(str(j.get("workdir") or ""))
            if wd_k:
                completed_idx_by_workdir[wd_k] = idx

    active_jobs: list[str] = []
    unresolved_failed_jobs: list[str] = []
    unmerged_worktrees: list[str] = []
    dirty_worktrees: list[str] = []
    checked_worktree_dirs: set[str] = set()
    repo_key = _canonical_workdir_key(repo) if repo else ""
    base_full = str(manifest.get("base_commit_full") or "").strip()
    base_ref = base_full or str(manifest.get("base_commit") or "").strip()
    if repo and base_ref and base_ref != "NO_GIT" and cur_head_full:
        if not is_git_ancestor(repo, base_ref, cur_head_full):
            blockers.append(
                f"当前 HEAD ({cur_head_full[:12]}) 不包含本 run 基线提交 ({base_ref[:12]})，可能已回退或切至历史/无关分支"
            )
    has_claude_write = any(j.get("harness") == "claude" and j.get("mode", "write") == "write" for j in jobs)
    claude_all_checked = query_claude_agents_checked(None) if has_claude_write else None

    for idx, (j, st) in enumerate(zip(jobs, job_statuses)):
        jid = str(j.get("job_id") or "-")
        mode = str(j.get("mode") or "write")
        wd = _safe_resolve_path(str(j.get("workdir") or ""))
        wd_key = _canonical_workdir_key(wd) if wd else ""
        if st == "CANCELLED":
            continue
        if st not in terminal_set or str(j.get("failover_state") or "") == "IN_PROGRESS":
            if mode == "write" and _summarize_job_status(j) in terminal_set:
                active_jobs.append(f"{jid}({st}:unreconciled_exit)")
            else:
                active_jobs.append(f"{jid}({st})")
            continue
        if mode != "write":
            continue
        # Live-probe ALL write jobs (including COMPLETED!) to ensure no lingering worker process group survives!
        live_st, live_det = _probe_job_liveness(j, repo=repo, claude_agents_checked=claude_all_checked)
        if live_st != "STOPPED":
            active_jobs.append(f"{jid}({st}:live={live_st}" + (f":{live_det}" if live_det else "") + ")")
            continue
        if st == "FAILOVER_SWITCHED":
            has_successor = _job_has_completed_lineage(jid, jobs_by_id, statuses_by_id) or (
                bool(wd_key) and completed_idx_by_workdir.get(wd_key, -1) > idx
            )
            if not has_successor:
                unresolved_failed_jobs.append(f"{jid}(FAILOVER_SWITCHED_NO_SUCCESSOR)")
        elif st in ("BLOCKED_OR_FAILED", "PROCESS_EXITED_FAILED", "STALLED", "TIMEOUT", "STOPPED"):
            superseded = (bool(wd_key) and completed_idx_by_workdir.get(wd_key, -1) > idx) or _job_has_completed_lineage(
                jid, jobs_by_id, statuses_by_id
            )
            if not superseded:
                unresolved_failed_jobs.append(f"{jid}({st})")
        elif st == "COMPLETED" and repo and cur_head_full and wd:
            recorded_sha = str(j.get("delivery_commit_full") or "").strip()
            expects_git_delivery = bool(base_ref and base_ref != "NO_GIT")
            if wd_key == repo_key:
                # Invariant (#4/#5): main-repo completed Git write deliveries MUST bind a verifiable delivery SHA
                # and remain ancestors of signoff HEAD (NEVER skip ancestry check on missing delivery SHA)!
                if not allow_squashed and expects_git_delivery:
                    if not recorded_sha:
                        unmerged_worktrees.append(f"{jid}(main:missing_delivery_sha)")
                    elif recorded_sha != base_full and not is_git_ancestor(repo, recorded_sha, cur_head_full):
                        unmerged_worktrees.append(f"{jid}(main:delivery={recorded_sha[:7]})")
            else:
                wt_path = Path(wd)
                if wt_path.exists():
                    if not allow_dirty and wd_key not in checked_worktree_dirs:
                        checked_worktree_dirs.add(wd_key)
                        ok_wt_st, wt_dirty, err_wt_st = git_status_short_checked(wt_path)
                        if not ok_wt_st:
                            dirty_worktrees.append(f"{wt_path.name}(git_status_error:{err_wt_st})")
                        elif wt_dirty:
                            dirty_worktrees.append(f"{wt_path.name}({len(wt_dirty)} dirty)")
                    if not allow_squashed and expects_git_delivery:
                        live_wt_head = git_head_full(wt_path)
                        if not live_wt_head:
                            unmerged_worktrees.append(f"{jid}({wt_path.name}:unreadable_HEAD)")
                        elif not recorded_sha:
                            unmerged_worktrees.append(f"{jid}({wt_path.name}:missing_delivery_sha)")
                        elif live_wt_head != base_full and not is_git_ancestor(repo, live_wt_head, cur_head_full):
                            unmerged_worktrees.append(f"{jid}({wt_path.name}:live={live_wt_head[:7]})")
                        elif (
                            recorded_sha != live_wt_head
                            and recorded_sha != base_full
                            and not is_git_ancestor(repo, recorded_sha, cur_head_full)
                        ):
                            unmerged_worktrees.append(f"{jid}({wt_path.name}:delivery={recorded_sha[:7]})")
                elif not allow_squashed and expects_git_delivery:
                    if not recorded_sha:
                        unmerged_worktrees.append(f"{jid}({wt_path.name}:deleted_without_delivery_sha)")
                    elif recorded_sha != base_full and not is_git_ancestor(repo, recorded_sha, cur_head_full):
                        unmerged_worktrees.append(f"{jid}({wt_path.name}:delivery={recorded_sha[:7]})")

    if active_jobs:
        blockers.append(f"仍有活跃或未确认停止的任务: {', '.join(active_jobs)}")
    if unresolved_failed_jobs:
        blockers.append(f"存在未闭环的失败/卡死/中止任务: {', '.join(unresolved_failed_jobs)}")
    if dirty_worktrees:
        blockers.append(
            f"以下独立 worktree 存在未提交改动或无法检查状态: {', '.join(dirty_worktrees)}（请提交/清理或传 --allow-dirty）"
        )
    if unmerged_worktrees:
        blockers.append(
            f"以下独立 worktree 写任务提交尚未合并至当前 HEAD 或缺少证据: {', '.join(unmerged_worktrees)}（若已 squash 合并请传 --allow-squashed）"
        )

    if audit_result is not None and not audit_result.get("ok"):
        failed_names = [c.get("name") for c in (audit_result.get("checks") or []) if not c.get("passed")]
        blockers.append(f"audit_commits 未通过: {', '.join(str(x) for x in failed_names) or audit_result.get('error') or 'failed'}")

    has_ux = any(
        isinstance(ev, dict)
        and ev.get("event") == "ux_walkthrough"
        and _ev_matches_head(ev)
        and _ev_matches_gen(ev)
        for ev in gen_events
    )
    if not skip_ux and not has_ux:
        blockers.append("缺少当前交付代次且匹配当前 HEAD 的实机体验记录 (event=ux_walkthrough)；纯后端/脚本任务可显式传 --skip-ux")

    contract_details: dict[str, Any] = {"contract_armed": False}
    if run_dir is not None:
        ok_contract, contract_blockers, contract_details = ep_mod.check_contract_signoff_gate(
            run_dir,
            manifest,
            cur_head_full=cur_head_full,
            cur_gen=cur_gen,
        )
        if not ok_contract:
            blockers.extend(contract_blockers)

    details = {
        "verdict": cur_verdict,
        "verdict_event": verdict_event,
        "has_verifier_pass_event": has_verifier_pass_event,
        "verdict_head_full": verdict_head_full,
        "current_head_full": cur_head_full,
        "dirty_files": dirty_files,
        "dirty_worktrees": dirty_worktrees,
        "active_jobs": active_jobs,
        "unresolved_failed_jobs": unresolved_failed_jobs,
        "unmerged_worktrees": unmerged_worktrees,
        "audit_result": audit_result,
        "has_ux_walkthrough": has_ux,
        "skip_ux": skip_ux,
        "contract": contract_details,
    }
    return len(blockers) == 0, blockers, details


def _enforce_dispatch_loop_guards(
    repo: Path,
    run_dir: Path,
    manifest: dict[str, Any],
    *,
    from_role: str,
    is_rework: bool,
    force: bool,
    dry_run: bool,
) -> tuple[bool, int | None]:
    """Preview/check terminal phase or max_rounds guard (atomic reservation uses _reserve_dispatch_slot)."""
    cur_phase = str(manifest.get("phase") or "")
    if cur_phase in BLOCKED_DISPATCH_PHASES and not force:
        print(
            json.dumps(
                {
                    "ok": False,
                    "dispatched": False,
                    "reason": "run_already_terminal",
                    "phase": cur_phase,
                    "terminal_reason": manifest.get("terminal_reason", ""),
                    "hint": "当前闭环已处于终态或中止中，需用户确认后加 --force 才能重新派活。",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return False, 2

    if not force:
        exit_eval = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=git_head_full(repo))
        if exit_eval.get("action") == "ESCALATE" and exit_eval.get("exit_reason_code") in (
            "CAPABILITY_BOUNDARY",
            "CONTRACT_DRIFT",
            "WALL_TIMEOUT",
            "CIRCUIT_OPEN",
            "SAME_ROOT_CAUSE",
            "NO_PROGRESS",
            "REGRESSION",
            "MAX_INFRA_RETRIES",
            "REACTION_ESCALATED",
        ):
            reason_code = str(exit_eval["exit_reason_code"])
            esc_ctx = exit_eval.get("escalation_context") or {}
            blockers_list = exit_eval.get("blockers") or [reason_code]
            if not dry_run:
                append_event(
                    repo,
                    run_dir,
                    role=from_role,
                    event="escalate",
                    summary=f"退出策略拦截派活 [{reason_code}]：{blockers_list[0]}",
                    body=json.dumps(esc_ctx, ensure_ascii=False, indent=2),
                    phase="ESCALATED",
                    terminal_reason=f"{reason_code}: {blockers_list[0]}",
                    extra={"exit_reason_code": reason_code, "escalation_context": esc_ctx},
                )
            print(
                json.dumps(
                    {
                        "ok": False,
                        "dispatched": False,
                        "reason": "exit_policy_escalated",
                        "exit_reason_code": reason_code,
                        "circuit_state": exit_eval.get("circuit_state", ""),
                        "phase": "ESCALATED" if not dry_run else cur_phase,
                        "blockers": blockers_list,
                        "escalation_context": esc_ctx,
                        "hint": "退出策略/熔断器已触发停机升级，请先解决根因或经用户确认后加 --force 放行。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return False, 2

    if is_rework:
        cur_round = int(manifest.get("round", 0))
        max_rounds = int(manifest.get("max_rounds", DEFAULT_MAX_ROUNDS))
        if cur_round >= max_rounds and not force:
            esc_ctx = ep_mod.build_escalation_context(
                manifest,
                exit_reason_code="MAX_ROUNDS",
                summary=f"达到自动返工上限 ({cur_round}/{max_rounds})，强制停机升级用户裁决",
                category="max_rounds",
                attempts=cur_round,
            )
            if not dry_run:
                ep_state = ep_mod.ensure_exit_policy(manifest)
                ep_state["exit_reason_code"] = "MAX_ROUNDS"
                ep_state["escalation_context"] = esc_ctx
                save_manifest(run_dir, manifest)
                append_event(
                    repo,
                    run_dir,
                    role=from_role,
                    event="escalate",
                    summary=f"达到自动返工上限 ({cur_round}/{max_rounds})，强制停机升级用户裁决",
                    body=f"自动返工轮次已达上限 ({cur_round}/{max_rounds})，停止继续自动打回，等待用户决策或明确授权 --force。",
                    phase="ESCALATED",
                    terminal_reason=f"auto_rework_cap ({cur_round}/{max_rounds})",
                    extra={"exit_reason_code": "MAX_ROUNDS", "escalation_context": esc_ctx},
                )
            print(
                json.dumps(
                    {
                        "ok": False,
                        "dispatched": False,
                        "reason": "max_rework_rounds_reached",
                        "exit_reason_code": "MAX_ROUNDS",
                        "round": cur_round,
                        "max_rounds": max_rounds,
                        "phase": "ESCALATED" if not dry_run else cur_phase,
                        "escalation_context": esc_ctx,
                        "hint": "已达自动返工上限，请升级用户决定，或经用户授权后加 --force 放行。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return False, 2

    return True, None


def _reserve_dispatch_slot(
    repo: Path,
    run_dir: Path,
    *,
    job_id: str,
    harness: str,
    workdir: Path,
    branch: str,
    spawn_token: str,
    from_role: str,
    is_rework: bool,
    force: bool,
    role_name: str = "executor",
    label: str = "",
    wave: str = "",
    track: str = "",
    mode: str = "write",
    sandbox: str = "workspace-write",
    session_name: str = "",
    backend: str = "",
    pid_file: str = "",
    exit_file: str = "",
    stdout_jsonl: str = "",
    runtime_dir: str = "",
    raw_reply_file: str = "",
    last_msg_file: str = "",
    failover_from: str = "",
    failover_parent_token: tuple[str, str] | None = None,
) -> tuple[bool, int | None, int, dict[str, Any]]:
    """Atomically validate phase + rework cap, reserve round, bump delivery_generation, and register STARTING job."""
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        cur_phase = str(manifest.get("phase") or "")
        if cur_phase in BLOCKED_DISPATCH_PHASES and not force:
            err = {
                "ok": False,
                "dispatched": False,
                "reason": "run_already_terminal",
                "phase": cur_phase,
                "terminal_reason": manifest.get("terminal_reason", ""),
                "hint": "当前闭环已处于终态或中止中，需用户确认后加 --force 才能重新派活。",
            }
            return False, 2, int(manifest.get("round", 0)), err
        if failover_parent_token is not None:
            fo_pid_id, fo_tok_exp = failover_parent_token
            parent_j = _find_job_in_manifest(manifest, fo_pid_id)
            parent_st = str((parent_j or {}).get("status") or "").strip().upper()
            if (
                parent_j is None
                or parent_j.get("failover_token") != fo_tok_exp
                or parent_st in MONOTONIC_FINAL_JOB_STATUSES
            ):
                err_fo = {
                    "ok": False,
                    "dispatched": False,
                    "reason": "failover_parent_already_terminal" if parent_st in MONOTONIC_FINAL_JOB_STATUSES else "failover_cas_lost",
                    "parent_job_id": fo_pid_id,
                    "parent_status": parent_st,
                }
                return False, 1, int(manifest.get("round", 0)), err_fo

        if not force and failover_parent_token is None:
            exit_eval = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=git_head_full(repo))
            if exit_eval.get("action") == "ESCALATE" and exit_eval.get("exit_reason_code") in (
                "CAPABILITY_BOUNDARY",
                "CONTRACT_DRIFT",
                "WALL_TIMEOUT",
                "CIRCUIT_OPEN",
                "SAME_ROOT_CAUSE",
                "NO_PROGRESS",
                "REGRESSION",
                "MAX_INFRA_RETRIES",
                "REACTION_ESCALATED",
            ):
                reason_code = str(exit_eval["exit_reason_code"])
                esc_ctx = exit_eval.get("escalation_context") or {}
                blockers_list = exit_eval.get("blockers") or [reason_code]
                ep_state = ep_mod.ensure_exit_policy(manifest)
                ep_state["exit_reason_code"] = reason_code
                ep_state["escalation_context"] = esc_ctx
                save_manifest(run_dir, manifest)
                append_event(
                    repo,
                    run_dir,
                    role=from_role,
                    event="escalate",
                    summary=f"退出策略拦截派活 [{reason_code}]：{blockers_list[0]}",
                    body=json.dumps(esc_ctx, ensure_ascii=False, indent=2),
                    phase="ESCALATED",
                    terminal_reason=f"{reason_code}: {blockers_list[0]}",
                    extra={"exit_reason_code": reason_code, "escalation_context": esc_ctx},
                )
                err_ep = {
                    "ok": False,
                    "dispatched": False,
                    "reason": "exit_policy_escalated",
                    "exit_reason_code": reason_code,
                    "circuit_state": exit_eval.get("circuit_state", ""),
                    "phase": "ESCALATED",
                    "blockers": blockers_list,
                    "escalation_context": esc_ctx,
                    "hint": "退出策略/熔断器已触发停机升级，请先解决根因或经用户确认后加 --force 放行。",
                }
                return False, 2, int(manifest.get("round", 0)), err_ep

        cur_round = int(manifest.get("round", 0))
        max_rounds = int(manifest.get("max_rounds", DEFAULT_MAX_ROUNDS))
        reserved_round = cur_round
        if is_rework:
            if cur_round >= max_rounds and not force:
                esc_ctx = ep_mod.build_escalation_context(
                    manifest,
                    exit_reason_code="MAX_ROUNDS",
                    summary=f"达到自动返工上限 ({cur_round}/{max_rounds})，强制停机升级用户裁决",
                    category="max_rounds",
                    attempts=cur_round,
                )
                ep_state = ep_mod.ensure_exit_policy(manifest)
                ep_state["exit_reason_code"] = "MAX_ROUNDS"
                ep_state["escalation_context"] = esc_ctx
                save_manifest(run_dir, manifest)
                append_event(
                    repo,
                    run_dir,
                    role=from_role,
                    event="escalate",
                    summary=f"达到自动返工上限 ({cur_round}/{max_rounds})，强制停机升级用户裁决",
                    body=f"自动返工轮次已达上限 ({cur_round}/{max_rounds})，停止继续自动打回，等待用户决策或明确授权 --force。",
                    phase="ESCALATED",
                    terminal_reason=f"auto_rework_cap ({cur_round}/{max_rounds})",
                    extra={"exit_reason_code": "MAX_ROUNDS", "escalation_context": esc_ctx},
                )
                err = {
                    "ok": False,
                    "dispatched": False,
                    "reason": "max_rework_rounds_reached",
                    "exit_reason_code": "MAX_ROUNDS",
                    "round": cur_round,
                    "max_rounds": max_rounds,
                    "phase": "ESCALATED",
                    "escalation_context": esc_ctx,
                    "hint": "已达自动返工上限，请升级用户决定，或经用户授权后加 --force 放行。",
                }
                return False, 2, cur_round, err
            reserved_round = cur_round + 1
            manifest["round"] = reserved_round

        resolved_backend = (backend or "").strip() or ("claude_bg" if harness == "claude" else "wrapper")
        if mode == "write":
            _bump_delivery_generation(manifest, force=force)

        placeholder: dict[str, Any] = {
            "job_id": job_id,
            "wave": wave,
            "label": label,
            "track": track,
            "harness": harness,
            "backend": resolved_backend,
            "role_name": role_name,
            "mode": mode,
            "workdir": str(workdir.resolve()),
            "branch": branch,
            "sandbox": sandbox,
            "pid": 0,
            "child_pgid": 0,
            "launcher_pid": os.getpid(),
            "spawn_token": spawn_token,
            "name": session_name,
            "pid_file": str(pid_file or "") if resolved_backend == "wrapper" else "",
            "exit_file": str(exit_file or "") if resolved_backend == "wrapper" else "",
            "stdout_jsonl": str(stdout_jsonl or "") if resolved_backend == "wrapper" else "",
            "runtime_dir": str(runtime_dir or ""),
            "raw_reply_file": str(raw_reply_file or ""),
            "last_msg_file": str(last_msg_file or ""),
            "cancel_requested": False,
            "status": "STARTING",
            "rework_reserved": is_rework,
            "started_at": now_iso(),
        }
        if failover_from:
            placeholder["failover_from"] = failover_from
        manifest.setdefault("jobs", []).append(placeholder)
        save_manifest(run_dir, manifest)
        return True, None, reserved_round, {}


def _is_dispatch_slot_cancelled(
    run_dir: Path,
    *,
    job_id: str,
    spawn_token: str = "",
    force: bool = False,
    require_existing: bool = False,
) -> bool:
    """Pre-launch cancellation gate: check under manifest lock if abort/cancel/failover arrived before side effects."""
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        cur_phase = str(manifest.get("phase") or "")
        if not force and cur_phase in BLOCKED_DISPATCH_PHASES:
            return True
        existing = next(
            (j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id),
            None,
        )
        if existing is None:
            return bool(require_existing)
        if spawn_token and existing.get("spawn_token") and existing.get("spawn_token") != spawn_token:
            return True
        if (
            bool(existing.get("cancel_requested"))
            or str(existing.get("failover_state") or "") in ("IN_PROGRESS", "DONE")
            or str(existing.get("status") or "")
            in ("STOPPED", "STOPPING", "STOP_FAILED", "ABORTED", "CANCELLED", "FAILOVER_SWITCHED")
        ):
            return True
    return False


def _pid_is_managed_run_job(pid: int, job_id: str) -> bool:
    """Return True ONLY if live process `pid`'s command line invokes `loopctl.py _run-job` for `<job_id>.spec.json`."""
    if not pid or pid <= 0 or not job_id:
        return False
    try:
        r = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return r.returncode == 0 and _is_managed_run_job_cmd(r.stdout or "", job_id)
    except (OSError, subprocess.SubprocessError):
        return False


def _pid_command_contains(pid: int, needle: str) -> bool:
    """Return True if process `pid` currently has `needle` in its command line."""
    if not pid or pid <= 0 or not needle:
        return False
    try:
        r = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return r.returncode == 0 and needle in (r.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_claude_bg_launch_stdout(stdout: str) -> tuple[str, str]:
    """Parse `(bg_id, session_id)` from `claude --bg` stdout (supports both text and JSON output)."""
    s = (stdout or "").strip()
    bg_id = ""
    parsed_sid = ""
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                bg_id = str(obj.get("bg_id") or obj.get("id") or "").strip()
                parsed_sid = str(obj.get("session_id") or obj.get("sessionId") or "").strip()
        except json.JSONDecodeError:
            pass
    if not bg_id:
        m = re.search(r"\b([0-9a-f]{8})\b", s)
        if m:
            bg_id = m.group(1)
    return bg_id, parsed_sid


def _mark_slot_cancel_and_verify_uncertain_launch(
    repo: Path,
    run_dir: Path,
    workdir: Path,
    *,
    job_id: str,
    spawn_token: str,
    harness: str,
    backend: str = "wrapper",
    tmux_sess: str = "",
    win_name: str = "",
    pid_file: Path | None = None,
    sid: str = "",
    bg_id: str = "",
    session_name: str = "",
    pre_existing_claude_ids: set[str] | tuple[str, ...] = (),
    pre_claude_snapshot_ok: bool = False,
) -> tuple[bool, str]:
    """Handle lost/timed-out launch ACK (e.g. tmux new-window or claude --bg timeout).

    Dekker-synchronized with `cmd__run_job`:
    1. Immediately sets cancel_requested=True under `_manifest_lock` BEFORE inspecting pid_file/tmux so any
       delayed `_run-job` that has not yet written `pid_file` is guaranteed to see cancel_requested and exit 143.
    2. Matches tmux windows STRICTLY by unique `{job_id}.spec.json` identity (NEVER by non-unique `win_name`!)
       and Claude agents ONLY when identity (bg_id / session_id / unique session_name) is positively verified —
       if an unverified new busy Claude agent appears in `workdir`, refuse to stop it AND fail closed so unrelated
       user sessions are NEVER killed while this job's claim/runtime remain protected!
    3. Returns (confirmed_stopped, detail): ONLY returns True when positively verified that no worker survives!
    """
    with _manifest_lock(run_dir):
        m = load_manifest(run_dir)
        for j in m.get("jobs") or []:
            if isinstance(j, dict) and j.get("job_id") == job_id:
                j["cancel_requested"] = True
                break
        save_manifest(run_dir, m)

    # Brief pause so any wrapper already forked by tmux/Popen can write its early pid_file or self-cancel
    time.sleep(0.25)

    if harness == "claude" and backend != "wrapper":
        ok_q, agents, err_q = query_claude_agents_checked(workdir)
        if not ok_q:
            return False, f"lost claude --bg ACK and agents query failed: {err_q}"
        wd_res = workdir.resolve()
        pre_ids = {str(x) for x in pre_existing_claude_ids if str(x)}
        verified_by_bg: list[dict[str, Any]] = []
        ambiguous_agents: list[dict[str, Any]] = []
        for a in agents:
            a_cwd = str(a.get("cwd") or "")
            if a_cwd:
                try:
                    if not _same_physical_dir(a_cwd, wd_res):
                        continue
                except OSError:
                    continue
            a_id = str(a.get("id") or "")
            a_sid = str(a.get("sessionId") or "")
            is_active = _is_claude_agent_active(a)
            # Invariant (#6): ONLY an exact fresh `bg_id` returned from THIS launch proves Claude ownership!
            # On a lost launch ACK (`bg_id == ""`), NEVER infer ownership from a generic `session_name` or shared
            # `sid`, NEVER stop or persist an unverified agent, and NEVER release the claim on an empty lookup
            # (the external claude daemon has no Dekker flag and may publish a delayed worker after lookup)!
            if bg_id and a_id == bg_id and (not pre_claude_snapshot_ok or a_id not in pre_ids):
                verified_by_bg.append(a)
            elif is_active and (
                not pre_claude_snapshot_ok
                or (a_id and a_id not in pre_ids)
                or (sid and a_sid == sid)
            ):
                ambiguous_agents.append(a)

        verified_agents: list[dict[str, Any]] = list(verified_by_bg)
        # Invariant (#4/#6): persist positively verified exact bg_id handles BEFORE attempting stop so even if
        # the first stop fails (leaving STOP_FAILED), later retries hold the exact bg_id/session_id!
        if verified_agents:
            first_ag = verified_agents[0]
            v_bg = str(first_ag.get("id") or "")
            v_sid = str(first_ag.get("sessionId") or sid)
            rt_for_persist = ""
            if v_bg or v_sid:
                _update_workdir_writer_claim(
                    repo,
                    workdir,
                    job_id=job_id,
                    spawn_token=spawn_token,
                    bg_id=v_bg,
                    session_id=v_sid,
                )
                with _manifest_lock(run_dir):
                    m_p = load_manifest(run_dir)
                    for j_p in m_p.get("jobs") or []:
                        if isinstance(j_p, dict) and j_p.get("job_id") == job_id:
                            if v_bg:
                                j_p["bg_id"] = v_bg
                                j_p["attach_bg_id"] = v_bg
                            if v_sid:
                                j_p["session_id"] = v_sid
                            rt_for_persist = str(j_p.get("runtime_dir") or "")
                            break
                    save_manifest(run_dir, m_p)
                if rt_for_persist:
                    pf.update_runtime_lease(
                        rt_for_persist,
                        expected_job_id=job_id,
                        bg_id=v_bg,
                        session_id=v_sid,
                    )
        errors_c: list[str] = []
        for ag in verified_agents:
            probe_meta = {
                "job_id": job_id,
                "harness": "claude",
                "backend": backend,
                "workdir": str(workdir),
                "bg_id": str(ag.get("id") or ""),
                "attach_bg_id": str(ag.get("id") or ""),
                "session_id": str(ag.get("sessionId") or sid),
            }
            s_ok, _, s_err = _stop_job_worker_checked(probe_meta, "claude", workdir, str(ag.get("sessionId") or sid))
            if not s_ok:
                errors_c.append(s_err or f"failed to stop claude agent {ag.get('id')}")
        if ambiguous_agents:
            amb_ids = ", ".join(str(a.get("id") or a.get("sessionId") or "?") for a in ambiguous_agents)
            errors_c.append(
                f"ambiguous_claude_agent_after_lost_ack: refusing to stop unverified busy agent(s) ({amb_ids}) in {wd_res}"
            )
        if not bg_id:
            # Invariant (#2): ALWAYS persist `launch_identity_unverified=True` onto BOTH manifest slot AND
            # writer claim whenever `bg_id` is absent (even if `ambiguous_agents` is non-empty!) so retries,
            # explicit stop, abort, and claim probes NEVER treat a pre-existing resumed `session_id` as this
            # dispatch's verified handle!
            _update_workdir_writer_claim(
                repo,
                workdir,
                job_id=job_id,
                spawn_token=spawn_token,
                state="STARTING",
                launch_identity_unverified=True,
            )
            with _manifest_lock(run_dir):
                m_u = load_manifest(run_dir)
                for j_u in m_u.get("jobs") or []:
                    if isinstance(j_u, dict) and j_u.get("job_id") == job_id:
                        j_u["launch_identity_unverified"] = True
                        break
                save_manifest(run_dir, m_u)
            if not ambiguous_agents:
                errors_c.append(
                    f"uncertain_claude_bg_launch_without_bg_id: lost claude --bg ACK without parseable bg_id in {wd_res}; refusing to release claim"
                )
        return len(errors_c) == 0, "; ".join(errors_c)

    matched_targets: list[dict[str, Any]] = []
    if tmux_sess and tmux_bin():
        ok_lw, windows, err_lw = _tmux_list_windows_checked(tmux_sess)
        if not ok_lw:
            return False, f"lost tmux launch ACK and tmux verification failed: {err_lw}"
        for w in windows:
            w_hl_jid = str(w.get("hl_job_id") or "").strip()
            w_hl_tok = str(w.get("hl_spawn_token") or "").strip()
            if w_hl_jid and w_hl_jid != job_id:
                continue
            if w_hl_tok and spawn_token and w_hl_tok != spawn_token:
                continue
            start_cmd = str(w.get("pane_start_command") or "")
            ppid = int(w.get("pane_pid") or 0)
            # Invariant (#6): NEVER infer wrapper ownership from a raw filename substring (e.g. `vim <job_id>.spec.json`)!
            # Require strict `loopctl.py _run-job ... <job_id>.spec.json` proof, and ONLY persist/signal `wrapper_pid`
            # when live `ps` positively confirms `ppid` is running THIS job's `_run-job` wrapper!
            cmd_matches = _is_managed_run_job_cmd(start_cmd, job_id)
            pid_verified = ppid > 0 and _pid_is_managed_run_job(ppid, job_id)
            if cmd_matches or pid_verified:
                matched_targets.append(
                    {
                        "job_id": job_id,
                        "harness": harness,
                        "backend": "wrapper",
                        "workdir": str(workdir),
                        "pid": 0,
                        "child_pgid": 0,
                        "wrapper_pid": ppid if pid_verified else 0,
                        "pid_file": str(pid_file) if pid_file else "",
                        "tmux_window_id": str(w.get("window_id") or ""),
                        "tmux_target": "",
                        "spawn_token": spawn_token,
                    }
                )

    if matched_targets:
        first_t = matched_targets[0]
        t_wpid = int(first_t.get("wrapper_pid") or 0)
        t_wid = str(first_t.get("tmux_window_id") or "")
        if t_wpid > 0:
            _update_workdir_writer_claim(
                repo, workdir, job_id=job_id, spawn_token=spawn_token, wrapper_pid=t_wpid,
            )
        with _manifest_lock(run_dir):
            m_t = load_manifest(run_dir)
            for j_t in m_t.get("jobs") or []:
                if isinstance(j_t, dict) and j_t.get("job_id") == job_id:
                    if t_wpid > 0:
                        j_t["wrapper_pid"] = t_wpid
                    if t_wid:
                        j_t["tmux_window_id"] = t_wid
                    break
            save_manifest(run_dir, m_t)

    if not matched_targets:
        matched_targets.append(
            {
                "job_id": job_id,
                "harness": harness,
                "backend": "wrapper",
                "workdir": str(workdir),
                "pid": 0,
                "child_pgid": 0,
                "wrapper_pid": 0,
                "pid_file": str(pid_file) if pid_file else "",
                "tmux_window_id": "",
                "tmux_target": "",
            }
        )

    for probe_meta_w in matched_targets:
        stop_ok, _, stop_err = _stop_job_worker_checked(probe_meta_w, harness, workdir, sid)
        if not stop_ok:
            return False, stop_err or "uncertain launch worker still active"
        live_st, live_det = _probe_job_liveness(probe_meta_w, repo=repo)
        if live_st != "STOPPED":
            return False, f"uncertain launch worker still {live_st}: {live_det}"
    return True, ""


def _cancel_reserved_dispatch_slot(
    repo: Path,
    run_dir: Path,
    *,
    job_id: str,
    spawn_token: str,
    rollback_round: bool = False,
    final_status: str = "CANCELLED",
    job_updates: dict[str, Any] | None = None,
) -> None:
    """Roll back or finalize a STARTING/STOPPING reservation, persisting any discovered live handles for retries."""
    _HANDLE_KEYS = (
        "bg_id", "attach_bg_id", "session_id", "pid", "child_pgid", "wrapper_pid",
        "tmux_session", "tmux_window_id", "tmux_target", "pid_file", "exit_file",
        "runtime_dir", "raw_reply_file", "last_msg_file",
        "dispatch_ts", "baseline_log_path", "baseline_log_offset",
        "launch_identity_unverified",
    )
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        found = False
        for j in manifest.get("jobs") or []:
            if isinstance(j, dict) and j.get("job_id") == job_id and j.get("spawn_token") == spawn_token:
                if isinstance(job_updates, dict):
                    for hk in _HANDLE_KEYS:
                        val = job_updates.get(hk)
                        if val:
                            j[hk] = val
                cur_slot_st = str(j.get("status") or "")
                if cur_slot_st in ("STARTING", "STOPPING", "RUNNING") or (
                    cur_slot_st == "STOP_FAILED" and final_status in ("STOPPED", "CANCELLED")
                ):
                    j["status"] = final_status
                    j["finished_at"] = now_iso()
                    found = True
                    if rollback_round and j.get("rework_reserved"):
                        manifest["round"] = max(int(manifest.get("round", 0)) - 1, 0)
                        j["rework_reserved"] = False
                elif isinstance(job_updates, dict) and job_updates:
                    found = True
                break
        if found:
            save_manifest(run_dir, manifest)
            render_dialogue(repo, run_dir)


def _commit_started_job(
    repo: Path,
    run_dir: Path,
    job_meta: dict[str, Any],
    *,
    harness: str,
    spawn_token: str,
    session_id: str = "",
    model: str = "",
    bg_id: str = "",
    name: str = "",
    kind: str = "",
    log_path: str = "",
    dispatch_ts: float | None = None,
    tmux_sess: str = "",
    force: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Atomically promote a STARTING job to RUNNING unless aborted/cancelled/switched or writer claim lost."""
    job_mode = str(job_meta.get("mode") or "write")
    job_wd = Path(str(job_meta.get("workdir") or repo)).resolve()
    claim_lost = False
    if job_mode == "write" and not force and job_meta.get("job_id"):
        if not _writer_claim_matches(repo, job_wd, job_id=str(job_meta["job_id"]), spawn_token=spawn_token):
            claim_lost = True
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        cur_phase = str(manifest.get("phase") or "")
        jobs = manifest.setdefault("jobs", [])
        existing = next(
            (j for j in jobs if isinstance(j, dict) and j.get("job_id") == job_meta.get("job_id")),
            None,
        )
        existing_st = str(existing.get("status") or "").strip().upper() if existing is not None else ""
        # R33 #2 / R34 #2: Monotonic job state machine — if the job ALREADY finished (`COMPLETED` or exited
        # failure/timeout), a delayed launcher MUST NEVER overwrite it back to `RUNNING` or `STOPPING`, drop
        # `delivery_synced` / pinned completion offsets/commits, OR overwrite a newer `sessions[harness]` /
        # `cc_session_id` binding! Backfill only missing non-destructive launch metadata onto `existing` itself.
        if existing is not None and existing_st in (
            "COMPLETED", "FAILED", "PROCESS_EXITED_FAILED", "BLOCKED_OR_FAILED", "TIMEOUT",
        ):
            for k_meta in (
                "tmux_session", "tmux_window_id", "tmux_target", "spec_file", "prompt_file",
                "stdout_jsonl", "last_msg_file", "provider_id", "provider_name", "model",
            ):
                if not existing.get(k_meta) and job_meta.get(k_meta):
                    existing[k_meta] = job_meta[k_meta]
            if not int(existing.get("pid") or 0) and int(job_meta.get("pid") or 0) > 0:
                existing["pid"] = int(job_meta["pid"])
            save_manifest(run_dir, manifest)
            render_dialogue(repo, run_dir)
            return True, manifest

        aborted_mid_spawn = (
            claim_lost
            or (not force and cur_phase in BLOCKED_DISPATCH_PHASES)
            or (
                existing is not None
                and (
                    bool(existing.get("cancel_requested"))
                    or str(existing.get("failover_state") or "") in ("IN_PROGRESS", "DONE")
                    or existing_st in ("STOPPED", "STOPPING", "STOP_FAILED", "ABORTED", "CANCELLED", "FAILOVER_SWITCHED")
                )
            )
        )
        if aborted_mid_spawn:
            # Persist real launched handles as STOPPING (unless already FAILOVER_SWITCHED) so caller or retry can stop it!
            if existing is not None:
                prev_st = str(existing.get("status") or "")
                existing.update(job_meta)
                existing["status"] = prev_st if prev_st == "FAILOVER_SWITCHED" else "STOPPING"
                existing["cancel_requested"] = True
            else:
                stopping_meta = dict(job_meta)
                stopping_meta["status"] = "STOPPING"
                stopping_meta["cancel_requested"] = True
                jobs.append(stopping_meta)
            save_manifest(run_dir, manifest)
            return False, manifest

        if tmux_sess and (not manifest.get("tmux_session") or job_meta.get("explicit_tmux_session")):
            manifest["tmux_session"] = tmux_sess
        if dispatch_ts is not None:
            manifest["last_dispatch_epoch"] = dispatch_ts
        if existing is not None:
            idx = jobs.index(existing)
            jobs[idx] = job_meta
        else:
            jobs.append(job_meta)
        sync_manifest_session(
            manifest,
            harness,
            session_id=session_id or None,
            model=model or None,
            path=log_path or None,
            bg_id=bg_id or None,
            name=name or None,
            kind=kind or None,
            last_job_id=str(job_meta.get("job_id") or "") or None,
        )
        save_manifest(run_dir, manifest)
        render_dialogue(repo, run_dir)
        return True, manifest


def _run_signoff_audit(
    repo: Path,
    manifest: dict[str, Any],
    audit_stage: str,
    *,
    allow_dirty: bool = False,
    pinned_head_full: str = "",
    strict_pinned_head: bool = False,
) -> dict[str, Any] | None:
    """Invoke audit_commits.py bound to manifest base_commit..pinned_head_full. Fail closed on unreadable HEAD/diff."""
    mode = (audit_stage or "auto").strip().lower()
    if mode == "none":
        return None
    base = str(manifest.get("base_commit_full") or manifest.get("base_commit") or "").strip()
    cur_full = pinned_head_full.strip() if (strict_pinned_head or pinned_head_full) else git_head_full(repo)
    expects_git = bool(base and base != "NO_GIT")
    if expects_git and not cur_full:
        return {
            "ok": False,
            "error": f"Unable to resolve git HEAD during signoff audit (base={base!r}, stage={mode})",
        }
    if not base or base == "NO_GIT" or not cur_full:
        if mode in ("full", "cui"):
            return {
                "ok": False,
                "error": f"Explicit --audit-stage {mode} requires valid git base_commit and HEAD (base={base!r}, head={cur_full!r})",
            }
        # Invariant (#8): if the directory became a Git repo AFTER `loopctl init` (base=NO_GIT, cur_full!=empty),
        # NEVER auto-skip commit/report auditing silently!
        if mode == "auto" and cur_full:
            return {
                "ok": False,
                "error": (
                    f"Run lacks a valid git base_commit ({base!r}) while repo now has git HEAD ({cur_full[:12]}); "
                    "refusing to auto-skip commit/report audit (set a valid base_commit, run audit_commits.py, or pass --audit-stage none)"
                ),
                "audited_head_full": cur_full,
            }
        return None

    rc_bf, base_resolved, err_bf = run_git(repo, ["rev-parse", "--verify", f"{base}^{{commit}}"])
    if rc_bf != 0 or not base_resolved.strip():
        return {"ok": False, "error": f"Unable to resolve base commit {base!r}: {err_bf}", "audited_head_full": cur_full}
    base_full_resolved = base_resolved.strip()
    if not is_git_ancestor(repo, base_full_resolved, cur_full):
        return {
            "ok": False,
            "error": f"当前 HEAD ({cur_full[:12]}) 不包含 run 基线提交 ({base_full_resolved[:12]})，拒绝空范围审计放行",
            "audited_head_full": cur_full,
        }
    rc_cnt, cnt_out, err_cnt = run_git(repo, ["rev-list", "--count", f"{base_full_resolved}..{cur_full}"])
    if rc_cnt != 0:
        return {
            "ok": False,
            "error": f"git rev-list --count {base_full_resolved[:12]}..{cur_full[:12]} failed (rc={rc_cnt}): {err_cnt}",
            "audited_head_full": cur_full,
        }

    allow_empty_range = False
    if mode == "auto":
        # Invariant (#5/#8/#10): NEVER skip `audit_commits.py` in a real Git repo under default `auto` mode,
        # AND ONLY enable `--allow-empty-range` when `cur_full == base_full_resolved` (NEVER on rewind!).
        if cur_full == base_full_resolved:
            allow_empty_range = True
        stage_arg = "full"
    else:
        stage_arg = mode

    audit_script = Path(__file__).resolve().parent / "audit_commits.py"
    if not audit_script.exists():
        return {"ok": False, "error": f"audit_commits.py not found at {audit_script}"}
    cmd = [
        sys.executable,
        "-B",
        str(audit_script),
        "--repo",
        str(repo),
        "--base",
        base_full_resolved,
        "--head",
        cur_full,
        "--stage",
        stage_arg,
        "--json",
    ]
    if allow_empty_range:
        cmd.append("--allow-empty-range")
    if allow_dirty:
        cmd.append("--skip-worktree-check")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    try:
        parsed = json.loads(proc.stdout)
        if isinstance(parsed, dict):
            parsed["audited_head_full"] = str(parsed.get("audited_head_full") or cur_full)
            return parsed
    except json.JSONDecodeError:
        pass
    return {"ok": proc.returncode == 0, "error": (proc.stderr or proc.stdout).strip(), "audited_head_full": cur_full}


def cmd_record(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    body = read_prompt_or_body(args.body, args.body_file)
    phase = args.phase
    terminal_reason: str | None = None
    extra: dict[str, Any] = {}

    if args.event != "signoff" and phase and phase.strip().upper() == "DONE":
        raise ValueError("Cannot bypass signoff gate via `--phase DONE`; use `--event signoff`")
    if args.verdict == "PASS" and args.event != "verifier_audit":
        raise ValueError("Cannot set `--verdict PASS` outside `--event verifier_audit`")

    if args.event == "signoff":
        skip_ux = bool(getattr(args, "skip_ux", False))
        allow_dirty = bool(getattr(args, "allow_dirty", False))
        allow_squashed = bool(getattr(args, "allow_squashed", False))
        audit_stage = str(getattr(args, "audit_stage", "auto") or "auto")
        force = bool(getattr(args, "force", False))

        pre_manifest = load_manifest(run_dir)
        expects_git_signoff = bool(
            str(pre_manifest.get("base_commit") or "").strip() not in ("", "NO_GIT")
            or bool(str(pre_manifest.get("base_commit_full") or "").strip())
            or (repo / ".git").exists()
            or resolve_git_common_dir(repo) is not None
        )
        # Invariant (#12): pin a single immutable 40-char HEAD SHA upfront; if initial pin fails in a git repo,
        # abort immediately rather than letting downstream audit/gate/commit independently re-read drifting HEADs!
        pinned_head_full = git_head_full(repo)
        if expects_git_signoff and not pinned_head_full and not force:
            err_payload = {
                "ok": False,
                "reason": "unreadable_git_head",
                "blockers": ["结项初始固定 git HEAD 失败或超时，拒绝继续审计或写入 DONE，请重试 signoff"],
            }
            if args.json:
                print(json.dumps(err_payload, ensure_ascii=False, indent=2))
            else:
                print("[signoff 拦截] 无法固定主仓库当前 git HEAD，请重试 signoff", file=sys.stderr)
            return 2

        audit_res = _run_signoff_audit(
            repo,
            pre_manifest,
            audit_stage,
            allow_dirty=allow_dirty,
            pinned_head_full=pinned_head_full,
            strict_pinned_head=expects_git_signoff,
        )

        with _writers_lock(repo, repo):
            with _manifest_lock(run_dir):
                manifest = load_manifest(run_dir)
                events = load_events(run_dir)
                post_head_full = git_head_full(repo)
                head_moved = bool(pinned_head_full and post_head_full != pinned_head_full)
                if head_moved:
                    audit_res = {
                        "ok": False,
                        "error": f"HEAD moved during signoff ({pinned_head_full[:12]} -> {post_head_full[:12]}); re-run signoff",
                        "audited_head_full": pinned_head_full,
                    }
                ok_gate, blockers, gate_details = _evaluate_signoff_gate(
                    manifest,
                    events,
                    repo=repo,
                    run_dir=run_dir,
                    skip_ux=skip_ux,
                    allow_dirty=allow_dirty,
                    allow_squashed=allow_squashed,
                    audit_result=audit_res,
                    pinned_head_full=pinned_head_full,
                    strict_pinned_head=expects_git_signoff,
                )
                if head_moved and not any("HEAD moved during signoff" in b for b in blockers):
                    blockers.append(
                        f"结项审计期间主仓库 HEAD 发生变更 ({pinned_head_full[:12]} -> {post_head_full[:12]})，拒绝写入 DONE"
                    )
                    ok_gate = False
                if not ok_gate and not force:
                    err_payload = {
                        "ok": False,
                        "reason": "signoff_gate_failed",
                        "blockers": blockers,
                        "details": gate_details,
                    }
                    if args.json:
                        print(json.dumps(err_payload, ensure_ascii=False, indent=2))
                    else:
                        print("[signoff 拦截] 尚不满足闭环结束条件：")
                        for b in blockers:
                            print(f"  - {b}")
                    return 2
                phase = phase or "DONE"
                terminal_reason = "completed" if ok_gate else "forced_signoff"
                exit_reason_code = "COMPLETED" if ok_gate else "FORCED_SIGNOFF"
                extra["exit_reason_code"] = exit_reason_code
                ep_mod.ensure_exit_policy(manifest)["exit_reason_code"] = exit_reason_code
                save_manifest(run_dir, manifest)
                if skip_ux:
                    extra["ux_skipped"] = True
                if allow_squashed:
                    extra["worktree_squashed_accepted"] = True
                if audit_res is not None:
                    extra["audit_passed"] = bool(audit_res.get("ok"))
                    extra["audited_head_full"] = str(audit_res.get("audited_head_full") or pinned_head_full)
                else:
                    extra["audit_skipped"] = True
                if pinned_head_full:
                    extra["signed_off_head_full"] = pinned_head_full
                if force and not ok_gate:
                    extra["forced_signoff"] = True
                    extra["bypassed_blockers"] = blockers
                try:
                    entry = append_event(
                        repo,
                        run_dir,
                        role=args.role,
                        event=args.event,
                        summary=args.summary,
                        body=body,
                        phase=phase,
                        verdict=args.verdict,
                        terminal_reason=terminal_reason,
                        commits=args.commits,
                        extra=extra or None,
                        force_phase=True,
                        pinned_head_full=pinned_head_full,
                        expected_live_head_full="" if force else pinned_head_full,
                    )
                except RuntimeError as exc:
                    err_payload = {
                        "ok": False,
                        "reason": "signoff_head_moved_during_commit",
                        "blockers": [str(exc)],
                        "details": gate_details,
                    }
                    if args.json:
                        print(json.dumps(err_payload, ensure_ascii=False, indent=2))
                    else:
                        print(f"[signoff 拦截] {exc}", file=sys.stderr)
                    return 2
        if args.json:
            print(json.dumps({"ok": True, "event": entry}, ensure_ascii=False, indent=2))
        else:
            print(f"[{entry['role']}] {entry['event']} -> {entry['dialogue_md']}")
        return 0

    if args.event == "abort":
        stop_workers = not bool(getattr(args, "no_stop_workers", False))
        stopped_jobs: list[str] = []
        failed_stops: list[dict[str, Any]] = []
        if stop_workers:
            with _manifest_lock(run_dir):
                manifest = load_manifest(run_dir)
                manifest["phase"] = "ABORTING"
                manifest["terminal_reason"] = pf.redact_secret_like_strings(args.summary)
                save_manifest(run_dir, manifest)

            already_handled: set[str] = set()
            for _pass in range(2):
                with _manifest_lock(run_dir):
                    cur_m = load_manifest(run_dir)
                    all_write_jobs = [
                        dict(j)
                        for j in (cur_m.get("jobs") or [])
                        if isinstance(j, dict)
                        and j.get("mode", "write") == "write"
                        and str(j.get("job_id") or "") not in already_handled
                        and str(j.get("status") or "") not in ("FAILOVER_SWITCHED", "CANCELLED")
                    ]
                active_writers = [
                    j
                    for j in all_write_jobs
                    if str(j.get("status") or "") not in TERMINAL_JOB_STATUSES
                    or _probe_job_liveness(j, repo=repo)[0] != "STOPPED"
                ]
                if not active_writers:
                    break
                # Stop jobs with an explicit verified Claude bg_id BEFORE legacy SID-only jobs on the same session!
                active_writers.sort(key=lambda wj: (0 if _verified_claude_bg_id(wj) else 1))
                saw_starting = False
                for wj in active_writers:
                    jid = str(wj.get("job_id") or "")
                    if str(wj.get("status") or "").upper() == "STARTING":
                        saw_starting = True
                    ok_s, detail_s = _request_cancel_and_stop_job(repo, run_dir, jid, wait_launcher_sec=2.0)
                    already_handled.add(jid)
                    if ok_s:
                        stopped_jobs.append(jid)
                    else:
                        failed_stops.append({"job_id": jid, "error": detail_s or "failed to stop writer"})
                if not saw_starting:
                    break

            with _manifest_lock(run_dir):
                render_dialogue(repo, run_dir)
                if failed_stops:
                    extra["stopped_jobs"] = stopped_jobs
                    extra["failed_stops"] = failed_stops
                    entry = append_event(
                        repo,
                        run_dir,
                        role=args.role,
                        event="abort",
                        summary=f"中止部分失败：{args.summary}",
                        body=body or json.dumps({"stopped_jobs": stopped_jobs, "failed_stops": failed_stops}, ensure_ascii=False, indent=2),
                        phase="ABORT_FAILED",
                        terminal_reason=f"abort_failed: {', '.join(x['job_id'] for x in failed_stops)}",
                        extra=extra,
                        force_phase=True,
                    )
                    if args.json:
                        print(json.dumps({"ok": False, "reason": "abort_stop_failed", "stopped_jobs": stopped_jobs, "failed_stops": failed_stops, "event": entry}, ensure_ascii=False, indent=2))
                    else:
                        print(f"[abort:FAILED] 无法确认停止任务: {failed_stops}", file=sys.stderr)
                    return 1
            extra["stopped_jobs"] = stopped_jobs
        phase = phase or "ABORTED"
        terminal_reason = args.summary
        extra["exit_reason_code"] = "USER_ABORTED"
        with _manifest_lock(run_dir):
            m_ab = load_manifest(run_dir)
            ep_mod.ensure_exit_policy(m_ab)["exit_reason_code"] = "USER_ABORTED"
            save_manifest(run_dir, m_ab)
    elif args.event == "escalate":
        phase = phase or "ESCALATED"
        terminal_reason = args.summary
        erc = str(getattr(args, "exit_reason_code", "") or "").strip() or "MANUAL_ESCALATION"
        extra["exit_reason_code"] = erc
        with _manifest_lock(run_dir):
            m_esc = load_manifest(run_dir)
            ep_esc = ep_mod.ensure_exit_policy(m_esc)
            ep_esc["exit_reason_code"] = erc
            esc_ctx = ep_mod.build_escalation_context(
                m_esc,
                exit_reason_code=erc,
                summary=args.summary,
                last_error=body or args.summary,
            )
            ep_esc["escalation_context"] = esc_ctx
            extra["escalation_context"] = esc_ctx
            save_manifest(run_dir, m_esc)

    exit_decision_info: dict[str, Any] | None = None
    if args.event == "verifier_audit" and args.verdict in ("PASS", "NEEDS_FIX"):
        with _manifest_lock(run_dir):
            m_va = load_manifest(run_dir)
            if args.verdict == "PASS":
                sup = ep_mod.apply_superseding_event(m_va, "verifier_pass")
                extra["superseded_categories"] = sup.get("cleared_categories", [])
                extra["circuit_state"] = sup.get("circuit_state", "")
            else:
                fp_arg = str(getattr(args, "error_fingerprint", "") or "").strip()
                cat_arg = str(getattr(args, "category", "") or "").strip() or "verifier_needs_fix"
                rx = ep_mod.record_reaction(
                    m_va,
                    category=cat_arg,
                    summary=args.summary,
                    error_text=body or args.summary,
                    scope="verifier_audit",
                    fingerprint=fp_arg,
                )
                extra["reaction"] = rx
                exit_decision_info = ep_mod.evaluate_exit_policy(run_dir, m_va, cur_head_full=git_head_full(repo))
            save_manifest(run_dir, m_va)

    entry = append_event(
        repo,
        run_dir,
        role=args.role,
        event=args.event,
        summary=args.summary,
        body=body,
        phase=phase,
        verdict=args.verdict,
        terminal_reason=terminal_reason,
        commits=args.commits,
        extra=extra or None,
        force_phase=(args.event == "abort"),
    )
    if args.json:
        out_rec: dict[str, Any] = {"ok": True, "event": entry}
        if exit_decision_info is not None:
            out_rec["exit_decision"] = exit_decision_info
        print(json.dumps(out_rec, ensure_ascii=False, indent=2))
    else:
        print(f"[{entry['role']}] {entry['event']} -> {entry['dialogue_md']}")
    return 0


def _persist_starting_slot_updates(
    run_dir: Path,
    *,
    job_id: str,
    spawn_token: str,
    updates: dict[str, Any],
) -> None:
    """Persist known session/anchor metadata onto an active STARTING slot BEFORE invoking an RPC client."""
    if not updates:
        return
    with _manifest_lock(run_dir):
        m = load_manifest(run_dir)
        changed = False
        for j in m.get("jobs") or []:
            if (
                isinstance(j, dict)
                and j.get("job_id") == job_id
                and (not spawn_token or str(j.get("spawn_token") or "") == spawn_token)
                and str(j.get("status") or "") == "STARTING"
            ):
                for k, v in updates.items():
                    if v not in (None, ""):
                        j[k] = v
                changed = True
                break
        if changed:
            save_manifest(run_dir, m)


def _is_signal_terminated_rc(rc: int | None) -> bool:
    """Return True if a subprocess exit status indicates termination by signal (negative POSIX signal or 128+sig)."""
    return isinstance(rc, int) and (rc < 0 or (128 < rc <= 192))


def cmd_dispatch_cc(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    ok_guard, guard_rc = _enforce_dispatch_loop_guards(
        repo,
        run_dir,
        manifest,
        from_role="agy",
        is_rework=False,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    if not ok_guard:
        return int(guard_rc or 2)

    prompt_text = read_prompt_or_body(args.prompt, args.prompt_file)
    if not prompt_text.strip():
        print(json.dumps({"ok": False, "error": "empty prompt"}, ensure_ascii=False), file=sys.stderr)
        return 1

    use_ultracode = (
        args.ultracode
        if args.ultracode is not None
        else manifest.get("complexity", "complex") == "complex"
    )
    prompt_text = apply_ultracode_prefix(prompt_text, use_ultracode)
    job_id = f"claude-dispatch-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    session_name = args.name or f"AGY-Loop: {manifest.get('slug')} [{job_id[-4:]}]"
    prompt_file = run_dir / "LAUNCH-PROMPT.md"

    if args.dry_run:
        out = {
            "ok": True,
            "dispatched": False,
            "dry_run": True,
            "ultracode": use_ultracode,
            "prompt_file": str(prompt_file),
            "session_name": session_name,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    binary = claude_bin()
    if not binary:
        print(json.dumps({"ok": False, "error": "claude CLI not found"}, ensure_ascii=False), file=sys.stderr)
        return 1

    agents_checked = query_claude_agents_checked(repo)
    pre_claude_snapshot_ok = bool(agents_checked[0])
    pre_existing_ids = {str(a.get("id") or "") for a in agents_checked[1] if a.get("id")}
    ok_claim, claim_conflicts, spawn_token = _acquire_workdir_writer_claim(
        repo,
        repo,
        run_id=str(manifest.get("run_id") or run_dir.name),
        job_id=job_id,
        harness="claude",
        backend="claude_bg",
        session_name=session_name,
        claude_agents_checked=agents_checked,
        force=bool(args.force),
    )
    if not ok_claim:
        payload = {"ok": False, "dispatched": False, "reason": "busy_session_exists", "busy_sessions": claim_conflicts}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 2

    ok_res, res_rc, _, res_err = _reserve_dispatch_slot(
        repo,
        run_dir,
        job_id=job_id,
        harness="claude",
        workdir=repo,
        branch=resolve_worktree_branch(repo),
        spawn_token=spawn_token,
        from_role="agy",
        is_rework=False,
        force=bool(args.force),
        label="dispatch-cc",
        session_name=session_name,
        backend="claude_bg",
    )
    if not ok_res:
        _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
        print(json.dumps(res_err, ensure_ascii=False, indent=2))
        return int(res_rc or 2)

    launched_meta: dict[str, Any] | None = None
    try:
        if _is_dispatch_slot_cancelled(run_dir, job_id=job_id, spawn_token=spawn_token, force=bool(args.force)):
            _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, final_status="CANCELLED")
            _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
            print(json.dumps({"ok": False, "dispatched": False, "reason": "run_aborted_during_spawn", "job_id": job_id}, ensure_ascii=False, indent=2))
            return 2
        dispatch_ts = round(time.time(), 3)
        argv = [binary, "--bg", "-n", session_name]
        if prompt_text.startswith("-"):
            argv.append("--")
        argv.append(prompt_text)
        pre_exec_failed = False
        try:
            proc = subprocess.run(
                argv,
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except OSError:
            pre_exec_failed = True
            raise
        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()
        if _is_signal_terminated_rc(proc.returncode):
            raise RuntimeError(
                f"claude --bg terminated by signal (rc={proc.returncode}); launch outcome uncertain"
            )
        if proc.returncode != 0:
            _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token)
            _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
            out = {
                "ok": False,
                "dispatched": False,
                "returncode": proc.returncode,
                "stdout": pf.redact_secret_like_strings(stdout),
                "stderr": pf.redact_secret_like_strings(stderr),
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 1

        bg_id, parsed_sid_d = _parse_claude_bg_launch_stdout(stdout)
        launched_meta = {
            "job_id": job_id,
            "harness": "claude",
            "backend": "claude_bg",
            "mode": "write",
            "workdir": str(repo),
            "bg_id": bg_id,
            "attach_bg_id": bg_id,
            "session_id": parsed_sid_d,
            "name": session_name,
            "spawn_token": spawn_token,
            "launch_identity_unverified": not bool(bg_id),
        }
        _atomic_write_text(prompt_file, prompt_text)
        time.sleep(1.5)
        _, agents, _ = query_claude_agents_checked(repo)
        matched = next((a for a in agents if bg_id and a.get("id") == bg_id), None)
        sid = (matched.get("sessionId") if matched else "") or parsed_sid_d
        matched_bg = (matched.get("id") if matched else "") or bg_id
        # Invariant (#6): NEVER report launch success with no usable bg_id/session_id handle (and NEVER guess
        # ownership from a non-unique user-supplied `--name`)!
        if not matched_bg and not sid:
            launched_meta = None
            raise RuntimeError(
                "claude --bg exited 0 without parseable bg_id; refusing to claim unverified agent or report handle-less success"
            )
        matched_name = (matched.get("name") if matched else "") or session_name
        matched_kind = (matched.get("kind") if matched else "") or "background"
        launched_meta["bg_id"] = matched_bg
        launched_meta["attach_bg_id"] = matched_bg
        launched_meta["session_id"] = sid
        launched_meta["launch_identity_unverified"] = not bool(matched_bg)
        jsonl = find_cc_jsonl(repo, sid or matched_bg) if (sid or matched_bg) else None

        _update_workdir_writer_claim(
            repo,
            repo,
            job_id=job_id,
            spawn_token=spawn_token,
            state="RUNNING" if matched_bg else "STARTING",
            bg_id=matched_bg,
            session_id=sid if matched_bg else "",
            launch_identity_unverified=not bool(matched_bg),
        )
        job_meta = {
            "job_id": job_id,
            "wave": "",
            "label": "dispatch-cc",
            "harness": "claude",
            "backend": "claude_bg",
            "role_name": "executor",
            "mode": "write",
            "workdir": str(repo),
            "branch": resolve_worktree_branch(repo),
            "sandbox": "workspace-write",
            "pid": 0,
            "bg_id": matched_bg,
            "attach_bg_id": matched_bg,
            "session_id": sid,
            "name": matched_name,
            "kind": matched_kind,
            "spawn_token": spawn_token,
            "dispatch_ts": dispatch_ts,
            "launch_identity_unverified": not bool(matched_bg),
            "stdout_jsonl": str(jsonl) if jsonl else "",
            "prompt_file": str(prompt_file),
            "status": "RUNNING",
            "started_at": now_iso(),
        }
        launched_meta = job_meta
        committed, updated_manifest = _commit_started_job(
            repo,
            run_dir,
            job_meta,
            harness="claude",
            spawn_token=spawn_token,
            session_id=sid,
            bg_id=matched_bg,
            name=matched_name,
            kind=matched_kind,
            log_path=str(jsonl) if jsonl else "",
            dispatch_ts=dispatch_ts,
            force=bool(args.force),
        )
        if not committed:
            stop_ok, _, stop_err = _stop_job_worker_checked(job_meta, "claude", repo, sid)
            if stop_ok:
                _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, final_status="STOPPED", job_updates=job_meta)
                _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
            else:
                _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, final_status="STOP_FAILED", job_updates=job_meta)
            print(
                json.dumps(
                    {
                        "ok": False,
                        "dispatched": False,
                        "reason": "run_aborted_during_spawn" if stop_ok else "run_aborted_during_spawn_stop_unconfirmed",
                        "stopped_ok": stop_ok,
                        "stop_error": stop_err,
                        "job_id": job_id,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        dispatch_verdict = "PENDING" if updated_manifest.get("verdict") == "PASS" else None
        append_event(
            repo,
            run_dir,
            role="agy",
            event="handoff_to_cc",
            summary=f"向 Claude Code 派发执行任务（会话名：{session_name}，ultracode={use_ultracode}）",
            body=prompt_text,
            phase="CC_EXECUTING",
            verdict=dispatch_verdict,
            extra={"job_id": job_id, "workdir": str(repo)},
            force_phase=bool(args.force),
        )
        out = {
            "ok": True,
            "dispatched": True,
            "job_id": job_id,
            "ultracode": use_ultracode,
            "bg_id": updated_manifest.get("cc_bg_id") or bg_id,
            "session_id": updated_manifest.get("cc_session_id"),
            "session_name": session_name,
            "commands": format_cc_commands(updated_manifest),
            "prompt_file": str(prompt_file),
            "dialogue_md": str(run_dir / DIALOGUE_FILE),
            "raw_stdout": pf.redact_secret_like_strings(stdout),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except BaseException:
        with _SyncSignalGuard():
            if launched_meta is not None:
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOP_FAILED", job_updates=launched_meta,
                )
                stop_ok_ex, _, _ = _stop_job_worker_checked(launched_meta, "claude", repo, str(launched_meta.get("session_id") or ""))
            elif locals().get("pre_exec_failed"):
                # Known pre-exec OS error (e.g. E2BIG / ENOENT): claude binary never started!
                stop_ok_ex = True
            else:
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOP_FAILED",
                )
                stop_ok_ex, _ = _mark_slot_cancel_and_verify_uncertain_launch(
                    repo, run_dir, repo, job_id=job_id, spawn_token=spawn_token,
                    harness="claude", backend="claude_bg", session_name=session_name,
                    pre_existing_claude_ids=pre_existing_ids,
                    pre_claude_snapshot_ok=pre_claude_snapshot_ok,
                )
            if stop_ok_ex:
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOPPED" if launched_meta else "CANCELLED",
                    job_updates=launched_meta,
                )
                _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
        raise


def cmd_send_cc(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    is_rework = args.event == "rework_to_cc"
    ok_guard, guard_rc = _enforce_dispatch_loop_guards(
        repo,
        run_dir,
        manifest,
        from_role="agy",
        is_rework=is_rework,
        force=bool(getattr(args, "force", False)),
        dry_run=bool(args.dry_run),
    )
    if not ok_guard:
        return int(guard_rc or 2)

    prompt_text = read_prompt_or_body(args.prompt, args.prompt_file)
    if not prompt_text.strip():
        print(json.dumps({"ok": False, "error": "empty prompt"}, ensure_ascii=False), file=sys.stderr)
        return 1

    default_ultra = (
        manifest.get("complexity", "complex") == "complex"
        if args.event == "handoff_to_cc"
        else False
    )
    use_ultracode = args.ultracode if args.ultracode is not None else default_ultra
    prompt_text = apply_ultracode_prefix(prompt_text, use_ultracode)

    round_num = int(manifest.get("round", 0)) + (1 if is_rework else 0)
    prompt_file = run_dir / f"ROUND-{round_num}-PROMPT.md"
    sid = args.session_id or manifest.get("cc_session_id") or ""
    if sid and _is_consult_session_id(run_dir, manifest, sid):
        print(
            json.dumps(
                {
                    "ok": False,
                    "sent": False,
                    "reason": "consult_session_write_forbidden",
                    "session_id": sid,
                    "hint": "该会话来自只读咨询（consult / cross_feedback），禁止向其发送写入或返工指令；请改用写入会话 ID 或重新 delegate。",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    send_verdict = "NEEDS_FIX" if is_rework else ("PENDING" if manifest.get("verdict") == "PASS" else None)

    if args.dry_run:
        out = {
            "ok": True,
            "sent": False,
            "dry_run": True,
            "ultracode": use_ultracode,
            "session_id": sid,
            "round": round_num,
            "prompt_file": str(prompt_file),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    agents_checked = query_claude_agents_checked(repo)
    agents = agents_checked[1] if agents_checked[0] else []
    matched = next((a for a in agents if sid and a.get("sessionId") == sid), None)

    if matched and _is_claude_agent_active(matched):
        out = {
            "ok": True,
            "sent": False,
            "reason": "session_busy",
            "ultracode": use_ultracode,
            "session_id": sid,
            "prompt_file": str(prompt_file),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if matched and matched.get("kind") == "interactive":
        if args.cmux_target and os.environ.get("CMUX_SURFACE_ID"):
            cmux_bin = "/Applications/cmux.app/Contents/Resources/bin/cmux"
            cmux_job_id = f"claude-cmux-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
            ok_cl_cmux, cmux_conflicts, cmux_tok = _acquire_workdir_writer_claim(
                repo,
                repo,
                run_id=str(manifest.get("run_id") or run_dir.name),
                job_id=cmux_job_id,
                harness="claude",
                backend="cmux",
                claude_agents_checked=agents_checked,
                force=bool(getattr(args, "force", False)),
            )
            if not ok_cl_cmux:
                print(json.dumps({"ok": False, "sent": False, "reason": "active_writer_conflict", "conflicts": cmux_conflicts}, ensure_ascii=False, indent=2))
                return 2
            ok_res_c, res_rc_c, round_num, res_err_c = _reserve_dispatch_slot(
                repo,
                run_dir,
                job_id=cmux_job_id,
                harness="claude",
                workdir=repo,
                branch=resolve_worktree_branch(repo),
                spawn_token=cmux_tok,
                from_role="agy",
                is_rework=is_rework,
                force=bool(getattr(args, "force", False)),
                label=f"cmux-round-{round_num}",
                backend="cmux",
            )
            if not ok_res_c:
                _release_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok)
                print(json.dumps(res_err_c, ensure_ascii=False, indent=2))
                return int(res_rc_c or 2)
            prompt_file = run_dir / f"ROUND-{round_num}-PROMPT.md"
            cmux_launch_attempted = False
            cmux_meta_partial: dict[str, Any] = {
                "job_id": cmux_job_id,
                "harness": "claude",
                "backend": "cmux",
                "mode": "write",
                "workdir": str(repo),
                "session_id": sid,
                "spawn_token": cmux_tok,
            }
            try:
                if _is_dispatch_slot_cancelled(run_dir, job_id=cmux_job_id, spawn_token=cmux_tok, force=bool(getattr(args, "force", False))):
                    _cancel_reserved_dispatch_slot(repo, run_dir, job_id=cmux_job_id, spawn_token=cmux_tok, rollback_round=is_rework, final_status="CANCELLED")
                    _release_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok)
                    print(json.dumps({"ok": False, "sent": False, "reason": "run_aborted_during_spawn", "job_id": cmux_job_id}, ensure_ascii=False, indent=2))
                    return 2
                cmux_base_log_path, cmux_base_log_off = _extract_job_log_offset("claude", repo, sid, None)
                dispatch_ts = round(time.time(), 3)
                # Invariant (#1/#2): persist `session_id` + transcript baseline + `dispatch_ts` onto BOTH the
                # writer claim and STARTING manifest slot BEFORE invoking `cmux`, so even a timeout + secondary
                # Ctrl-C or SIGKILL NEVER leaves an unindexed STARTING slot missing `session_id`!
                cmux_meta_partial["dispatch_ts"] = dispatch_ts
                cmux_meta_partial["baseline_log_path"] = cmux_base_log_path
                cmux_meta_partial["baseline_log_offset"] = cmux_base_log_off
                if sid:
                    _update_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok, state="STARTING", session_id=sid)
                _persist_starting_slot_updates(
                    run_dir,
                    job_id=cmux_job_id,
                    spawn_token=cmux_tok,
                    updates={
                        "session_id": sid,
                        "dispatch_ts": dispatch_ts,
                        "baseline_log_path": cmux_base_log_path,
                        "baseline_log_offset": cmux_base_log_off,
                    },
                )
                cmux_launch_attempted = True
                try:
                    proc = subprocess.run(
                        [cmux_bin, "agent", "message", args.cmux_target, "--from", "AGY-Verifier", prompt_text],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                except OSError:
                    # Pre-exec OSError (e.g. E2BIG/ENOENT): cmux never executed; safe to roll back slot, round, and claim.
                    cmux_launch_attempted = False
                    raise
                if proc.returncode == 0:
                    _atomic_write_text(prompt_file, prompt_text)
                    _update_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok, state="RUNNING", session_id=sid)
                    cmux_meta = {
                        "job_id": cmux_job_id,
                        "wave": "",
                        "label": f"cmux-round-{round_num}",
                        "harness": "claude",
                        "backend": "cmux",
                        "role_name": "executor",
                        "mode": "write",
                        "workdir": str(repo),
                        "branch": resolve_worktree_branch(repo),
                        "sandbox": "workspace-write",
                        "pid": 0,
                        "session_id": sid,
                        "spawn_token": cmux_tok,
                        "dispatch_ts": dispatch_ts,
                        "baseline_log_path": cmux_base_log_path,
                        "baseline_log_offset": cmux_base_log_off,
                        "prompt_file": str(prompt_file),
                        "status": "RUNNING",
                        "started_at": now_iso(),
                    }
                    cmux_meta_partial = cmux_meta
                    committed, _ = _commit_started_job(
                        repo, run_dir, cmux_meta, harness="claude", spawn_token=cmux_tok,
                        session_id=sid, dispatch_ts=dispatch_ts, force=bool(getattr(args, "force", False)),
                    )
                    if not committed:
                        # Interactive cmux message was ALREADY sent! NEVER blindly release writer claim while
                        # interactive session may be executing writes!
                        stop_ok, _, stop_err = _stop_job_worker_checked(cmux_meta, "claude", repo, sid)
                        if stop_ok:
                            _cancel_reserved_dispatch_slot(repo, run_dir, job_id=cmux_job_id, spawn_token=cmux_tok, final_status="STOPPED", job_updates=cmux_meta)
                            _release_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok)
                        else:
                            _cancel_reserved_dispatch_slot(repo, run_dir, job_id=cmux_job_id, spawn_token=cmux_tok, final_status="STOP_FAILED", job_updates=cmux_meta)
                        print(
                            json.dumps(
                                {
                                    "ok": False,
                                    "sent": False,
                                    "reason": "run_aborted_during_spawn" if stop_ok else "run_aborted_during_spawn_stop_unconfirmed",
                                    "stopped_ok": stop_ok,
                                    "stop_error": stop_err,
                                    "job_id": cmux_job_id,
                                },
                                ensure_ascii=False,
                                indent=2,
                            )
                        )
                        return 2
                    append_event(
                        repo,
                        run_dir,
                        role="agy",
                        event=args.event,
                        summary=args.summary or f"第 {round_num} 轮指令发送给 Claude Code",
                        body=prompt_text,
                        phase="CC_EXECUTING",
                        verdict=send_verdict,
                        terminal_reason="",
                        extra={"job_id": cmux_job_id, "round": round_num},
                        skip_round_increment=is_rework,
                        force_phase=bool(getattr(args, "force", False)),
                    )
                    print(json.dumps({"ok": True, "sent": True, "job_id": cmux_job_id, "delivery_mode": "cmux_agent_message", "ultracode": use_ultracode, "session_id": sid, "prompt_file": str(prompt_file)}, ensure_ascii=False, indent=2))
                    return 0
                if _is_signal_terminated_rc(proc.returncode):
                    # Invariant (#4): signal-terminated cmux client (e.g. -15 SIGTERM / -9 SIGKILL) may have
                    # ALREADY enqueued the message before dying! NEVER mark CANCELLED, release writer lock, or
                    # emit manual paste instructions — retain job, transcript baseline, and writer claim!
                    with _SyncSignalGuard():
                        # Persist STOP_FAILED + anchors FIRST before interruptible stop probe
                        _cancel_reserved_dispatch_slot(
                            repo,
                            run_dir,
                            job_id=cmux_job_id,
                            spawn_token=cmux_tok,
                            rollback_round=False,
                            final_status="STOP_FAILED",
                            job_updates=cmux_meta_partial,
                        )
                        stop_ok_sig, _, stop_err_sig = _stop_job_worker_checked(cmux_meta_partial, "claude", repo, sid)
                        if stop_ok_sig:
                            _cancel_reserved_dispatch_slot(
                                repo,
                                run_dir,
                                job_id=cmux_job_id,
                                spawn_token=cmux_tok,
                                rollback_round=False,
                                final_status="STOPPED",
                                job_updates=cmux_meta_partial,
                            )
                            _release_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok)
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "sent": False,
                                "delivery_mode": "cmux_agent_message",
                                "reason": "cmux_send_uncertain_signal",
                                "returncode": proc.returncode,
                                "stopped_ok": stop_ok_sig,
                                "stop_error": stop_err_sig,
                                "job_id": cmux_job_id,
                                "session_id": sid,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return 1
                _cancel_reserved_dispatch_slot(repo, run_dir, job_id=cmux_job_id, spawn_token=cmux_tok, rollback_round=is_rework, final_status="CANCELLED")
                _release_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok)
            except BaseException:
                with _SyncSignalGuard():
                    if not cmux_launch_attempted:
                        _cancel_reserved_dispatch_slot(
                            repo, run_dir, job_id=cmux_job_id, spawn_token=cmux_tok,
                            rollback_round=is_rework, final_status="CANCELLED",
                        )
                        _release_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok)
                    else:
                        # Invariant (#2): persist STOP_FAILED + session_id/anchors FIRST under _SyncSignalGuard
                        # before interruptible stop verification; only upgrade to STOPPED + release claim if stop succeeds!
                        _cancel_reserved_dispatch_slot(
                            repo, run_dir, job_id=cmux_job_id, spawn_token=cmux_tok,
                            rollback_round=False,
                            final_status="STOP_FAILED",
                            job_updates=cmux_meta_partial,
                        )
                        stop_ok_cx, _, _ = _stop_job_worker_checked(cmux_meta_partial, "claude", repo, sid)
                        if stop_ok_cx:
                            _cancel_reserved_dispatch_slot(
                                repo, run_dir, job_id=cmux_job_id, spawn_token=cmux_tok,
                                rollback_round=False,
                                final_status="STOPPED",
                                job_updates=cmux_meta_partial,
                            )
                            _release_workdir_writer_claim(repo, repo, job_id=cmux_job_id, spawn_token=cmux_tok)
                raise
        _atomic_write_text(prompt_file, prompt_text)
        out = {
            "ok": True,
            "sent": False,
            "delivery_mode": "manual_paste_to_interactive_session",
            "ultracode": use_ultracode,
            "session_id": sid,
            "resume_cmd": f"claude --resume {sid}" if sid else "",
            "prompt_file": str(prompt_file),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if not sid:
        out = {"ok": True, "sent": False, "dry_run": False, "ultracode": use_ultracode, "session_id": sid, "prompt_file": str(prompt_file)}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    binary = claude_bin()
    if not binary:
        print(json.dumps({"ok": False, "error": "claude CLI not found"}, ensure_ascii=False), file=sys.stderr)
        return 1

    job_id = f"claude-send-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    ok_claim, claim_conflicts, spawn_token = _acquire_workdir_writer_claim(
        repo,
        repo,
        run_id=str(manifest.get("run_id") or run_dir.name),
        job_id=job_id,
        harness="claude",
        backend="claude_bg",
        claude_agents_checked=agents_checked,
        force=bool(getattr(args, "force", False)),
    )
    if not ok_claim:
        print(json.dumps({"ok": False, "sent": False, "reason": "active_writer_conflict", "conflicts": claim_conflicts}, ensure_ascii=False, indent=2))
        return 2

    ok_res, res_rc, round_num, res_err = _reserve_dispatch_slot(
        repo,
        run_dir,
        job_id=job_id,
        harness="claude",
        workdir=repo,
        branch=resolve_worktree_branch(repo),
        spawn_token=spawn_token,
        from_role="agy",
        is_rework=is_rework,
        force=bool(getattr(args, "force", False)),
        label=f"round-{round_num}",
        backend="claude_bg",
    )
    if not ok_res:
        _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
        print(json.dumps(res_err, ensure_ascii=False, indent=2))
        return int(res_rc or 2)
    prompt_file = run_dir / f"ROUND-{round_num}-PROMPT.md"

    launched_meta: dict[str, Any] | None = None
    send_meta_base: dict[str, Any] = {"session_id": sid}
    pre_claude_ids_send = {str(a.get("id") or "") for a in agents if a.get("id")}
    try:
        if _is_dispatch_slot_cancelled(run_dir, job_id=job_id, spawn_token=spawn_token, force=bool(getattr(args, "force", False))):
            _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, rollback_round=is_rework, final_status="CANCELLED")
            _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
            print(json.dumps({"ok": False, "sent": False, "reason": "run_aborted_during_spawn", "job_id": job_id}, ensure_ascii=False, indent=2))
            return 2
        send_base_log_path, send_base_log_off = _extract_job_log_offset("claude", repo, sid, None)
        dispatch_ts = round(time.time(), 3)
        send_meta_base = {
            "session_id": sid,
            "dispatch_ts": dispatch_ts,
            "baseline_log_path": send_base_log_path,
            "baseline_log_offset": send_base_log_off,
            "launch_identity_unverified": True,
        }
        # Invariant (#2): for `claude_bg` resume, NEVER write the old resumed `session_id` onto the STARTING
        # writer claim before a fresh `bg_id` is returned; mark claim unverified and persist transcript anchors
        # + `launch_identity_unverified=True` onto the manifest slot!
        _update_workdir_writer_claim(
            repo, repo, job_id=job_id, spawn_token=spawn_token, state="STARTING", launch_identity_unverified=True
        )
        _persist_starting_slot_updates(run_dir, job_id=job_id, spawn_token=spawn_token, updates=send_meta_base)
        argv = [binary, "--bg", "--resume", sid]
        if prompt_text.startswith("-"):
            argv.append("--")
        argv.append(prompt_text)
        pre_exec_failed = False
        try:
            proc = subprocess.run(
                argv,
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except OSError:
            pre_exec_failed = True
            raise
        if _is_signal_terminated_rc(proc.returncode):
            raise RuntimeError(
                f"claude --bg --resume terminated by signal (rc={proc.returncode}); launch outcome uncertain"
            )
        if proc.returncode != 0:
            _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, rollback_round=is_rework)
            _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
            out = {
                "ok": False,
                "sent": False,
                "delivery_mode": "claude_bg_resume",
                "ultracode": use_ultracode,
                "session_id": sid,
                "prompt_file": str(prompt_file),
                "raw_stdout": pf.redact_secret_like_strings(proc.stdout.strip()),
                "raw_stderr": pf.redact_secret_like_strings(proc.stderr.strip()),
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 1

        bg_id, parsed_sid_s = _parse_claude_bg_launch_stdout(proc.stdout.strip())
        if parsed_sid_s and not sid:
            sid = parsed_sid_s
        launched_meta = {
            "job_id": job_id,
            "harness": "claude",
            "backend": "claude_bg",
            "mode": "write",
            "workdir": str(repo),
            "bg_id": bg_id,
            "attach_bg_id": bg_id,
            "session_id": sid,
            "spawn_token": spawn_token,
            "dispatch_ts": dispatch_ts,
            "baseline_log_path": send_base_log_path,
            "baseline_log_offset": send_base_log_off,
            "launch_identity_unverified": not bool(bg_id),
        }
        _atomic_write_text(prompt_file, prompt_text)
        _update_workdir_writer_claim(
            repo,
            repo,
            job_id=job_id,
            spawn_token=spawn_token,
            state="RUNNING" if bg_id else "STARTING",
            bg_id=bg_id,
            session_id=sid if bg_id else "",
            launch_identity_unverified=not bool(bg_id),
        )
        job_meta = {
            "job_id": job_id,
            "wave": "",
            "label": f"round-{round_num}",
            "harness": "claude",
            "backend": "claude_bg",
            "role_name": "executor",
            "mode": "write",
            "workdir": str(repo),
            "branch": resolve_worktree_branch(repo),
            "sandbox": "workspace-write",
            "pid": 0,
            "bg_id": bg_id,
            "attach_bg_id": bg_id,
            "session_id": sid,
            "spawn_token": spawn_token,
            "dispatch_ts": dispatch_ts,
            "baseline_log_path": send_base_log_path,
            "baseline_log_offset": send_base_log_off,
            "launch_identity_unverified": not bool(bg_id),
            "prompt_file": str(prompt_file),
            "status": "RUNNING",
            "started_at": now_iso(),
        }
        launched_meta = job_meta
        committed, _ = _commit_started_job(
            repo,
            run_dir,
            job_meta,
            harness="claude",
            spawn_token=spawn_token,
            session_id=sid,
            bg_id=bg_id,
            dispatch_ts=dispatch_ts,
            force=bool(getattr(args, "force", False)),
        )
        if not committed:
            stop_ok, _, stop_err = _stop_job_worker_checked(job_meta, "claude", repo, sid)
            if stop_ok:
                _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, final_status="STOPPED", job_updates=job_meta)
                _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
            else:
                _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, final_status="STOP_FAILED", job_updates=job_meta)
            print(
                json.dumps(
                    {
                        "ok": False,
                        "sent": False,
                        "reason": "run_aborted_during_spawn" if stop_ok else "run_aborted_during_spawn_stop_unconfirmed",
                        "stopped_ok": stop_ok,
                        "stop_error": stop_err,
                        "job_id": job_id,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        append_event(
            repo,
            run_dir,
            role="agy",
            event=args.event,
            summary=args.summary or f"第 {round_num} 轮指令发送给 Claude Code",
            body=prompt_text,
            phase="CC_EXECUTING",
            verdict=send_verdict,
            terminal_reason="",
            extra={"job_id": job_id, "round": round_num},
            skip_round_increment=is_rework,
            force_phase=bool(getattr(args, "force", False)),
        )
        out = {
            "ok": True,
            "sent": True,
            "job_id": job_id,
            "delivery_mode": "claude_bg_resume",
            "ultracode": use_ultracode,
            "session_id": sid,
            "prompt_file": str(prompt_file),
            "raw_stdout": pf.redact_secret_like_strings(proc.stdout.strip()),
            "raw_stderr": pf.redact_secret_like_strings(proc.stderr.strip()),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except BaseException:
        with _SyncSignalGuard():
            if launched_meta is not None:
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOP_FAILED", job_updates=launched_meta,
                )
                stop_ok_ex, _, _ = _stop_job_worker_checked(launched_meta, "claude", repo, sid)
            elif locals().get("pre_exec_failed"):
                stop_ok_ex = True
            else:
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOP_FAILED", job_updates=send_meta_base,
                )
                stop_ok_ex, _ = _mark_slot_cancel_and_verify_uncertain_launch(
                    repo,
                    run_dir,
                    repo,
                    job_id=job_id,
                    spawn_token=spawn_token,
                    harness="claude",
                    backend="claude_bg",
                    sid=sid,
                    pre_existing_claude_ids=pre_claude_ids_send,
                    pre_claude_snapshot_ok=bool(agents_checked[0]),
                )
            if stop_ok_ex:
                _cancel_reserved_dispatch_slot(
                    repo,
                    run_dir,
                    job_id=job_id,
                    spawn_token=spawn_token,
                    rollback_round=is_rework and launched_meta is None,
                    final_status="STOPPED" if launched_meta else "CANCELLED",
                    job_updates=launched_meta,
                )
                _release_workdir_writer_claim(repo, repo, job_id=job_id, spawn_token=spawn_token)
        raise


def _sync_discovered_session(
    repo: Path,
    manifest: dict[str, Any],
    harness: str,
    *,
    session_id: str,
    model: str,
    run_dir: Path | None = None,
) -> None:
    """Sync discovered session metadata (including Codex rollout/thread name) into manifest.

    Invariant (#8): NEVER overwrite global write-session bindings (`manifest['sessions'][harness]`)
    with a read-only `consult` session ID!
    """
    if session_id and _is_consult_session_id(run_dir, manifest, session_id):
        return
    extra_kwargs: dict[str, Any] = {}
    if harness == "codex" and session_id:
        rollout_path = find_codex_rollout(repo, session_id)
        thread_name = lookup_codex_thread_names().get(session_id, "")
        if thread_name:
            extra_kwargs["name"] = thread_name
        if rollout_path:
            extra_kwargs["path"] = str(rollout_path)
    sync_manifest_session(
        manifest,
        harness,
        session_id=session_id or None,
        model=model or None,
        **extra_kwargs,
    )


def _resolve_tmux_session_from_args(manifest: dict[str, Any], repo: Path, args: argparse.Namespace) -> str:
    explicit = (getattr(args, "tmux_session", "") or "").strip()
    if explicit:
        return sanitize_tmux_name(explicit, max_len=36)
    return default_tmux_session_name(manifest, repo)


def _record_job_in_manifest(
    repo: Path,
    run_dir: Path,
    job_meta: dict[str, Any],
    *,
    harness: str,
    session_id: str = "",
    model: str = "",
    bg_id: str = "",
    name: str = "",
    kind: str = "",
    log_path: str = "",
    dispatch_ts: float | None = None,
    tmux_sess: str = "",
) -> dict[str, Any]:
    """Thread/process-safely record or update a job entry and sync manifest session."""
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        if tmux_sess and (not manifest.get("tmux_session") or job_meta.get("explicit_tmux_session")):
            manifest["tmux_session"] = tmux_sess
        if dispatch_ts is not None:
            manifest["last_dispatch_epoch"] = dispatch_ts
        jobs = manifest.setdefault("jobs", [])
        existing_idx = next(
            (i for i, j in enumerate(jobs) if isinstance(j, dict) and j.get("job_id") == job_meta.get("job_id")),
            None,
        )
        prev_st = ""
        final_recorded = job_meta
        if existing_idx is not None:
            existing_job = jobs[existing_idx]
            prev_st = str(existing_job.get("status") or "")
            merged_job = dict(job_meta)
            # Monotonic invariant: late sync completions MUST NOT overwrite STOPPED / FAILOVER_SWITCHED
            # or clobber already-recorded delivery sync flags and completion log bounds!
            for preserve_k in ("delivery_synced", "completed_log_path", "completed_log_offset", "completed_reply_ts"):
                if existing_job.get(preserve_k) and not merged_job.get(preserve_k):
                    merged_job[preserve_k] = existing_job[preserve_k]
            if prev_st in MONOTONIC_FINAL_JOB_STATUSES:
                merged_job["status"] = prev_st
                merged_job["finished_at"] = existing_job.get("finished_at") or merged_job.get("finished_at") or now_iso()
                if existing_job.get("replaced_by_job_id"):
                    merged_job["replaced_by_job_id"] = existing_job["replaced_by_job_id"]
            jobs[existing_idx] = merged_job
            final_recorded = merged_job
        else:
            jobs.append(job_meta)
        # Invariant (#9): any write job transitioning to COMPLETED MUST atomically bump delivery_generation
        # and invalidate pre-completion PASS / UX evidence inside the SAME manifest lock save!
        if (
            str(final_recorded.get("mode") or "write").strip().lower() == "write"
            and str(final_recorded.get("status") or "") == "COMPLETED"
            and prev_st != "COMPLETED"
        ):
            _bump_delivery_generation(manifest)
        # Invariant (#5): NEVER let read-only consult jobs overwrite the harness's global write session slot!
        is_consult_job = (
            str(final_recorded.get("mode") or "").strip().lower() != "write"
            or str(final_recorded.get("sandbox") or "").strip().lower() == "read-only"
        )
        if not is_consult_job:
            sync_manifest_session(
                manifest,
                harness,
                session_id=session_id or None,
                model=model or None,
                path=log_path or None,
                bg_id=bg_id or None,
                name=name or None,
                kind=kind or None,
                last_job_id=str(job_meta.get("job_id") or "") or None,
            )
        save_manifest(run_dir, manifest)
        render_dialogue(repo, run_dir)
        return manifest


def _resolve_provider_runtime_for_job(
    manifest: dict[str, Any],
    harness: str,
    run_slug: str,
    job_id: str,
    workdir: Path,
    *,
    repo: Path | None = None,
    explicit_provider: str = "",
    dry_run: bool = False,
    backend: str = "",
    session_name: str = "",
    pid_file: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Resolve optional CC Switch provider and materialize isolated 0600 runtime config with global lease."""
    selector = (explicit_provider or "").strip()
    if not selector:
        policy = (manifest.get("failover") or {}).get(harness)
        if isinstance(policy, dict) and isinstance(policy.get("primary"), dict):
            selector = str(policy["primary"].get("id") or policy["primary"].get("name") or "").strip()
    if not selector:
        return None, {"env_overrides": {}, "env_unset": [], "env_unset_prefixes": []}

    summary = pf.resolve_provider(harness, selector)
    if harness not in pf.SUPPORTED_PROVIDER_HARNESSES:
        raise ValueError(
            f"Provider switching/isolation is only supported for {', '.join(pf.SUPPORTED_PROVIDER_HARNESSES)}, not {harness!r}"
        )
    run_scope = str(manifest.get("run_id") or run_slug)
    rt = pf.materialize_provider_runtime(
        harness,
        summary["id"],
        run_scope,
        job_id,
        workdir,
        dry_run=dry_run,
        lease_meta={
            "repo": str((repo or workdir).resolve()),
            "workdir": str(workdir.resolve()),
            "run_id": run_scope,
            "backend": backend or ("claude_bg" if harness == "claude" else "wrapper"),
            "session_name": session_name,
            "pid_file": pid_file,
        },
    )
    return summary, rt


def _extract_job_log_offset(harness: str, workdir: Path, sid: str, job_meta: dict[str, Any] | None) -> tuple[str, int]:
    """Capture baseline transcript/rollout file path + byte offset before Tier-1 resume."""
    path: Path | None = None
    if job_meta and job_meta.get("stdout_jsonl"):
        cand = Path(str(job_meta["stdout_jsonl"]))
        ok_cand, _ = _validate_public_reply_path(cand)
        if ok_cand and cand.exists() and (harness != "claude" or cand.name.endswith(f"{sid}.jsonl")):
            path = cand
    if not path and harness == "claude" and sid:
        path = find_cc_jsonl(workdir, sid)
    elif not path and harness == "codex" and sid:
        path = find_codex_rollout(workdir, sid)
    if path and path.exists():
        try:
            return str(path), int(path.stat().st_size)
        except OSError:
            return str(path), 0
    return "", 0


def _spawn_worker_job(
    *,
    repo: Path,
    run_dir: Path,
    manifest: dict[str, Any],
    next_env: dict[str, str],
    to_harness: str,
    workdir: Path,
    branch: str,
    job_id: str,
    wave: str,
    track: str,
    label: str,
    win_name: str,
    role_name: str,
    cli_model: str,
    display_model: str,
    reasoning_effort: str,
    sid: str,
    session_name: str,
    prompt_text: str,
    prompt_file: Path,
    sandbox: str,
    use_ultracode: bool,
    use_tmux: bool,
    tmux_sess: str,
    provider_summary: dict[str, Any] | None = None,
    runtime_info: dict[str, Any] | None = None,
    fallback_providers: list[dict[str, Any]] | None = None,
    fork_session: bool = False,
    extra_job_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Unified background/tmux launcher used by both `cmd_delegate` and `_execute_failover`."""
    jobs_dir = run_dir / JOBS_DIR
    jobs_dir.mkdir(parents=True, exist_ok=True)
    run_id_str_early = str(manifest.get("run_id") or run_dir.name)
    extra = dict(extra_job_fields or {})
    pre_raw_reply = str(extra.pop("raw_reply_file", "") or "").strip()
    stdout_log = jobs_dir / f"{job_id}.jsonl"
    last_msg_file = jobs_dir / f"{job_id}-last.md"
    raw_reply_file = (
        Path(pre_raw_reply)
        if pre_raw_reply
        else (
            pf.get_private_reply_path(run_id_str_early, job_id, "last.raw.tmp")
            if to_harness == "codex"
            else None
        )
    )
    pid_file = jobs_dir / f"{job_id}.pid.json"
    exit_file = jobs_dir / f"{job_id}.exit.json"
    spec_file = jobs_dir / f"{job_id}.spec.json"

    rt = runtime_info or {}
    claude_settings_file = str(rt.get("settings_file") or "")
    req_transport = str(extra.get("transport") or "").strip().lower()
    trust_repo_flag = bool(extra.pop("trust_repo", False))
    argv = build_delegate_argv(
        to_harness,
        workdir,
        prompt_text,
        model=cli_model,
        session_id=sid,
        session_name=session_name,
        sandbox=sandbox,
        last_msg_file=raw_reply_file or last_msg_file,
        sync=False,
        reasoning_effort=reasoning_effort,
        claude_settings_file=claude_settings_file,
        fork_session=fork_session,
        transport=req_transport,
        repo_root=repo,
        trust_repo=trust_repo_flag,
    )

    env_unset = [str(k) for k in (rt.get("env_unset") or ())]
    env_unset_prefixes = [str(p) for p in (rt.get("env_unset_prefixes") or ())]
    env_overrides: dict[str, str] = {
        str(k): str(v) for k, v in (rt.get("env_overrides") or {}).items()
    }
    env_overrides["HARNESS_LOOP_DEPTH"] = next_env["HARNESS_LOOP_DEPTH"]
    env_overrides["AGY_LOOP_DEPTH"] = next_env["AGY_LOOP_DEPTH"]
    proc_env = _apply_provider_env(
        next_env,
        env_unset=env_unset,
        env_unset_prefixes=env_unset_prefixes,
        env_overrides=env_overrides,
    )

    prov_id = str((provider_summary or {}).get("id") or "")
    prov_name = str((provider_summary or {}).get("name") or "")
    prov_url = str((provider_summary or {}).get("base_url") or "")
    runtime_dir = str(rt.get("runtime_dir") or "")

    spawn_token = str(extra.get("spawn_token") or secrets.token_hex(8))
    force_commit = bool(extra.pop("force_commit", False))
    has_pre_claude_snap_flag = "pre_claude_snapshot_ok" in extra
    pre_claude_snapshot_ok = bool(extra.pop("pre_claude_snapshot_ok", False))
    pre_existing_claude_ids = set(extra.pop("pre_existing_claude_ids", ()))
    env_overrides["HARNESS_LOOP_JOB_TOKEN"] = spawn_token
    proc_env["HARNESS_LOOP_JOB_TOKEN"] = spawn_token
    run_id_str = str(manifest.get("run_id") or run_dir.name)
    explicit_tmux = bool(extra.pop("explicit_tmux_session", False))

    if _is_dispatch_slot_cancelled(run_dir, job_id=job_id, spawn_token=spawn_token, force=force_commit):
        _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, final_status="CANCELLED")
        _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
        if raw_reply_file is not None:
            pf.cleanup_private_reply_path(raw_reply_file)
        if runtime_dir:
            pf.release_runtime_lease(runtime_dir, job_id=job_id)
        return {
            "ok": False,
            "launched": False,
            "aborted_mid_spawn": True,
            "stopped_ok": True,
            "returncode": 2,
            "stderr": "dispatch slot cancelled before launching worker",
            "stdout": "",
            "job_id": job_id,
        }

    if to_harness == "claude" and req_transport not in ("acp", "acpx"):
        cc_base_log_path = str(extra.get("baseline_log_path") or "")
        cc_base_log_off = int(extra.get("baseline_log_offset") or 0)
        if sid and not cc_base_log_path:
            cc_base_log_path, cc_base_log_off = _extract_job_log_offset("claude", workdir, sid, None)
        dispatch_ts = round(time.time(), 3)
        cc_anchor_meta: dict[str, Any] = {
            "job_id": job_id,
            "session_id": sid,
            "dispatch_ts": dispatch_ts,
            "baseline_log_path": cc_base_log_path,
            "baseline_log_offset": cc_base_log_off,
            "launch_identity_unverified": True,
        }
        if not has_pre_claude_snap_flag:
            ok_pre_c, pre_ag, _ = query_claude_agents_checked(workdir)
            pre_claude_snapshot_ok = bool(ok_pre_c)
            if ok_pre_c:
                pre_existing_claude_ids = {str(a.get("id") or "") for a in pre_ag if a.get("id")}
        try:
            proc = subprocess.run(
                argv,
                cwd=str(workdir),
                env=proc_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if _is_signal_terminated_rc(proc.returncode):
                raise RuntimeError(
                    f"claude --bg terminated by signal (rc={proc.returncode}); launch outcome uncertain"
                )
        except OSError as exc:
            # Invariant (#4): known pre-exec OS failure (e.g. E2BIG, ENOENT, EACCES) — claude binary NEVER ran!
            # Mark launched=False so caller (`cmd_delegate` / `_execute_failover`) rolls back rework round, slot,
            # writer claim, and runtime cleanly as CANCELLED (NOT an unindexed STOP_FAILED slot!).
            setattr(exc, "_harness_loop_spawn_state", {"launched": False, "stopped_ok": True, "pre_exec_error": str(exc)})
            raise
        except BaseException as exc:
            # Lost launch ACK (e.g. subprocess.TimeoutExpired / signal mid-RPC): NEVER assume not launched!
            # Invariant (#1): shield recovery with _SyncSignalGuard AND attach `_harness_loop_spawn_state` even
            # if a second KeyboardInterrupt interrupts recovery, so callers NEVER mark CANCELLED or drop claim!
            try:
                with _SyncSignalGuard():
                    stop_ok_u, stop_err_u = _mark_slot_cancel_and_verify_uncertain_launch(
                        repo,
                        run_dir,
                        workdir,
                        job_id=job_id,
                        spawn_token=spawn_token,
                        harness="claude",
                        backend="claude_bg",
                        sid=sid,
                        session_name=session_name,
                        pre_existing_claude_ids=pre_existing_claude_ids,
                        pre_claude_snapshot_ok=pre_claude_snapshot_ok,
                    )
                    if stop_ok_u:
                        _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                        if runtime_dir:
                            pf.release_runtime_lease(runtime_dir, job_id=job_id)
            except BaseException as inner_exc:
                setattr(
                    inner_exc,
                    "_harness_loop_spawn_state",
                    {
                        "launched": True,
                        "stopped_ok": False,
                        "stop_error": f"lost-ack recovery interrupted: {inner_exc!r}",
                        "job_meta": dict(cc_anchor_meta),
                    },
                )
                raise
            setattr(
                exc,
                "_harness_loop_spawn_state",
                {"launched": True, "stopped_ok": stop_ok_u, "stop_error": stop_err_u, "job_meta": dict(cc_anchor_meta)},
            )
            raise
        stdout = proc.stdout.strip()
        if proc.returncode != 0:
            return {
                "ok": False,
                "launched": False,
                "stopped_ok": True,
                "returncode": proc.returncode,
                "stdout": pf.redact_secret_like_strings(stdout),
                "stderr": pf.redact_secret_like_strings(proc.stderr.strip()),
                "argv": argv,
                "job_id": job_id,
            }
        bg_id, parsed_sid_w = _parse_claude_bg_launch_stdout(stdout)
        if parsed_sid_w and not sid:
            sid = parsed_sid_w
        # Immediately capture a stoppable handle right after `claude --bg` returns 0 so ANY subsequent
        # failure (agents query, tmux attach, claim update, manifest commit) stops the worker safely!
        # Invariant (#2): NEVER fall back `attach_bg_id` to an old resumed `sid` or omit `launch_identity_unverified`
        # when `claude --bg` did not emit a fresh parseable `bg_id`!
        launched_meta: dict[str, Any] | None = {
            "job_id": job_id,
            "harness": "claude",
            "backend": "claude_bg",
            "mode": "write",
            "workdir": str(workdir),
            "bg_id": bg_id,
            "attach_bg_id": bg_id,
            "session_id": sid,
            "name": session_name,
            "spawn_token": spawn_token,
            "runtime_dir": runtime_dir,
            "dispatch_ts": dispatch_ts,
            "baseline_log_path": cc_base_log_path,
            "baseline_log_offset": cc_base_log_off,
            "launch_identity_unverified": not bool(bg_id),
        }
        try:
            if runtime_dir:
                pf.update_runtime_lease(
                    runtime_dir,
                    state="RUNNING" if bg_id else "STARTING",
                    bg_id=bg_id,
                    session_id=sid if bg_id else "",
                    backend="claude_bg",
                    launch_identity_unverified=not bool(bg_id),
                )
            _update_workdir_writer_claim(
                repo,
                workdir,
                job_id=job_id,
                spawn_token=spawn_token,
                state="RUNNING" if bg_id else "STARTING",
                bg_id=bg_id,
                session_id=sid if bg_id else "",
                launch_identity_unverified=not bool(bg_id),
            )
            time.sleep(0.5 if extra.get("fast_test") else 1.5)
            _, agents, _ = query_claude_agents_checked(workdir)
            # Invariant (#6): strict launch identity — require exact bg_id from stdout (or pre-known resumed sid);
            # NEVER guess ownership from non-unique session_name and NEVER report success with an empty handle!
            matched = next((a for a in agents if bg_id and a.get("id") == bg_id), None)
            final_sid = (matched.get("sessionId") if matched else None) or sid
            matched_bg = (matched.get("id") if matched else None) or bg_id
            if not matched_bg and not final_sid:
                launched_meta = None
                raise RuntimeError(
                    "claude --bg exited 0 without parseable bg_id or session_id; refusing to report handle-less launch"
                )
            matched_name = (matched.get("name") if matched else None) or session_name
            matched_kind = (matched.get("kind") if matched else None) or "background"
            launched_meta["bg_id"] = matched_bg
            launched_meta["attach_bg_id"] = matched_bg
            launched_meta["session_id"] = final_sid
            launched_meta["launch_identity_unverified"] = not bool(matched_bg)
            # Strict identity: ONLY look up JSONL when we actually have final_sid or matched_bg!
            jsonl = find_cc_jsonl(workdir, final_sid or matched_bg) if (final_sid or matched_bg) else None
            if not final_sid and jsonl:
                final_sid = read_cc_session_meta(jsonl).get("session_id") or jsonl.stem
                launched_meta["session_id"] = final_sid

            if runtime_dir:
                pf.update_runtime_lease(
                    runtime_dir,
                    state="RUNNING" if matched_bg else "STARTING",
                    bg_id=matched_bg,
                    session_id=final_sid if matched_bg else "",
                    backend="claude_bg",
                    launch_identity_unverified=not bool(matched_bg),
                )

            resume_hint = f'cd "{workdir}" && claude --resume {final_sid}' if final_sid else (f"claude attach {matched_bg}" if matched_bg else "")
            tmux_info: dict[str, Any] = {}
            attach_target = matched_bg
            if use_tmux and attach_target:
                spec_payload = {
                    "job_id": job_id,
                    "wave": wave or "-",
                    "label": label or win_name,
                    "harness": "claude",
                    "model": display_model,
                    "provider_name": prov_name,
                    "mode": "write",
                    "workdir": str(workdir),
                    "branch": branch,
                    "attach_bg_id": attach_target,
                    "prompt_file": str(prompt_file),
                    "resume_hint": resume_hint,
                    "spawn_token": spawn_token,
                    "runtime_dir": runtime_dir,
                    "env_unset": env_unset,
                    "env_unset_prefixes": env_unset_prefixes,
                    "env_overrides": env_overrides,
                }
                _atomic_write_text(spec_file, json.dumps(spec_payload, ensure_ascii=False, indent=2))
                tmux_info = _launch_in_tmux(
                    tmux_sess,
                    repo,
                    spec_path=spec_file,
                    win_name=win_name,
                    workdir=workdir,
                    pid_file=None,
                    wait_for_child_pid=False,
                    run_id=run_id_str,
                )
                launched_meta["tmux_window_id"] = tmux_info.get("tmux_window_id", "")
                launched_meta["tmux_target"] = tmux_info.get("tmux_target", "")

            _update_workdir_writer_claim(
                repo,
                workdir,
                job_id=job_id,
                spawn_token=spawn_token,
                state="RUNNING" if matched_bg else "STARTING",
                bg_id=matched_bg,
                session_id=final_sid if matched_bg else "",
                launch_identity_unverified=not bool(matched_bg),
            )
            job_meta: dict[str, Any] = {
                "job_id": job_id,
                "wave": wave,
                "label": label or win_name,
                "track": track,
                "harness": "claude",
                "backend": "claude_bg",
                "role_name": role_name,
                "mode": "write",
                "workdir": str(workdir),
                "branch": branch,
                "sandbox": sandbox,
                "pid": 0,
                "child_pgid": 0,
                "spawn_token": spawn_token,
                "bg_id": matched_bg,
                "attach_bg_id": matched_bg,
                "session_id": final_sid,
                "launch_identity_unverified": not bool(matched_bg),
                "name": matched_name,
                "kind": matched_kind,
                "model": display_model,
                "cli_model": cli_model,
                "reasoning_effort": reasoning_effort,
                "provider_id": prov_id,
                "provider_name": prov_name,
                "provider_base_url": prov_url,
                "runtime_dir": runtime_dir,
                "claude_settings_file": claude_settings_file,
                "fallback_providers": list(fallback_providers or []),
                "dispatch_ts": dispatch_ts,
                "baseline_log_path": cc_base_log_path,
                "baseline_log_offset": cc_base_log_off,
                "stdout_jsonl": str(jsonl) if jsonl else "",
                "prompt_file": str(prompt_file),
                "tmux_session": tmux_info.get("tmux_session", ""),
                "tmux_window_index": tmux_info.get("tmux_window_index"),
                "tmux_window_id": tmux_info.get("tmux_window_id", ""),
                "tmux_window_name": tmux_info.get("tmux_window_name", ""),
                "tmux_pane_id": tmux_info.get("tmux_pane_id", ""),
                "tmux_pane_pid": tmux_info.get("tmux_pane_pid", 0),
                "tmux_target": tmux_info.get("tmux_target", ""),
                "explicit_tmux_session": explicit_tmux,
                "status": "RUNNING",
                "started_at": now_iso(),
            }
            job_meta.update({k: v for k, v in extra.items() if k != "fast_test"})
            launched_meta = job_meta
            committed, updated_manifest = _commit_started_job(
                repo,
                run_dir,
                job_meta,
                harness="claude",
                spawn_token=spawn_token,
                session_id=final_sid,
                model=display_model,
                bg_id=matched_bg,
                name=matched_name,
                kind=matched_kind,
                log_path=str(jsonl) if jsonl else "",
                dispatch_ts=dispatch_ts,
                tmux_sess=tmux_info.get("tmux_session", "") or (tmux_sess if explicit_tmux else ""),
                force=force_commit,
            )
        except BaseException as exc:
            # Post-launch failure: stop the already-launched Claude worker (or verify uncertain launch if no handle!).
            # Invariant (#1): shield teardown with _SyncSignalGuard AND attach `_harness_loop_spawn_state` even if a
            # second KeyboardInterrupt/BaseException interrupts teardown, so callers NEVER mark CANCELLED or release claim!
            try:
                with _SyncSignalGuard():
                    if launched_meta is not None:
                        stop_ok, _, stop_err = _stop_job_worker_checked(
                            launched_meta, "claude", workdir, str(launched_meta.get("session_id") or "")
                        )
                    else:
                        stop_ok, stop_err = _mark_slot_cancel_and_verify_uncertain_launch(
                            repo,
                            run_dir,
                            workdir,
                            job_id=job_id,
                            spawn_token=spawn_token,
                            harness="claude",
                            backend="claude_bg",
                            sid=sid,
                            session_name=session_name,
                            pre_existing_claude_ids=pre_existing_claude_ids,
                            pre_claude_snapshot_ok=pre_claude_snapshot_ok,
                        )
                    if stop_ok:
                        _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                        if runtime_dir:
                            pf.release_runtime_lease(runtime_dir, job_id=job_id)
            except BaseException as inner_exc:
                setattr(
                    inner_exc,
                    "_harness_loop_spawn_state",
                    {
                        "launched": True,
                        "stopped_ok": False,
                        "stop_error": f"teardown interrupted: {inner_exc!r}",
                        "job_meta": launched_meta,
                    },
                )
                raise
            setattr(
                exc,
                "_harness_loop_spawn_state",
                {
                    "launched": True,
                    "stopped_ok": stop_ok,
                    "stop_error": stop_err,
                    "job_meta": launched_meta,
                },
            )
            raise
        if not committed:
            try:
                with _SyncSignalGuard():
                    stop_ok, _, stop_err = _stop_job_worker_checked(job_meta, "claude", workdir, final_sid)
            except BaseException as inner_exc:
                setattr(
                    inner_exc,
                    "_harness_loop_spawn_state",
                    {
                        "launched": True,
                        "stopped_ok": False,
                        "stop_error": f"mid-spawn abort teardown interrupted: {inner_exc!r}",
                        "job_meta": job_meta,
                    },
                )
                raise
            if stop_ok:
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOPPED", job_updates=job_meta,
                )
                _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                if runtime_dir:
                    pf.release_runtime_lease(runtime_dir, job_id=job_id)
            else:
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOP_FAILED", job_updates=job_meta,
                )
            return {
                "ok": False,
                "launched": True,
                "aborted_mid_spawn": True,
                "stopped_ok": stop_ok,
                "stop_error": stop_err,
                "returncode": 2,
                "stderr": "run transitioned to ABORTING/ABORTED/DONE during spawn",
                "stdout": "",
                "job_id": job_id,
                "job_meta": job_meta,
            }
        return {
            "ok": True,
            "job_meta": job_meta,
            "updated_manifest": updated_manifest,
            "tmux_info": tmux_info,
            "argv": argv,
            "use_ultracode": use_ultracode,
        }

    # codex / agy / generic background worker: ALWAYS use `_run-job` wrapper (with or without tmux)
    w_base_log_path = str(extra.get("baseline_log_path") or "")
    w_base_log_off = int(extra.get("baseline_log_offset") or 0)
    if sid and not w_base_log_path:
        w_base_log_path, w_base_log_off = _extract_job_log_offset(to_harness, workdir, sid, None)
    dispatch_ts = round(time.time(), 3)
    tmux_info = {}
    spec_payload = {
        "job_id": job_id,
        "wave": wave or "-",
        "label": label or win_name,
        "harness": to_harness,
        "model": display_model,
        "provider_name": prov_name,
        "reasoning_effort": reasoning_effort,
        "mode": "write",
        "workdir": str(workdir),
        "branch": branch,
        "argv": argv,
        "env_unset": env_unset,
        "env_unset_prefixes": env_unset_prefixes,
        "env_overrides": env_overrides,
        "spawn_token": spawn_token,
        "runtime_dir": runtime_dir,
        "repo": str(repo),
        "run_dir": str(run_dir),
        "force": force_commit,
        "require_active_slot": True,
        "quiet_console": not use_tmux,
        "prompt_file": str(prompt_file),
        "stdout_jsonl": str(stdout_log),
        "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
        "last_msg_file": str(last_msg_file),
        "pid_file": str(pid_file),
        "exit_file": str(exit_file),
        "resume_hint": f'cd "{workdir}" && codex resume {sid}' if (to_harness == "codex" and sid) else "",
    }
    _atomic_write_text(spec_file, json.dumps(spec_payload, ensure_ascii=False, indent=2))

    tracked_pgid = 0
    wrapper_pid_val = 0
    wrapper_lstart_val = ""
    child_lstart_val = ""
    launched_meta_w: dict[str, Any] | None = None
    try:
        if use_tmux:
            tmux_info = _launch_in_tmux(
                tmux_sess,
                repo,
                spec_path=spec_file,
                win_name=win_name,
                workdir=workdir,
                pid_file=pid_file,
                wait_for_child_pid=True,
                run_id=run_id_str,
            )
            tracked_pid = tmux_info["child_pid"] or tmux_info["tmux_pane_pid"]
            tracked_pgid = int(tmux_info.get("child_pgid") or 0)
            wrapper_pid_val = int(tmux_info.get("tmux_pane_pid") or 0)
            if pid_file.exists():
                try:
                    pdata_t = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(pdata_t, dict):
                        wrapper_lstart_val = str(pdata_t.get("wrapper_lstart") or "").strip()
                        child_lstart_val = str(pdata_t.get("child_lstart") or "").strip()
                except (OSError, json.JSONDecodeError):
                    pass
            if not wrapper_lstart_val and wrapper_pid_val > 0:
                _, wrapper_lstart_val = _read_pid_lstart(wrapper_pid_val)
            launched_meta_w = {
                "job_id": job_id,
                "harness": to_harness,
                "mode": "write",
                "workdir": str(workdir),
                "pid": tracked_pid,
                "child_pgid": tracked_pgid,
                "wrapper_pid": wrapper_pid_val,
                "wrapper_lstart": wrapper_lstart_val,
                "child_lstart": child_lstart_val,
                "pid_file": str(pid_file),
                "exit_file": str(exit_file),
                "tmux_window_id": tmux_info.get("tmux_window_id", ""),
                "tmux_target": tmux_info.get("tmux_target", ""),
                "spawn_token": spawn_token,
                "runtime_dir": runtime_dir,
                "dispatch_ts": dispatch_ts,
                "baseline_log_path": w_base_log_path,
                "baseline_log_offset": w_base_log_off,
            }
        else:
            wrapper_proc = subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).resolve()), "_run-job", "--spec", str(spec_file)],
                cwd=str(workdir),
                env=proc_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            wrapper_pid_val = wrapper_proc.pid
            tracked_pid = wrapper_proc.pid
            _, wrapper_lstart_val = _read_pid_lstart(wrapper_pid_val)
            launched_meta_w = {
                "job_id": job_id,
                "harness": to_harness,
                "mode": "write",
                "workdir": str(workdir),
                "pid": tracked_pid,
                "child_pgid": tracked_pgid,
                "wrapper_pid": wrapper_pid_val,
                "wrapper_lstart": wrapper_lstart_val,
                "child_lstart": child_lstart_val,
                "pid_file": str(pid_file),
                "exit_file": str(exit_file),
                "spawn_token": spawn_token,
                "runtime_dir": runtime_dir,
                "dispatch_ts": dispatch_ts,
                "baseline_log_path": w_base_log_path,
                "baseline_log_offset": w_base_log_off,
            }
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if pid_file.exists():
                    try:
                        pdata = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
                        cpid = int(pdata.get("child_pid") or 0)
                        cpgid = int(pdata.get("child_pgid") or 0)
                        if pdata.get("wrapper_lstart"):
                            wrapper_lstart_val = str(pdata.get("wrapper_lstart") or "").strip()
                            launched_meta_w["wrapper_lstart"] = wrapper_lstart_val
                        if pdata.get("child_lstart"):
                            child_lstart_val = str(pdata.get("child_lstart") or "").strip()
                            launched_meta_w["child_lstart"] = child_lstart_val
                        if cpid > 0:
                            tracked_pid = cpid
                            tracked_pgid = cpgid or cpid
                            launched_meta_w["pid"] = tracked_pid
                            launched_meta_w["child_pgid"] = tracked_pgid
                            break
                    except (OSError, json.JSONDecodeError, ValueError):
                        pass
                if exit_file.exists() or wrapper_proc.poll() is not None:
                    break
                time.sleep(0.05)

        if runtime_dir:
            pf.update_runtime_lease(
                runtime_dir,
                state="RUNNING",
                worker_pid=tracked_pid,
                worker_pgid=tracked_pgid,
                backend="wrapper",
            )
        _update_workdir_writer_claim(
            repo,
            workdir,
            job_id=job_id,
            spawn_token=spawn_token,
            state="RUNNING",
            pid=tracked_pid,
            pgid=tracked_pgid,
            wrapper_pid=wrapper_pid_val,
            session_id=sid,
            pid_file=str(pid_file),
            exit_file=str(exit_file),
        )
        job_meta = {
            "job_id": job_id,
            "wave": wave,
            "label": label or win_name,
            "track": track,
            "harness": to_harness,
            "backend": "wrapper",
            "role_name": role_name,
            "mode": "write",
            "workdir": str(workdir),
            "branch": branch,
            "sandbox": sandbox,
            "pid": tracked_pid,
            "child_pgid": tracked_pgid,
            "wrapper_pid": wrapper_pid_val,
            "wrapper_lstart": wrapper_lstart_val,
            "child_lstart": child_lstart_val,
            "spawn_token": spawn_token,
            "session_id": sid,
            "model": display_model,
            "cli_model": cli_model,
            "reasoning_effort": reasoning_effort,
            "provider_id": prov_id,
            "provider_name": prov_name,
            "provider_base_url": prov_url,
            "runtime_dir": runtime_dir,
            "fallback_providers": list(fallback_providers or []),
            "dispatch_ts": dispatch_ts,
            "baseline_log_path": w_base_log_path,
            "baseline_log_offset": w_base_log_off,
            "stdout_jsonl": str(stdout_log),
            "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
            "last_msg_file": str(last_msg_file),
            "prompt_file": str(prompt_file),
            "pid_file": str(pid_file),
            "exit_file": str(exit_file),
            "tmux_session": tmux_info.get("tmux_session", ""),
            "tmux_window_index": tmux_info.get("tmux_window_index"),
            "tmux_window_id": tmux_info.get("tmux_window_id", ""),
            "tmux_window_name": tmux_info.get("tmux_window_name", ""),
            "tmux_pane_id": tmux_info.get("tmux_pane_id", ""),
            "tmux_pane_pid": tmux_info.get("tmux_pane_pid", 0),
            "tmux_target": tmux_info.get("tmux_target", ""),
            "explicit_tmux_session": explicit_tmux,
            "status": "RUNNING",
            "started_at": now_iso(),
        }
        job_meta.update({k: v for k, v in extra.items() if k != "fast_test"})
        launched_meta_w = job_meta
        committed, updated_manifest = _commit_started_job(
            repo,
            run_dir,
            job_meta,
            harness=to_harness,
            spawn_token=spawn_token,
            session_id=sid,
            model=display_model,
            dispatch_ts=dispatch_ts,
            tmux_sess=tmux_info.get("tmux_session", "") or (tmux_sess if explicit_tmux else ""),
            force=force_commit,
        )
    except BaseException as exc:
        # Invariant (#1): shield wrapper teardown with _SyncSignalGuard AND attach `_harness_loop_spawn_state` even
        # if a second KeyboardInterrupt/BaseException interrupts teardown, so callers NEVER mark CANCELLED or drop claim!
        fallback_jm_w = launched_meta_w or {
            "job_id": job_id,
            "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
            "last_msg_file": str(last_msg_file),
        }
        try:
            with _SyncSignalGuard():
                if launched_meta_w is not None:
                    stop_ok, _, stop_err = _stop_job_worker_checked(launched_meta_w, to_harness, workdir, sid)
                else:
                    # Lost launch ACK (e.g. tmux new-window timed out after server already opened window):
                    # trigger cancel_requested Lease-Before-Exec gate and verify no window/process remains!
                    stop_ok, stop_err = _mark_slot_cancel_and_verify_uncertain_launch(
                        repo,
                        run_dir,
                        workdir,
                        job_id=job_id,
                        spawn_token=spawn_token,
                        harness=to_harness,
                        backend="wrapper",
                        tmux_sess=tmux_sess if use_tmux else "",
                        win_name=win_name if use_tmux else "",
                        pid_file=pid_file,
                        sid=sid,
                    )
                if stop_ok:
                    _publish_redacted_reply_file(raw_reply_file, last_msg_file)
                    _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                    if runtime_dir:
                        pf.release_runtime_lease(runtime_dir, job_id=job_id)
        except BaseException as inner_exc:
            setattr(
                inner_exc,
                "_harness_loop_spawn_state",
                {
                    "launched": True,
                    "stopped_ok": False,
                    "stop_error": f"teardown interrupted: {inner_exc!r}",
                    "job_meta": fallback_jm_w,
                },
            )
            raise
        setattr(
            exc,
            "_harness_loop_spawn_state",
            {
                "launched": True,
                "stopped_ok": stop_ok,
                "stop_error": stop_err,
                "job_meta": fallback_jm_w,
            },
        )
        raise
    if not committed:
        try:
            with _SyncSignalGuard():
                stop_ok, _, stop_err = _stop_job_worker_checked(job_meta, to_harness, workdir, sid)
        except BaseException as inner_exc:
            setattr(
                inner_exc,
                "_harness_loop_spawn_state",
                {
                    "launched": True,
                    "stopped_ok": False,
                    "stop_error": f"mid-spawn abort teardown interrupted: {inner_exc!r}",
                    "job_meta": job_meta,
                },
            )
            raise
        if stop_ok:
            _publish_redacted_reply_file(raw_reply_file, last_msg_file)
            _cancel_reserved_dispatch_slot(
                repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                final_status="STOPPED", job_updates=job_meta,
            )
            _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
            if runtime_dir:
                pf.release_runtime_lease(runtime_dir, job_id=job_id)
        else:
            _cancel_reserved_dispatch_slot(
                repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                final_status="STOP_FAILED", job_updates=job_meta,
            )
        return {
            "ok": False,
            "launched": True,
            "aborted_mid_spawn": True,
            "stopped_ok": stop_ok,
            "stop_error": stop_err,
            "returncode": 2,
            "stderr": "run transitioned to ABORTING/ABORTED/DONE during spawn",
            "stdout": "",
            "job_id": job_id,
            "job_meta": job_meta,
        }
    return {
        "ok": True,
        "job_meta": job_meta,
        "updated_manifest": updated_manifest,
        "tmux_info": tmux_info,
        "argv": argv,
        "use_ultracode": use_ultracode,
    }


class _SyncSignalGuard:
    """Continuous SIGINT/SIGTERM guard covering sync wrapper launch, wait, and stop confirmation.

    Invariant (#3): installs signal handlers BEFORE launching any worker and keeps them active
    until AFTER worker process-group termination is verified and recorded, eliminating both
    startup and teardown Ctrl-C windows.
    """

    def __init__(self) -> None:
        self.signum: int = 0
        self._can_install = threading.current_thread() is threading.main_thread()
        self._prev_int: Any = None
        self._prev_term: Any = None

    def _on_signal(self, signum: int, _frame: Any) -> None:
        if not self.signum:
            self.signum = int(signum)

    def __enter__(self) -> "_SyncSignalGuard":
        if self._can_install:
            self._prev_int = signal.signal(signal.SIGINT, self._on_signal)
            self._prev_term = signal.signal(signal.SIGTERM, self._on_signal)
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._can_install:
            if self._prev_int is not None:
                signal.signal(signal.SIGINT, self._prev_int)
            if self._prev_term is not None:
                signal.signal(signal.SIGTERM, self._prev_term)


def _wait_for_wrapper_exit_with_signals(
    job_meta: dict[str, Any],
    *,
    harness: str,
    workdir: Path,
    sid: str,
    deadline: float,
    wrapper_proc: subprocess.Popen[bytes] | None = None,
    poll_interval: float = 0.12,
    sig_guard: _SyncSignalGuard | None = None,
) -> tuple[dict[str, Any] | None, int, bool]:
    """Wait for a supervised `_run-job` wrapper with kqueue wakeup + SIGINT/SIGTERM stop confirmation."""
    owned_guard = _SyncSignalGuard() if sig_guard is None else None
    guard = owned_guard if owned_guard is not None else sig_guard
    assert guard is not None
    if owned_guard is not None:
        owned_guard.__enter__()
    exit_data: dict[str, Any] | None = None
    kq_paths: list[Path] = []
    if job_meta.get("exit_file"):
        ep = Path(str(job_meta["exit_file"]))
        kq_paths.append(ep.parent)
    kq_pids: list[int] = []
    if wrapper_proc is not None and wrapper_proc.pid > 0:
        kq_pids.append(int(wrapper_proc.pid))
    for k in ("wrapper_pid", "pid"):
        pv = int(job_meta.get(k) or 0)
        if pv > 0 and pv not in kq_pids:
            kq_pids.append(pv)
    try:
        with perf_mod.KQueueWaiter() as waiter:
            while time.monotonic() < deadline:
                if guard.signum:
                    break
                exit_data = _is_job_exit_recorded(job_meta)
                if exit_data is not None:
                    break
                if wrapper_proc is not None and wrapper_proc.poll() is not None:
                    exit_data = _is_job_exit_recorded(job_meta)
                    break
                rem = max(deadline - time.monotonic(), 0.0)
                if rem <= 0:
                    break
                try:
                    waiter.wait(
                        min(poll_interval, rem),
                        paths=kq_paths,
                        pids=kq_pids,
                        post_subscribe_ready_fn=lambda: bool(guard.signum)
                        or (_is_job_exit_recorded(job_meta) is not None)
                        or (wrapper_proc is not None and wrapper_proc.poll() is not None),
                    )
                except KeyboardInterrupt:
                    if not guard.signum:
                        guard.signum = int(signal.SIGINT)
                    break
        if guard.signum:
            # Stop the entire worker group BEFORE restoring signal handlers so a second Ctrl-C never aborts cleanup!
            stop_ok, _, _ = _stop_job_worker_checked(job_meta, harness, workdir, sid)
            if wrapper_proc is not None:
                try:
                    wrapper_proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            return None, guard.signum, stop_ok
        return exit_data, 0, True
    finally:
        if owned_guard is not None:
            owned_guard.__exit__(None, None, None)


def cmd_fanout(args: argparse.Namespace) -> int:
    """Blind-isolated parallel read-only consultation across multiple harnesses."""
    ok_depth, depth, _next_env = check_recursion_depth(bool(getattr(args, "allow_nested", False)))
    if not ok_depth:
        print(
            json.dumps(
                {"ok": False, "reason": "max_recursion_depth", "depth": depth},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    if (getattr(args, "session_id", "") or "").strip():
        raise ValueError("Multi-target fanout prohibits --session-id to enforce blind isolation")
    if getattr(args, "pool", False):
        raise ValueError("Multi-target fanout prohibits --pool to enforce blind isolation")
    if (getattr(args, "provider", "") or "").strip():
        raise ValueError("Multi-target fanout does not support single --provider override across heterogeneous harnesses")

    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    workdir = Path(args.workdir).resolve() if getattr(args, "workdir", "") else repo
    if not workdir.exists():
        raise FileNotFoundError(f"Workdir not found: {workdir}")

    prompt_text = read_prompt_or_body(args.prompt, args.prompt_file)
    if not prompt_text.strip():
        print(json.dumps({"ok": False, "error": "empty prompt"}, ensure_ascii=False), file=sys.stderr)
        return 1

    raw_targets = [t.strip().lower() for t in str(args.to or "").split(",") if t.strip()]
    targets = list(dict.fromkeys(raw_targets))
    if not targets:
        raise ValueError("fanout requires at least one target harness in --to")

    trust_repo = bool(getattr(args, "trust_repo", False))
    req_transport = (getattr(args, "transport", "") or "auto").strip().lower()
    allow_coop_ro = bool(getattr(args, "allow_cooperative_readonly", False))
    dry_run = bool(getattr(args, "dry_run", False))
    timeout_sec = max(int(getattr(args, "timeout", 300) or 300), 1)
    concurrency = max(int(getattr(args, "concurrency", 6) or 6), 1)
    compact = bool(getattr(args, "compact", False))
    if getattr(args, "tmux", None) is True:
        raise ValueError("fanout executes blind in-memory parallel consultations and does not support --tmux")

    # Validate every target upfront before spawning any subprocess
    for t_id in targets:
        hreg.resolve_harness_spec(t_id, repo=repo, trust_repo=trust_repo)

    loopctl_py = str(Path(__file__).resolve())
    prompt_file_arg = str(Path(args.prompt_file).resolve()) if (getattr(args, "prompt_file", "") or "").strip() else ""

    # Zero-disk-artifact blind-isolation barrier (#7): record the shared prompt ONCE before any target starts,
    # execute every sibling strictly in memory over anonymous kernel pipes (`--blind-in-memory`, ZERO temp/scratch
    # or ledger files anywhere on disk during execution!), and commit `cross_feedback` + session provenance ONLY
    # AFTER ALL targets exit!
    if not dry_run:
        append_event(
            repo,
            run_dir,
            role=args.from_role,
            event="cross_consult",
            summary=getattr(args, "summary", "") or f"{args.from_role} 向 {', '.join(targets)} 发起盲审并发只读评审",
            body=prompt_text,
            extra={
                "target": ",".join(targets),
                "targets": list(targets),
                "workdir": str(workdir),
                "blind_isolated": True,
            },
        )

    def _run_one(target: str) -> dict[str, Any]:
        t0 = time.monotonic()
        cmd = [
            sys.executable,
            loopctl_py,
            "consult",
            "--repo",
            str(repo),
            "--run-id",
            run_dir.name,
            "--workdir",
            str(workdir),
            "--from",
            str(args.from_role),
            "--to",
            target,
            "--transport",
            req_transport,
            "--timeout",
            str(timeout_sec),
            "--no-tmux",
            "--blind-in-memory",
            "--json",
        ]
        if prompt_file_arg:
            cmd.extend(["--prompt-file", prompt_file_arg])
        else:
            cmd.extend(["--prompt", prompt_text])
        if trust_repo:
            cmd.append("--trust-repo")
        if allow_coop_ro:
            cmd.append("--allow-cooperative-readonly")
        if getattr(args, "allow_nested", False):
            cmd.append("--allow-nested")
        if getattr(args, "summary", ""):
            cmd.extend(["--summary", str(args.summary)])
        if getattr(args, "reasoning_effort", ""):
            cmd.extend(["--reasoning-effort", str(args.reasoning_effort)])
        if getattr(args, "model", None):
            cmd.extend(["--model", str(args.model)])
        if dry_run:
            cmd.append("--dry-run")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        pgid = int(proc.pid)
        try:
            stdout_s, stderr_s = proc.communicate(timeout=timeout_sec + 30)
        except subprocess.TimeoutExpired:
            # Send SIGTERM first so child `consult` extracts any partial session ID & stops worker PGID cleanly!
            try:
                os.kill(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            out_to = ""
            err_to = ""
            try:
                out_to, err_to = proc.communicate(timeout=4.0)
            except subprocess.TimeoutExpired:
                acp_mod._terminate_process_group(proc, grace_sec=1.0, pgid_hint=pgid)
                try:
                    out_to, err_to = proc.communicate(timeout=1.0)
                except Exception:
                    pass
            parsed_to: dict[str, Any] = {}
            for raw_s in (out_to, err_to):
                s = (raw_s or "").strip()
                if s.startswith("{"):
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            parsed_to = obj
                            break
                    except json.JSONDecodeError:
                        pass
            return {
                "ok": False,
                "to": target,
                "returncode": 124,
                "session_id": str(parsed_to.get("session_id") or ""),
                "job_id": str(parsed_to.get("job_id") or ""),
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                "error": f"fanout target timed out after {timeout_sec}s",
            }

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        parsed: dict[str, Any] = {}
        for raw_s in (stdout_s, stderr_s):
            s = (raw_s or "").strip()
            if s.startswith("{"):
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        parsed = obj
                        break
                except json.JSONDecodeError:
                    pass
        ok = proc.returncode == 0 and bool(parsed.get("ok", True))
        res: dict[str, Any] = {
            "ok": ok,
            "to": target,
            "returncode": proc.returncode,
            "elapsed_ms": elapsed_ms,
            "dry_run": dry_run,
            "job_id": parsed.get("job_id", ""),
            "transport": parsed.get("transport", req_transport),
            "readonly_enforcement": parsed.get("readonly_enforcement", ""),
            "session_id": parsed.get("session_id", ""),
            "model": parsed.get("model", ""),
            "reply": parsed.get("reply", ""),
        }
        if dry_run and parsed.get("argv"):
            res["argv"] = parsed["argv"]
        if not ok:
            res["error"] = str(
                parsed.get("error")
                or parsed.get("stderr")
                or (stderr_s or stdout_s or f"exit {proc.returncode}").strip()
            )[:500]
        return res

    fanout_res = perf_mod.run_parallel_fanout(targets, _run_one, max_concurrency=concurrency)
    # Post-barrier atomic ledger commit: publish all sibling replies & provenance ONLY AFTER every blind target has exited!
    if not dry_run:
        for r in fanout_res.get("results") or []:
            r_sid = str(r.get("session_id") or "").strip()
            r_to = str(r.get("to") or "").strip()
            r_jid = str(r.get("job_id") or "").strip()
            if r_sid and r_to:
                _record_consult_session_provenance(run_dir, r_sid, harness=r_to, job_id=r_jid)
            if r.get("ok") and r_to:
                append_event(
                    repo,
                    run_dir,
                    role=r_to,
                    event="cross_feedback",
                    summary=f"{r_to} 返回只读盲审意见（回复给 {args.from_role}）",
                    body=str(r.get("reply") or ""),
                    extra={
                        "target": args.from_role,
                        "model": str(r.get("model") or ""),
                        "session_id": r_sid,
                        "job_id": r_jid,
                        "blind_isolated": True,
                    },
                )

    fanout_res["from"] = args.from_role
    fanout_res["dry_run"] = dry_run
    fanout_res["blind_isolated"] = True
    fanout_res["dialogue_md"] = str(run_dir / DIALOGUE_FILE)

    if getattr(args, "json", False) or compact:
        if compact:
            compact_out = {
                "ok": fanout_res["ok"],
                "compact": True,
                "blind_isolated": True,
                "wall_ms": fanout_res["wall_ms"],
                "speedup": fanout_res["parallel_speedup"],
                "results": [
                    {
                        "to": r.get("to", ""),
                        "ok": bool(r.get("ok")),
                        "ms": r.get("elapsed_ms", 0),
                        "tr": r.get("transport", ""),
                        "ro": r.get("readonly_enforcement", ""),
                        "reply": str(r.get("reply") or r.get("error") or "")[:240],
                    }
                    for r in fanout_res["results"]
                ],
            }
            print(json.dumps(compact_out, ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps(fanout_res, ensure_ascii=False, indent=2))
    else:
        print(perf_mod.render_fanout_comparison_markdown(fanout_res, compact=compact).rstrip())
    return 0 if fanout_res["ok"] else 1


def cmd_consult(args: argparse.Namespace) -> int:
    if "," in str(getattr(args, "to", "") or ""):
        return cmd_fanout(args)
    ok_depth, depth, next_env = check_recursion_depth(args.allow_nested)
    if not ok_depth:
        print(
            json.dumps(
                {"ok": False, "reason": "max_recursion_depth", "depth": depth},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    workdir = Path(args.workdir).resolve() if getattr(args, "workdir", "") else repo
    if not workdir.exists():
        raise FileNotFoundError(f"Workdir not found: {workdir}")
    branch = resolve_worktree_branch(workdir)

    prompt_text = read_prompt_or_body(args.prompt, args.prompt_file)
    if not prompt_text.strip():
        print(json.dumps({"ok": False, "error": "empty prompt"}, ensure_ascii=False), file=sys.stderr)
        return 1

    req_transport = (getattr(args, "transport", "") or "").strip().lower()
    use_pool = bool(getattr(args, "pool", False))
    trust_repo = bool(getattr(args, "trust_repo", False))
    allow_coop_ro = bool(getattr(args, "allow_cooperative_readonly", False))
    to_harness_id = str(args.to or "").strip().lower()
    to_spec = hreg.resolve_harness_spec(to_harness_id, repo=repo, trust_repo=trust_repo)
    if use_pool:
        if not (args.session_id or "").strip():
            raise ValueError("--pool requires an explicit non-empty --session-id (blind calls never share pooled workers)")
        if trust_repo or to_spec.origin == "repo_config":
            raise ValueError("--pool forbids --trust-repo / repo-defined harnesses; run without --pool")
        if (getattr(args, "provider", "") or "").strip():
            raise ValueError("--pool does not support per-job --provider override; run without --pool")
        if "acp" not in to_spec.transports:
            raise ValueError(f"--pool requires ACP transport, which harness {to_spec.id!r} does not support")
        if req_transport in ("", "auto"):
            req_transport = "acp"
        elif req_transport != "acp":
            raise ValueError(f"--pool requires --transport acp (got {req_transport!r})")
    eff_transport, transport_fb = hadapt.validate_harness_options(
        to_spec,
        mode="consult",
        model=resolve_harness_model(manifest, to_harness_id, args.model),
        reasoning_effort=(getattr(args, "reasoning_effort", "") or "").strip().lower(),
        session_id=(args.session_id or "").strip(),
        transport=req_transport,
        allow_cooperative_readonly=allow_coop_ro,
    )
    args.to = to_spec.id

    model = resolve_harness_model(manifest, args.to, args.model)
    reasoning_effort = (getattr(args, "reasoning_effort", "") or "").strip().lower()
    # Consult defaults to a fresh read-only session unless --session-id is explicitly requested
    sid = (args.session_id or "").strip()
    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    rand4 = secrets.token_hex(2)
    job_id = f"consult-{args.to}-{ts_tag}-{rand4}"
    blind_in_memory = bool(getattr(args, "blind_in_memory", False))
    if blind_in_memory and (getattr(args, "provider", "") or "").strip():
        raise ValueError("--blind-in-memory does not support per-job --provider override")
    blind_scratch_raw = (getattr(args, "blind_scratch_dir", "") or "").strip()
    blind_scratch_dir = Path(blind_scratch_raw).resolve() if blind_scratch_raw else None
    jobs_dir = blind_scratch_dir if blind_scratch_dir is not None else (run_dir / JOBS_DIR)
    reply_file = jobs_dir / f"{job_id}-reply.md"
    stdout_log = jobs_dir / f"{job_id}.jsonl"
    pid_file = jobs_dir / f"{job_id}.pid.json"
    exit_file = jobs_dir / f"{job_id}.exit.json"
    spec_file = jobs_dir / f"{job_id}.spec.json"
    prompt_file = (blind_scratch_dir / f"CONSULT-{job_id}.md") if blind_scratch_dir is not None else (run_dir / f"CONSULT-{job_id}.md")

    if not args.dry_run and not harness_bin(args.to, repo=repo, trust_repo=trust_repo):
        print(json.dumps({"ok": False, "error": f"{args.to} CLI not found"}, ensure_ascii=False), file=sys.stderr)
        return 1

    use_tmux = _should_use_tmux(getattr(args, "tmux", None)) if not args.dry_run else bool(
        getattr(args, "tmux", None) if getattr(args, "tmux", None) is not None else tmux_bin()
    )
    tmux_sess = _resolve_tmux_session_from_args(manifest, repo, args)
    explicit_tmux = bool((getattr(args, "tmux_session", "") or "").strip())
    win_name = sanitize_tmux_name(getattr(args, "label", "") or f"c-{args.to}", max_len=18)

    if blind_in_memory or use_pool:
        # Strict zero-disk-artifact invariant: blind_in_memory & pooled consults NEVER materialize temp provider configs/leases!
        provider_summary = None
        runtime_info = {"env_overrides": {}, "env_unset": [], "env_unset_prefixes": []}
    else:
        provider_summary, runtime_info = _resolve_provider_runtime_for_job(
            manifest,
            args.to,
            str(manifest.get("slug") or repo.name),
            job_id,
            workdir,
            repo=repo,
            explicit_provider=getattr(args, "provider", "") or "",
            dry_run=bool(args.dry_run),
            backend="wrapper",
            pid_file=str(pid_file),
        )
    rt_dir_str = str(runtime_info.get("runtime_dir") or "")
    raw_reply_file: Path | None = None

    def _cleanup_consult_prelaunch_artifacts() -> None:
        if raw_reply_file is not None:
            pf.cleanup_private_reply_path(raw_reply_file)
        if rt_dir_str:
            pf.release_runtime_lease(rt_dir_str, job_id=job_id)
            try:
                pf.cleanup_runtime_dir(rt_dir_str)
            except (OSError, ValueError):
                pass

    try:
        if args.to == "claude" and eff_transport in ("acp", "acpx") and (provider_summary or runtime_info.get("settings_file")):
            raise ValueError("Claude CC Switch `--provider` isolation requires `--transport native_cli` (not acp/acpx)")
        raw_reply_file = (
            pf.get_private_reply_path(str(manifest.get("run_id") or run_dir.name), job_id, "reply.raw.tmp")
            if (not args.dry_run and not blind_in_memory and args.to == "codex")
            else None
        )
        cli_model = model if (args.model or not provider_summary) else ""
        display_model = model or (provider_summary.get("model") if provider_summary else "") or ""

        blind_deny_paths = [Path(p).resolve() for p in (getattr(args, "blind_deny_dir", None) or ()) if str(p).strip()]
        if blind_scratch_dir is not None:
            blind_deny_paths.append(blind_scratch_dir)
        argv = build_consult_argv(
            args.to,
            workdir,
            prompt_text,
            model=cli_model,
            session_id=sid,
            reply_file=None if blind_in_memory else (reply_file if (args.dry_run or raw_reply_file is None) else raw_reply_file),
            reasoning_effort=reasoning_effort,
            claude_settings_file=str(runtime_info.get("settings_file") or ""),
            timeout=int(args.timeout),
            transport=eff_transport,
            repo_root=repo,
            trust_repo=trust_repo,
            allow_cooperative_readonly=allow_coop_ro,
            extra_deny_write_paths=blind_deny_paths or None,
            extra_deny_read_paths=blind_deny_paths or None,
            omit_codex_reply_file=blind_in_memory,
        )
    except BaseException:
        if not args.dry_run:
            _cleanup_consult_prelaunch_artifacts()
        raise

    ro_enforcement = (
        "acp_permission_and_sandbox"
        if eff_transport in ("acp", "acpx")
        else (
            "cli_enforced"
            if to_spec.readonly_tier == "cli_enforced"
            else ("macos_sandbox_exec" if acp_mod.sandbox_exec_available() else "cooperative_only_explicit")
        )
    )

    # --dry-run must have strictly ZERO disk or ledger side effects
    if args.dry_run:
        out = {
            "ok": True,
            "dry_run": True,
            "job_id": job_id,
            "from": args.from_role,
            "to": args.to,
            "transport": eff_transport,
            "transport_fallback": transport_fb,
            "readonly_enforcement": ro_enforcement,
            "workdir": str(workdir),
            "branch": branch,
            "tmux": use_tmux,
            "tmux_session": tmux_sess if use_tmux else "",
            "model": display_model,
            "provider": provider_summary,
            "reasoning_effort": reasoning_effort,
            "session_id": sid,
            "pooled": use_pool,
            "argv": argv,
            "dialogue_md": str(run_dir / DIALOGUE_FILE),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    # Zero-disk-artifact blind-in-memory execution path (used by `cmd_fanout` for 100% OS-level sibling isolation):
    # Captures stdout/stderr strictly via anonymous kernel pipes (ZERO files on disk for any sibling to read/modify)
    # and preserves partial session provenance even on timeout or SIGTERM!
    if blind_in_memory:
        env_unset_b = list(dict.fromkeys([str(k) for k in (runtime_info.get("env_unset") or ())] + list(acp_mod.GIT_INJECTION_ENV_VARS)))
        env_unset_pfx_b = [str(p) for p in (runtime_info.get("env_unset_prefixes") or ())]
        env_ov_b: dict[str, str] = {str(k): str(v) for k, v in (runtime_info.get("env_overrides") or {}).items()}
        env_ov_b["HARNESS_LOOP_DEPTH"] = next_env["HARNESS_LOOP_DEPTH"]
        env_ov_b["AGY_LOOP_DEPTH"] = next_env["AGY_LOOP_DEPTH"]
        proc_env_b = _apply_provider_env(
            next_env,
            env_unset=env_unset_b,
            env_unset_prefixes=env_unset_pfx_b,
            env_overrides=env_ov_b,
        )
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        proc_b: subprocess.Popen[bytes] | None = None
        rc_b = 1
        timed_out_b = False
        int_sig_b = 0
        try:
            with _SyncSignalGuard() as sig_b:
                proc_b = subprocess.Popen(
                    argv,
                    cwd=str(workdir),
                    env=proc_env_b,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                pgid_b = int(proc_b.pid)

                stop_drain_b = threading.Event()

                def _drain(stream: Any, dest: list[bytes]) -> None:
                    try:
                        fd_d = stream.fileno()
                        os.set_blocking(fd_d, False)
                    except (OSError, ValueError):
                        return
                    while not stop_drain_b.is_set():
                        try:
                            rl, _, _ = select.select([fd_d], [], [], 0.03)
                        except (OSError, ValueError):
                            break
                        if not rl:
                            continue
                        try:
                            chunk = os.read(fd_d, 8192)
                        except BlockingIOError:
                            continue
                        except OSError:
                            break
                        if not chunk:
                            break
                        dest.append(chunk)

                t_out = threading.Thread(target=_drain, args=(proc_b.stdout, out_chunks), daemon=True)
                t_err = threading.Thread(target=_drain, args=(proc_b.stderr, err_chunks), daemon=True)
                t_out.start()
                t_err.start()
                dl_b = time.monotonic() + max(int(args.timeout), 1)
                with perf_mod.KQueueWaiter() as kqw:
                    while proc_b.poll() is None:
                        if sig_b.signum:
                            int_sig_b = sig_b.signum
                            break
                        rem_b = dl_b - time.monotonic()
                        if rem_b <= 0:
                            timed_out_b = True
                            break
                        kqw.wait(min(rem_b, 0.2), pids=[proc_b.pid])
                if proc_b.poll() is None or timed_out_b or int_sig_b:
                    # 1.3s TERM grace strictly exceeds inner ACP/acpx bridge teardown (~0.7-1.05s) so child PGIDs are never orphaned!
                    acp_mod._terminate_process_group(proc_b, grace_sec=1.3, pgid_hint=pgid_b, total_budget_sec=1.7)
                    t_out.join(timeout=0.1)
                    t_err.join(timeout=0.1)
                else:
                    # Wait briefly for natural pipe EOF; if same-PGID helpers still hold stdout/stderr open, reap the PGID!
                    t_out.join(timeout=0.2)
                    t_err.join(timeout=0.2)
                    if t_out.is_alive() or t_err.is_alive() or acp_mod._pgid_alive(pgid_b):
                        acp_mod._terminate_process_group(proc_b, grace_sec=1.3, pgid_hint=pgid_b, total_budget_sec=1.7)
                        t_out.join(timeout=0.1)
                        t_err.join(timeout=0.1)
                stop_drain_b.set()
                for th_b, st_b in ((t_out, proc_b.stdout), (t_err, proc_b.stderr)):
                    if th_b.is_alive():
                        th_b.join(timeout=0.25)
                    if st_b is not None and not th_b.is_alive():
                        try:
                            st_b.close()
                        except OSError:
                            pass
                rc_b = int(proc_b.returncode if proc_b.returncode is not None else 1)
        finally:
            _cleanup_consult_prelaunch_artifacts()

        so_b = b"".join(out_chunks).decode("utf-8", errors="replace")
        se_b = b"".join(err_chunks).decode("utf-8", errors="replace")
        rep_b, sid_b = extract_reply_and_session(args.to, so_b, reply_file=None)
        if int_sig_b:
            print(json.dumps({"ok": False, "job_id": job_id, "session_id": sid_b, "interrupted_signal": int_sig_b}, ensure_ascii=False))
            return 128 + int_sig_b
        if timed_out_b:
            print(json.dumps({"ok": False, "job_id": job_id, "session_id": sid_b, "error": f"consult timeout after {args.timeout}s"}, ensure_ascii=False))
            return 1
        if rc_b != 0:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "job_id": job_id,
                        "session_id": sid_b,
                        "returncode": rc_b,
                        "stderr": pf.redact_secret_like_strings(se_b.strip()),
                        "error_output": pf.redact_secret_like_strings(rep_b),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1
        out_b = {
            "ok": True,
            "job_id": job_id,
            "from": args.from_role,
            "to": args.to,
            "transport": eff_transport,
            "readonly_enforcement": ro_enforcement,
            "workdir": str(workdir),
            "model": display_model,
            "reasoning_effort": reasoning_effort,
            "session_id": sid_b,
            "reply": rep_b,
            "dialogue_md": str(run_dir / DIALOGUE_FILE),
        }
        print(json.dumps(out_b, ensure_ascii=False, indent=2) if args.json else rep_b)
        return 0

    # Invariant (#4): determine write-session provenance BEFORE launch so BOTH pooled and normal consults
    # preserve `reused_write_session` & NEVER taint a caller-supplied write session!
    input_sid_is_known_write = bool(sid and _is_known_write_session_id(run_dir, manifest, sid))

    # Opt-in warm ACP worker pool via `loopd` (strictly requires explicit --session-id, never for blind calls)
    if use_pool:
        _cleanup_consult_prelaunch_artifacts()
        append_event(
            repo,
            run_dir,
            role=args.from_role,
            event="cross_consult",
            summary=args.summary or f"{args.from_role} 向 {args.to} 发起只读评审/咨询 (ACP Pool)",
            body=prompt_text,
            extra={
                "target": args.to,
                "model": display_model,
                "workdir": str(workdir),
                "job_id": job_id,
                "pooled": True,
                **({"reused_write_session": True} if input_sid_is_known_write else {}),
            },
        )
        loopd_mod.start_daemon_background()
        pool_resp = loopd_mod.query_daemon(
            "acp_pool_turn",
            {
                "repo": str(repo),
                "workdir": str(workdir),
                "harness": args.to,
                "session_id": sid,
                "prompt": prompt_text,
                "readonly": True,
                "model": cli_model,
                "reasoning_effort": reasoning_effort,
                "timeout": int(args.timeout),
                "trust_repo": False,
                "allow_cooperative_readonly": allow_coop_ro,
            },
            timeout=float(args.timeout) + 15.0,
        )
        if not pool_resp or not pool_resp.get("ok"):
            # Preserve consult provenance even if pooled turn failed after receiving a new session ID!
            err_sid_p = str((pool_resp or {}).get("session_id") or "").strip()
            if err_sid_p and err_sid_p != sid:
                _record_consult_session_provenance(run_dir, err_sid_p, harness=args.to, job_id=job_id)
            err_p = (pool_resp or {}).get("error") or "loopd acp_pool_turn failed"
            print(
                json.dumps(
                    {"ok": False, "job_id": job_id, "pooled": True, "session_id": err_sid_p or sid, "error": err_p},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1
        reply_p = str(pool_resp.get("reply") or "")
        final_sid_p = str(pool_resp.get("session_id") or sid)
        if sid and not input_sid_is_known_write:
            input_sid_is_known_write = _is_known_write_session_id(run_dir, manifest, sid)
        reused_write_sid_p = bool(input_sid_is_known_write and final_sid_p == sid)
        if final_sid_p and final_sid_p != sid:
            _record_consult_session_provenance(run_dir, final_sid_p, harness=args.to, job_id=job_id)
        fb_extra_p: dict[str, Any] = {
            "target": args.from_role,
            "session_id": final_sid_p,
            "job_id": job_id,
            "pooled": True,
        }
        if reused_write_sid_p:
            fb_extra_p["reused_write_session"] = True
        append_event(
            repo,
            run_dir,
            role=args.to,
            event="cross_feedback",
            summary=f"{args.to} 返回只读评审意见（ACP Pool, reused={pool_resp.get('pool_reused')}）",
            body=reply_p,
            extra=fb_extra_p,
        )
        out_p = {
            "ok": True,
            "job_id": job_id,
            "from": args.from_role,
            "to": args.to,
            "transport": "acp",
            "readonly_enforcement": pool_resp.get("enforcement_mode", ro_enforcement),
            "pooled": True,
            "pool_reused": bool(pool_resp.get("pool_reused")),
            "workdir": str(workdir),
            "session_id": final_sid_p,
            "reply": reply_p,
            "dialogue_md": str(run_dir / DIALOGUE_FILE),
        }
        print(json.dumps(out_p, ensure_ascii=False, indent=2) if args.json else reply_p)
        return 0

    try:
        jobs_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(prompt_file, prompt_text)
        if blind_scratch_dir is None:
            append_event(
                repo,
                run_dir,
                role=args.from_role,
                event="cross_consult",
                summary=args.summary or f"{args.from_role} 向 {args.to} 发起只读评审/咨询",
                body=prompt_text,
                extra={
                    "target": args.to,
                    "model": display_model,
                    "provider": (provider_summary or {}).get("name") or "",
                    "reasoning_effort": reasoning_effort,
                    "workdir": str(workdir),
                    "job_id": job_id,
                },
            )
    except BaseException:
        _cleanup_consult_prelaunch_artifacts()
        raise

    env_unset = list(dict.fromkeys([str(k) for k in (runtime_info.get("env_unset") or ())] + list(acp_mod.GIT_INJECTION_ENV_VARS)))
    env_unset_prefixes = [str(p) for p in (runtime_info.get("env_unset_prefixes") or ())]
    env_overrides: dict[str, str] = {
        str(k): str(v) for k, v in (runtime_info.get("env_overrides") or {}).items()
    }
    spawn_token = secrets.token_hex(8)
    env_overrides["HARNESS_LOOP_DEPTH"] = next_env["HARNESS_LOOP_DEPTH"]
    env_overrides["AGY_LOOP_DEPTH"] = next_env["AGY_LOOP_DEPTH"]
    env_overrides["HARNESS_LOOP_JOB_TOKEN"] = spawn_token
    proc_env = _apply_provider_env(
        next_env,
        env_unset=env_unset,
        env_unset_prefixes=env_unset_prefixes,
        env_overrides=env_overrides,
    )
    tmux_info: dict[str, Any] = {}
    returncode = 1
    stdout_text = ""
    stderr_text = ""
    job_meta: dict[str, Any] = {}
    consult_wrapper_proc: subprocess.Popen[bytes] | None = None
    worker_still_running = False
    launch_attempted = False
    starting_consult_meta: dict[str, Any] = {}
    def _rec_consult_job(meta: dict[str, Any], **kw: Any) -> None:
        if blind_scratch_dir is None:
            _record_job_in_manifest(repo, run_dir, meta, **kw)

    def _cancel_consult_slot(**kw: Any) -> None:
        if blind_scratch_dir is None:
            _cancel_reserved_dispatch_slot(repo, run_dir, **kw)

    with _SyncSignalGuard() as sig_guard:
        try:
            # Invariant (#3): BOTH `consult --tmux` AND `consult --no-tmux` pre-register STARTING slot and run
            # through the dedicated shared-PGID `_run-job` wrapper with continuous SIGINT/SIGTERM protection!
            starting_consult_meta: dict[str, Any] = {
                "job_id": job_id,
                "wave": "consult",
                "label": getattr(args, "label", "") or win_name,
                "harness": args.to,
                "backend": "wrapper",
                "role_name": "advisor",
                "mode": "consult",
                "sandbox": "read-only",
                "workdir": str(workdir),
                "branch": branch,
                "pid": 0,
                "child_pgid": 0,
                "wrapper_pid": 0,
                "launcher_pid": os.getpid(),
                "spawn_token": spawn_token,
                "model": display_model,
                "provider_id": (provider_summary or {}).get("id") or "",
                "provider_name": (provider_summary or {}).get("name") or "",
                "runtime_dir": rt_dir_str,
                "stdout_jsonl": str(stdout_log),
                "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                "last_msg_file": str(reply_file),
                "prompt_file": str(prompt_file),
                "pid_file": str(pid_file),
                "exit_file": str(exit_file),
                "input_session_id": sid,
                "reused_write_session": input_sid_is_known_write,
                "status": "STARTING",
                "started_at": now_iso(),
            }
            _rec_consult_job(
                starting_consult_meta, harness=args.to, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
            )
            if sig_guard.signum:
                _cancel_consult_slot(job_id=job_id, spawn_token=spawn_token, final_status="CANCELLED")
                print(json.dumps({"ok": False, "job_id": job_id, "stopped": True, "interrupted_signal": sig_guard.signum}, ensure_ascii=False))
                return 128 + sig_guard.signum
            spec_payload = {
                "job_id": job_id,
                "wave": "consult",
                "label": getattr(args, "label", "") or win_name,
                "harness": args.to,
                "model": display_model,
                "provider_name": (provider_summary or {}).get("name") or "",
                "reasoning_effort": reasoning_effort,
                "mode": "consult",
                "workdir": str(workdir),
                "branch": branch,
                "argv": argv,
                "env_unset": env_unset,
                "env_unset_prefixes": env_unset_prefixes,
                "env_overrides": env_overrides,
                "spawn_token": spawn_token,
                "runtime_dir": rt_dir_str,
                "repo": str(repo),
                "run_dir": str(run_dir),
                "force": True,
                "require_active_slot": blind_scratch_dir is None,
                "quiet_console": not use_tmux,
                "prompt_file": str(prompt_file),
                "stdout_jsonl": str(stdout_log),
                "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                "last_msg_file": str(reply_file),
                "pid_file": str(pid_file),
                "exit_file": str(exit_file),
                "resume_hint": f"cd {shlex.quote(str(workdir))} && codex resume {shlex.quote(sid)}" if (args.to == "codex" and sid) else "",
            }
            _atomic_write_text(spec_file, json.dumps(spec_payload, ensure_ascii=False, indent=2))
            launch_attempted = True
            worker_still_running = True
            consult_wrapper_proc: subprocess.Popen[bytes] | None = None
            if use_tmux:
                try:
                    tmux_info = _launch_in_tmux(
                        tmux_sess,
                        repo,
                        spec_path=spec_file,
                        win_name=win_name,
                        workdir=workdir,
                        pid_file=pid_file,
                        wait_for_child_pid=True,
                        run_id=str(manifest.get("run_id") or run_dir.name),
                        cancel_check=lambda: bool(sig_guard.signum),
                    )
                except BaseException:
                    stop_u_c, _ = _mark_slot_cancel_and_verify_uncertain_launch(
                        repo, run_dir, workdir,
                        job_id=job_id, spawn_token=spawn_token,
                        harness=args.to, backend="wrapper",
                        tmux_sess=tmux_sess, win_name=win_name, pid_file=pid_file, sid=sid,
                    )
                    worker_still_running = not stop_u_c
                    _cancel_consult_slot(
                        job_id=job_id, spawn_token=spawn_token,
                        final_status="STOPPED" if stop_u_c else "STOP_FAILED",
                        job_updates=starting_consult_meta,
                    )
                    raise
                c_pid = tmux_info["child_pid"] or tmux_info["tmux_pane_pid"]
                c_pgid = int(tmux_info.get("child_pgid") or 0)
                c_wpid = int(tmux_info.get("tmux_pane_pid") or 0)
            else:
                try:
                    consult_wrapper_proc = subprocess.Popen(
                        [sys.executable, str(Path(__file__).resolve()), "_run-job", "--spec", str(spec_file)],
                        cwd=str(workdir),
                        env=proc_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                except BaseException:
                    stop_u_c, _ = _mark_slot_cancel_and_verify_uncertain_launch(
                        repo, run_dir, workdir,
                        job_id=job_id, spawn_token=spawn_token,
                        harness=args.to, backend="wrapper",
                        pid_file=pid_file, sid=sid,
                    )
                    worker_still_running = not stop_u_c
                    _cancel_consult_slot(
                        job_id=job_id, spawn_token=spawn_token,
                        final_status="STOPPED" if stop_u_c else "STOP_FAILED",
                        job_updates=starting_consult_meta,
                    )
                    raise
                c_wpid = consult_wrapper_proc.pid
                c_pgid = c_wpid
                c_pid = c_wpid
                pid_wait_dl = time.monotonic() + 2.0
                while time.monotonic() < pid_wait_dl:
                    if sig_guard.signum:
                        break
                    if pid_file.exists():
                        try:
                            pdata = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
                            cpid = int(pdata.get("child_pid") or 0)
                            cpgid = int(pdata.get("child_pgid") or 0)
                            if cpgid > 1:
                                c_pgid = cpgid
                            if cpid > 0:
                                c_pid = cpid
                                break
                        except (OSError, json.JSONDecodeError, ValueError):
                            pass
                    if exit_file.exists() or consult_wrapper_proc.poll() is not None:
                        break
                    time.sleep(0.05)

            job_meta = {
                "job_id": job_id,
                "wave": "consult",
                "label": getattr(args, "label", "") or win_name,
                "harness": args.to,
                "backend": "wrapper",
                "role_name": "advisor",
                "mode": "consult",
                "sandbox": "read-only",
                "workdir": str(workdir),
                "branch": branch,
                "pid": c_pid,
                "child_pgid": c_pgid,
                "wrapper_pid": c_wpid,
                "spawn_token": spawn_token,
                "tmux_session": tmux_info.get("tmux_session", ""),
                "tmux_window_index": tmux_info.get("tmux_window_index"),
                "tmux_window_id": tmux_info.get("tmux_window_id", ""),
                "tmux_window_name": win_name if use_tmux else "",
                "tmux_pane_id": tmux_info.get("tmux_pane_id", ""),
                "tmux_target": tmux_info.get("tmux_target", ""),
                "explicit_tmux_session": explicit_tmux if use_tmux else False,
                "model": display_model,
                "provider_id": (provider_summary or {}).get("id") or "",
                "provider_name": (provider_summary or {}).get("name") or "",
                "runtime_dir": rt_dir_str,
                "stdout_jsonl": str(stdout_log),
                "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                "last_msg_file": str(reply_file),
                "prompt_file": str(prompt_file),
                "pid_file": str(pid_file),
                "exit_file": str(exit_file),
                "input_session_id": sid,
                "reused_write_session": input_sid_is_known_write,
                "status": "RUNNING",
                "started_at": now_iso(),
            }
            def _capture_partial_consult_sid() -> str:
                """Extract & record any newly created consult session ID from partial stdout_log on timeout/interrupt."""
                ok_p, raw_p = _safe_read_job_artifact_text(stdout_log)
                if not ok_p or not raw_p:
                    return ""
                _, psid = extract_reply_and_session(args.to, raw_p, reply_file=None)
                if psid and (not sid or psid != sid):
                    if blind_scratch_dir is None:
                        _record_consult_session_provenance(run_dir, psid, harness=args.to, job_id=job_id)
                    return psid
                return ""

            if sig_guard.signum:
                stop_ok_i, _, _ = _stop_job_worker_checked(job_meta, args.to, workdir, sid)
                if consult_wrapper_proc is not None:
                    try:
                        consult_wrapper_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                if stop_ok_i:
                    _publish_redacted_reply_file(raw_reply_file, reply_file)
                partial_sid_start = _capture_partial_consult_sid()
                worker_still_running = not stop_ok_i
                job_meta["status"] = "STOPPED" if stop_ok_i else "STOP_FAILED"
                job_meta["finished_at"] = now_iso()
                _rec_consult_job(
                    job_meta, harness=args.to, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
                )
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "job_id": job_id,
                            "session_id": partial_sid_start,
                            "stopped": stop_ok_i,
                            "interrupted_signal": sig_guard.signum,
                        },
                        ensure_ascii=False,
                    )
                )
                return 128 + sig_guard.signum

            if rt_dir_str:
                pf.update_runtime_lease(
                    rt_dir_str,
                    expected_job_id=job_id,
                    state="RUNNING",
                    worker_pid=c_pid,
                    worker_pgid=c_pgid,
                    wrapper_pid=c_wpid,
                )
            _rec_consult_job(
                job_meta, harness=args.to, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
            )

            deadline = time.monotonic() + max(int(args.timeout), 1)
            exit_data, int_sig, int_stopped = _wait_for_wrapper_exit_with_signals(
                job_meta,
                harness=args.to,
                workdir=workdir,
                sid=sid,
                deadline=deadline,
                wrapper_proc=consult_wrapper_proc,
                poll_interval=0.15 if use_tmux else 0.08,
                sig_guard=sig_guard,
            )

            if int_sig:
                if int_stopped:
                    _publish_redacted_reply_file(raw_reply_file, reply_file)
                partial_sid_i = _capture_partial_consult_sid()
                worker_still_running = not int_stopped
                job_meta["status"] = "STOPPED" if int_stopped else "STOP_FAILED"
                job_meta["finished_at"] = now_iso()
                _rec_consult_job(
                    job_meta, harness=args.to, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
                )
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "job_id": job_id,
                            "session_id": partial_sid_i,
                            "stopped": int_stopped,
                            "interrupted_signal": int_sig,
                        },
                        ensure_ascii=False,
                    )
                )
                return 128 + int_sig
            if exit_data is None:
                stop_ok, _, _ = _stop_job_worker_checked(job_meta, args.to, workdir, sid)
                if consult_wrapper_proc is not None:
                    try:
                        consult_wrapper_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                if stop_ok:
                    _publish_redacted_reply_file(raw_reply_file, reply_file)
                partial_sid_t = _capture_partial_consult_sid()
                worker_still_running = not stop_ok
                is_to = time.monotonic() >= deadline
                job_meta["status"] = "TIMEOUT" if is_to else "PROCESS_EXITED_FAILED"
                job_meta["finished_at"] = now_iso()
                _rec_consult_job(
                    job_meta, harness=args.to, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
                )
                err_msg = f"consult timeout after {args.timeout}s" if is_to else "consult wrapper exited without exit_file"
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "job_id": job_id,
                            "session_id": partial_sid_t,
                            "tmux_target": tmux_info.get("tmux_target"),
                            "stopped": stop_ok,
                            "error": err_msg,
                        },
                        ensure_ascii=False,
                    )
                )
                return 1
            if consult_wrapper_proc is not None:
                try:
                    consult_wrapper_proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            worker_still_running = (exit_data.get("group_stopped", True) is False) or (
                consult_wrapper_proc is not None and consult_wrapper_proc.poll() is None
            )
            returncode = 0 if _exit_data_is_clean_completed(exit_data) else (int(exit_data.get("exit_code", 1)) or 1)
            ok_so_c, stdout_text, err_so_c = _safe_read_job_artifact_strict(stdout_log)
            stderr_log = stdout_log.with_suffix(".stderr.log")
            ok_se_c, stderr_text, err_se_c = _safe_read_job_artifact_strict(stderr_log)
            if not ok_so_c:
                stderr_text = f"{stderr_text}\n{err_so_c}".strip() if stderr_text else err_so_c
                if returncode == 0:
                    returncode = 1
            if not ok_se_c:
                stderr_text = f"{stderr_text}\n{err_se_c}".strip() if stderr_text else err_se_c
                if returncode == 0:
                    returncode = 1
            job_meta["exit_code"] = returncode
            job_meta["finished_at"] = exit_data.get("finished_at") or now_iso()
        except BaseException:
            # Invariant (#5): if ANY exception (e.g. manifest write error, lease error, KeyboardInterrupt) escapes
            # AFTER worker launch, stop the live worker cleanly before releasing resources!
            if worker_still_running:
                stop_target_c = job_meta if job_meta else {
                    "job_id": job_id,
                    "harness": args.to,
                    "backend": "wrapper",
                    "workdir": str(workdir),
                    "pid_file": str(pid_file),
                    "wrapper_pid": consult_wrapper_proc.pid if consult_wrapper_proc is not None else 0,
                    "tmux_window_id": tmux_info.get("tmux_window_id", ""),
                    "tmux_target": tmux_info.get("tmux_target", ""),
                    "spawn_token": spawn_token,
                    "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                    "last_msg_file": str(reply_file),
                }
                stop_ok_c_ex, _, _ = _stop_job_worker_checked(stop_target_c, args.to, workdir, sid)
                if consult_wrapper_proc is not None:
                    try:
                        consult_wrapper_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                worker_still_running = not stop_ok_c_ex
                try:
                    stop_target_c["status"] = "STOPPED" if stop_ok_c_ex else "STOP_FAILED"
                    stop_target_c["finished_at"] = now_iso()
                    _rec_consult_job(
                        stop_target_c, harness=args.to, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
                    )
                except Exception:
                    pass
            elif not launch_attempted:
                # Invariant (#2): pre-launch failure (e.g. ENOSPC writing `.spec.json`) MUST roll back STARTING slot!
                try:
                    _cancel_consult_slot(
                        job_id=job_id,
                        spawn_token=spawn_token,
                        final_status="CANCELLED",
                        job_updates=starting_consult_meta or None,
                    )
                except Exception:
                    pass
            raise
        finally:
            if not worker_still_running:
                pub_ok_c, pub_err_c = _publish_redacted_reply_file(raw_reply_file, reply_file)
                if rt_dir_str:
                    pf.release_runtime_lease(rt_dir_str, job_id=job_id)
                    try:
                        pf.cleanup_runtime_dir(rt_dir_str)
                        if job_meta and not Path(rt_dir_str).exists():
                            job_meta["runtime_dir"] = ""
                    except (OSError, ValueError):
                        pass

    effective_reply_file_c: Path | None = reply_file
    if not locals().get("pub_ok_c", True):
        effective_reply_file_c = None
        err_c = str(locals().get("pub_err_c") or "reply publish rejected")
        stderr_text = f"{stderr_text}\n{err_c}".strip() if stderr_text else err_c
        if returncode == 0:
            returncode = 1
    elif reply_file.exists():
        ok_rf_c, reason_rf_c = _validate_public_reply_path(reply_file)
        if not ok_rf_c:
            effective_reply_file_c = None
            err_c = f"refusing untrusted/symlinked public reply path ({reason_rf_c}): {reply_file}"
            stderr_text = f"{stderr_text}\n{err_c}".strip() if stderr_text else err_c
            if returncode == 0:
                returncode = 1
        else:
            try:
                raw_rf = _read_public_reply_text(reply_file)
                safe_rf = pf.redact_secret_like_strings(raw_rf)
                if safe_rf != raw_rf:
                    _atomic_write_text(reply_file, safe_rf)
            except (OSError, RuntimeError):
                effective_reply_file_c = None
    reply_text, new_sid = extract_reply_and_session(args.to, stdout_text, reply_file=effective_reply_file_c)
    # Invariant (#4/#5): ONLY record sessions CREATED by this consultation (`new_sid` when no input `--session-id`
    # was supplied, or when child forked to a distinct `new_sid != sid`), NEVER taint an input write `--session-id`!
    if sid and not input_sid_is_known_write:
        input_sid_is_known_write = _is_known_write_session_id(run_dir, manifest, sid)
    created_consult_sid = new_sid if (new_sid and (not sid or new_sid != sid)) else ""
    if created_consult_sid and blind_scratch_dir is None:
        _record_consult_session_provenance(run_dir, created_consult_sid, harness=args.to, job_id=job_id)
    # Non-zero exit code MUST ALWAYS fail — never return ok=True or bind session on CLI failure!
    if returncode != 0:
        if job_meta:
            job_meta["status"] = "PROCESS_EXITED_FAILED"
            if input_sid_is_known_write:
                job_meta["reused_write_session"] = True
            _rec_consult_job(job_meta, harness=args.to, model=display_model, tmux_sess=tmux_sess if use_tmux else "")
        print(
            json.dumps(
                {
                    "ok": False,
                    "job_id": job_id,
                    "session_id": created_consult_sid or new_sid,
                    "returncode": returncode,
                    "stderr": pf.redact_secret_like_strings(stderr_text.strip()),
                    "stdout": pf.redact_secret_like_strings(stdout_text.strip()),
                    "error_output": pf.redact_secret_like_strings(reply_text),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    final_sid = new_sid or sid
    reused_write_sid = bool(input_sid_is_known_write and final_sid == sid)
    if job_meta:
        job_meta["status"] = "COMPLETED"
        job_meta["session_id"] = final_sid
        if reused_write_sid:
            job_meta["reused_write_session"] = True
        _rec_consult_job(
            job_meta,
            harness=args.to,
            session_id=final_sid,
            model=display_model,
            tmux_sess=tmux_sess if use_tmux else "",
        )

    if blind_scratch_dir is None:
        fb_extra: dict[str, Any] = {
            "target": args.from_role,
            "model": display_model,
            "provider": (provider_summary or {}).get("name") or "",
            "session_id": final_sid,
            "job_id": job_id,
        }
        if reused_write_sid:
            fb_extra["reused_write_session"] = True
        append_event(
            repo,
            run_dir,
            role=args.to,
            event="cross_feedback",
            summary=f"{args.to} 返回只读评审意见（回复给 {args.from_role}）",
            body=reply_text,
            extra=fb_extra,
        )
    out: dict[str, Any] = {
        "ok": True,
        "job_id": job_id,
        "from": args.from_role,
        "to": args.to,
        "transport": eff_transport,
        "readonly_enforcement": ro_enforcement,
        "workdir": str(workdir),
        "model": display_model,
        "provider": provider_summary,
        "reasoning_effort": reasoning_effort,
        "session_id": final_sid,
        "reply": reply_text,
        "dialogue_md": str(run_dir / DIALOGUE_FILE),
    }
    if tmux_info:
        out["tmux_target"] = tmux_info.get("tmux_target")
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else reply_text)
    return 0


def _find_rework_session_for_workdir(
    manifest: dict[str, Any], harness: str, workdir: Path, *, run_dir: Path | None = None
) -> str:
    """Find the most recent write session_id for the exact same (harness, workdir) for --rework."""
    for j in reversed(manifest.get("jobs") or []):
        if not isinstance(j, dict):
            continue
        if j.get("mode", "write") != "write" or j.get("harness") != harness:
            continue
        if str(j.get("sandbox") or "").strip().lower() == "read-only":
            continue
        if _same_physical_dir(j.get("workdir"), workdir) and j.get("session_id"):
            cand = str(j["session_id"]).strip()
            if cand and (run_dir is None or not _is_consult_session_id(run_dir, manifest, cand)):
                return cand
    return ""


def cmd_delegate(args: argparse.Namespace) -> int:
    ok_depth, depth, next_env = check_recursion_depth(args.allow_nested)
    if not ok_depth:
        print(
            json.dumps(
                {"ok": False, "reason": "max_recursion_depth", "depth": depth},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)
    is_rework = bool(getattr(args, "rework", False))
    ok_guard, guard_rc = _enforce_dispatch_loop_guards(
        repo,
        run_dir,
        manifest,
        from_role=args.from_role,
        is_rework=is_rework,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    if not ok_guard:
        return int(guard_rc or 2)

    track = (getattr(args, "track", "") or "").strip()

    to_harness = (getattr(args, "to", "") or "").strip().lower()
    if not to_harness and track:
        t_spec = (manifest.get("roster") or {}).get("tracks", {}).get(track)
        if isinstance(t_spec, dict) and t_spec.get("harness"):
            to_harness = str(t_spec["harness"])
    if not to_harness:
        r_spec = (manifest.get("roster") or {}).get(args.role_name)
        if isinstance(r_spec, dict) and r_spec.get("harness"):
            to_harness = str(r_spec["harness"])
    trust_repo = bool(getattr(args, "trust_repo", False))
    req_transport = (getattr(args, "transport", "") or "").strip().lower()
    if not to_harness:
        raise ValueError("Specify --to <harness> or valid --track")
    to_spec = hreg.resolve_harness_spec(to_harness, repo=repo, trust_repo=trust_repo)
    to_harness = to_spec.id

    workdir = Path(args.workdir).resolve() if getattr(args, "workdir", "") else repo
    if not workdir.exists():
        raise FileNotFoundError(f"Workdir not found: {workdir}")
    branch = resolve_worktree_branch(workdir)

    prompt_text = read_prompt_or_body(args.prompt, args.prompt_file)
    if not prompt_text.strip():
        print(json.dumps({"ok": False, "error": "empty prompt"}, ensure_ascii=False), file=sys.stderr)
        return 1

    model = resolve_harness_model(manifest, to_harness, args.model, role_name=args.role_name, track=track or None)
    reasoning_effort = (getattr(args, "reasoning_effort", "") or "").strip().lower()
    # Explicit session isolation: never bleed sessions across parallel worktrees or from consult slots.
    sid = (args.session_id or "").strip()
    if not sid and is_rework:
        sid = _find_rework_session_for_workdir(manifest, to_harness, workdir, run_dir=run_dir)
    if sid and _is_consult_session_id(run_dir, manifest, sid):
        print(
            json.dumps(
                {
                    "ok": False,
                    "dispatched": False,
                    "reason": "consult_session_write_forbidden",
                    "session_id": sid,
                    "hint": "该会话来自只读咨询（consult / cross_feedback），禁止向其派发写入或返工任务；请改用写入会话 ID 或不传 --session-id 新起会话。",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    use_ultracode = False
    if to_harness == "claude":
        use_ultracode = (
            args.ultracode
            if args.ultracode is not None
            else manifest.get("complexity", "complex") == "complex"
        )
        prompt_text = apply_ultracode_prefix(prompt_text, use_ultracode)

    wave = (getattr(args, "wave", "") or "").strip()
    label = (getattr(args, "label", "") or "").strip()
    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    rand4 = secrets.token_hex(2)
    label_slug = sanitize_tmux_name(label or track or args.role_name, max_len=16)
    job_id = f"{to_harness}-{label_slug}-{ts_tag}-{rand4}"
    prompt_file = run_dir / f"DELEGATE-{job_id}.md"
    session_name = args.name or f"{manifest.get('slug')}: {label or track or args.role_name} [{rand4}]"

    eff_transport, transport_fb = hadapt.validate_harness_options(
        to_spec,
        mode="delegate",
        model=model,
        reasoning_effort=reasoning_effort,
        session_id=sid,
        transport=req_transport,
    )
    if not args.dry_run and not harness_bin(to_harness, repo=repo, trust_repo=trust_repo):
        print(json.dumps({"ok": False, "error": f"{to_harness} CLI not found"}, file=sys.stderr, ensure_ascii=False))
        return 1

    jobs_dir = run_dir / JOBS_DIR
    stdout_log = jobs_dir / f"{job_id}.jsonl"
    last_msg_file = jobs_dir / f"{job_id}-last.md"
    sync_mode = bool(args.sync)
    pid_file = jobs_dir / f"{job_id}.pid.json"
    exit_file = jobs_dir / f"{job_id}.exit.json"
    spec_file = jobs_dir / f"{job_id}.spec.json"
    del_backend = "claude_bg" if (to_harness == "claude" and not sync_mode and eff_transport == "native_cli") else "wrapper"

    # Validate explicit --tmux availability and --fallback selectors BEFORE materializing credentials or reply files!
    use_tmux = _should_use_tmux(getattr(args, "tmux", None)) if not args.dry_run else bool(
        getattr(args, "tmux", None) if getattr(args, "tmux", None) is not None else tmux_bin()
    )
    tmux_sess = _resolve_tmux_session_from_args(manifest, repo, args)
    explicit_tmux = bool((getattr(args, "tmux_session", "") or "").strip())
    sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
    sock_flag = f"-L {sock} " if sock else ""
    win_name = sanitize_tmux_name(label or track or f"{to_harness}-{args.role_name}", max_len=18)
    next_round = int(manifest.get("round", 0)) + (1 if is_rework else 0)

    fallback_raw = (getattr(args, "fallback", "") or "").strip()
    if fallback_raw:
        if to_harness not in pf.SUPPORTED_PROVIDER_HARNESSES:
            raise ValueError(f"--fallback is only supported for {', '.join(pf.SUPPORTED_PROVIDER_HARNESSES)}, not {to_harness!r}")
        # Pre-validate fallback selectors without materializing credentials yet
        pf.expand_fallback_specs(to_harness, fallback_raw)

    provider_summary, runtime_info = _resolve_provider_runtime_for_job(
        manifest,
        to_harness,
        str(manifest.get("slug") or repo.name),
        job_id,
        workdir,
        repo=repo,
        explicit_provider=getattr(args, "provider", "") or "",
        dry_run=bool(args.dry_run),
        backend=del_backend,
        session_name=session_name,
        pid_file=str(pid_file) if del_backend == "wrapper" else "",
    )
    cli_model = model if (args.model or not provider_summary) else ""
    display_model = model or (provider_summary.get("model") if provider_summary else "") or ""

    raw_reply_file: Path | None = None
    fallback_providers: list[dict[str, Any]] = []
    try:
        if to_harness == "claude" and eff_transport in ("acp", "acpx") and (provider_summary or runtime_info.get("settings_file")):
            raise ValueError("Claude CC Switch `--provider` isolation requires `--transport native_cli` (not acp/acpx)")
        # Invariant (#7): allocate Codex private raw reply path inside the runtime cleanup guard AFTER CLI validation
        # and BEFORE reserving STARTING slot so any error leaves zero leaked runtime or reply artifacts!
        raw_reply_file = (
            pf.get_private_reply_path(str(manifest.get("run_id") or run_dir.name), job_id, "last.raw.tmp")
            if (not args.dry_run and to_harness == "codex")
            else None
        )
        if fallback_raw:
            exclude = [provider_summary["id"]] if provider_summary else []
            fallback_providers = pf.expand_fallback_specs(to_harness, fallback_raw, exclude_ids=exclude)
        else:
            policy = (manifest.get("failover") or {}).get(to_harness)
            if isinstance(policy, dict) and isinstance(policy.get("fallback_providers"), list):
                fallback_providers = list(policy["fallback_providers"])

        argv = build_delegate_argv(
            to_harness,
            workdir,
            prompt_text,
            model=cli_model,
            session_id=sid,
            session_name=session_name,
            sandbox=args.sandbox,
            last_msg_file=last_msg_file if (args.dry_run or raw_reply_file is None) else raw_reply_file,
            sync=sync_mode,
            reasoning_effort=reasoning_effort,
            claude_settings_file=str(runtime_info.get("settings_file") or ""),
            timeout=int(args.timeout) if sync_mode else 0,
            transport=eff_transport,
            repo_root=repo,
            trust_repo=trust_repo,
        )
    except BaseException:
        if raw_reply_file is not None:
            pf.cleanup_private_reply_path(raw_reply_file)
        rt_pre = str(runtime_info.get("runtime_dir") or "")
        if rt_pre and not args.dry_run:
            pf.release_runtime_lease(rt_pre, job_id=job_id)
            try:
                pf.cleanup_runtime_dir(rt_pre)
            except (OSError, ValueError):
                pass
        raise

    # --dry-run must have strictly ZERO disk, manifest, or event side effects
    if args.dry_run:
        out = {
            "ok": True,
            "dry_run": True,
            "dispatched": False,
            "job_id": job_id,
            "from": args.from_role,
            "to": to_harness,
            "transport": eff_transport,
            "transport_fallback": transport_fb,
            "role_name": args.role_name,
            "rework": is_rework,
            "round": next_round,
            "track": track,
            "wave": wave,
            "label": label,
            "workdir": str(workdir),
            "branch": branch,
            "tmux": use_tmux,
            "tmux_session": tmux_sess if use_tmux else "",
            "tmux_window_name": win_name if use_tmux else "",
            "model": display_model,
            "provider": provider_summary,
            "fallback_providers": fallback_providers,
            "reasoning_effort": reasoning_effort,
            "ultracode": use_ultracode,
            "sync": sync_mode,
            "argv": argv,
            "prompt_file": str(prompt_file),
            "dialogue_md": str(run_dir / DIALOGUE_FILE),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    def _cleanup_unsent_runtime() -> None:
        if raw_reply_file is not None:
            pf.cleanup_private_reply_path(raw_reply_file)
        if runtime_info.get("runtime_dir"):
            pf.release_runtime_lease(runtime_info["runtime_dir"], job_id=job_id)
            try:
                pf.cleanup_runtime_dir(runtime_info["runtime_dir"])
            except (OSError, ValueError):
                pass

    # Query Claude agents outside locks, then atomically claim workdir writer lock AND reserve manifest slot!
    claude_agents_checked = query_claude_agents_checked(workdir)
    claude_agents = claude_agents_checked[1] if claude_agents_checked[0] else []
    pre_existing_claude_ids = {str(a.get("id") or "") for a in claude_agents if a.get("id")}
    if to_harness == "claude" and sid:
        matched_i = next((a for a in claude_agents if a.get("sessionId") == sid), None)
        if matched_i and matched_i.get("kind") == "interactive":
            _cleanup_unsent_runtime()
            _atomic_write_text(prompt_file, prompt_text)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dispatched": False,
                        "delivery_mode": "manual_paste_to_interactive_session",
                        "workdir": str(workdir),
                        "session_id": sid,
                        "resume_cmd": f'cd "{workdir}" && claude --resume {sid}',
                        "prompt_file": str(prompt_file),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

    ok_claim, claim_conflicts, spawn_token = _acquire_workdir_writer_claim(
        repo,
        workdir,
        run_id=str(manifest.get("run_id") or run_dir.name),
        job_id=job_id,
        harness=to_harness,
        backend=del_backend,
        session_name=session_name,
        pid_file=str(pid_file) if del_backend == "wrapper" else "",
        exit_file=str(exit_file) if del_backend == "wrapper" else "",
        claude_agents_checked=claude_agents_checked,
        force=bool(args.force),
    )
    if not ok_claim:
        _cleanup_unsent_runtime()
        print(
            json.dumps(
                {"ok": False, "dispatched": False, "reason": "active_writer_conflict", "workdir": str(workdir), "conflicts": claim_conflicts},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    if not args.force:
        manifest_conflicts = find_active_write_conflicts(
            repo,
            load_manifest(run_dir),
            target_workdir=workdir,
            claude_agents_checked=claude_agents_checked,
            ignore_job_ids={job_id},
        )
        if manifest_conflicts:
            _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
            _cleanup_unsent_runtime()
            print(
                json.dumps(
                    {"ok": False, "dispatched": False, "reason": "active_writer_conflict", "workdir": str(workdir), "conflicts": manifest_conflicts},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

    # Atomic phase + rework round reservation + STARTING registration under _manifest_lock!
    ok_res, res_rc, next_round, res_err = _reserve_dispatch_slot(
        repo,
        run_dir,
        job_id=job_id,
        harness=to_harness,
        workdir=workdir,
        branch=branch,
        spawn_token=spawn_token,
        from_role=args.from_role,
        is_rework=is_rework,
        force=bool(args.force),
        role_name=args.role_name,
        label=label or win_name,
        wave=wave,
        track=track,
        mode="write",
        sandbox=args.sandbox,
        session_name=session_name,
        backend=del_backend,
        pid_file=str(pid_file) if del_backend == "wrapper" else "",
        exit_file=str(exit_file) if del_backend == "wrapper" else "",
        stdout_jsonl=str(stdout_log) if del_backend == "wrapper" else "",
        runtime_dir=str(runtime_info.get("runtime_dir") or ""),
        raw_reply_file=str(raw_reply_file) if raw_reply_file else "",
        last_msg_file=str(last_msg_file),
    )
    if not ok_res:
        _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
        _cleanup_unsent_runtime()
        print(json.dumps(res_err, ensure_ascii=False, indent=2))
        return int(res_rc or 2)

    # Invariant (#3): once slot + writer claim + runtime are reserved, wrap prompt file write AND dispatch prep
    # in rollback so pre-launch I/O errors (e.g. ENOSPC writing DELEGATE-*.md) roll back round/claim/runtime cleanly!
    try:
        jobs_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(prompt_file, prompt_text)
    except BaseException:
        _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, rollback_round=is_rework)
        _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
        _cleanup_unsent_runtime()
        raise

    phase_hint = "CC_EXECUTING" if to_harness == "claude" else f"{to_harness.upper()}_EXECUTING"
    del_event = "rework" if is_rework else "delegate_task"
    del_verdict = "NEEDS_FIX" if is_rework else ("PENDING" if manifest.get("verdict") == "PASS" else None)
    default_summary = (
        f"{args.from_role} 发起第 {next_round} 轮返工 ({label or track or args.role_name}) 给 {to_harness}"
        if is_rework
        else f"{args.from_role} 派发 {label or track or args.role_name} 任务给 {to_harness}"
    )

    if not sync_mode:
        try:
            spawned = _spawn_worker_job(
                repo=repo,
                run_dir=run_dir,
                manifest=manifest,
                next_env=next_env,
                to_harness=to_harness,
                workdir=workdir,
                branch=branch,
                job_id=job_id,
                wave=wave,
                track=track,
                label=label,
                win_name=win_name,
                role_name=args.role_name,
                cli_model=cli_model,
                display_model=display_model,
                reasoning_effort=reasoning_effort,
                sid=sid,
                session_name=session_name,
                prompt_text=prompt_text,
                prompt_file=prompt_file,
                sandbox=args.sandbox,
                use_ultracode=use_ultracode,
                use_tmux=use_tmux,
                tmux_sess=tmux_sess,
                provider_summary=provider_summary,
                runtime_info=runtime_info,
                fallback_providers=fallback_providers,
                extra_job_fields={
                    "recovery_mode": (getattr(args, "recovery_mode", "") or "").strip().lower(),
                    "failover_count": 0,
                    "tried_providers": [provider_summary["id"]] if provider_summary else [],
                    "spawn_token": spawn_token,
                    "explicit_tmux_session": explicit_tmux,
                    "force_commit": bool(args.force),
                    "pre_existing_claude_ids": pre_existing_claude_ids,
                    "pre_claude_snapshot_ok": bool(claude_agents_checked[0]),
                    "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                    "transport": eff_transport,
                    "trust_repo": trust_repo,
                },
            )
        except BaseException as exc:
            sp_st = getattr(exc, "_harness_loop_spawn_state", None)
            sp_jm = sp_st.get("job_meta") if isinstance(sp_st, dict) else None
            if isinstance(sp_st, dict) and sp_st.get("launched"):
                if sp_st.get("stopped_ok"):
                    _cancel_reserved_dispatch_slot(
                        repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                        rollback_round=False, final_status="STOPPED", job_updates=sp_jm,
                    )
                    _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                    _cleanup_unsent_runtime()
                else:
                    _cancel_reserved_dispatch_slot(
                        repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                        rollback_round=False, final_status="STOP_FAILED", job_updates=sp_jm,
                    )
            else:
                _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, rollback_round=is_rework)
                _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                _cleanup_unsent_runtime()
            raise
        if not spawned.get("ok"):
            is_aborted = bool(spawned.get("aborted_mid_spawn"))
            stopped_ok = bool(spawned.get("stopped_ok", True))
            final_st = ("STOPPED" if stopped_ok else "STOP_FAILED") if is_aborted else "CANCELLED"
            _cancel_reserved_dispatch_slot(
                repo,
                run_dir,
                job_id=job_id,
                spawn_token=spawn_token,
                rollback_round=is_rework and not is_aborted and not spawned.get("launched"),
                final_status=final_st,
                job_updates=spawned.get("job_meta") if isinstance(spawned.get("job_meta"), dict) else None,
            )
            if stopped_ok:
                _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                _cleanup_unsent_runtime()
            print(
                json.dumps(
                    {
                        "ok": False,
                        "dispatched": False,
                        "reason": "run_aborted_during_spawn" if is_aborted else "spawn_failed",
                        "returncode": spawned.get("returncode", 1),
                        "stderr": pf.redact_secret_like_strings(str(spawned.get("stderr") or "")),
                        "stdout": pf.redact_secret_like_strings(str(spawned.get("stdout") or "")),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2 if is_aborted else 1
        append_event(
            repo,
            run_dir,
            role=args.from_role,
            event=del_event,
            summary=args.summary or default_summary,
            body=prompt_text,
            phase=phase_hint,
            verdict=del_verdict,
            terminal_reason="",
            extra={
                "target": to_harness,
                "model": display_model,
                "provider": (provider_summary or {}).get("name") or "",
                "reasoning_effort": reasoning_effort,
                "ultracode": use_ultracode,
                "workdir": str(workdir),
                "branch": branch,
                "wave": wave,
                "track": track,
                "job_id": job_id,
                "rework": is_rework,
                "round": next_round,
            },
            skip_round_increment=is_rework,
            force_phase=bool(args.force),
        )
        job_meta = spawned["job_meta"]
        updated_manifest = load_manifest(run_dir)
        tmux_info = spawned["tmux_info"]
        out: dict[str, Any] = {
            "ok": True,
            "dispatched": True,
            "background": True,
            "harness": to_harness,
            "job_id": job_id,
            "rework": is_rework,
            "round": next_round,
            "job": job_meta,
            "workdir": str(workdir),
            "branch": branch,
            "model": display_model,
            "provider": provider_summary,
            "fallback_providers": fallback_providers,
            "ultracode": use_ultracode,
            "prompt_file": str(prompt_file),
            "dialogue_md": str(run_dir / DIALOGUE_FILE),
            "watch_cmd": f'python3 -B "{Path(__file__).resolve()}" watch --repo "{repo}" --run-id "{run_dir.name}" --job-id "{job_id}" --json',
            "wait_protocol": (
                "Run watch_cmd (or watch_wave_cmd) as a background shell command "
                "and end your turn to wait for exit notification; "
                "do NOT set schedule timers, sleep, or poll."
            ),
        }
        if wave:
            out["watch_wave_cmd"] = f'python3 -B "{Path(__file__).resolve()}" watch --repo "{repo}" --run-id "{run_dir.name}" --wave "{wave}" --json'
        if to_harness == "claude":
            out["bg_id"] = job_meta.get("bg_id", "")
            out["session_id"] = job_meta.get("session_id", "")
            out["commands"] = format_cc_commands(updated_manifest)
        if tmux_info:
            out["tmux_session"] = tmux_sess
            out["tmux_target"] = tmux_info["tmux_target"]
            out["tmux_attach_cmd"] = f"tmux {sock_flag}attach -t {tmux_sess}"
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    # sync_mode: holds cross-run writer claim & real child PGID throughout execution, releases cleanly on exit/stop.
    # Invariant (#6): ONLY emit the dispatch event AFTER the reserved slot is verified non-cancelled & committed!
    def _emit_sync_dispatch_event() -> None:
        append_event(
            repo,
            run_dir,
            role=args.from_role,
            event=del_event,
            summary=args.summary or default_summary,
            body=prompt_text,
            phase=phase_hint,
            verdict=del_verdict,
            terminal_reason="",
            extra={
                "target": to_harness,
                "model": display_model,
                "provider": (provider_summary or {}).get("name") or "",
                "reasoning_effort": reasoning_effort,
                "ultracode": use_ultracode,
                "workdir": str(workdir),
                "branch": branch,
                "wave": wave,
                "track": track,
                "job_id": job_id,
                "rework": is_rework,
                "round": next_round,
            },
            skip_round_increment=is_rework,
            force_phase=bool(args.force),
        )

    env_unset = [str(k) for k in (runtime_info.get("env_unset") or ())]
    env_unset_prefixes = [str(p) for p in (runtime_info.get("env_unset_prefixes") or ())]
    env_overrides = {str(k): str(v) for k, v in (runtime_info.get("env_overrides") or {}).items()}
    env_overrides["HARNESS_LOOP_DEPTH"] = next_env["HARNESS_LOOP_DEPTH"]
    env_overrides["AGY_LOOP_DEPTH"] = next_env["AGY_LOOP_DEPTH"]
    env_overrides["HARNESS_LOOP_JOB_TOKEN"] = spawn_token
    proc_env = _apply_provider_env(
        next_env,
        env_unset=env_unset,
        env_unset_prefixes=env_unset_prefixes,
        env_overrides=env_overrides,
    )
    rt_dir_str = str(runtime_info.get("runtime_dir") or "")
    tmux_info = {}
    returncode = 1
    stdout_text = ""
    stderr_text = ""
    job_meta = {}
    wrapper_proc: subprocess.Popen[bytes] | None = None
    worker_still_running = False
    launch_attempted = False
    delivery_head_full = ""
    with _SyncSignalGuard() as sig_guard:
        try:
            if sig_guard.signum or _is_dispatch_slot_cancelled(run_dir, job_id=job_id, spawn_token=spawn_token, force=bool(args.force)):
                _cancel_reserved_dispatch_slot(repo, run_dir, job_id=job_id, spawn_token=spawn_token, rollback_round=is_rework, final_status="CANCELLED")
                if sig_guard.signum:
                    print(json.dumps({"ok": False, "dispatched": False, "job_id": job_id, "stopped": True, "interrupted_signal": sig_guard.signum}, ensure_ascii=False))
                    return 128 + sig_guard.signum
                print(json.dumps({"ok": False, "dispatched": False, "reason": "run_aborted_during_spawn", "job_id": job_id}, ensure_ascii=False))
                return 2

            # Unified shared-PGID `_run-job` spec for BOTH `sync --tmux` and `sync --no-tmux`!
            spec_payload = {
                "job_id": job_id,
                "wave": wave or "-",
                "label": label or win_name,
                "harness": to_harness,
                "model": display_model,
                "provider_name": (provider_summary or {}).get("name") or "",
                "reasoning_effort": reasoning_effort,
                "mode": "write",
                "workdir": str(workdir),
                "branch": branch,
                "argv": argv,
                "env_unset": env_unset,
                "env_unset_prefixes": env_unset_prefixes,
                "env_overrides": env_overrides,
                "spawn_token": spawn_token,
                "runtime_dir": rt_dir_str,
                "repo": str(repo),
                "run_dir": str(run_dir),
                "force": bool(args.force),
                "require_active_slot": True,
                "quiet_console": not use_tmux,
                "prompt_file": str(prompt_file),
                "stdout_jsonl": str(stdout_log),
                "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                "last_msg_file": str(last_msg_file),
                "pid_file": str(pid_file),
                "exit_file": str(exit_file),
            }
            _atomic_write_text(spec_file, json.dumps(spec_payload, ensure_ascii=False, indent=2))
            launch_attempted = True
            worker_still_running = True
            wrapper_proc: subprocess.Popen[bytes] | None = None
            if use_tmux:
                try:
                    tmux_info = _launch_in_tmux(
                        tmux_sess,
                        repo,
                        spec_path=spec_file,
                        win_name=win_name,
                        workdir=workdir,
                        pid_file=pid_file,
                        wait_for_child_pid=True,
                        run_id=str(manifest.get("run_id") or run_dir.name),
                        cancel_check=lambda: bool(sig_guard.signum),
                    )
                except BaseException:
                    stop_u, _ = _mark_slot_cancel_and_verify_uncertain_launch(
                        repo,
                        run_dir,
                        workdir,
                        job_id=job_id,
                        spawn_token=spawn_token,
                        harness=to_harness,
                        backend="wrapper",
                        tmux_sess=tmux_sess,
                        win_name=win_name,
                        pid_file=pid_file,
                        sid=sid,
                    )
                    worker_still_running = not stop_u
                    _cancel_reserved_dispatch_slot(
                        repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                        final_status="STOPPED" if stop_u else "STOP_FAILED",
                        job_updates={"raw_reply_file": str(raw_reply_file) if raw_reply_file else "", "last_msg_file": str(last_msg_file)},
                    )
                    raise
                t_pid = tmux_info["child_pid"] or tmux_info["tmux_pane_pid"]
                t_pgid = int(tmux_info.get("child_pgid") or 0)
                w_pid = int(tmux_info.get("tmux_pane_pid") or 0)
            else:
                try:
                    wrapper_proc = subprocess.Popen(
                        [sys.executable, "-B", str(Path(__file__).resolve()), "_run-job", "--spec", str(spec_file)],
                        cwd=str(workdir),
                        env=proc_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                except BaseException:
                    stop_u, _ = _mark_slot_cancel_and_verify_uncertain_launch(
                        repo,
                        run_dir,
                        workdir,
                        job_id=job_id,
                        spawn_token=spawn_token,
                        harness=to_harness,
                        backend="wrapper",
                        pid_file=pid_file,
                        sid=sid,
                    )
                    worker_still_running = not stop_u
                    _cancel_reserved_dispatch_slot(
                        repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                        final_status="STOPPED" if stop_u else "STOP_FAILED",
                        job_updates={"raw_reply_file": str(raw_reply_file) if raw_reply_file else "", "last_msg_file": str(last_msg_file)},
                    )
                    raise
                w_pid = wrapper_proc.pid
                t_pgid = w_pid
                t_pid = w_pid
                pid_wait_dl = time.monotonic() + 2.0
                while time.monotonic() < pid_wait_dl:
                    if sig_guard.signum:
                        break
                    if pid_file.exists():
                        try:
                            pdata = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
                            cpid = int(pdata.get("child_pid") or 0)
                            cpgid = int(pdata.get("child_pgid") or 0)
                            if cpgid > 1:
                                t_pgid = cpgid
                            if cpid > 0:
                                t_pid = cpid
                                break
                        except (OSError, json.JSONDecodeError, ValueError):
                            pass
                    if exit_file.exists() or wrapper_proc.poll() is not None:
                        break
                    time.sleep(0.05)

            job_meta = {
                "job_id": job_id,
                "wave": wave,
                "label": label or win_name,
                "track": track,
                "harness": to_harness,
                "backend": "wrapper",
                "role_name": args.role_name,
                "mode": "write",
                "workdir": str(workdir),
                "branch": branch,
                "sandbox": args.sandbox,
                "pid": t_pid,
                "child_pgid": t_pgid,
                "wrapper_pid": w_pid,
                "spawn_token": spawn_token,
                "model": display_model,
                "provider_id": (provider_summary or {}).get("id") or "",
                "provider_name": (provider_summary or {}).get("name") or "",
                "runtime_dir": rt_dir_str,
                "stdout_jsonl": str(stdout_log),
                "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                "last_msg_file": str(last_msg_file),
                "prompt_file": str(prompt_file),
                "pid_file": str(pid_file),
                "exit_file": str(exit_file),
                "tmux_session": tmux_sess if use_tmux else "",
                "tmux_window_index": tmux_info.get("tmux_window_index"),
                "tmux_window_id": tmux_info.get("tmux_window_id", ""),
                "tmux_window_name": win_name if use_tmux else "",
                "tmux_pane_id": tmux_info.get("tmux_pane_id", ""),
                "tmux_target": tmux_info.get("tmux_target", ""),
                "explicit_tmux_session": explicit_tmux if use_tmux else False,
                "status": "RUNNING",
                "started_at": now_iso(),
            }
            if sig_guard.signum:
                stop_ok_i, _, _ = _stop_job_worker_checked(job_meta, to_harness, workdir, sid)
                if wrapper_proc is not None:
                    try:
                        wrapper_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                if stop_ok_i:
                    _publish_redacted_reply_file(raw_reply_file, last_msg_file)
                worker_still_running = not stop_ok_i
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOPPED" if stop_ok_i else "STOP_FAILED",
                    job_updates=job_meta,
                )
                print(json.dumps({"ok": False, "dispatched": True, "background": False, "job_id": job_id, "stopped": stop_ok_i, "interrupted_signal": sig_guard.signum}, ensure_ascii=False))
                return 128 + sig_guard.signum

            if rt_dir_str:
                pf.update_runtime_lease(
                    rt_dir_str,
                    expected_job_id=job_id,
                    state="RUNNING",
                    worker_pid=t_pid,
                    worker_pgid=t_pgid,
                    wrapper_pid=w_pid,
                )
            _update_workdir_writer_claim(
                repo,
                workdir,
                job_id=job_id,
                spawn_token=spawn_token,
                state="RUNNING",
                pid=t_pid,
                pgid=t_pgid,
                wrapper_pid=w_pid,
                pid_file=str(pid_file),
                exit_file=str(exit_file),
            )
            committed_s, _ = _commit_started_job(
                repo,
                run_dir,
                job_meta,
                harness=to_harness,
                spawn_token=spawn_token,
                model=display_model,
                tmux_sess=tmux_sess if use_tmux else "",
                force=bool(args.force),
            )
            if not committed_s:
                stop_ok, _, _ = _stop_job_worker_checked(job_meta, to_harness, workdir, sid)
                if wrapper_proc is not None:
                    try:
                        wrapper_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                worker_still_running = not stop_ok
                _cancel_reserved_dispatch_slot(
                    repo, run_dir, job_id=job_id, spawn_token=spawn_token,
                    final_status="STOPPED" if stop_ok else "STOP_FAILED",
                    job_updates=job_meta,
                )
                print(json.dumps({"ok": False, "dispatched": False, "reason": "run_aborted_during_spawn", "job_id": job_id}, ensure_ascii=False))
                return 2
            _emit_sync_dispatch_event()

            deadline = time.monotonic() + max(int(args.timeout), 1)
            exit_data, int_sig_s, int_stopped_s = _wait_for_wrapper_exit_with_signals(
                job_meta,
                harness=to_harness,
                workdir=workdir,
                sid=sid,
                deadline=deadline,
                wrapper_proc=wrapper_proc,
                poll_interval=0.15 if use_tmux else 0.08,
                sig_guard=sig_guard,
            )
            if int_sig_s:
                if int_stopped_s:
                    _publish_redacted_reply_file(raw_reply_file, last_msg_file)
                worker_still_running = not int_stopped_s
                job_meta["status"] = "STOPPED" if int_stopped_s else "STOP_FAILED"
                job_meta["finished_at"] = now_iso()
                _record_job_in_manifest(
                    repo, run_dir, job_meta, harness=to_harness, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
                )
                print(json.dumps({"ok": False, "dispatched": True, "background": False, "job_id": job_id, "stopped": int_stopped_s, "interrupted_signal": int_sig_s}, ensure_ascii=False))
                return 128 + int_sig_s
            if exit_data is None:
                stop_ok, _, _ = _stop_job_worker_checked(job_meta, to_harness, workdir, sid)
                if wrapper_proc is not None:
                    try:
                        wrapper_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                if stop_ok:
                    _publish_redacted_reply_file(raw_reply_file, last_msg_file)
                worker_still_running = not stop_ok
                is_to = time.monotonic() >= deadline
                job_meta["status"] = "TIMEOUT" if is_to else "PROCESS_EXITED_FAILED"
                job_meta["finished_at"] = now_iso()
                _record_job_in_manifest(
                    repo, run_dir, job_meta, harness=to_harness, model=display_model, tmux_sess=tmux_sess if use_tmux else ""
                )
                err_msg = f"delegate timeout after {args.timeout}s" if is_to else "wrapper exited without exit_file"
                print(json.dumps({"ok": False, "dispatched": True, "background": False, "job_id": job_id, "stopped": stop_ok, "error": err_msg}, ensure_ascii=False))
                return 1
            if wrapper_proc is not None:
                try:
                    wrapper_proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            worker_still_running = (exit_data.get("group_stopped", True) is False) or (
                wrapper_proc is not None and wrapper_proc.poll() is None
            )
            returncode = 0 if _exit_data_is_clean_completed(exit_data) else (int(exit_data.get("exit_code", 1)) or 1)
            # Invariant (#10): atomically verify claim ownership AND read HEAD under `_writers_lock`!
            delivery_head_full = str(exit_data.get("head_commit_full") or "").strip() or _read_head_if_claim_owned(
                repo, workdir, job_id=job_id, spawn_token=spawn_token
            )
            ok_so_d, stdout_text, err_so_d = _safe_read_job_artifact_strict(stdout_log)
            stderr_log = stdout_log.with_suffix(".stderr.log")
            ok_se_d, stderr_text, err_se_d = _safe_read_job_artifact_strict(stderr_log)
            if not ok_so_d:
                stderr_text = f"{stderr_text}\n{err_so_d}".strip() if stderr_text else err_so_d
                if returncode == 0:
                    returncode = 1
            if not ok_se_d:
                stderr_text = f"{stderr_text}\n{err_se_d}".strip() if stderr_text else err_se_d
                if returncode == 0:
                    returncode = 1
            m_base_sync = str(manifest.get("base_commit_full") or manifest.get("base_commit") or "").strip()
            if returncode == 0 and m_base_sync and m_base_sync != "NO_GIT" and not delivery_head_full:
                returncode = 1
                err_hd = "Git write job could not bind a verified delivery_commit_full (writer claim lost or HEAD unreadable)"
                stderr_text = f"{stderr_text}\n{err_hd}".strip() if stderr_text else err_hd
                if job_meta:
                    job_meta["delivery_commit_unverified"] = True
            job_meta["exit_code"] = returncode
            job_meta["finished_at"] = exit_data.get("finished_at") or now_iso()
        except BaseException:
            # Invariant (#5): if ANY exception (lease/claim/manifest/event write error or signal) escapes
            # AFTER worker launch in `delegate --sync`, stop the live worker cleanly before releasing claim/runtime!
            if worker_still_running:
                stop_target_d = job_meta if job_meta else {
                    "job_id": job_id,
                    "harness": to_harness,
                    "backend": "wrapper",
                    "workdir": str(workdir),
                    "pid_file": str(pid_file),
                    "wrapper_pid": wrapper_proc.pid if wrapper_proc is not None else 0,
                    "tmux_window_id": tmux_info.get("tmux_window_id", ""),
                    "tmux_target": tmux_info.get("tmux_target", ""),
                    "spawn_token": spawn_token,
                    "raw_reply_file": str(raw_reply_file) if raw_reply_file else "",
                    "last_msg_file": str(last_msg_file),
                }
                stop_ok_d_ex, _, _ = _stop_job_worker_checked(stop_target_d, to_harness, workdir, sid)
                if wrapper_proc is not None:
                    try:
                        wrapper_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                worker_still_running = not stop_ok_d_ex
                try:
                    _cancel_reserved_dispatch_slot(
                        repo,
                        run_dir,
                        job_id=job_id,
                        spawn_token=spawn_token,
                        final_status="STOPPED" if stop_ok_d_ex else "STOP_FAILED",
                        job_updates=stop_target_d,
                    )
                except Exception:
                    pass
            elif not launch_attempted:
                # Invariant (#2): pre-launch failure (e.g. ENOSPC writing `.spec.json`) MUST roll back rework round & STARTING slot!
                try:
                    _cancel_reserved_dispatch_slot(
                        repo,
                        run_dir,
                        job_id=job_id,
                        spawn_token=spawn_token,
                        rollback_round=is_rework,
                        final_status="CANCELLED",
                    )
                except Exception:
                    pass
            raise
        finally:
            if not worker_still_running:
                pub_ok_d, pub_err_d = _publish_redacted_reply_file(raw_reply_file, last_msg_file)
                _release_workdir_writer_claim(repo, workdir, job_id=job_id, spawn_token=spawn_token)
                if rt_dir_str:
                    pf.release_runtime_lease(rt_dir_str, job_id=job_id)
                    try:
                        pf.cleanup_runtime_dir(rt_dir_str)
                        if job_meta and not Path(rt_dir_str).exists():
                            job_meta["runtime_dir"] = ""
                    except (OSError, ValueError):
                        pass

    effective_last_msg_d: Path | None = last_msg_file
    if not locals().get("pub_ok_d", True):
        effective_last_msg_d = None
        err_d = str(locals().get("pub_err_d") or "reply publish rejected")
        stderr_text = f"{stderr_text}\n{err_d}".strip() if stderr_text else err_d
        if returncode == 0:
            returncode = 1
    elif last_msg_file.exists():
        ok_rf_d, reason_rf_d = _validate_public_reply_path(last_msg_file)
        if not ok_rf_d:
            effective_last_msg_d = None
            err_d = f"refusing untrusted/symlinked public reply path ({reason_rf_d}): {last_msg_file}"
            stderr_text = f"{stderr_text}\n{err_d}".strip() if stderr_text else err_d
            if returncode == 0:
                returncode = 1
        else:
            try:
                raw_lm = _read_public_reply_text(last_msg_file)
                safe_lm = pf.redact_secret_like_strings(raw_lm)
                if safe_lm != raw_lm:
                    _atomic_write_text(last_msg_file, safe_lm)
            except (OSError, RuntimeError):
                effective_last_msg_d = None
    reply_text, new_sid = extract_reply_and_session(to_harness, stdout_text, reply_file=effective_last_msg_d)
    final_sid = new_sid or sid
    if returncode != 0:
        if job_meta:
            job_meta["status"] = "PROCESS_EXITED_FAILED"
            job_meta["session_id"] = final_sid
            job_meta["finished_at"] = job_meta.get("finished_at") or now_iso()
            _record_job_in_manifest(repo, run_dir, job_meta, harness=to_harness, session_id=final_sid, model=display_model, tmux_sess=tmux_sess if use_tmux else "")
        err_out = {
            "ok": False,
            "dispatched": True,
            "background": False,
            "returncode": returncode,
            "harness": to_harness,
            "job_id": job_id,
            "model": display_model,
            "provider": provider_summary,
            "session_id": final_sid,
            "error_output": pf.redact_secret_like_strings(reply_text),
            "stderr": pf.redact_secret_like_strings(stderr_text.strip()),
            "dialogue_md": str(run_dir / DIALOGUE_FILE),
        }
        print(json.dumps(err_out, ensure_ascii=False, indent=2))
        return 1

    # Invariant (#2): execute authoritative COMPLETED merge, dedup check, delivery event append, and
    # `delivery_synced = True` inside ONE atomic `_manifest_lock` transaction (prevents duplicate deliveries
    # when `inspect --sync-ledger` or `watch` races with sync `delegate`)!
    with _manifest_lock(run_dir):
        already_delivered_sync = False
        if job_meta:
            job_meta["status"] = "COMPLETED"
            job_meta["session_id"] = final_sid
            job_meta["finished_at"] = job_meta.get("finished_at") or now_iso()
            if delivery_head_full:
                job_meta["delivery_commit_full"] = delivery_head_full
            updated_m_sync = _record_job_in_manifest(
                repo,
                run_dir,
                job_meta,
                harness=to_harness,
                session_id=final_sid,
                model=display_model,
                tmux_sess=tmux_sess if use_tmux else "",
            )
            rec_j_sync = _find_job_in_manifest(updated_m_sync, job_id)
            if rec_j_sync is not None and str(rec_j_sync.get("status") or "").upper() != "COMPLETED":
                err_term = {
                    "ok": False,
                    "dispatched": True,
                    "background": False,
                    "returncode": 1,
                    "harness": to_harness,
                    "job_id": job_id,
                    "status": rec_j_sync.get("status"),
                    "reason": "job_already_terminal",
                    "error": f"同步派发任务在完成前已被置为终态 ({rec_j_sync.get('status')})，拒绝写入 delivery 事件。",
                    "model": display_model,
                    "provider": provider_summary,
                    "session_id": final_sid,
                    "dialogue_md": str(run_dir / DIALOGUE_FILE),
                }
                print(json.dumps(err_term, ensure_ascii=False, indent=2))
                return 1
            if rec_j_sync is not None and bool(rec_j_sync.get("delivery_synced")):
                already_delivered_sync = True
        if not already_delivered_sync:
            prev_ev_sync, prev_ev_sync_latest = _find_recorded_delivery_event(
                run_dir, job_id=job_id, sid=final_sid, body=reply_text
            )
            if prev_ev_sync is not None:
                already_delivered_sync = True
                m_heal = load_manifest(run_dir)
                _reconcile_manifest_from_recorded_delivery(
                    m_heal, prev_ev_sync, job_id=job_id, is_latest_event=prev_ev_sync_latest
                )
                save_manifest(run_dir, m_heal)
        if not already_delivered_sync:
            sync_rts = _stable_artifact_reply_ts(job_meta, stdout_log, last_msg_file)
            def _mark_sync_delivered(m_ds: dict[str, Any]) -> None:
                if job_meta:
                    j_ds = _find_job_in_manifest(m_ds, job_id)
                    if j_ds is not None:
                        j_ds["delivery_synced"] = True
                        if not j_ds.get("completed_reply_ts"):
                            j_ds["completed_reply_ts"] = sync_rts
            append_event(
                repo,
                run_dir,
                role=to_harness,
                event="delivery",
                summary=f"{to_harness} 完成同步派发任务",
                body=reply_text,
                phase="POST_VERIFIER",
                extra={"model": display_model, "provider": (provider_summary or {}).get("name") or "", "session_id": final_sid, "job_id": job_id, "workdir": str(workdir), "reply_ts": sync_rts},
                post_event_manifest_fn=_mark_sync_delivered,
            )
    out = {
        "ok": True,
        "dispatched": True,
        "background": False,
        "harness": to_harness,
        "job_id": job_id,
        "rework": is_rework,
        "round": next_round,
        "workdir": str(workdir),
        "model": display_model,
        "provider": provider_summary,
        "session_id": final_sid,
        "reply": reply_text,
        "dialogue_md": str(run_dir / DIALOGUE_FILE),
    }
    if tmux_info:
        out["tmux_target"] = tmux_info.get("tmux_target")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _collect_active_runtime_dirs(repo: Path | None) -> set[str]:
    """Collect runtime_dir paths of any non-terminal or conservatively alive jobs across all runs in repo."""
    active: set[str] = set()
    if not repo:
        return active
    loop_root = repo / LOOP_DIR_NAME
    if not loop_root.exists():
        return active
    claude_all_checked = query_claude_agents_checked(None)
    for m_file in loop_root.glob(f"*/{MANIFEST_FILE}"):
        try:
            m = json.loads(m_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(m, dict):
            continue
        for j in m.get("jobs") or []:
            if not isinstance(j, dict):
                continue
            rt = str(j.get("runtime_dir") or "").strip()
            if not rt:
                continue
            st = _summarize_job_status(j)
            liveness, _ = _probe_job_liveness(j, repo=repo, claude_agents_checked=claude_all_checked)
            if liveness != "STOPPED" or st not in TERMINAL_JOB_STATUSES:
                active.add(rt)
    return active


def _collect_authorized_legacy_runtime_jobs(
    repo: Path | None, *, only_run_id: str = ""
) -> dict[str, dict[str, Any]]:
    """Collect manifest-recorded legacy (pre-lease) runtime_dir paths mapped to their manifest job record.

    Invariant (#2/#7): ownership of unleased pre-upgrade credential dirs MUST come from recorded run manifests,
    NEVER from guessing file contents or directory layouts! Only jobs positively verified STOPPED and in a
    terminal status are authorized for cleanup. When `only_run_id` is non-empty, ONLY that exact run's manifest
    is authorized (preventing sibling runs in the same repo from cleaning each other's runtimes).
    """
    authorized: dict[str, dict[str, Any]] = {}
    if not repo:
        return authorized
    loop_root = repo / LOOP_DIR_NAME
    if not loop_root.exists():
        return authorized
    filter_rid = str(only_run_id or "")
    for rd in loop_root.iterdir():
        if not rd.is_dir():
            continue
        mf = rd / MANIFEST_FILE
        if not mf.exists():
            continue
        try:
            m = load_manifest(rd)
        except Exception:
            continue
        if filter_rid and rd.name != filter_rid and str(m.get("run_id") or "") != filter_rid:
            continue
        for j in m.get("jobs") or []:
            if not isinstance(j, dict):
                continue
            rt = str(j.get("runtime_dir") or "").strip()
            if not rt:
                continue
            raw_rt_p = Path(rt).expanduser()
            # Invariant (#3): NEVER resolve symlinks or transfer legacy authorization to a symlink destination!
            if raw_rt_p.is_symlink() or pf._has_symlink_component_within_root(raw_rt_p, pf.get_runtime_root()):
                continue
            try:
                rt_p = raw_rt_p.resolve()
            except OSError:
                continue
            if not rt_p.exists() or not rt_p.is_dir() or (rt_p / pf.RUNTIME_LEASE_FILE).exists():
                continue
            st = str(j.get("status") or "")
            liveness, _ = _probe_job_liveness(j, repo=repo)
            if liveness == "STOPPED" and st in TERMINAL_JOB_STATUSES:
                authorized[str(rt_p)] = dict(j)
    return authorized


def _collect_authorized_legacy_runtime_dirs(repo: Path | None) -> set[str]:
    """Return the set of manifest-authorized stopped legacy runtime_dir paths for `repo`."""
    return set(_collect_authorized_legacy_runtime_jobs(repo).keys())


def _is_legacy_job_active_checked(job_dir: Path, job_meta: dict[str, Any], *, repo: Path | None = None) -> bool:
    """Verify freshness of a manifest-authorized legacy job right before cleanup."""
    st = str(job_meta.get("status") or "")
    if st not in TERMINAL_JOB_STATUSES:
        return True
    liveness, _ = _probe_job_liveness(job_meta, repo=repo)
    if liveness != "STOPPED":
        return True
    harness = str(job_meta.get("harness") or "").strip().lower()
    backend = str(job_meta.get("backend") or "").strip().lower()
    if harness == "claude" and backend != "wrapper":
        bg_id = str(job_meta.get("bg_id") or "")
        sid = str(job_meta.get("session_id") or "")
        if not bg_id and not sid:
            ok_q, agents, _ = query_claude_agents_checked(None)
            if not ok_q:
                return True
            match_dirs = [d for d in (str(job_meta.get("workdir") or "").strip(), str(repo or "").strip()) if d]
            for a in agents:
                if _is_claude_agent_active(a):
                    a_cwd = str(a.get("cwd") or "").strip()
                    if not match_dirs or not a_cwd:
                        return True
                    try:
                        if any(_same_physical_dir(a_cwd, md) for md in match_dirs):
                            return True
                    except OSError:
                        return True
    else:
        # Invariant (#4): cover BOTH `backend == "wrapper"` AND legacy baseline records with `backend == ""`!
        # Check whether any live process references this exact runtime_dir or job spec when pid/pgid wasn't recorded.
        pid_m, pgid_m, _ = _read_pid_file_meta(job_meta)
        if pid_m <= 0 and pgid_m <= 0:
            jid = str(job_meta.get("job_id") or "").strip()
            needle = str(job_dir)
            try:
                p_ps = subprocess.run(
                    ["ps", "-eo", "pid=,command="],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                    start_new_session=True,
                )
                if p_ps.returncode != 0:
                    return True
                for line in p_ps.stdout.splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) < 2:
                        continue
                    try:
                        if int(parts[0]) == os.getpid():
                            continue
                    except ValueError:
                        continue
                    cmd_s = parts[1]
                    if needle in cmd_s or (jid and f"{jid}.spec.json" in cmd_s):
                        return True
            except (OSError, subprocess.SubprocessError):
                return True
    return False


def _is_runtime_lease_active_global(
    job_dir: Path,
    lease: dict[str, Any] | None,
    *,
    claude_all_checked: tuple[bool, list[dict[str, Any]], str] | None = None,
) -> bool:
    """Global 3-state lease guard protecting active runtimes across ALL repos, worktrees, consults, and startups.

    Invariant (#2): When `claude_all_checked` is None, Claude agent liveness is probed FRESH *after* reading
    `lease` so cleanup can NEVER evaluate a newly started job against a stale pre-loop agent snapshot!
    """
    if not lease:
        return False
    state = str(lease.get("state") or "").upper()
    # Manifest-authorized legacy unleased dir (baseline 92f44f0): verify no active worker before cleaning!
    if state == "LEGACY":
        leg_h = str(lease.get("harness") or "").strip().lower()
        if leg_h in ("claude", ""):
            ok_q, agents, _ = claude_all_checked if claude_all_checked is not None else query_claude_agents_checked(None)
            if not ok_q:
                return True
            if any(_is_claude_agent_active(a) for a in agents):
                return True
        if leg_h in ("codex", ""):
            try:
                p_chk = subprocess.run(
                    ["pgrep", "-f", "loopctl\\.py _run-job|codex exec"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                    start_new_session=True,
                )
                if p_chk.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                return True
        return False

    owner_pid = int(lease.get("owner_pid") or 0)
    worker_pid, worker_pgid, wrapper_pid = _read_pid_file_meta(
        {
            "pid": lease.get("worker_pid"),
            "child_pgid": lease.get("worker_pgid"),
            "wrapper_pid": lease.get("wrapper_pid"),
            "pid_file": lease.get("pid_file"),
        }
    )
    # Invariant: even if state == RELEASED, NEVER delete credentials while worker/wrapper process group is alive!
    if worker_pgid > 1 or worker_pid > 0:
        if _probe_process_group_state(worker_pid, worker_pgid)[0] != "STOPPED":
            return True
    if wrapper_pid > 0 and wrapper_pid != worker_pid and wrapper_pid != os.getpid():
        if _probe_process_group_state(wrapper_pid, 0)[0] != "STOPPED":
            return True
    if state == "RELEASED":
        return False
    if state == "STARTING" and owner_pid > 0 and _pid_exists_syscall(owner_pid):
        if is_pid_alive(owner_pid):
            return True
    if owner_pid > 0 and owner_pid != worker_pid and _pid_exists_syscall(owner_pid) and is_pid_alive(owner_pid):
        return True
    backend_l = str(lease.get("backend") or "").strip().lower()
    if (lease.get("harness") == "claude" or backend_l in ("claude_bg", "cmux")) and backend_l != "wrapper":
        bg_id = str(lease.get("bg_id") or "").strip()
        sid = str(lease.get("session_id") or "").strip()
        # Invariant (#2/#4): NEVER clean up a non-RELEASED `claude_bg` lease that has no confirmed fresh `bg_id`
        # or is flagged `launch_identity_unverified` based solely on an old resumed `session_id` appearing idle!
        if backend_l != "cmux" and (bool(lease.get("launch_identity_unverified")) or not bg_id):
            return True
        ok_q, agents, _ = claude_all_checked if claude_all_checked is not None else query_claude_agents_checked(None)
        if not ok_q:
            # Conservative: cannot verify Claude background task stopped, do NOT delete its credentials!
            return True
        for a in agents:
            if (bg_id and a.get("id") == bg_id) or (not bg_id and sid and a.get("sessionId") == sid):
                if _is_claude_agent_active(a):
                    return True
        if not bg_id and not sid:
            return True
    return False


def cmd_providers(args: argparse.Namespace) -> int:
    """Inspect CC Switch providers, manage run fallback policy, or wipe isolated runtimes."""
    subcmd = str(getattr(args, "providers_cmd", "") or "")
    if subcmd == "list":
        harness_arg = (getattr(args, "harness", "") or "").strip().lower() or None
        if harness_arg and harness_arg not in pf.SUPPORTED_PROVIDER_HARNESSES:
            raise ValueError(
                f"CC Switch providers are only supported for {', '.join(pf.SUPPORTED_PROVIDER_HARNESSES)}, not {harness_arg!r}"
            )
        queue_only = bool(getattr(args, "queue_only", False))
        items = pf.list_cc_switch_providers(harness_arg, queue_only=queue_only)
        out = {"ok": True, "count": len(items), "providers": items}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            if not items:
                print("(未在 CC Switch 中找到匹配的供应商配置)")
                return 0
            for it in items:
                cur_mark = "*" if it.get("is_current") else " "
                q_mark = "Q" if it.get("in_failover_queue") else "-"
                print(
                    f"{cur_mark} [{it['app_type']}] {it['name'] or '-'} "
                    f"(id={it['id']}, queue={q_mark}, model={it.get('model') or '-'}, url={it.get('base_url') or '-'})"
                )
        return 0

    if subcmd == "show":
        repo = Path(args.repo).resolve()
        run_dir, manifest = _try_load_run(repo, args.run_id)
        avail = {h: pf.list_cc_switch_providers(h) for h in pf.SUPPORTED_PROVIDER_HARNESSES}
        out = {
            "ok": True,
            "run_id": manifest.get("run_id") or "",
            "failover": manifest.get("failover") or {},
            "available_providers": avail,
            "dialogue_md": str(run_dir / DIALOGUE_FILE) if run_dir else "",
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if subcmd == "set-fallback":
        repo = Path(args.repo).resolve()
        run_dir = resolve_run_dir(repo, args.run_id)
        harness = args.harness.strip().lower()
        if harness not in pf.SUPPORTED_PROVIDER_HARNESSES:
            raise ValueError(
                f"Fallback policy is only supported for {', '.join(pf.SUPPORTED_PROVIDER_HARNESSES)}, not {harness!r}"
            )
        primary_obj: dict[str, Any] | None = None
        if getattr(args, "primary", ""):
            primary_obj = pf.resolve_provider(harness, args.primary)
        exclude = [primary_obj["id"]] if primary_obj else []
        fallbacks = pf.expand_fallback_specs(harness, args.providers, exclude_ids=exclude)
        if not fallbacks:
            raise ValueError(f"No usable fallback providers resolved from {args.providers!r}")
        policy: dict[str, Any] = {
            "primary": primary_obj,
            "fallback_providers": fallbacks,
            "recovery_mode": str(args.recovery_mode or "auto"),
            "max_failovers": max(int(args.max_failovers), 1),
            "updated_at": now_iso(),
        }
        with _manifest_lock(run_dir):
            manifest = load_manifest(run_dir)
            failover_map = manifest.setdefault("failover", {})
            failover_map[harness] = policy
            save_manifest(run_dir, manifest)
            render_dialogue(repo, run_dir)
        chain_names = " -> ".join(f["name"] or f["id"] for f in fallbacks)
        append_event(
            repo,
            run_dir,
            role="user",
            event="roster_set",
            summary=f"设置 {harness} 备用故障转移队列：{chain_names}",
            body=json.dumps({"harness": harness, "policy": policy}, ensure_ascii=False, indent=2),
        )
        out = {"ok": True, "harness": harness, "policy": policy, "dialogue_md": str(run_dir / DIALOGUE_FILE)}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"[set-fallback:{harness}] {chain_names}")
        return 0

    if subcmd == "cleanup":
        clean_all = bool(getattr(args, "all", False))
        repo = Path(args.repo).resolve() if getattr(args, "repo", "") else None
        explicit_run_id = str(getattr(args, "run_id", "") or "")
        target_repo = repo or Path.cwd().resolve()
        run_dir: Path | None = None
        manifest: dict[str, Any] = {}
        run_id_scope = ""
        slug_scope = ""
        if not clean_all:
            run_dir, manifest = _try_load_run(target_repo, explicit_run_id or None)
            run_id_scope = str(manifest.get("run_id") or (run_dir.name if run_dir else "") or explicit_run_id)
            slug_scope = str(
                manifest.get("slug") or ("" if explicit_run_id else (target_repo.name if target_repo else ""))
            )
        effective_repo = target_repo if not clean_all else repo
        skip_dirs = _collect_active_runtime_dirs(effective_repo)
        auth_legacy_jobs = _collect_authorized_legacy_runtime_jobs(
            effective_repo, only_run_id=run_id_scope if not clean_all else ""
        )
        auth_legacy_dirs = set(auth_legacy_jobs.keys())

        def _active_cb(jdir: Path, lease: dict[str, Any] | None) -> bool:
            # Fresh probe AFTER reading this directory's lease version (never reuse stale pre-loop snapshots!)
            if lease and str(lease.get("state") or "").upper() == "LEGACY":
                try:
                    jmeta = auth_legacy_jobs.get(str(jdir.resolve()))
                except OSError:
                    jmeta = None
                if jmeta is not None:
                    return _is_legacy_job_active_checked(jdir, jmeta, repo=effective_repo)
            # Invariant (#1/#2): scoped cleanup (`not clean_all`) MUST verify BOTH exact repository AND exact
            # unstripped `run_id` ownership so colliding sanitized dirs (`review-a` vs `review a`, `review` vs `review `)
            # or shared run_ids across repos NEVER wipe a sibling run's runtime!
            if not clean_all and lease:
                if effective_repo is not None:
                    lease_repo = str(lease.get("repo") or lease.get("workdir") or "").strip()
                    if not lease_repo:
                        return True
                    try:
                        if not _same_physical_dir(lease_repo, effective_repo):
                            return True
                    except OSError:
                        return True
                expected_rid = run_id_scope or slug_scope
                if expected_rid:
                    lease_rid = str(lease.get("run_id") or "")
                    if not lease_rid or lease_rid != expected_rid:
                        return True
            return _is_runtime_lease_active_global(jdir, lease, claude_all_checked=None)

        removed: list[str] = []
        skipped_active: set[str] = set(skip_dirs)
        if clean_all:
            res_c = pf.cleanup_run_runtimes_detailed(
                clean_all=True,
                skip_dirs=skip_dirs,
                authorized_legacy_dirs=auth_legacy_dirs,
                is_dir_active_fn=_active_cb,
            )
            removed.extend(res_c["removed"])
            skipped_active.update(res_c["skipped"])
        else:
            # Pass raw scope names directly — `cleanup_run_runtimes_detailed` sanitizes each once
            # for both 64-char current and 32-char baseline scopes without double-sanitization!
            scopes_to_clean: list[str] = []
            for raw_sc in (run_id_scope, slug_scope):
                if raw_sc and raw_sc not in scopes_to_clean:
                    scopes_to_clean.append(raw_sc)
            for sc in scopes_to_clean:
                r_sc = pf.cleanup_run_runtimes_detailed(
                    run_slug=sc,
                    skip_dirs=skip_dirs,
                    authorized_legacy_dirs=auth_legacy_dirs,
                    is_dir_active_fn=_active_cb,
                )
                removed.extend(r_sc["removed"])
                skipped_active.update(r_sc["skipped"])
        out = {"ok": True, "removed": removed, "skipped_active": sorted(skipped_active)}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"Cleaned {len(removed)} runtime dirs")
        return 0

    raise ValueError(f"Unknown providers subcommand: {subcmd!r}")


def _list_direct_child_pids(parent_pid: int) -> list[int]:
    """Return direct child PIDs of `parent_pid` (best-effort defense-in-depth before killing an early wrapper)."""
    if parent_pid <= 0:
        return []
    try:
        r = subprocess.run(
            ["pgrep", "-P", str(parent_pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if r.returncode != 0:
            return []
        out: list[int] = []
        for tok in (r.stdout or "").split():
            try:
                v = int(tok.strip())
                if v > 0:
                    out.append(v)
            except ValueError:
                pass
        return out
    except (OSError, subprocess.SubprocessError):
        return []


def _verify_pid_pgid_match(pid: int, expected_pgid: int) -> tuple[str, str]:
    """Return ('MATCH'|'EXITED'|'MISMATCH'|'UNKNOWN', detail) guarding against PID recycling."""
    if expected_pgid <= 0:
        return "MATCH", ""
    try:
        actual_pgid = os.getpgid(pid)
        if actual_pgid == expected_pgid:
            return "MATCH", ""
        return "MISMATCH", f"pid={pid} belongs to pgid={actual_pgid}, expected pgid={expected_pgid}"
    except ProcessLookupError:
        return "EXITED", ""
    except OSError as exc:
        return "UNKNOWN", f"getpgid({pid}) failed: {exc}"


def _collect_other_claude_ownership_state(
    manifest: dict[str, Any] | None,
    *,
    exclude_job_id: str = "",
    repo: Path | None = None,
    workdir: Path | None = None,
) -> tuple[set[str], list[str]]:
    """Collect (owned_other_bg_ids, other_unverified_or_starting_job_ids) across current run, ALL nested/sibling
    runs under `<repo>/.agent-loop/**/manifest.json`, and the workdir writer claim.

    Invariant (#4/#5): legacy SID-only Claude stops MUST exclude every verified `bg_id` owned by another run
    (including legacy nested run directories!) AND fail closed whenever another Claude job on this workdir is
    currently `STARTING` or lacks a verified `bg_id` (closing the spawn-to-claim window!).
    """
    out: set[str] = set()
    unverified_others: list[str] = []
    cur_run_id = str(manifest.get("run_id") or "") if isinstance(manifest, dict) else ""

    def _same_wd_or_any(j_wd_raw: str) -> bool:
        if workdir is None or not j_wd_raw:
            return True
        return _same_physical_dir(Path(j_wd_raw).resolve(), workdir.resolve())

    def _scan_jobs(jobs_list: Any, *, is_current_run: bool) -> None:
        if not isinstance(jobs_list, list):
            return
        for j in jobs_list:
            if not isinstance(j, dict) or j.get("harness") != "claude":
                continue
            jid = str(j.get("job_id") or "")
            if is_current_run and exclude_job_id and jid == exclude_job_id:
                continue
            vbg = _verified_claude_bg_id(j)
            if vbg:
                out.add(vbg)
                continue
            st = str(j.get("status") or "").strip().upper()
            be = str(j.get("backend") or "").strip().lower()
            if (
                be != "wrapper"
                and (st in ("STARTING", "RUNNING", "COMPLETING", "") or bool(j.get("launch_identity_unverified")))
                and st not in TERMINAL_JOB_STATUSES
                and _same_wd_or_any(str(j.get("workdir") or ""))
            ):
                unverified_others.append(jid or "<unindexed-claude-job>")

    if isinstance(manifest, dict):
        _scan_jobs(manifest.get("jobs"), is_current_run=True)

    if repo is not None:
        loop_root = repo / LOOP_DIR_NAME
        if loop_root.exists() and not loop_root.is_symlink():
            for m_file in loop_root.rglob(MANIFEST_FILE):
                if m_file.is_symlink():
                    continue
                try:
                    sib_m = json.loads(m_file.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(sib_m, dict):
                    continue
                sib_run_id = str(sib_m.get("run_id") or m_file.parent.name)
                if cur_run_id and sib_run_id == cur_run_id:
                    continue
                _scan_jobs(sib_m.get("jobs"), is_current_run=False)

    if repo is not None and workdir is not None:
        snap = _read_writer_claim_snapshot(repo, workdir)
        if isinstance(snap, dict):
            for holder in (snap, snap.get("previous_holder")):
                if not isinstance(holder, dict):
                    continue
                if str(holder.get("harness") or "") != "claude":
                    continue
                h_jid = str(holder.get("job_id") or "")
                if exclude_job_id and h_jid == exclude_job_id:
                    continue
                h_bg = str(holder.get("bg_id") or "").strip()
                if h_bg:
                    out.add(h_bg)
                else:
                    h_st = str(holder.get("state") or "").strip().upper()
                    h_be = str(holder.get("backend") or "").strip().lower()
                    if h_be != "wrapper" and (h_st in ("STARTING", "RUNNING") or bool(holder.get("launch_identity_unverified"))):
                        unverified_others.append(h_jid or "<claim-claude-job>")
    return out, unverified_others


def _collect_other_job_claude_bg_ids(
    manifest: dict[str, Any] | None,
    *,
    exclude_job_id: str = "",
    repo: Path | None = None,
    workdir: Path | None = None,
) -> set[str]:
    """Collect verified Claude background agent IDs explicitly owned by OTHER jobs (current run, nested/sibling runs, and writer claim)."""
    bg_ids, _ = _collect_other_claude_ownership_state(
        manifest, exclude_job_id=exclude_job_id, repo=repo, workdir=workdir
    )
    return bg_ids


def _stop_job_worker_checked(
    job: dict[str, Any],
    harness: str,
    workdir: Path,
    sid: str,
    *,
    owned_other_bg_ids: set[str] | None = None,
    other_unverified_claude_jobs: list[str] | None = None,
) -> tuple[bool, bool, str]:
    """Stop the entire worker process group or Claude bg agent and positively verify termination.
    Returns (stopped_ok, fork_needed, error_detail). Never treats query failures or PGID mismatches as stopped."""
    fork_needed = False
    errors: list[str] = []

    if harness == "claude":
        bg_id = _verified_claude_bg_id(job)
        # Explicit backend invariant: NEVER infer wrapper from predicted pid_file/exit_file paths!
        is_supervised_wrapper = str(job.get("backend") or "").strip().lower() == "wrapper"
        is_cmux_backend = str(job.get("backend") or "").strip().lower() == "cmux"
        if not is_supervised_wrapper:
            resolved_from_legacy_sid = False
            if is_cmux_backend:
                # Invariant (#2/#3): delegate to shared `_probe_cmux_session_state` (fail-closed whenever open!)
                st_cm, det_cm = _probe_cmux_session_state(workdir, session_id=sid)
                if st_cm != "STOPPED":
                    if st_cm == "ALIVE":
                        fork_needed = True
                    errors.append(det_cm)
            elif bool(job.get("launch_identity_unverified")) and not bg_id:
                # Invariant (#2): NEVER target a pre-existing resumed `session_id` or declare STOPPED when
                # THIS `claude_bg` dispatch has no confirmed fresh `bg_id`!
                ok_qu, agents_u, err_qu = query_claude_agents_checked(workdir)
                if not ok_qu:
                    errors.append(f"unable to inspect claude agents for unverified claude_bg job: {err_qu}")
                else:
                    busy_u = [a for a in agents_u if _is_claude_agent_active(a)]
                    if busy_u:
                        errors.append(
                            f"unverified claude_bg launch cannot be confirmed stopped while agent {busy_u[0].get('id') or busy_u[0].get('sessionId')} is active (refusing to target old session_id)"
                        )
                    else:
                        errors.append(
                            "unverified claude_bg launch without confirmed bg_id cannot be confirmed stopped via empty agents list (refusing to target old session_id)"
                        )
            elif not bg_id and sid:
                # Invariant (#2): when recovering a legacy SID-only Claude stop target, inspect ALL matching
                # agents for `sid` (never stop at an earlier idle entry while a sibling agent is still busy!).
                ok_q0, agents0, err_q0 = query_claude_agents_checked(workdir)
                if not ok_q0:
                    errors.append(f"unable to inspect claude agents for sid={sid}: {err_q0}")
                else:
                    sid_matches = [ag for ag in agents0 if ag.get("sessionId") == sid]
                    interactive_matches = [ag for ag in sid_matches if ag.get("kind") == "interactive"]
                    for ag_i in interactive_matches:
                        fork_needed = True
                        if _is_claude_agent_active(ag_i):
                            errors.append(
                                f"interactive claude session {sid} is still active ({ag_i.get('state')}/{ag_i.get('status')}) and cannot be force-stopped"
                            )
                    active_bg = [
                        ag for ag in sid_matches
                        if ag.get("kind") != "interactive" and _is_claude_agent_active(ag)
                    ]
                    other_owned_set = set(owned_other_bg_ids or ())
                    owned_by_others = [
                        ag for ag in active_bg if ag.get("id") and str(ag["id"]) in other_owned_set
                    ]
                    unowned_active = [
                        ag for ag in active_bg if not (ag.get("id") and str(ag["id"]) in other_owned_set)
                    ]
                    if len(unowned_active) > 1:
                        ids_str = ", ".join(str(a.get("id") or "<no-id>") for a in unowned_active)
                        errors.append(
                            f"ambiguous stop target for legacy claude session {sid}: {len(unowned_active)} active background agents ({ids_str})"
                        )
                    elif len(unowned_active) == 1:
                        if other_unverified_claude_jobs:
                            errors.append(
                                f"refusing legacy SID-only stop for {sid}: sibling claude job(s) {', '.join(other_unverified_claude_jobs[:3])} are starting/unverified on workdir"
                            )
                        elif unowned_active[0].get("id"):
                            bg_id = str(unowned_active[0]["id"])
                            resolved_from_legacy_sid = True
                        else:
                            errors.append(
                                f"active claude session {sid} has no background id and cannot be force-stopped"
                            )
                    elif owned_by_others:
                        ids_str = ", ".join(str(a.get("id")) for a in owned_by_others)
                        errors.append(
                            f"refusing to stop claude agent(s) {ids_str} on session {sid}: explicitly owned by another job"
                        )
            elif not bg_id and not sid and int(job.get("pid") or 0) <= 0 and int(job.get("child_pgid") or 0) <= 0:
                # Invariant (#6): unindexed claude_bg job without bg_id/session_id has no Dekker flag with the
                # external daemon — an empty lookup CANNOT prove a delayed worker won't appear! Always fail closed!
                ok_qu, agents_u, err_qu = query_claude_agents_checked(workdir)
                if not ok_qu:
                    errors.append(f"unable to inspect claude agents for unindexed job: {err_qu}")
                else:
                    busy_u = [a for a in agents_u if _is_claude_agent_active(a)]
                    if busy_u:
                        errors.append(
                            f"unindexed claude job cannot be confirmed stopped while agent {busy_u[0].get('id') or busy_u[0].get('sessionId')} is busy"
                        )
                    else:
                        errors.append(
                            "unindexed claude_bg job without bg_id/session_id cannot be confirmed stopped via empty agents list"
                        )
            if bg_id:
                binary = claude_bin() or "claude"
                try:
                    stop_proc = subprocess.run(
                        [binary, "stop", bg_id],
                        cwd=str(workdir),
                        capture_output=True,
                        text=True,
                        timeout=8,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    stop_proc = None
                    errors.append(f"claude stop {bg_id} failed: {exc}")
                final_c_state = "UNKNOWN"
                final_c_detail = ""
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    # Invariant (#2): when `bg_id` is verified directly, check THAT exact `bg_id` only;
                    # when recovered from a legacy SID-only record, also verify no active sibling remains on `sid`!
                    c_state, c_det, _ = _probe_claude_bg_state(workdir, bg_id=bg_id, session_id="")
                    if c_state == "STOPPED" and resolved_from_legacy_sid and sid:
                        ok_s2, ags_s2, err_s2 = query_claude_agents_checked(workdir)
                        if not ok_s2:
                            c_state, c_det = "UNKNOWN", err_s2 or "claude agents query failed"
                        else:
                            other_owned_set2 = set(owned_other_bg_ids or ())
                            rem_active = [
                                a for a in ags_s2
                                if a.get("sessionId") == sid
                                and _is_claude_agent_active(a)
                                and not (a.get("id") and str(a["id"]) in other_owned_set2)
                            ]
                            if rem_active:
                                c_state = "ALIVE"
                                c_det = f"active sibling agent {rem_active[0].get('id') or sid} still running on session {sid}"
                    final_c_state = c_state
                    final_c_detail = c_det
                    if c_state == "STOPPED":
                        break
                    time.sleep(0.2)
                if final_c_state != "STOPPED":
                    err_extra = (stop_proc.stderr.strip() if stop_proc and stop_proc.stderr else "")
                    errors.append(
                        f"claude background agent {bg_id} stop unconfirmed ({final_c_state}: {final_c_detail})"
                        + (f" ({pf.redact_secret_like_strings(err_extra)})" if err_extra else "")
                    )

    pid, child_pgid, wrapper_pid = _read_pid_file_meta(job)
    self_pgid = os.getpgrp()
    self_pid = os.getpid()

    # Invariants (#1/#2/#3): verify EACH OS entity (`wrapper`, `child`, `pgid`) independently BEFORE sending ANY
    # signal! An `UNKNOWN` query fails closed (never signals that entity and blocks claim release); a `RECYCLED`
    # child PID is skipped WITHOUT hiding a still-live original `wrapper` or surviving `pgid`!
    ent = _verify_job_entities_identity(job, pid=pid, pgid=child_pgid, wrapper_pid=wrapper_pid)
    pg_id_st, pg_id_det = ent["pgid"]
    ch_id_st, ch_id_det = ent["child"]
    wr_id_st, wr_id_det = ent["wrapper"]
    seen_unk: set[str] = set()
    for st_u, det_u in ((pg_id_st, pg_id_det), (ch_id_st, ch_id_det), (wr_id_st, wr_id_det)):
        if st_u == "UNKNOWN" and det_u not in seen_unk:
            seen_unk.add(det_u)
            errors.append(det_u)

    eff_pgid = child_pgid if (pg_id_st == "MATCH" and child_pgid > 1 and child_pgid != self_pgid) else 0
    eff_pid = pid if (ch_id_st == "MATCH" and pid > 0 and pid != self_pid) else 0
    eff_wpid = wrapper_pid if (wr_id_st == "MATCH" and wrapper_pid > 0 and wrapper_pid != self_pid) else 0

    if child_pgid > 1 and child_pgid != self_pgid:
        # Verify pid/pgid identity ONLY for matched leaders still present in process table (even when
        # `child_pgid` itself does not exist in OS, a live matched `eff_pid` with a different PGID MUST
        # fail closed instead of falling through to bare `kill(eff_pid)`!).
        pgid_safe = True
        check_leader = eff_pid if (eff_pid > 0 and _pid_exists_syscall(eff_pid)) else (
            eff_wpid
            if (eff_wpid > 0 and eff_wpid == child_pgid and _pid_exists_syscall(eff_wpid))
            else 0
        )
        if check_leader > 0:
            match_st, match_det = _verify_pid_pgid_match(check_leader, child_pgid)
            if match_st in ("MISMATCH", "UNKNOWN"):
                pgid_safe = False
                errors.append(f"cannot safely stop worker group: {match_det}")
        if pgid_safe and eff_pgid > 1:
            pre_st, _ = _probe_process_group_state(eff_pid, eff_pgid)
            if pre_st != "STOPPED":
                try:
                    os.killpg(eff_pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    errors.append(f"killpg({eff_pgid}, SIGTERM) failed: {exc}")
                if eff_wpid > 0 and eff_wpid != eff_pid and _pid_exists_syscall(eff_wpid):
                    try:
                        os.kill(eff_wpid, signal.SIGTERM)
                    except OSError:
                        pass
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    st_now, _ = _probe_process_group_state(eff_pid, eff_pgid)
                    if st_now == "STOPPED":
                        break
                    time.sleep(0.12)
                st_after_term, _ = _probe_process_group_state(eff_pid, eff_pgid)
                if st_after_term != "STOPPED":
                    try:
                        os.killpg(eff_pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except OSError as exc:
                        errors.append(f"killpg({eff_pgid}, SIGKILL) failed: {exc}")
                    if eff_wpid > 0 and eff_wpid != eff_pid and _pid_exists_syscall(eff_wpid):
                        try:
                            os.kill(eff_wpid, signal.SIGKILL)
                        except OSError:
                            pass
                    k_deadline = time.monotonic() + 1.5
                    while time.monotonic() < k_deadline:
                        st_k, _ = _probe_process_group_state(eff_pid, eff_pgid)
                        if st_k == "STOPPED":
                            break
                        time.sleep(0.1)
                final_pg_st, final_pg_det = _probe_process_group_state(eff_pid, eff_pgid)
                if final_pg_st != "STOPPED":
                    errors.append(f"worker group pgid={eff_pgid} not confirmed stopped ({final_pg_st}: {final_pg_det})")
    elif child_pgid <= 1 and eff_pid > 0:
        pre_st, _ = _probe_process_group_state(eff_pid, 0)
        if pre_st != "STOPPED":
            try:
                os.kill(eff_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as exc:
                errors.append(f"kill({eff_pid}, SIGTERM) failed: {exc}")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if _probe_process_group_state(eff_pid, 0)[0] == "STOPPED":
                    break
                time.sleep(0.12)
            if _probe_process_group_state(eff_pid, 0)[0] != "STOPPED":
                try:
                    os.kill(eff_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    errors.append(f"kill({eff_pid}, SIGKILL) failed: {exc}")
                k_deadline = time.monotonic() + 1.5
                while time.monotonic() < k_deadline:
                    if _probe_process_group_state(eff_pid, 0)[0] == "STOPPED":
                        break
                    time.sleep(0.1)
            final_p_st, final_p_det = _probe_process_group_state(eff_pid, 0)
            if final_p_st != "STOPPED":
                errors.append(f"process pid={eff_pid} not confirmed stopped ({final_p_st}: {final_p_det})")

    # Invariant (#1/#2/#3): an early or still-live verified `wrapper_pid` MUST be signalled and confirmed stopped
    # (even when `child_pid` was recycled!), AND any direct child process groups discovered before killing the
    # wrapper plus verified late `pid_file` entries MUST also be stopped!
    if eff_wpid > 0 and eff_wpid != eff_pid:
        pre_child_groups: set[int] = set()
        pre_child_pids: list[int] = []
        w_pre_st, _ = _probe_process_group_state(eff_wpid, 0)
        if w_pre_st != "STOPPED":
            for cpid in _list_direct_child_pids(eff_wpid):
                if cpid != self_pid:
                    pre_child_pids.append(cpid)
                    try:
                        cpg = os.getpgid(cpid)
                        if cpg > 1 and cpg != self_pgid:
                            pre_child_groups.add(cpg)
                    except OSError:
                        pass
            try:
                os.kill(eff_wpid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as exc:
                errors.append(f"kill(wrapper_pid={eff_wpid}, SIGTERM) failed: {exc}")
            w_dl = time.monotonic() + 2.0
            while time.monotonic() < w_dl:
                if _probe_process_group_state(eff_wpid, 0)[0] == "STOPPED":
                    break
                time.sleep(0.1)
            if _probe_process_group_state(eff_wpid, 0)[0] != "STOPPED":
                # Refresh child list once more right before SIGKILL in case a child spawned during grace period
                for cpid in _list_direct_child_pids(eff_wpid):
                    if cpid != self_pid and cpid not in pre_child_pids:
                        pre_child_pids.append(cpid)
                        try:
                            cpg = os.getpgid(cpid)
                            if cpg > 1 and cpg != self_pgid:
                                pre_child_groups.add(cpg)
                        except OSError:
                            pass
                try:
                    os.kill(eff_wpid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    errors.append(f"kill(wrapper_pid={eff_wpid}, SIGKILL) failed: {exc}")
                wk_dl = time.monotonic() + 1.5
                while time.monotonic() < wk_dl:
                    if _probe_process_group_state(eff_wpid, 0)[0] == "STOPPED":
                        break
                    time.sleep(0.1)
            w_fin_st, w_fin_det = _probe_process_group_state(eff_wpid, 0)
            if w_fin_st != "STOPPED":
                errors.append(f"wrapper_pid={eff_wpid} not confirmed stopped ({w_fin_st}: {w_fin_det})")
        # Stop any direct child groups discovered before killing the wrapper (defense-in-depth for non-shared PGIDs)
        for cpg in sorted(pre_child_groups):
            if cpg == eff_pgid or cpg == self_pgid:
                continue
            if _probe_process_group_state(0, cpg)[0] != "STOPPED":
                try:
                    os.killpg(cpg, signal.SIGTERM)
                except OSError:
                    pass
                c_dl = time.monotonic() + 1.5
                while time.monotonic() < c_dl:
                    if _probe_process_group_state(0, cpg)[0] == "STOPPED":
                        break
                    time.sleep(0.1)
                if _probe_process_group_state(0, cpg)[0] != "STOPPED":
                    try:
                        os.killpg(cpg, signal.SIGKILL)
                    except OSError:
                        pass
                    time.sleep(0.2)
                cp_st, cp_det = _probe_process_group_state(0, cpg)
                if cp_st != "STOPPED":
                    errors.append(f"wrapper child group pgid={cpg} not confirmed stopped ({cp_st}: {cp_det})")
        # Re-read pid_file after stopping wrapper in case wrapper spawned a child group right before exiting!
        late_pid, late_pgid, _ = _read_pid_file_meta(job)
        if late_pgid > 1 and late_pgid != self_pgid and late_pgid != child_pgid:
            late_ent = _verify_job_entities_identity(job, pid=late_pid, pgid=late_pgid, wrapper_pid=0)
            late_pg_st, late_pg_det = late_ent["pgid"]
            late_eff_pid = late_pid if late_ent["child"][0] == "MATCH" else 0
            if late_pg_st == "UNKNOWN":
                errors.append(late_pg_det)
            elif late_pg_st == "MATCH":
                if _probe_process_group_state(late_eff_pid, late_pgid)[0] != "STOPPED":
                    try:
                        os.killpg(late_pgid, signal.SIGTERM)
                    except OSError:
                        pass
                    ld_dl = time.monotonic() + 1.5
                    while time.monotonic() < ld_dl:
                        if _probe_process_group_state(late_eff_pid, late_pgid)[0] == "STOPPED":
                            break
                        time.sleep(0.1)
                    if _probe_process_group_state(late_eff_pid, late_pgid)[0] != "STOPPED":
                        try:
                            os.killpg(late_pgid, signal.SIGKILL)
                        except OSError:
                            pass
                        time.sleep(0.2)
                    lp_st, lp_det = _probe_process_group_state(late_eff_pid, late_pgid)
                    if lp_st != "STOPPED":
                        errors.append(f"late child group pgid={late_pgid} not confirmed stopped ({lp_st}: {lp_det})")

    tmux_target = str(job.get("tmux_window_id") or job.get("tmux_target") or "").strip()
    if tmux_bin() and tmux_target:
        # Invariant (#6/#7): NEVER call coarse `kill-window` (TOCTOU can kill a concurrently split sibling pane!).
        # Kill ONLY each positively verified `pane_id` belonging to THIS job; tmux auto-closes empty windows!
        panes_t = _tmux_list_panes_in_window(tmux_target)
        matched_panes = [p for p in panes_t if _tmux_pane_matches_job(p, job)]
        for mp in matched_panes:
            pid_t = str(mp.get("pane_id") or "").strip()
            if pid_t:
                rc_kp, _, err_kp = _tmux_run(["kill-pane", "-t", pid_t])
                if rc_kp != 0 and err_kp and "can't find" not in err_kp.lower() and "no server" not in err_kp.lower():
                    errors.append(f"tmux kill-pane {pid_t} failed: {err_kp}")

    # Invariant (#7/#13): redact & publish private Codex `-o` raw reply temp file once worker is confirmed stopped,
    # NEVER wiping raw_reply_file if publishing public reply fails!
    if len(errors) == 0 and job.get("raw_reply_file"):
        pub_ok, pub_err = _publish_redacted_reply_file(
            Path(str(job["raw_reply_file"])),
            Path(str(job["last_msg_file"])) if job.get("last_msg_file") else None,
        )
        if not pub_ok:
            print(f"[warn] {pub_err}", file=sys.stderr)

    return len(errors) == 0, fork_needed, "; ".join(errors)


def _stop_job_worker(job: dict[str, Any], harness: str, workdir: Path, sid: str) -> bool:
    """Backward-compatible wrapper returning fork_needed boolean."""
    _, fork_needed, _ = _stop_job_worker_checked(job, harness, workdir, sid)
    return fork_needed


def _collect_job_diagnostic_text(job: dict[str, Any] | None, res: dict[str, Any] | None = None) -> str:
    """Gather failure diagnostics cleanly for Tier-1 resume incompatibility detection."""
    parts: list[str] = []
    if res:
        if isinstance(res.get("last_msg"), dict) and res["last_msg"].get("text"):
            parts.append(str(res["last_msg"]["text"]))
        diag = res.get("diagnostic") or {}
        if isinstance(diag, dict):
            if diag.get("stdout_tail"):
                parts.append(str(diag["stdout_tail"]))
            jsonl_d = diag.get("jsonl") or {}
            if isinstance(jsonl_d, dict) and isinstance(jsonl_d.get("last_assistant_message"), dict):
                parts.append(str(jsonl_d["last_assistant_message"].get("text") or ""))
    if job:
        parts.append(_read_job_stdout_tail(job, max_lines=40))
        if job.get("stdout_jsonl"):
            err_p = Path(str(job["stdout_jsonl"])).with_suffix(".stderr.log")
            ok_ep, ep_txt = _safe_read_job_artifact_text(err_p)
            if ok_ep and ep_txt:
                parts.append(ep_txt[-1200:])
    return pf.redact_secret_like_strings("\n".join(p for p in parts if p).strip())


def _probe_tier1_resume(
    job_meta: dict[str, Any],
    probe_seconds: float,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Wait briefly after Tier-1 native --resume to catch immediate cross-provider 400/signature failures."""
    harness = str(job_meta.get("harness") or "")
    workdir = Path(str(job_meta.get("workdir") or ".")).resolve()
    sid = str(job_meta.get("session_id") or "")
    bg_id = str(job_meta.get("bg_id") or "")
    pid = int(job_meta.get("pid") or 0)
    min_offset = int(job_meta.get("baseline_log_offset") or 0)
    baseline_path = str(job_meta.get("baseline_log_path") or "")
    dispatch_ts = float(job_meta.get("dispatch_ts") or (time.time() - 1.0))

    deadline = time.monotonic() + max(float(probe_seconds), 0.0)
    last_agent_poll = 0.0
    ever_alive = is_pid_alive(pid) if pid else False

    while time.monotonic() < deadline:
        if cancel_check is not None and cancel_check():
            raise KeyboardInterrupt("Failover Tier-1 probe interrupted by signal")
        ex = _is_job_exit_recorded(job_meta)
        if ex is not None:
            rc = int(ex.get("exit_code", 1))
            if _exit_data_is_clean_completed(ex):
                return "COMPLETED", {"exit_code": 0}
            err_text = _collect_job_diagnostic_text(job_meta)
            verdict = "INCOMPATIBLE" if pf.is_resume_incompatible_error(err_text) else "FAILED"
            return verdict, {"exit_code": rc, "diagnostic_text": err_text}

        if harness in ("codex", "agy") and pid > 0:
            alive_now = is_pid_alive(pid)
            if not alive_now:
                time.sleep(0.15)
                roll_p = find_codex_rollout(workdir, sid or None) if harness == "codex" else None
                use_off = min_offset if (roll_p and baseline_path and str(roll_p.resolve()) == str(Path(baseline_path).resolve())) else 0
                r_info = parse_codex_rollout_tail(roll_p, 4, min_offset=use_off) if (roll_p and roll_p.exists()) else None
                if not r_info and harness == "codex":
                    r_info = _synthesize_codex_rollout_from_job(job_meta, sid, dispatch_ts)
                if r_info and r_info.get("has_task_complete"):
                    return "COMPLETED", {"rollout": r_info}
                err_text = _collect_job_diagnostic_text(job_meta)
                verdict = "INCOMPATIBLE" if pf.is_resume_incompatible_error(err_text) else "FAILED"
                return verdict, {"diagnostic_text": err_text}

        if harness == "claude":
            cc_p = _safe_job_artifact_path(job_meta.get("stdout_jsonl"))
            if cc_p is None and (sid or bg_id):
                cc_p = _safe_job_artifact_path(find_cc_jsonl(workdir, sid or bg_id))
            if cc_p is not None:
                use_off = min_offset if (baseline_path and str(cc_p.resolve()) == str(Path(baseline_path).resolve())) else 0
                cc_info = parse_cc_jsonl_tail(cc_p, 4, min_offset=use_off)
                last_msg = cc_info.get("last_assistant_message")
                if cc_info.get("has_stop_failure"):
                    raw_tail = "\n".join(_read_tail_lines(cc_p, min_offset=use_off)[-20:])
                    msg_txt = str((last_msg or {}).get("text") or "")
                    combined = f"{msg_txt}\n{raw_tail}"
                    verdict = "INCOMPATIBLE" if pf.is_resume_incompatible_error(combined) else "FAILED"
                    return verdict, {"jsonl": cc_info, "diagnostic_text": combined}
                if cc_info.get("last_stop_reason") == "end_turn" and last_msg:
                    msg_txt = str(last_msg.get("text") or "")
                    if pf.is_resume_incompatible_error(msg_txt):
                        return "INCOMPATIBLE", {"jsonl": cc_info, "diagnostic_text": msg_txt}
                    return "COMPLETED", {"jsonl": cc_info, "last_msg": last_msg}
            now_m = time.monotonic()
            if bg_id and (now_m - last_agent_poll) >= 0.4:
                last_agent_poll = now_m
                agents = query_claude_agents(workdir)
                hit = next((a for a in agents if a.get("id") == bg_id), None)
                if hit and hit.get("state") in ("blocked", "failed"):
                    err_text = f"{hit.get('error') or ''}\n{_collect_job_diagnostic_text(job_meta)}"
                    verdict = "INCOMPATIBLE" if pf.is_resume_incompatible_error(err_text) else "FAILED"
                    return verdict, {"agent_entry": hit, "diagnostic_text": err_text}

        time.sleep(0.15)

    return "OK", {}


def _resolve_effective_fallbacks(
    harness: str,
    manifest: dict[str, Any],
    *,
    job_meta: dict[str, Any] | None = None,
    cli_fallback: str = "",
) -> list[dict[str, Any]]:
    """Resolve ordered fallback providers from CLI flag > job metadata > manifest policy."""
    if cli_fallback.strip():
        return pf.expand_fallback_specs(harness, cli_fallback)
    if job_meta and isinstance(job_meta.get("fallback_providers"), list) and job_meta["fallback_providers"]:
        return [dict(x) for x in job_meta["fallback_providers"] if isinstance(x, dict) and x.get("id")]
    policy = (manifest.get("failover") or {}).get(harness)
    if isinstance(policy, dict) and isinstance(policy.get("fallback_providers"), list):
        return [dict(x) for x in policy["fallback_providers"] if isinstance(x, dict) and x.get("id")]
    return []


def _select_next_fallback_provider(
    fallbacks: list[dict[str, Any]],
    *,
    tried_ids: set[str],
    current_id: str = "",
) -> dict[str, Any] | None:
    skip = set(tried_ids)
    if current_id:
        skip.add(current_id)
    for item in fallbacks:
        pid = str(item.get("id") or "")
        if pid and pid not in skip:
            return item
    return None


CONSULT_PROVENANCE_FILE = ".consult-sessions.jsonl"


def _resolve_loop_root(run_dir: Path) -> Path:
    """Resolve the enclosing `.agent-loop` root for both flat runs and legacy nested runs (e.g. `release/review`)."""
    try:
        cur = run_dir.resolve()
    except OSError:
        cur = run_dir
    for anc in cur.parents:
        if anc.name == LOOP_DIR_NAME:
            return anc
    return cur.parent


def _record_consult_session_provenance(run_dir: Path, sid: str, *, harness: str = "", job_id: str = "") -> None:
    """Persist read-only consultation session provenance at repo `.agent-loop/` root so it follows `sid` across runs."""
    target = (sid or "").strip()
    if not target or not run_dir:
        return
    try:
        loop_root = _resolve_loop_root(run_dir)
        reg_path = loop_root / CONSULT_PROVENANCE_FILE
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            rel_rid = str(run_dir.resolve().relative_to(loop_root))
        except (OSError, ValueError):
            rel_rid = run_dir.name
        _append_jsonl_line(
            reg_path,
            {
                "session_id": target,
                "run_id": rel_rid,
                "harness": harness,
                "job_id": job_id,
                "timestamp": now_iso(),
            },
        )
    except OSError:
        pass


def _is_known_write_session_id(run_dir: Path, manifest: dict[str, Any], sid: str) -> bool:
    """Return True if `sid` belongs to a write-mode job OR explicit `bind-cc`/`bind-session` binding under `.agent-loop/`."""
    target = (sid or "").strip()
    if not target:
        return False

    def _m_has_write_sid(rd_chk: Path, m: dict[str, Any] | None, *, lock_free: bool = False) -> bool:
        if not isinstance(m, dict):
            return False
        for j in m.get("jobs") or []:
            if not isinstance(j, dict):
                continue
            if str(j.get("mode") or "write").strip().lower() != "write":
                continue
            if str(j.get("sandbox") or "").strip().lower() == "read-only":
                continue
            if str(j.get("session_id") or "").strip() == target:
                return True
            if j.get("stdout_jsonl"):
                ok_jl, jl_txt = _safe_read_job_artifact_text(j["stdout_jsonl"])
                if ok_jl and jl_txt:
                    _, ex_sid = extract_reply_and_session(str(j.get("harness") or ""), jl_txt)
                    if ex_sid and ex_sid == target:
                        return True
        # Explicit bindings recorded by `bind-cc` / `bind-session`
        bound_list = m.get("bound_write_sessions")
        if isinstance(bound_list, list) and any(str(x).strip() == target for x in bound_list):
            return True
        # Pre-upgrade native `bind-cc` / `bind-session` bindings stored in `sessions` / `cc_session_id`
        # (ONLY when not already tainted as a legacy consult session in that run's jobs/events!)
        sess_match = str(m.get("cc_session_id") or "").strip() == target
        if not sess_match and isinstance(m.get("sessions"), dict):
            for sv in m["sessions"].values():
                if isinstance(sv, dict) and str(sv.get("session_id") or "").strip() == target:
                    sess_match = True
                    break
        if sess_match and not _is_consult_session_id(run_dir, manifest, target):
            return True
        return False

    if _m_has_write_sid(run_dir, manifest, lock_free=False):
        return True
    loop_root = _resolve_loop_root(run_dir)
    if loop_root.exists():
        try:
            for mf in loop_root.rglob(MANIFEST_FILE):
                try:
                    raw_m = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
                    if _m_has_write_sid(mf.parent, raw_m, lock_free=True):
                        return True
                except (OSError, json.JSONDecodeError):
                    continue
        except OSError:
            pass
    return False


def _manifest_and_events_contain_consult_sid(
    rd: Path, m: dict[str, Any] | None, target: str, *, lock_free: bool = False
) -> bool:
    """Inspect a single run directory's manifest + events for read-only consultation provenance of `target`."""
    if isinstance(m, dict):
        for j in m.get("jobs") or []:
            if not isinstance(j, dict):
                continue
            inp_sid = str(j.get("input_session_id") or "").strip()
            if j.get("reused_write_session") and (not inp_sid or inp_sid == target):
                continue
            is_ro = (
                str(j.get("mode") or "").strip().lower() != "write"
                or str(j.get("sandbox") or "").strip().lower() == "read-only"
            )
            if not is_ro:
                continue
            if str(j.get("session_id") or "").strip() == target:
                return True
            if j.get("stdout_jsonl"):
                ok_jl, jl_txt = _safe_read_job_artifact_text(j["stdout_jsonl"])
                if ok_jl and jl_txt:
                    _, ex_sid = extract_reply_and_session(str(j.get("harness") or ""), jl_txt)
                    if ex_sid and ex_sid == target:
                        # If caller supplied an existing input session and consult did not complete (e.g. interrupted/failed),
                        # echoing that input SID does NOT make it consult-originated!
                        if inp_sid == target and str(j.get("status") or "") != "COMPLETED":
                            continue
                        return True
    try:
        evs: list[dict[str, Any]] = []
        if lock_free:
            ev_p = rd / EVENTS_FILE
            if ev_p.exists():
                for line in _iter_jsonl_lines(ev_p.read_text(encoding="utf-8", errors="replace")):
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            evs.append(obj)
                    except json.JSONDecodeError:
                        continue
            evs.extend(_collect_pending_committed_events(m))
        else:
            evs = load_events(rd)
        for ev in evs:
            if not isinstance(ev, dict) or ev.get("event") not in ("cross_consult", "cross_feedback"):
                continue
            if ev.get("reused_write_session") or (ev.get("extra") or {}).get("reused_write_session"):
                continue
            ev_sid = str(ev.get("session_id") or (ev.get("extra") or {}).get("session_id") or "").strip()
            if ev_sid == target:
                return True
    except OSError:
        pass
    return False


def _is_consult_session_id(run_dir: Path, manifest: dict[str, Any], sid: str) -> bool:
    """Return True if `sid` belongs to ANY read-only/consult job or cross_consult/cross_feedback event across ALL runs in `.agent-loop/`."""
    target = (sid or "").strip()
    if not target:
        return False
    # 1. Check current run first (fast path)
    if _manifest_and_events_contain_consult_sid(run_dir, manifest, target, lock_free=False):
        return True
    # 2. Check repo-level durable consultation provenance log (and any legacy nested provenance logs under `.agent-loop/`)
    loop_root = _resolve_loop_root(run_dir)
    if loop_root.exists():
        try:
            reg_files = list(loop_root.rglob(CONSULT_PROVENANCE_FILE))
        except OSError:
            reg_files = []
        for reg_path in reg_files:
            try:
                for line in _iter_jsonl_lines(reg_path.read_text(encoding="utf-8", errors="replace")):
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict) and str(obj.get("session_id") or "").strip() == target:
                            return True
                    except json.JSONDecodeError:
                        continue
            except OSError:
                continue
        # 3. Recursively scan EVERY run directory (both flat and legacy nested e.g. `release/review`) under `.agent-loop/`
        # using lock-free atomic reads to avoid cross-run AB/BA lock nesting!
        try:
            cur_res = run_dir.resolve()
        except OSError:
            cur_res = run_dir
        try:
            manifest_files = list(loop_root.rglob(MANIFEST_FILE))
        except OSError:
            manifest_files = []
        for mf in manifest_files:
            sib_rd = mf.parent
            try:
                if sib_rd.resolve() == cur_res:
                    continue
            except OSError:
                continue
            sib_m: dict[str, Any] | None = None
            try:
                raw_m = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw_m, dict):
                    sib_m = raw_m
            except (OSError, json.JSONDecodeError):
                sib_m = None
            if _manifest_and_events_contain_consult_sid(sib_rd, sib_m, target, lock_free=True):
                return True
    return False


def _verified_job_session_id(job: dict[str, Any], harness: str, workdir: Path) -> str:
    """Resolve a job's own verified session_id ONLY from its own metadata, private stdout log, or exact bg_id."""
    recorded = str(job.get("session_id") or "").strip()
    if recorded:
        return recorded
    if job.get("stdout_jsonl"):
        ok_jl, jl_txt = _safe_read_job_artifact_text(job["stdout_jsonl"])
        if ok_jl and jl_txt:
            _, extracted_sid = extract_reply_and_session(harness, jl_txt)
            if extracted_sid:
                return str(extracted_sid).strip()
    if harness == "claude" and job.get("bg_id"):
        ok_qa, agents_a, _ = query_claude_agents_checked(workdir)
        if ok_qa:
            hit_a = next((a for a in agents_a if a.get("id") == job.get("bg_id")), None)
            if hit_a and hit_a.get("sessionId"):
                return str(hit_a["sessionId"]).strip()
    return ""


def _execute_failover(
    *,
    repo: Path,
    run_dir: Path,
    manifest: dict[str, Any],
    old_job: dict[str, Any] | None,
    harness: str,
    workdir: Path,
    session_id: str,
    to_provider_spec: str,
    reason: str,
    recovery_mode: str = "auto",
    resume_probe_seconds: float = 4.0,
    max_failovers: int = DEFAULT_MAX_FAILOVERS,
    use_tmux: bool = False,
    tmux_sess: str = "",
    force: bool = False,
    dry_run: bool = False,
    same_provider_downgrade: bool = False,
    cli_fallback: str = "",
    extra_diagnostic_tail: str = "",
) -> dict[str, Any]:
    """Execute transactional CC Switch provider switch + Two-Tier session checkpoint recovery."""
    ok_depth, depth, next_env = check_recursion_depth(False)
    if not ok_depth:
        return {"ok": False, "reason": "max_recursion_depth", "depth": depth}

    if harness not in pf.SUPPORTED_PROVIDER_HARNESSES:
        return {
            "ok": False,
            "reason": "unsupported_failover_harness",
            "error": f"Provider failover is only supported for {', '.join(pf.SUPPORTED_PROVIDER_HARNESSES)}, not {harness!r}",
        }

    cur_phase = str(manifest.get("phase") or "")
    if cur_phase in BLOCKED_DISPATCH_PHASES and not force:
        return {
            "ok": False,
            "reason": "run_already_terminal",
            "phase": cur_phase,
            "error": f"Run is in phase {cur_phase}; pass --force to override",
        }

    # Security invariant: NEVER fail over without a verified write-mode source job, NEVER escalate consult -> write,
    # and NEVER allow an explicit session_id unless it matches the write source job's OWN verified session_id!
    if not isinstance(old_job, dict) or not old_job.get("job_id"):
        return {
            "ok": False,
            "reason": "unverified_failover_source",
            "error": "未找到可验证的写模式源任务 (mode=write)；禁止在权限上限未确认时执行写恢复 failover。",
        }
    old_job_id = str(old_job.get("job_id") or "")
    old_mode = str(old_job.get("mode") or "").strip().lower()
    old_sandbox = str(old_job.get("sandbox") or "").strip().lower()
    if old_mode != "write" or old_sandbox == "read-only":
        return {
            "ok": False,
            "reason": "consult_failover_forbidden",
            "error": "只读咨询任务 (mode=consult / sandbox=read-only) 禁止故障转移为可写 delegate worker；请直接重新执行 `loopctl.py consult --provider <目标>`。",
            "old_job_id": old_job_id,
        }
    old_status_pre = str(old_job.get("status") or "").strip().upper()
    if old_status_pre in MONOTONIC_FINAL_JOB_STATUSES:
        return {
            "ok": False,
            "reason": "failover_already_in_progress" if old_status_pre == "FAILOVER_SWITCHED" else "job_already_terminal",
            "status": old_status_pre,
            "old_job_id": old_job_id,
            "replaced_by_job_id": str(old_job.get("replaced_by_job_id") or ""),
            "error": f"源任务 {old_job_id} 已处于不可逆终态 ({old_status_pre})，禁止故障转移。",
        }
    # Invariant (#5): source job's workdir MUST match the failover target workdir in the shared entrypoint
    # (guards BOTH manual `providers failover` AND automatic `watch --auto-failover`)!
    old_workdir_raw = str(old_job.get("workdir") or "").strip()
    if old_workdir_raw:
        old_wd_resolved = Path(old_workdir_raw).resolve()
        if not _same_physical_dir(old_wd_resolved, workdir):
            return {
                "ok": False,
                "reason": "conflicting_failover_selectors",
                "error": f"传入的工作目录 ({workdir.resolve()}) 与源任务 {old_job_id} 的工作目录 ({old_wd_resolved}) 不一致，拒绝跨工作树恢复。",
                "old_job_id": old_job_id,
                "expected_workdir": str(old_wd_resolved),
                "received_workdir": str(workdir.resolve()),
            }
    explicit_sid = (session_id or "").strip()
    verified_old_sid = _verified_job_session_id(old_job, harness, workdir)
    # Invariant (#5): unconditionally block consult session_id whether passed explicitly OR implicitly attached to old_job!
    for cand_sid in (explicit_sid, verified_old_sid):
        if cand_sid and _is_consult_session_id(run_dir, manifest, cand_sid):
            return {
                "ok": False,
                "reason": "consult_failover_forbidden",
                "error": f"会话 ({cand_sid}) 属于只读咨询任务 (consult)，禁止故障转移为可写 delegate worker。",
                "old_job_id": old_job_id,
            }
    if explicit_sid and (not verified_old_sid or explicit_sid != verified_old_sid):
        return {
            "ok": False,
            "reason": "conflicting_failover_selectors",
            "error": f"传入的 --session-id ({explicit_sid}) 与源任务 {old_job_id} 已验证的 session_id ({verified_old_sid or '<empty>'}) 不一致，拒绝恢复。",
            "old_job_id": old_job_id,
        }

    safe_reason = pf.redact_secret_like_strings(str(reason or ""))
    old_prov_id = str((old_job or {}).get("provider_id") or "")
    old_prov_name = str((old_job or {}).get("provider_name") or "")
    if not old_prov_name:
        try:
            all_provs = pf.list_cc_switch_providers(harness)
            cur_p = next((p for p in all_provs if p.get("is_current")), None)
            if cur_p:
                old_prov_id = old_prov_id or str(cur_p.get("id") or "")
                old_prov_name = str(cur_p.get("name") or "")
        except Exception:
            pass

    tried_list = [str(x) for x in ((old_job or {}).get("tried_providers") or []) if str(x)]
    if old_prov_id and old_prov_id not in tried_list:
        tried_list.append(old_prov_id)

    failover_count = int((old_job or {}).get("failover_count") or 0)
    if not same_provider_downgrade and failover_count >= max_failovers and not force:
        return {
            "ok": False,
            "reason": "max_failovers_reached",
            "failover_count": failover_count,
            "max_failovers": max_failovers,
            "old_job_id": old_job_id,
        }

    fallbacks = _resolve_effective_fallbacks(harness, manifest, job_meta=old_job, cli_fallback=cli_fallback)
    if to_provider_spec.strip():
        target_provider = pf.resolve_provider(harness, to_provider_spec)
    else:
        target_provider = _select_next_fallback_provider(
            fallbacks, tried_ids=set(tried_list), current_id=old_prov_id
        )
        if not target_provider:
            return {
                "ok": False,
                "reason": "no_fallback_provider_available",
                "old_job_id": old_job_id,
                "tried_providers": tried_list,
            }

    effective_sid = verified_old_sid

    # Gather recent turns & stdout tail for zero-token checkpoint before modifying files
    recent_turns: list[dict[str, Any]] = []
    last_stop_reason = ""
    if harness == "claude":
        cc_p = _safe_job_artifact_path(old_job.get("stdout_jsonl"))
        if cc_p is None and effective_sid:
            cc_p = _safe_job_artifact_path(find_cc_jsonl(workdir, effective_sid))
        if cc_p is not None:
            cc_info = parse_cc_jsonl_tail(cc_p, 6)
            recent_turns = list(cc_info.get("recent_turns") or [])
            last_stop_reason = str(cc_info.get("last_stop_reason") or "")
    elif harness == "codex":
        roll_p = find_codex_rollout(workdir, effective_sid) if effective_sid else None
        if roll_p and roll_p.exists():
            r_info = parse_codex_rollout_tail(roll_p, 6)
            recent_turns = list(r_info.get("recent_turns") or [])
            last_stop_reason = "turn_aborted" if r_info.get("has_aborted") else ("task_complete" if r_info.get("has_task_complete") else "")

    stdout_tail = extra_diagnostic_tail or _collect_job_diagnostic_text(old_job)
    orig_prompt_file = str((old_job or {}).get("prompt_file") or "")
    branch = str((old_job or {}).get("branch") or resolve_worktree_branch(workdir))
    base_commit = str(manifest.get("base_commit") or git_head_short(workdir))

    cp_payload = pf.build_session_checkpoint(
        job_id=old_job_id,
        harness=harness,
        workdir=workdir,
        branch=branch,
        base_commit=base_commit,
        session_id=effective_sid,
        from_provider=old_prov_name or old_prov_id or "当前默认配置",
        to_provider=target_provider,
        reason=safe_reason,
        original_prompt_file=orig_prompt_file,
        recent_turns=recent_turns,
        last_stop_reason=last_stop_reason,
        stdout_tail=stdout_tail,
    )
    cp_md_text = pf.render_checkpoint_markdown(cp_payload)
    checkpoint_md_path = run_dir / f"CHECKPOINT-{old_job_id}.md"
    checkpoint_json_path = run_dir / JOBS_DIR / f"{old_job_id}.checkpoint.json"

    norm_mode = (recovery_mode or "auto").strip().lower()
    if norm_mode == "resume" and not effective_sid:
        return {"ok": False, "reason": "missing_session_id_for_resume", "old_job_id": old_job_id}
    want_tier1 = norm_mode in ("auto", "resume") and bool(effective_sid)

    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    rand4 = secrets.token_hex(2)
    wave = str((old_job or {}).get("wave") or "")
    track = str((old_job or {}).get("track") or "")
    label = str((old_job or {}).get("label") or f"fo-{harness}")
    role_name = str((old_job or {}).get("role_name") or "executor")
    sandbox_mode = str((old_job or {}).get("sandbox") or "workspace-write")
    label_slug = sanitize_tmux_name(label or track or role_name, max_len=14)
    win_name = sanitize_tmux_name(label or track or f"{harness}-{role_name}", max_len=18)
    slug = str(manifest.get("slug") or repo.name)
    run_scope = str(manifest.get("run_id") or run_dir.name)
    reasoning_effort = str((old_job or {}).get("reasoning_effort") or "")
    new_failover_count = failover_count if same_provider_downgrade else (failover_count + 1)
    next_tried = list(tried_list)
    if target_provider["id"] not in next_tried:
        next_tried.append(target_provider["id"])

    if dry_run:
        tier_label = "native_resume" if want_tier1 else "checkpoint_handoff"
        preview_job_id = f"{harness}-{label_slug}-{ts_tag}-{rand4}"
        rt_preview = pf.materialize_provider_runtime(harness, target_provider["id"], run_scope, preview_job_id, workdir, dry_run=True)
        prompt_preview = pf.render_native_resume_prompt(cp_payload, checkpoint_md_path) if want_tier1 else cp_md_text
        argv_preview = build_delegate_argv(
            harness,
            workdir,
            prompt_preview,
            model="",
            session_id=effective_sid if want_tier1 else "",
            session_name=f"{slug}: {label}",
            sandbox=sandbox_mode,
            last_msg_file=run_dir / JOBS_DIR / f"{preview_job_id}-last.md",
            sync=False,
            reasoning_effort=reasoning_effort,
            claude_settings_file=str(rt_preview.get("settings_file") or ""),
        )
        return {
            "ok": True,
            "dry_run": True,
            "old_job_id": old_job_id,
            "from_provider": old_prov_name or old_prov_id,
            "to_provider": target_provider,
            "recovery_mode": tier_label,
            "checkpoint_md": str(checkpoint_md_path),
            "checkpoint_json": str(checkpoint_json_path),
            "argv": argv_preview,
        }

    def _safe_clean_rt(rt_path: str, *, jid_hint: str = "") -> None:
        if rt_path:
            pf.release_runtime_lease(rt_path, job_id=jid_hint)
            try:
                pf.cleanup_runtime_dir(rt_path)
            except (OSError, ValueError):
                pass

    # Pre-validate AND materialize the exact target provider runtime ONCE BEFORE CAS or stopping old worker!
    # Guarantees malformed config (incl. Python 3.10 missing TOML parser) aborts cleanly without touching old worker,
    # and the first replacement launch uses this exact already-verified runtime directory without re-reading DB.
    fo_backend = "claude_bg" if harness == "claude" else "wrapper"
    first_replacement_jid = f"{harness}-{label_slug}-{ts_tag}-{rand4}"
    first_pid_file = str(run_dir / JOBS_DIR / f"{first_replacement_jid}.pid.json") if fo_backend == "wrapper" else ""
    pre_materialized_rt: dict[str, Any] | None = pf.materialize_provider_runtime(
        harness,
        target_provider["id"],
        run_scope,
        first_replacement_jid,
        workdir,
        dry_run=False,
        lease_meta={
            "repo": str(repo.resolve()),
            "workdir": str(workdir.resolve()),
            "run_id": run_scope,
            "session_name": f"{slug}: {label} [{first_replacement_jid[-4:]}]",
            "pid_file": first_pid_file,
            "backend": fo_backend,
        },
    )
    pre_rt_dir = str(pre_materialized_rt.get("runtime_dir") or "")

    # Step 1 (CAS under manifest lock): wait/cancel if source is still STARTING, reload latest old_job handles,
    # then claim exclusive failover ownership for old_job!
    cas_token = secrets.token_hex(6)
    prev_old_status = str(old_job.get("status") or "RUNNING")
    starting_launcher_pid = 0
    def _is_active_failover_in_progress(tj: dict[str, Any]) -> bool:
        if tj.get("status") == "FAILOVER_SWITCHED":
            return True
        if tj.get("failover_state") != "IN_PROGRESS":
            return False
        fo_pid = int(tj.get("failover_pid") or 0)
        # Invariant (#7): if the previous failover coordinator process died (e.g. SIGKILL), allow recovery
        # instead of permanently bricking the job!
        if fo_pid > 0 and fo_pid != os.getpid() and not is_pid_alive(fo_pid):
            return False
        return True

    def _reconcile_orphaned_successor_if_any() -> dict[str, Any] | None:
        """If a previous failover coordinator died after launching a successor (`failover_from == old_job_id`),
        reconcile a COMPLETED or still-ALIVE successor instead of launching a duplicate replacement!"""
        cand_succs: list[dict[str, Any]] = []
        with _manifest_lock(run_dir, readonly=True):
            pre_m = load_manifest(run_dir)
            tj_now = next((j for j in (pre_m.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == old_job_id), None)
            if tj_now is not None and _is_active_failover_in_progress(tj_now):
                return None
            for sj in pre_m.get("jobs") or []:
                if isinstance(sj, dict) and str(sj.get("failover_from") or "") == old_job_id:
                    cand_succs.append(dict(sj))
        live_or_done: tuple[str, str, dict[str, Any] | None, dict[str, Any]] | None = None
        for sj in reversed(cand_succs):
            s_jid = str(sj.get("job_id") or "")
            s_st = str(sj.get("status") or "").strip().upper()
            if not s_jid or s_st in ("STOPPED", "CANCELLED"):
                continue
            if s_st == "COMPLETED":
                live_or_done = ("COMPLETED", s_jid, None, sj)
                break
            ex_s = _is_job_exit_recorded(sj)
            if ex_s is not None and _exit_data_is_clean_completed(ex_s):
                live_or_done = ("COMPLETED", s_jid, ex_s, sj)
                break
            if _probe_job_liveness(sj, repo=repo)[0] != "STOPPED":
                live_or_done = ("ALIVE", s_jid, None, sj)
                break
        if live_or_done is None:
            return None
        succ_kind, succ_jid, succ_ex, succ_snap = live_or_done
        succ_delivery_head = ""
        succ_liveness = "ALIVE"
        if succ_kind == "COMPLETED" and succ_ex is not None:
            succ_liveness = _probe_job_liveness(succ_snap, repo=repo)[0]
            succ_delivery_head = str(succ_ex.get("head_commit_full") or "").strip()
            if (
                not succ_delivery_head
                and succ_snap.get("mode", "write") == "write"
                and succ_snap.get("workdir")
            ):
                succ_delivery_head = _read_head_if_claim_owned(
                    repo,
                    Path(str(succ_snap["workdir"])),
                    job_id=succ_jid,
                    spawn_token=str(succ_snap.get("spawn_token") or ""),
                )
        succ_raw_reply = ""
        succ_last_msg = ""
        succ_release_wd: Path | None = None
        succ_spawn_token = ""
        succ_rt_to_clean = ""
        with _manifest_lock(run_dir):
            rec_m = load_manifest(run_dir)
            tj_rec = next((j for j in (rec_m.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == old_job_id), None)
            sj_rec = next((j for j in (rec_m.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == succ_jid), None)
            # Invariant (#7): verify child successor did NOT concurrently transition to STOPPED/CANCELLED!
            if sj_rec is not None and str(sj_rec.get("status") or "").strip().upper() in ("STOPPED", "CANCELLED"):
                return None
            if tj_rec is not None:
                if _is_active_failover_in_progress(tj_rec):
                    return None
                if str(tj_rec.get("status") or "").upper() not in MONOTONIC_FINAL_JOB_STATUSES:
                    tj_rec["status"] = "FAILOVER_SWITCHED"
                    tj_rec["replaced_by_job_id"] = succ_jid
                    tj_rec["finished_at"] = tj_rec.get("finished_at") or now_iso()
                tj_rec["failover_state"] = "DONE"
                tj_rec["failover_token"] = ""
                tj_rec["failover_pid"] = 0
            if succ_kind == "COMPLETED" and succ_ex is not None:
                if sj_rec is not None and str(sj_rec.get("status") or "").strip().upper() not in MONOTONIC_FINAL_JOB_STATUSES:
                    prev_sj_st = str(sj_rec.get("status") or "")
                    rec_base_sha = str(rec_m.get("base_commit_full") or rec_m.get("base_commit") or "").strip()
                    is_git_rec = bool(rec_base_sha and rec_base_sha != "NO_GIT")
                    eff_succ_head = str(sj_rec.get("delivery_commit_full") or succ_delivery_head or "").strip()
                    if sj_rec.get("mode", "write") == "write" and is_git_rec and not eff_succ_head:
                        sj_rec["status"] = "BLOCKED_OR_FAILED"
                        sj_rec["delivery_commit_unverified"] = True
                        sj_rec["failure_reason"] = "missing_verified_delivery_commit"
                        sj_rec["exit_code"] = 1
                        sj_rec["finished_at"] = str(succ_ex.get("finished_at") or sj_rec.get("finished_at") or now_iso())
                    else:
                        sj_rec["status"] = "COMPLETED"
                        sj_rec["exit_code"] = 0
                        sj_rec["finished_at"] = str(succ_ex.get("finished_at") or sj_rec.get("finished_at") or now_iso())
                        # Invariant (#1): failover successor completion MUST follow the EXACT same delivery_generation
                        # and delivery_commit_full binding contract as normal `_update_job_terminal_state`!
                        if sj_rec.get("mode", "write") == "write":
                            if prev_sj_st != "COMPLETED" and str(rec_m.get("phase") or "") not in BLOCKED_DISPATCH_PHASES:
                                _bump_delivery_generation(rec_m)
                            if eff_succ_head and not sj_rec.get("delivery_commit_full"):
                                sj_rec["delivery_commit_full"] = eff_succ_head
                            if succ_ex.get("head_commit_full"):
                                sj_rec["head_commit_full"] = str(succ_ex["head_commit_full"])
                    succ_raw_reply = str(sj_rec.get("raw_reply_file") or "")
                    succ_last_msg = str(sj_rec.get("last_msg_file") or "")
                    if succ_liveness == "STOPPED":
                        if sj_rec.get("mode", "write") == "write" and sj_rec.get("workdir"):
                            succ_release_wd = Path(str(sj_rec["workdir"]))
                            succ_spawn_token = str(sj_rec.get("spawn_token") or "")
                        if sj_rec.get("runtime_dir"):
                            succ_rt_to_clean = str(sj_rec["runtime_dir"])
            save_manifest(run_dir, rec_m)
        if succ_liveness == "STOPPED" and succ_raw_reply:
            _publish_redacted_reply_file(
                Path(succ_raw_reply),
                Path(succ_last_msg) if succ_last_msg else None,
            )
        if succ_release_wd is not None:
            _release_workdir_writer_claim(repo, succ_release_wd, job_id=succ_jid, spawn_token=succ_spawn_token)
        if succ_rt_to_clean:
            _safe_clean_rt(succ_rt_to_clean, jid_hint=succ_jid)
        _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
        try:
            render_dialogue(repo, run_dir)
        except Exception:
            pass
        return {
            "ok": False,
            "reason": (
                "failover_already_completed_by_successor"
                if succ_kind == "COMPLETED"
                else "failover_successor_still_running"
            ),
            "reconciled": True,
            "old_job_id": old_job_id,
            "replaced_by_job_id": succ_jid,
        }

    with _manifest_lock(run_dir):
        cur_m = load_manifest(run_dir)
        if str(cur_m.get("phase") or "") in BLOCKED_DISPATCH_PHASES and not force:
            _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
            return {"ok": False, "reason": "run_already_terminal", "phase": cur_m.get("phase"), "old_job_id": old_job_id}
        target_j = next((j for j in (cur_m.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == old_job["job_id"]), None)
        if target_j is not None:
            if _is_active_failover_in_progress(target_j):
                _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
                return {
                    "ok": False,
                    "reason": "failover_already_in_progress",
                    "old_job_id": old_job_id,
                    "replaced_by_job_id": str(target_j.get("replaced_by_job_id") or ""),
                }
            tj_st1 = str(target_j.get("status") or "").strip().upper()
            if tj_st1 in MONOTONIC_FINAL_JOB_STATUSES:
                _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
                return {
                    "ok": False,
                    "reason": "job_already_terminal",
                    "status": tj_st1,
                    "old_job_id": old_job_id,
                    "error": f"源任务 {old_job_id} 已处于不可逆终态 ({tj_st1})，拒绝故障转移。",
                }
            # Invariant (#7): do NOT arm `cancel_requested = True` while waiting for a live STARTING source job!
            # Only observe until it settles or its launcher exits so rejecting with `source_job_still_starting`
            # never leaves cancellation armed on the surviving source job.
            if target_j.get("status") == "STARTING":
                starting_launcher_pid = int(target_j.get("launcher_pid") or 0)

    if starting_launcher_pid > 0 or prev_old_status == "STARTING":
        wait_deadline = time.monotonic() + 2.0
        while time.monotonic() < wait_deadline:
            with _manifest_lock(run_dir):
                poll_m = load_manifest(run_dir)
                poll_j = next((j for j in (poll_m.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == old_job["job_id"]), None)
                poll_st = str((poll_j or {}).get("status") or "")
            if poll_st != "STARTING":
                break
            if starting_launcher_pid > 0 and not is_pid_alive(starting_launcher_pid):
                break
            time.sleep(0.1)

    rec_res = _reconcile_orphaned_successor_if_any()
    if rec_res is not None:
        return rec_res

    with _manifest_lock(run_dir):
        cur_m = load_manifest(run_dir)
        if str(cur_m.get("phase") or "") in BLOCKED_DISPATCH_PHASES and not force:
            _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
            return {"ok": False, "reason": "run_already_terminal", "phase": cur_m.get("phase"), "old_job_id": old_job_id}
        target_j = next((j for j in (cur_m.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == old_job["job_id"]), None)
        if target_j is not None:
            if _is_active_failover_in_progress(target_j):
                _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
                return {
                    "ok": False,
                    "reason": "failover_already_in_progress",
                    "old_job_id": old_job_id,
                    "replaced_by_job_id": str(target_j.get("replaced_by_job_id") or ""),
                }
            tj_st2 = str(target_j.get("status") or "").strip().upper()
            if tj_st2 in MONOTONIC_FINAL_JOB_STATUSES:
                _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
                return {
                    "ok": False,
                    "reason": "job_already_terminal",
                    "status": tj_st2,
                    "old_job_id": old_job_id,
                    "error": f"源任务 {old_job_id} 已处于不可逆终态 ({tj_st2})，拒绝故障转移。",
                }
            if target_j.get("status") == "STARTING":
                live_lpid = int(target_j.get("launcher_pid") or 0)
                if live_lpid > 0 and is_pid_alive(live_lpid):
                    _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
                    return {
                        "ok": False,
                        "reason": "source_job_still_starting",
                        "error": f"源任务 {old_job_id} 仍处于 STARTING 且启动器 PID {live_lpid} 仍在运行，拒绝并发接管；请稍后重试。",
                        "old_job_id": old_job_id,
                    }
            # Refresh old_job snapshot from latest manifest so newly written pid/pgid/bg_id/sid are never missed!
            old_job = dict(target_j)
            refreshed_sid = _verified_job_session_id(old_job, harness, workdir)
            if refreshed_sid:
                if _is_consult_session_id(run_dir, cur_m, refreshed_sid):
                    _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
                    return {
                        "ok": False,
                        "reason": "consult_failover_forbidden",
                        "error": f"刷新后的会话 ({refreshed_sid}) 属于只读咨询任务 (consult)，禁止故障转移为可写 delegate worker。",
                        "old_job_id": old_job_id,
                    }
                if explicit_sid and refreshed_sid != explicit_sid:
                    _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
                    return {
                        "ok": False,
                        "reason": "conflicting_failover_selectors",
                        "error": f"传入的 --session-id ({explicit_sid}) 与源任务最新 session_id ({refreshed_sid}) 不一致，拒绝恢复。",
                        "old_job_id": old_job_id,
                    }
                effective_sid = refreshed_sid
            prev_old_status = str(target_j.get("status") or prev_old_status)
            target_j["failover_state"] = "IN_PROGRESS"
            target_j["failover_token"] = cas_token
            target_j["failover_pid"] = os.getpid()
            save_manifest(run_dir, cur_m)

    def _rollback_old_job(*, stopped_old: bool) -> None:
        with _manifest_lock(run_dir):
            cur_m = load_manifest(run_dir)
            for j in cur_m.get("jobs") or []:
                if isinstance(j, dict) and j.get("job_id") == old_job["job_id"] and j.get("failover_token") == cas_token:
                    j["failover_state"] = ""
                    j["failover_token"] = ""
                    j["failover_pid"] = 0
                    cur_j_st = str(j.get("status") or "").upper()
                    if stopped_old and cur_j_st not in (
                        MONOTONIC_FINAL_JOB_STATUSES | {"BLOCKED_OR_FAILED", "PROCESS_EXITED_FAILED", "STALLED", "TIMEOUT"}
                    ):
                        j["status"] = "STOPPED"
                        j["finished_at"] = j.get("finished_at") or now_iso()
                    break
            save_manifest(run_dir, cur_m)
        try:
            render_dialogue(repo, run_dir)
        except Exception:
            pass

    def _commit_old_job_switched(replacement_jid: str) -> tuple[bool, str]:
        """Atomically verify CAS token + non-terminal run phase + non-monotonic source status before committing FAILOVER_SWITCHED.
        Dialogue rendering runs best-effort AFTER commit so rendering errors NEVER roll back a committed switch."""
        with _manifest_lock(run_dir):
            cur_m = load_manifest(run_dir)
            if not force and str(cur_m.get("phase") or "") in BLOCKED_DISPATCH_PHASES:
                return False, f"run transitioned to {cur_m.get('phase')} during failover"
            target_j = next(
                (j for j in (cur_m.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == old_job["job_id"]),
                None,
            )
            if target_j is None or target_j.get("failover_token") != cas_token:
                return False, "failover CAS token lost before commit"
            if str(target_j.get("status") or "").upper() in MONOTONIC_FINAL_JOB_STATUSES:
                # Keep `failover_token` intact here so caller's `_rollback_old_job(stopped_old=...)` runs cleanly!
                return False, f"source job already reached terminal state {target_j.get('status')} before failover commit"
            rep_j = _find_job_in_manifest(cur_m, replacement_jid)
            if rep_j is not None and str(rep_j.get("status") or "").strip().upper() in ("STOPPED", "CANCELLED"):
                # Keep `failover_token` intact so caller's `_rollback_old_job(stopped_old=True)` transitions old job to STOPPED!
                return False, f"replacement job {replacement_jid} already reached {rep_j.get('status')} before failover commit"
            target_j["status"] = "FAILOVER_SWITCHED"
            target_j["failover_state"] = "DONE"
            target_j["failover_token"] = ""
            target_j["failover_pid"] = 0
            target_j["replaced_by_job_id"] = replacement_jid
            target_j["finished_at"] = target_j.get("finished_at") or now_iso()
            target_j["checkpoint_file"] = str(checkpoint_md_path)
            target_j["failover_reason"] = safe_reason
            # Atomically advance delivery_generation and clear stale PASS/UX inside commit so even if
            # subsequent append_event fails, stale pre-failover signoff gates can NEVER remain valid!
            _bump_delivery_generation(cur_m)
            save_manifest(run_dir, cur_m)
            return True, ""

    stopped_old_flag = False
    handoff_jid = f"failover-handoff-{cas_token}"
    handoff_tok = ""
    active_claim_jid = ""
    active_claim_tok = ""
    active_rt_dir = pre_rt_dir
    active_rt_jid = first_replacement_jid
    active_spawned: dict[str, Any] | None = None
    committed_ok = False
    pre_rt_consumed = False

    def _restore_claim_to_old_job() -> None:
        nonlocal active_claim_jid, active_claim_tok
        if not active_claim_jid:
            return
        o_pid, o_pgid, o_wpid = _read_pid_file_meta(old_job)
        old_be = str(old_job.get("backend") or ("claude_bg" if harness == "claude" else "wrapper"))
        restored = _update_workdir_writer_claim(
            repo,
            workdir,
            job_id=active_claim_jid,
            spawn_token=active_claim_tok,
            state="RUNNING",
            new_job_id=old_job_id,
            new_spawn_token=str(old_job.get("spawn_token") or secrets.token_hex(8)),
            harness=harness,
            backend=old_be,
            pid=o_pid,
            pgid=o_pgid,
            wrapper_pid=o_wpid,
            bg_id=str(old_job.get("bg_id") or ""),
            session_id=effective_sid,
            pid_file=str(old_job.get("pid_file") or "") if old_be == "wrapper" else "",
            exit_file=str(old_job.get("exit_file") or "") if old_be == "wrapper" else "",
            clear_previous_holder=True,
        )
        if restored:
            active_claim_jid = ""
            active_claim_tok = ""

    fo_sig_guard = _SyncSignalGuard()
    fo_sig_guard.__enter__()
    try:
        _atomic_write_text(checkpoint_md_path, cp_md_text)
        checkpoint_json_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(checkpoint_json_path, json.dumps(cp_payload, ensure_ascii=False, indent=2) + "\n")

        # Step 2a: Reserve handoff writer claim BEFORE stopping old worker, embedding previous_holder handles
        # so even if this failover process crashes before Step 2b completes, the live old worker stays protected!
        pre_agents_checked = query_claude_agents_checked(workdir)
        old_claude_ids = {
            x for x in (str(old_job.get("bg_id") or ""), str(old_job.get("attach_bg_id") or ""), effective_sid) if x
        }
        prev_claim_snap = _read_writer_claim_snapshot(repo, workdir)
        o_pid_h, o_pgid_h, o_wpid_h = _read_pid_file_meta(old_job)
        old_be_h = str(old_job.get("backend") or fo_backend)
        prev_holder_payload: dict[str, Any] = {
            "job_id": old_job_id,
            "harness": harness,
            "backend": old_be_h,
            "workdir": str(workdir.resolve()),
            "state": "RUNNING",
            "owner_pid": int((prev_claim_snap or {}).get("owner_pid") or old_job.get("launcher_pid") or 0),
            "pid": o_pid_h or int((prev_claim_snap or {}).get("pid") or 0),
            "pgid": o_pgid_h or int((prev_claim_snap or {}).get("pgid") or 0),
            "wrapper_pid": o_wpid_h or int((prev_claim_snap or {}).get("wrapper_pid") or 0),
            "bg_id": str(old_job.get("bg_id") or (prev_claim_snap or {}).get("bg_id") or ""),
            "session_id": effective_sid or str((prev_claim_snap or {}).get("session_id") or ""),
            "pid_file": str(old_job.get("pid_file") or (prev_claim_snap or {}).get("pid_file") or "") if old_be_h == "wrapper" else "",
            "exit_file": str(old_job.get("exit_file") or (prev_claim_snap or {}).get("exit_file") or "") if old_be_h == "wrapper" else "",
        }
        ok_ho, ho_conflicts, handoff_tok = _acquire_workdir_writer_claim(
            repo,
            workdir,
            run_id=run_scope,
            job_id=handoff_jid,
            harness=harness,
            backend=fo_backend,
            claude_agents_checked=pre_agents_checked,
            ignore_job_ids={old_job_id},
            ignore_claude_ids=old_claude_ids,
            previous_holder=prev_holder_payload,
            force=force,
        )
        if not ok_ho:
            _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
            active_rt_dir = ""
            _rollback_old_job(stopped_old=False)
            return {
                "ok": False,
                "reason": "failover_workdir_conflict",
                "error": f"workdir write conflict during failover handoff: {ho_conflicts}",
                "old_job_id": old_job_id,
                "checkpoint_md": str(checkpoint_md_path),
            }
        active_claim_jid = handoff_jid
        active_claim_tok = handoff_tok

        # Step 2b (outside lock, protected by handoff claim): Stop old worker & positively verify termination!
        fo_other_bg_ids, fo_other_unver = _collect_other_claude_ownership_state(
            load_manifest(run_dir), exclude_job_id=old_job_id, repo=repo, workdir=workdir
        )
        stop_ok, fork_needed, stop_err = _stop_job_worker_checked(
            old_job,
            harness,
            workdir,
            effective_sid,
            owned_other_bg_ids=fo_other_bg_ids,
            other_unverified_claude_jobs=fo_other_unver,
        )
        if not stop_ok:
            _restore_claim_to_old_job()
            _safe_clean_rt(pre_rt_dir, jid_hint=first_replacement_jid)
            active_rt_dir = ""
            _rollback_old_job(stopped_old=False)
            return {
                "ok": False,
                "reason": "stop_old_worker_failed",
                "error": pf.redact_secret_like_strings(stop_err or "Failed to confirm old worker termination"),
                "old_job_id": old_job_id,
                "checkpoint_md": str(checkpoint_md_path),
            }
        stopped_old_flag = True

        baseline_log_path, baseline_log_offset = _extract_job_log_offset(harness, workdir, effective_sid, old_job)
        resolved_tmux_sess = tmux_sess or default_tmux_session_name(manifest, repo)
        fallback_for_new = fallbacks if fallbacks else _resolve_effective_fallbacks(harness, manifest, job_meta=old_job, cli_fallback=cli_fallback)

        # Step 3: Launch replacement worker keeping continuous writer claim & atomic STARTING reservation
        def _launch_mode(mode_kind: str, suffix: str = "") -> tuple[dict[str, Any], dict[str, Any], str, str]:
            nonlocal active_claim_jid, active_claim_tok, active_rt_dir, active_rt_jid, active_spawned, pre_rt_consumed
            jid = first_replacement_jid if (not suffix and not pre_rt_consumed) else f"{harness}-{label_slug}-{ts_tag}-{rand4}{suffix}"
            sp_tok = secrets.token_hex(8)
            jobs_dir_f = run_dir / JOBS_DIR
            pid_file_f = str(jobs_dir_f / f"{jid}.pid.json") if fo_backend == "wrapper" else ""
            exit_file_f = str(jobs_dir_f / f"{jid}.exit.json") if fo_backend == "wrapper" else ""
            last_msg_file_f = str(jobs_dir_f / f"{jid}-last.md")
            raw_reply_file_f = (
                str(pf.get_private_reply_path(run_scope, jid, "last.raw.tmp"))
                if harness == "codex"
                else ""
            )
            handed_off = _update_workdir_writer_claim(
                repo,
                workdir,
                job_id=active_claim_jid,
                spawn_token=active_claim_tok,
                state="STARTING",
                new_job_id=jid,
                new_spawn_token=sp_tok,
                harness=harness,
                backend=fo_backend,
                pid_file=pid_file_f,
                exit_file=exit_file_f,
                clear_previous_holder=True,
            )
            if not handed_off:
                ok_cl, cl_conflicts, sp_tok = _acquire_workdir_writer_claim(
                    repo,
                    workdir,
                    run_id=run_scope,
                    job_id=jid,
                    harness=harness,
                    backend=fo_backend,
                    pid_file=pid_file_f,
                    exit_file=exit_file_f,
                    claude_agents_checked=query_claude_agents_checked(workdir),
                    ignore_job_ids={old_job_id, active_claim_jid},
                    handoff_token=active_claim_tok,
                    force=force,
                )
                if not ok_cl:
                    return {"ok": False, "launched": False, "stopped_ok": True, "stderr": f"workdir write conflict: {cl_conflicts}", "stdout": ""}, {}, jid, ""
            active_claim_jid = jid
            active_claim_tok = sp_tok

            if not suffix and not pre_rt_consumed and pre_materialized_rt is not None:
                rt = pre_materialized_rt
                pre_rt_consumed = True
            else:
                rt = pf.materialize_provider_runtime(
                    harness,
                    target_provider["id"],
                    run_scope,
                    jid,
                    workdir,
                    dry_run=False,
                    lease_meta={
                        "repo": str(repo.resolve()),
                        "workdir": str(workdir.resolve()),
                        "run_id": run_scope,
                        "session_name": f"{slug}: {label} [{jid[-4:]}]",
                        "pid_file": pid_file_f,
                        "backend": fo_backend,
                    },
                )
            active_rt_dir = str(rt.get("runtime_dir") or "")
            active_rt_jid = jid

            ok_res, _, _, res_err = _reserve_dispatch_slot(
                repo,
                run_dir,
                job_id=jid,
                harness=harness,
                workdir=workdir,
                branch=branch,
                spawn_token=sp_tok,
                from_role="user",
                is_rework=False,
                force=force,
                role_name=role_name,
                label=label,
                wave=wave,
                track=track,
                mode="write",
                sandbox=sandbox_mode,
                session_name=f"{slug}: {label} [{jid[-4:]}]",
                pid_file=pid_file_f,
                exit_file=exit_file_f,
                stdout_jsonl=str(jobs_dir_f / f"{jid}.jsonl") if fo_backend == "wrapper" else "",
                runtime_dir=active_rt_dir,
                backend=fo_backend,
                raw_reply_file=raw_reply_file_f,
                last_msg_file=last_msg_file_f,
                failover_from=old_job_id,
                failover_parent_token=(old_job_id, cas_token),
            )
            if not ok_res:
                if raw_reply_file_f:
                    pf.cleanup_private_reply_path(raw_reply_file_f)
                return {"ok": False, "launched": False, "stopped_ok": True, "stderr": str(res_err.get("reason") or "run_already_terminal"), "stdout": ""}, rt, jid, sp_tok

            try:
                use_sid = effective_sid if mode_kind == "native_resume" else ""
                p_text = pf.render_native_resume_prompt(cp_payload, checkpoint_md_path) if use_sid else cp_md_text
                p_file = run_dir / f"FAILOVER-{jid}.md"
                _atomic_write_text(p_file, p_text)
                extra_fields: dict[str, Any] = {
                    "resumed_from_job_id": old_job_id,
                    "failover_from": old_job_id,
                    "failover_reason": safe_reason,
                    "failover_count": new_failover_count,
                    "tried_providers": list(next_tried),
                    "checkpoint_file": str(checkpoint_md_path),
                    "recovery_mode": mode_kind,
                    "same_provider_downgraded": same_provider_downgrade or bool(suffix),
                    "baseline_log_path": baseline_log_path if use_sid else "",
                    "baseline_log_offset": baseline_log_offset if use_sid else 0,
                    "spawn_token": sp_tok,
                    "force_commit": force,
                    "fast_test": bool(os.environ.get(pf.CC_SWITCH_DB_ENV)),
                    "raw_reply_file": raw_reply_file_f,
                }
                sp = _spawn_worker_job(
                    repo=repo,
                    run_dir=run_dir,
                    manifest=load_manifest(run_dir),
                    next_env=next_env,
                    to_harness=harness,
                    workdir=workdir,
                    branch=branch,
                    job_id=jid,
                    wave=wave,
                    track=track,
                    label=label,
                    win_name=win_name,
                    role_name=role_name,
                    cli_model="",
                    display_model=str(target_provider.get("model") or ""),
                    reasoning_effort=reasoning_effort,
                    sid=use_sid,
                    session_name=f"{slug}: {label} [{jid[-4:]}]",
                    prompt_text=p_text,
                    prompt_file=p_file,
                    sandbox=sandbox_mode,
                    use_ultracode=False,
                    use_tmux=use_tmux,
                    tmux_sess=resolved_tmux_sess,
                    provider_summary=target_provider,
                    runtime_info=rt,
                    fallback_providers=fallback_for_new,
                    fork_session=fork_needed if use_sid else False,
                    extra_job_fields=extra_fields,
                )
            except BaseException as exc:
                sp_st = getattr(exc, "_harness_loop_spawn_state", None)
                sp_jm_fo = sp_st.get("job_meta") if isinstance(sp_st, dict) else None
                if isinstance(sp_st, dict) and sp_st.get("launched"):
                    if sp_st.get("stopped_ok"):
                        _cancel_reserved_dispatch_slot(
                            repo, run_dir, job_id=jid, spawn_token=sp_tok,
                            final_status="STOPPED", job_updates=sp_jm_fo,
                        )
                        if active_rt_dir:
                            _safe_clean_rt(active_rt_dir, jid_hint=jid)
                            active_rt_dir = ""
                    else:
                        # Worker is STILL ALIVE after stop failed: DO NOT clean runtime or release claim!
                        # Persist any known live handles (bg_id/pid/tmux_window_id) onto manifest for later retries!
                        _cancel_reserved_dispatch_slot(
                            repo, run_dir, job_id=jid, spawn_token=sp_tok,
                            final_status="STOP_FAILED", job_updates=sp_jm_fo,
                        )
                else:
                    _cancel_reserved_dispatch_slot(repo, run_dir, job_id=jid, spawn_token=sp_tok, final_status="CANCELLED")
                    if active_rt_dir:
                        _safe_clean_rt(active_rt_dir, jid_hint=jid)
                        active_rt_dir = ""
                raise
            if not sp.get("ok"):
                stopped_sp = bool(sp.get("stopped_ok", True))
                final_sp_st = ("STOPPED" if stopped_sp else "STOP_FAILED") if sp.get("aborted_mid_spawn") else "CANCELLED"
                _cancel_reserved_dispatch_slot(
                    repo,
                    run_dir,
                    job_id=jid,
                    spawn_token=sp_tok,
                    final_status=final_sp_st,
                    job_updates=sp.get("job_meta") if isinstance(sp.get("job_meta"), dict) else None,
                )
                return sp, rt, jid, sp_tok
            active_spawned = sp
            return sp, rt, jid, sp_tok

        downgraded = False
        tier1_jid = ""
        mode_used = "native_resume" if want_tier1 else "checkpoint_handoff"
        spawned, rt_used, cur_new_jid, cur_sp_tok = _launch_mode(mode_used)

        if mode_used == "native_resume":
            tier1_failed_reason = ""
            if not spawned.get("ok"):
                err_msg = pf.redact_secret_like_strings(f"{spawned.get('stderr') or ''}\n{spawned.get('stdout') or ''}").strip()
                stopped_sp1 = bool(spawned.get("stopped_ok", True))
                if (
                    not spawned.get("aborted_mid_spawn")
                    and stopped_sp1
                    and norm_mode == "auto"
                    and (pf.is_resume_incompatible_error(err_msg) or "resume" in err_msg.lower() or "session" in err_msg.lower())
                ):
                    tier1_failed_reason = err_msg
                    _safe_clean_rt(str(rt_used.get("runtime_dir") or ""), jid_hint=cur_new_jid)
                    active_rt_dir = ""
                else:
                    if stopped_sp1:
                        _safe_clean_rt(str(rt_used.get("runtime_dir") or ""), jid_hint=cur_new_jid)
                        active_rt_dir = ""
                        _release_workdir_writer_claim(repo, workdir, job_id=active_claim_jid, spawn_token=active_claim_tok)
                        active_claim_jid = ""
                    _rollback_old_job(stopped_old=stopped_old_flag)
                    return {
                        "ok": False,
                        "reason": "run_aborted_during_failover" if spawned.get("aborted_mid_spawn") else "failover_spawn_failed",
                        "stopped_ok": stopped_sp1,
                        "error": err_msg,
                        "old_job_id": old_job_id,
                        "to_provider": target_provider,
                        "checkpoint_md": str(checkpoint_md_path),
                    }
            elif norm_mode == "auto" and resume_probe_seconds > 0:
                probe_verdict, probe_info = _probe_tier1_resume(
                    spawned["job_meta"],
                    resume_probe_seconds,
                    cancel_check=lambda: bool(fo_sig_guard.signum),
                )
                if probe_verdict == "INCOMPATIBLE":
                    tier1_failed_reason = pf.redact_secret_like_strings(
                        str(probe_info.get("diagnostic_text") or "Tier-1 native resume incompatible")
                    )
                    stop1_ok, _, stop1_err = _stop_job_worker_checked(spawned["job_meta"], harness, workdir, effective_sid)
                    if not stop1_ok:
                        _rollback_old_job(stopped_old=stopped_old_flag)
                        return {
                            "ok": False,
                            "reason": "stop_tier1_worker_failed",
                            "error": pf.redact_secret_like_strings(stop1_err or "Tier-1 worker did not stop before Tier-2 downgrade"),
                            "old_job_id": old_job_id,
                            "to_provider": target_provider,
                            "checkpoint_md": str(checkpoint_md_path),
                        }
                    _safe_clean_rt(str(rt_used.get("runtime_dir") or ""), jid_hint=cur_new_jid)
                    active_rt_dir = ""
                    active_spawned = None
                    tier1_jid = spawned["job_meta"]["job_id"]
                elif probe_verdict == "FAILED":
                    stop1_ok, _, stop1_err = _stop_job_worker_checked(spawned["job_meta"], harness, workdir, effective_sid)
                    if stop1_ok:
                        _release_workdir_writer_claim(repo, workdir, job_id=active_claim_jid, spawn_token=active_claim_tok)
                        active_claim_jid = ""
                        _safe_clean_rt(str(rt_used.get("runtime_dir") or ""), jid_hint=cur_new_jid)
                        active_rt_dir = ""
                    _update_job_terminal_state(
                        repo,
                        run_dir,
                        spawned["job_meta"]["job_id"],
                        reason="PROCESS_EXITED_FAILED",
                        sid=spawned["job_meta"].get("session_id") or "",
                        log_path=Path(spawned["job_meta"]["stdout_jsonl"]) if spawned["job_meta"].get("stdout_jsonl") else None,
                        exit_code=probe_info.get("exit_code"),
                    )
                    ok_c1, err_c1 = _commit_old_job_switched(spawned["job_meta"]["job_id"])
                    if ok_c1:
                        committed_ok = True
                        try:
                            render_dialogue(repo, run_dir)
                        except Exception:
                            pass
                        _safe_clean_rt(str(old_job.get("runtime_dir") or ""), jid_hint=old_job_id)
                    else:
                        _rollback_old_job(stopped_old=stopped_old_flag)
                    return {
                        "ok": False,
                        "reason": "target_provider_failed" if ok_c1 else "failover_commit_aborted",
                        "diagnostic": pf.redact_secret_like_strings(str(probe_info.get("diagnostic_text") or err_c1)),
                        "old_job_id": old_job_id,
                        "failed_job": spawned["job_meta"],
                        "to_provider": target_provider,
                        "checkpoint_md": str(checkpoint_md_path),
                    }

            if tier1_failed_reason:
                downgraded = True
                mode_used = "checkpoint_handoff"
                spawned, rt_used, cur_new_jid, cur_sp_tok = _launch_mode("checkpoint_handoff", suffix="-cp")
                if tier1_jid:
                    safe_t1 = pf.redact_secret_like_strings(tier1_failed_reason)[:200]
                    with _manifest_lock(run_dir):
                        cur_m = load_manifest(run_dir)
                        for j in cur_m.get("jobs") or []:
                            if isinstance(j, dict) and j.get("job_id") == tier1_jid:
                                if str(j.get("status") or "").strip().upper() not in MONOTONIC_FINAL_JOB_STATUSES:
                                    j["status"] = "FAILOVER_SWITCHED" if spawned.get("ok") else "PROCESS_EXITED_FAILED"
                                    if spawned.get("ok"):
                                        j["replaced_by_job_id"] = cur_new_jid
                                    j["finished_at"] = j.get("finished_at") or now_iso()
                                j["failover_reason"] = f"Tier-1 incompatible: {safe_t1}"
                                break
                        save_manifest(run_dir, cur_m)

        if not spawned.get("ok"):
            stopped_sp_final = bool(spawned.get("stopped_ok", True))
            if stopped_sp_final:
                _safe_clean_rt(str(rt_used.get("runtime_dir") or ""), jid_hint=cur_new_jid)
                active_rt_dir = ""
                if active_claim_jid:
                    _release_workdir_writer_claim(repo, workdir, job_id=active_claim_jid, spawn_token=active_claim_tok)
                    active_claim_jid = ""
            _rollback_old_job(stopped_old=stopped_old_flag)
            return {
                "ok": False,
                "reason": "run_aborted_during_failover" if spawned.get("aborted_mid_spawn") else "failover_spawn_failed",
                "stopped_ok": stopped_sp_final,
                "error": pf.redact_secret_like_strings(f"{spawned.get('stderr') or ''} {spawned.get('stdout') or ''}").strip(),
                "old_job_id": old_job_id,
                "to_provider": target_provider,
                "checkpoint_md": str(checkpoint_md_path),
            }

        # Step 4 (CAS + phase verified commit under lock): ONLY now mark old_job FAILOVER_SWITCHED!
        if fo_sig_guard.signum:
            raise KeyboardInterrupt(f"Failover interrupted by signal {fo_sig_guard.signum} before commit")
        new_job = spawned["job_meta"]
        ok_commit, commit_err = _commit_old_job_switched(new_job["job_id"])
        if not ok_commit:
            stop_new_ok, _, _ = _stop_job_worker_checked(new_job, harness, workdir, str(new_job.get("session_id") or ""))
            if stop_new_ok:
                _release_workdir_writer_claim(repo, workdir, job_id=active_claim_jid, spawn_token=active_claim_tok)
                active_claim_jid = ""
                _safe_clean_rt(str(rt_used.get("runtime_dir") or ""), jid_hint=new_job["job_id"])
                active_rt_dir = ""
            cur_nj_rec = _find_job_in_manifest(load_manifest(run_dir), new_job["job_id"])
            if not (cur_nj_rec and str(cur_nj_rec.get("status") or "") == "COMPLETED"):
                _update_job_terminal_state(
                    repo,
                    run_dir,
                    new_job["job_id"],
                    reason="STOPPED" if stop_new_ok else "STOP_FAILED",
                    sid=str(new_job.get("session_id") or ""),
                    log_path=None,
                    keep_runtime=not stop_new_ok,
                )
            _rollback_old_job(stopped_old=stopped_old_flag)
            return {
                "ok": False,
                "reason": "failover_commit_aborted",
                "stopped_ok": stop_new_ok,
                "error": commit_err,
                "old_job_id": old_job_id,
                "checkpoint_md": str(checkpoint_md_path),
            }
        committed_ok = True
        if old_job.get("runtime_dir"):
            _safe_clean_rt(str(old_job["runtime_dir"]), jid_hint=old_job_id)
    except BaseException as exc:
        if not committed_ok:
            sp_st = getattr(exc, "_harness_loop_spawn_state", None)
            stop_ok_exc = True
            if isinstance(sp_st, dict) and sp_st.get("launched"):
                stop_ok_exc = bool(sp_st.get("stopped_ok", False))
            elif active_spawned and active_spawned.get("ok") and active_spawned.get("job_meta"):
                jm_ex = active_spawned["job_meta"]
                stop_ok_exc, _, _ = _stop_job_worker_checked(jm_ex, harness, workdir, str(jm_ex.get("session_id") or ""))
                _update_job_terminal_state(
                    repo,
                    run_dir,
                    str(jm_ex.get("job_id") or ""),
                    reason="STOPPED" if stop_ok_exc else "STOP_FAILED",
                    sid=str(jm_ex.get("session_id") or ""),
                    log_path=None,
                    keep_runtime=not stop_ok_exc,
                )
            if stop_ok_exc:
                if active_claim_jid:
                    if not stopped_old_flag:
                        _restore_claim_to_old_job()
                    else:
                        _release_workdir_writer_claim(repo, workdir, job_id=active_claim_jid, spawn_token=active_claim_tok)
                if active_rt_dir:
                    _safe_clean_rt(active_rt_dir, jid_hint=active_rt_jid or active_claim_jid)
            _rollback_old_job(stopped_old=stopped_old_flag)
        raise
    finally:
        fo_sig_guard.__exit__(None, None, None)

    # Best-effort post-commit dialogue/event update (NEVER rolls back committed replacement worker!)
    try:
        render_dialogue(repo, run_dir)
    except Exception:
        pass

    mode_desc = "Tier-2 断点交接（Tier-1 兼容失败自动降级）" if downgraded else ("Tier-1 原生续接 (--resume)" if mode_used == "native_resume" else "Tier-2 断点交接")
    fo_verdict = "PENDING" if load_manifest(run_dir).get("verdict") == "PASS" else None
    try:
        append_event(
            repo,
            run_dir,
            role="user",
            event="failover",
            summary=f"{harness} 故障转移：{old_prov_name or old_prov_id or '默认'} → {target_provider['name'] or target_provider['id']}（{mode_desc}）",
            body=(
                f"- **原任务**：`{old_job_id}`\n"
                f"- **新任务**：`{new_job['job_id']}`\n"
                f"- **恢复方式**：`{mode_used}`" + ("（自动降级）" if downgraded else "") + "\n"
                f"- **原因**：{safe_reason}\n"
                f"- **断点快照**：`{checkpoint_md_path}`\n"
            ),
            phase="CC_EXECUTING" if harness == "claude" else f"{harness.upper()}_EXECUTING",
            verdict=fo_verdict,
            terminal_reason="",
            extra={
                "target": harness,
                "model": new_job.get("model") or "",
                "provider": target_provider.get("name") or "",
                "old_job_id": old_job_id,
                "job_id": new_job["job_id"],
                "recovery_mode": mode_used,
                "checkpoint_md": str(checkpoint_md_path),
            },
            force_phase=force,
        )
    except Exception:
        pass
    out_fo: dict[str, Any] = {
        "ok": True,
        "old_job_id": old_job_id,
        "new_job": new_job,
        "from_provider": old_prov_name or old_prov_id,
        "to_provider": target_provider,
        "recovery_mode": mode_used,
        "downgraded_from_resume": downgraded,
        "checkpoint_md": str(checkpoint_md_path),
        "checkpoint_json": str(checkpoint_json_path),
        "failover_count": new_failover_count,
        "tmux_target": (spawned.get("tmux_info") or {}).get("tmux_target") or "",
        "dialogue_md": str(run_dir / DIALOGUE_FILE),
        "watch_cmd": f'python3 -B "{Path(__file__).resolve()}" watch --repo "{repo}" --run-id "{run_dir.name}" --job-id "{new_job["job_id"]}" --json',
        "wait_protocol": (
            "Run watch_cmd as a background shell command and end your turn to wait for exit notification; "
            "do NOT set schedule timers, sleep, or poll."
        ),
    }
    if new_job.get("wave"):
        out_fo["watch_wave_cmd"] = f'python3 -B "{Path(__file__).resolve()}" watch --repo "{repo}" --run-id "{run_dir.name}" --wave "{new_job["wave"]}" --json'
    return out_fo


def cmd_failover(args: argparse.Namespace) -> int:
    """Switch a running, slow, or failed job to another CC Switch provider with checkpoint recovery."""
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    manifest = load_manifest(run_dir)

    job_id_arg = (getattr(args, "job_id", "") or "").strip()
    explicit_sid = (getattr(args, "session_id", "") or "").strip()
    all_jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
    old_job: dict[str, Any] | None = None
    reject_res: dict[str, Any] | None = None

    if job_id_arg:
        old_job = _find_job_in_manifest(manifest, job_id_arg)
        if not old_job:
            raise ValueError(f"Job not found: {job_id_arg}")
        job_h = str(old_job.get("harness") or "").strip().lower()
        arg_h = (args.harness or "").strip().lower()
        if arg_h and job_h and arg_h != job_h:
            reject_res = {
                "ok": False,
                "reason": "conflicting_failover_selectors",
                "error": f"--harness {arg_h} 与任务 {job_id_arg} 的 harness ({job_h}) 冲突",
                "old_job_id": job_id_arg,
            }
        harness = arg_h or job_h
        if explicit_sid:
            wd_check = Path(args.workdir).resolve() if getattr(args, "workdir", "") else Path(str(old_job.get("workdir") or repo)).resolve()
            if _is_consult_session_id(run_dir, manifest, explicit_sid):
                reject_res = {
                    "ok": False,
                    "reason": "consult_failover_forbidden",
                    "error": f"--session-id {explicit_sid} 属于只读咨询任务 (consult)，禁止故障转移为可写 delegate worker。",
                    "old_job_id": job_id_arg,
                }
            else:
                verified_sid_arg = _verified_job_session_id(old_job, harness, wd_check)
                if not verified_sid_arg or verified_sid_arg != explicit_sid:
                    reject_res = {
                        "ok": False,
                        "reason": "conflicting_failover_selectors",
                        "error": f"--session-id {explicit_sid} 与任务 {job_id_arg} 已验证的 session_id ({verified_sid_arg or '<empty>'}) 不一致",
                        "old_job_id": job_id_arg,
                    }
    else:
        harness = (args.harness or "").strip().lower()
        if not harness and explicit_sid:
            sid_any = [j for j in all_jobs if str(j.get("session_id") or "").strip() == explicit_sid]
            if sid_any:
                harness = str(sid_any[-1].get("harness") or "").strip().lower()
        if not harness:
            r_spec = (manifest.get("roster") or {}).get("executor")
            harness = str((r_spec or {}).get("harness") or "")
        if harness not in HARNESSES:
            raise ValueError("Specify --job-id <id> or --harness <claude|codex|agy>")

        if explicit_sid:
            # Search ALL jobs (write AND consult) for explicit_sid so consult sessions can NEVER masquerade as write!
            sid_hits = [
                j for j in all_jobs
                if str(j.get("session_id") or "").strip() == explicit_sid
                and (not harness or str(j.get("harness") or "").strip().lower() == harness)
            ]
            if sid_hits:
                # If ANY matching job with this session_id is read-only/consult, block immediately!
                consult_hit = next(
                    (
                        j for j in sid_hits
                        if str(j.get("mode") or "").strip().lower() != "write"
                        or str(j.get("sandbox") or "").strip().lower() == "read-only"
                    ),
                    None,
                )
                old_job = consult_hit if consult_hit is not None else sid_hits[-1]
            else:
                # Also inspect events.jsonl for consult sessions recorded via cross_consult / cross_feedback
                events_fo = load_events(run_dir)
                is_consult_ev = any(
                    isinstance(ev, dict)
                    and ev.get("event") in ("cross_consult", "cross_feedback")
                    and str((ev.get("extra") or {}).get("session_id") or "").strip() == explicit_sid
                    for ev in events_fo
                )
                if is_consult_ev:
                    reject_res = {
                        "ok": False,
                        "reason": "consult_failover_forbidden",
                        "error": f"会话 {explicit_sid} 属于只读咨询任务 (consult)，禁止故障转移为可写 delegate worker。",
                    }
                else:
                    reject_res = {
                        "ok": False,
                        "reason": "unverified_failover_source",
                        "error": f"未在台账中找到 --session-id {explicit_sid} 对应的可写任务 (mode=write)，拒绝在权限上限未知时写恢复。",
                    }
        else:
            matching = [j for j in all_jobs if j.get("harness") == harness and j.get("mode") == "write"]
            if matching:
                active_hits = [j for j in matching if _summarize_job_status(j) not in TERMINAL_JOB_STATUSES]
                old_job = active_hits[-1] if active_hits else matching[-1]
            else:
                any_h = [j for j in all_jobs if j.get("harness") == harness]
                if any_h:
                    old_job = any_h[-1]

    if reject_res is not None:
        if args.json:
            print(json.dumps(reject_res, ensure_ascii=False, indent=2))
        else:
            print(f"[failover:FAILED] {reject_res.get('reason')}: {reject_res.get('error')}", file=sys.stderr)
        return 1

    if harness not in HARNESSES:
        raise ValueError(f"Unsupported harness: {harness!r}")

    old_job_wd_raw = str((old_job or {}).get("workdir") or "").strip()
    cli_wd_raw = str(getattr(args, "workdir", "") or "").strip()
    if cli_wd_raw and old_job_wd_raw:
        if not _same_physical_dir(cli_wd_raw, old_job_wd_raw):
            wd_reject = {
                "ok": False,
                "reason": "conflicting_failover_selectors",
                "error": f"--workdir ({Path(cli_wd_raw).resolve()}) 与源任务目录 ({Path(old_job_wd_raw).resolve()}) 不一致，拒绝跨目录停机/恢复。",
                "old_job_id": str((old_job or {}).get("job_id") or ""),
            }
            if args.json:
                print(json.dumps(wd_reject, ensure_ascii=False, indent=2))
            else:
                print(f"[failover:FAILED] {wd_reject['reason']}: {wd_reject['error']}", file=sys.stderr)
            return 1
    workdir = Path(old_job_wd_raw).resolve() if old_job_wd_raw else (Path(cli_wd_raw).resolve() if cli_wd_raw else repo)
    if not workdir.exists():
        raise FileNotFoundError(f"Workdir not found: {workdir}")

    session_id = explicit_sid
    use_tmux = _should_use_tmux(getattr(args, "tmux", None)) if not args.dry_run else bool(
        getattr(args, "tmux", None) if getattr(args, "tmux", None) is not None else tmux_bin()
    )
    tmux_sess = _resolve_tmux_session_from_args(manifest, repo, args)
    policy = (manifest.get("failover") or {}).get(harness) or {}
    rec_mode = (getattr(args, "recovery_mode", "") or str(policy.get("recovery_mode") or "auto")).strip().lower()
    max_fo = int(args.max_failovers) if int(getattr(args, "max_failovers", 0) or 0) > 0 else int(policy.get("max_failovers") or DEFAULT_MAX_FAILOVERS)

    res = _execute_failover(
        repo=repo,
        run_dir=run_dir,
        manifest=manifest,
        old_job=old_job,
        harness=harness,
        workdir=workdir,
        session_id=session_id,
        to_provider_spec=getattr(args, "to_provider", "") or "",
        reason=getattr(args, "reason", "") or "手动切换上游并断点恢复",
        recovery_mode=rec_mode,
        resume_probe_seconds=float(getattr(args, "resume_probe_seconds", 4.0)),
        max_failovers=max_fo,
        use_tmux=use_tmux,
        tmux_sess=tmux_sess,
        force=bool(getattr(args, "force", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        cli_fallback=getattr(args, "fallback", "") or "",
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res.get("ok"):
            nj = res.get("new_job") or {}
            to_p = (res.get("to_provider") or {}).get("name") or "-"
            print(f"[failover:{res.get('recovery_mode')}] {res.get('old_job_id')} -> {nj.get('job_id', 'dry-run')} ({to_p})")
        else:
            print(f"[failover:FAILED] {res.get('reason')}: {res.get('error') or res.get('diagnostic') or ''}", file=sys.stderr)
    return 0 if res.get("ok") else (2 if res.get("reason") == "max_failovers_reached" else 1)


def _try_load_run(repo: Path, run_id: str | None) -> tuple[Path | None, dict[str, Any]]:
    if run_id or (repo / LOOP_DIR_NAME / LATEST_RUN_FILE).exists():
        try:
            rd = resolve_run_dir(repo, run_id)
            return rd, load_manifest(rd)
        except FileNotFoundError:
            return None, {}
    return None, {}


def _find_job_in_manifest(manifest: dict[str, Any], job_id: str) -> dict[str, Any] | None:
    """Find a recorded job entry by exact job_id."""
    if not job_id or not manifest:
        return None
    for j in manifest.get("jobs") or []:
        if isinstance(j, dict) and j.get("job_id") == job_id:
            return j
    return None


def _validate_inspect_job_selectors(
    manifest: dict[str, Any],
    *,
    job_id: str,
    expected_harness: str,
    explicit_sid: str = "",
    explicit_workdir: str = "",
) -> dict[str, Any] | None:
    """Validate `--job-id`, `--session-id`, and `--workdir` selectors for `inspect*` against manifest.

    Invariant (#1): job, harness, session_id, and workdir MUST agree on the same dispatch before reading or
    syncing any delivery to the ledger (matching `_build_tracker_from_job`).
    """
    req_jid = (job_id or "").strip()
    if not req_jid:
        return None
    job = _find_job_in_manifest(manifest, req_jid)
    if job is None:
        raise ValueError(f"Job not found in manifest: {req_jid!r}")
    job_h = str(job.get("harness") or "").strip().lower()
    if job_h and expected_harness and job_h != expected_harness:
        raise ValueError(
            f"Conflicting --job-id ({req_jid}: harness={job_h}) and target harness ({expected_harness})"
        )
    req_sid = (explicit_sid or "").strip()
    job_sid = str(job.get("session_id") or "").strip()
    if req_sid and req_sid != job_sid:
        raise ValueError(
            f"Conflicting --job-id ({req_jid}: session_id={job_sid!r}) and --session-id ({req_sid!r})"
        )
    req_wd = (explicit_workdir or "").strip()
    job_wd = str(job.get("workdir") or "").strip()
    if req_wd and job_wd:
        if not _same_physical_dir(Path(req_wd).resolve(), Path(job_wd).resolve()):
            raise ValueError(
                f"Conflicting --job-id ({req_jid}: workdir={Path(job_wd).resolve()}) and --workdir ({Path(req_wd).resolve()})"
            )
    return job


def cmd_inspect_cc(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir, manifest = _try_load_run(repo, args.run_id)
    explicit_sid = (getattr(args, "session_id", "") or "").strip()
    explicit_wd = (getattr(args, "workdir", "") or "").strip()
    job = _validate_inspect_job_selectors(
        manifest,
        job_id=str(getattr(args, "job_id", "") or ""),
        expected_harness="claude",
        explicit_sid=explicit_sid,
        explicit_workdir=explicit_wd,
    )
    workdir = (
        Path(explicit_wd).resolve()
        if explicit_wd
        else (Path(job["workdir"]).resolve() if (job and job.get("workdir")) else repo)
    )

    verified_bg = _verified_claude_bg_id(job)
    unverified_launch = bool(
        job
        and str(job.get("backend") or "").strip().lower() != "cmux"
        and bool(job.get("launch_identity_unverified"))
        and not verified_bg
    )
    if job is not None:
        sid = str(job.get("session_id") or "").strip()
    else:
        sid = explicit_sid or str(manifest.get("cc_session_id") or "").strip()
    agents = query_claude_agents(workdir)
    agent_entry: dict[str, Any] | None = None
    if verified_bg:
        bg_hits = [a for a in agents if a.get("id") == verified_bg]
        if bg_hits:
            agent_entry = next((a for a in bg_hits if _is_claude_agent_active(a)), bg_hits[0])
            if not sid and agent_entry.get("sessionId"):
                sid = str(agent_entry["sessionId"])
    if agent_entry is None and not unverified_launch:
        if sid:
            agent_entry, _ = select_repo_agent(agents, sid)
        elif job is None:
            agent_entry, sid = select_repo_agent(agents, None)

    jsonl_path = _safe_job_artifact_path(job.get("stdout_jsonl")) if job else None
    if jsonl_path is None:
        if job is not None:
            lookup_key = sid or verified_bg
            jsonl_path = _safe_job_artifact_path(find_cc_jsonl(workdir, lookup_key)) if lookup_key else None
        else:
            jsonl_path = _safe_job_artifact_path(find_cc_jsonl(workdir, sid or None))
    if jsonl_path and not unverified_launch:
        if not sid or (len(sid) < len(jsonl_path.stem) and (jsonl_path.stem.startswith(sid) or jsonl_path.stem.endswith(sid))):
            sid = jsonl_path.stem
    # Invariant (#1): even when `--job-id` is omitted, bind to the owning manifest job (by sid, log_path, or workdir)
    # so STOPPED/failed/missing-exit_file/consult gates can NEVER be bypassed by omitting `--job-id`!
    if job is None and manifest:
        matched_cc_job = _find_matching_manifest_job(
            manifest,
            harness="claude",
            sid=sid,
            workdir=workdir,
            log_path=jsonl_path,
            allow_workdir_fallback=(not explicit_sid),
        )
        if matched_cc_job is not None:
            m_wd_raw = str(matched_cc_job.get("workdir") or "").strip()
            if explicit_wd and m_wd_raw and not _same_physical_dir(workdir, Path(m_wd_raw).resolve()):
                raise ValueError(
                    f"Conflicting matched job ({matched_cc_job.get('job_id')}: workdir={Path(m_wd_raw).resolve()}) and --workdir ({workdir})"
                )
            job = matched_cc_job
            if m_wd_raw:
                workdir = Path(m_wd_raw).resolve()
            verified_bg = _verified_claude_bg_id(job)
            unverified_launch = bool(
                str(job.get("backend") or "").strip().lower() != "cmux"
                and bool(job.get("launch_identity_unverified"))
                and not verified_bg
            )
            if jsonl_path is None and job.get("stdout_jsonl"):
                jsonl_path = _safe_job_artifact_path(job.get("stdout_jsonl"))
    min_off = _job_log_min_offset(job, jsonl_path)
    max_off_cc, max_ts_incl_cc, max_ts_excl_cc = _job_log_upper_bounds(manifest, job, jsonl_path)
    jsonl_info = (
        parse_cc_jsonl_tail(
            jsonl_path,
            args.tail_turns,
            min_offset=min_off,
            max_offset=max_off_cc,
            max_ts_incl=max_ts_incl_cc,
            max_ts_excl=max_ts_excl_cc,
        )
        if jsonl_path
        else None
    )
    job_terminal_failed = str((job or {}).get("status") or "").upper() in _DELIVERY_SYNC_BLOCKED_STATUSES
    job_has_exit_file = bool(job and str(job.get("exit_file") or "").strip())
    job_ex_cc = _is_job_exit_recorded(job) if job_has_exit_file else None
    if unverified_launch:
        normalized_state = "UNVERIFIED_LAUNCH"
    elif job_terminal_failed:
        normalized_state = str(job["status"]).upper()
    elif job_has_exit_file:
        # Invariant (#2): supervised jobs ALWAYS require a present, clean-completed `exit_file` regardless of manifest status!
        if job_ex_cc is None:
            normalized_state = "RUNNING" if (agent_entry and _is_claude_agent_active(agent_entry)) else "BLOCKED_OR_FAILED"
        elif not _exit_data_is_clean_completed(job_ex_cc):
            normalized_state = "BLOCKED_OR_FAILED"
        else:
            normalized_state = classify_cc_state(agent_entry, jsonl_info)
    else:
        normalized_state = classify_cc_state(agent_entry, jsonl_info)
    # Invariant (#1): when inspecting a specific dispatched job (cmux or resumed claude_bg), a reply timestamp
    # strictly older than this job's dispatch timestamp MUST NEVER be attributed as THIS job's delivery!
    eff_since_cc = _job_effective_since(job)
    cc_last_msg = jsonl_info.get("last_assistant_message") if jsonl_info else None
    cc_msg_ep = parse_iso_epoch(cc_last_msg.get("timestamp")) if cc_last_msg else 0.0
    if job and eff_since_cc > 0 and normalized_state == "IDLE_COMPLETED":
        if not cc_last_msg or cc_msg_ep <= 0 or cc_msg_ep < eff_since_cc:
            normalized_state = "RUNNING" if (agent_entry and _is_claude_agent_active(agent_entry)) else "PENDING_REPLY"

    base = manifest.get("base_commit") or ""
    commits_since_base: list[str] = []
    if base and base != "NO_GIT":
        rc, out, _ = run_git(workdir if workdir.exists() else repo, ["log", f"{base}..HEAD", "--oneline"])
        if rc == 0 and out:
            commits_since_base = out.splitlines()

    synced = False
    if (
        args.sync_ledger
        and not unverified_launch
        and run_dir is not None
        and normalized_state == "IDLE_COMPLETED"
        and jsonl_info
    ):
        last_msg = jsonl_info.get("last_assistant_message")
        msg_ts = last_msg.get("timestamp") if last_msg else None
        msg_fresh_ok = (not job) or (eff_since_cc <= 0) or (parse_iso_epoch(msg_ts) >= eff_since_cc)
        job_id = str(job.get("job_id") or "") if job else ""
        with _manifest_lock(run_dir):
            manifest = load_manifest(run_dir)
            j_auth_cc = (
                _find_job_in_manifest(manifest, job_id)
                if job_id
                else _find_matching_manifest_job(manifest, harness="claude", sid=sid, workdir=workdir, log_path=jsonl_path)
            )
            eff_cc_jid = str(j_auth_cc.get("job_id") or "") if j_auth_cc else job_id
            allow_cc_sync = True
            if job_id and j_auth_cc is None:
                allow_cc_sync = False
            elif j_auth_cc is None and _has_unbound_starting_job(manifest, harness="claude", workdir=workdir):
                allow_cc_sync = False
            elif j_auth_cc is not None:
                if bool(j_auth_cc.get("delivery_synced")):
                    allow_cc_sync = False
                else:
                    allow_cc_sync, _ = _job_allows_delivery_sync(j_auth_cc, require_completed=False)
                if allow_cc_sync and msg_ts:
                    _, u_incl_cc, u_excl_cc = _job_log_upper_bounds(manifest, j_auth_cc, jsonl_path)
                    ep_cc = parse_iso_epoch(str(msg_ts))
                    if ep_cc > 0.0 and ((u_excl_cc > 0.0 and ep_cc >= u_excl_cc) or (u_incl_cc > 0.0 and ep_cc > u_incl_cc)):
                        allow_cc_sync = False
            if allow_cc_sync and msg_fresh_ok and not _is_consult_job_or_session(run_dir, manifest, job=j_auth_cc or job, job_id=eff_cc_jid, sid=sid):
                already = set(manifest.get("synced_cc_assistant_ts") or [])
                dedup_key = _delivery_dedup_key(str(msg_ts or ""), job_id=eff_cc_jid, sid=sid) if msg_ts else ""
                sid_key = f"{sid}:{msg_ts}" if (sid and msg_ts) else ""
                is_synced = bool(msg_ts) and (
                    dedup_key in already
                    or (not eff_cc_jid and ((sid_key and sid_key in already) or (not sid and msg_ts in already)))
                )
                if last_msg and msg_ts and not is_synced:
                    prev_ev_cc, prev_ev_cc_latest = _find_recorded_delivery_event(
                        run_dir, job_id=eff_cc_jid, sid=sid, body=str(last_msg.get("text") or ""), msg_ts=str(msg_ts or ""), manifest=manifest
                    )
                    if prev_ev_cc is not None:
                        _reconcile_manifest_from_recorded_delivery(
                            manifest,
                            prev_ev_cc,
                            job_id=eff_cc_jid,
                            ts_key="synced_cc_assistant_ts",
                            dedup_key=dedup_key,
                            sid_key=sid_key,
                            is_latest_event=prev_ev_cc_latest,
                        )
                        save_manifest(run_dir, manifest)
                    else:
                        first_line = last_msg["text"].splitlines()[0][:100] if last_msg["text"] else "Claude Code 已交卷"
                        cc_extra: dict[str, Any] = {"workdir": str(workdir), "reply_ts": str(msg_ts)}
                        if eff_cc_jid:
                            cc_extra["job_id"] = eff_cc_jid
                        if sid:
                            cc_extra["session_id"] = sid
                        # Invariant (#9 / R33 #3): commit delivery event + dedup key + delivery_synced atomically in ONE manifest save!
                        def _patch_cc_delivery(m_cc: dict[str, Any]) -> None:
                            sync_manifest_session(
                                m_cc,
                                "claude",
                                session_id=sid or None,
                                path=str(jsonl_path) if jsonl_path else None,
                            )
                            recorded = m_cc.setdefault("synced_cc_assistant_ts", [])
                            if dedup_key not in recorded:
                                recorded.append(dedup_key)
                            if sid_key and sid_key != dedup_key and sid_key not in recorded:
                                recorded.append(sid_key)
                            if eff_cc_jid:
                                j_done_cc = _find_job_in_manifest(m_cc, eff_cc_jid)
                                if j_done_cc is not None:
                                    j_done_cc["delivery_synced"] = True
                                    if msg_ts and not j_done_cc.get("completed_reply_ts"):
                                        j_done_cc["completed_reply_ts"] = str(msg_ts)
                        append_event(
                            repo,
                            run_dir,
                            role="claude",
                            event="cc_delivery",
                            summary=first_line,
                            body=last_msg["text"],
                            phase="POST_VERIFIER",
                            commits=",".join(c.split()[0] for c in commits_since_base) if commits_since_base else None,
                            extra=cc_extra,
                            post_event_manifest_fn=_patch_cc_delivery,
                        )
                        synced = True

    result = {
        "harness": "claude",
        "repo": str(repo),
        "workdir": str(workdir),
        "job_id": job.get("job_id") if job else "",
        "normalized_state": normalized_state,
        "session_id": sid,
        "agent_entry": agent_entry,
        "all_repo_agents": agents,
        "jsonl": jsonl_info,
        "git_status_short": git_status_short(workdir) if workdir.exists() else [],
        "commits_since_base": commits_since_base,
        "synced_to_ledger": synced,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_inspect_codex(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir, manifest = _try_load_run(repo, args.run_id)
    ensure_manifest_v2(manifest) if manifest else None

    explicit_sid = (args.session_id or "").strip()
    explicit_wd = (getattr(args, "workdir", "") or "").strip()
    req_jid = str(getattr(args, "job_id", "") or "").strip()
    job = _validate_inspect_job_selectors(
        manifest,
        job_id=req_jid,
        expected_harness="codex",
        explicit_sid=explicit_sid,
        explicit_workdir=explicit_wd,
    )
    if job is not None:
        latest_job: dict[str, Any] | None = job
    elif explicit_sid:
        # Strict explicit identity: match by manifest `session_id` OR unbound job's `stdout_jsonl`!
        latest_job = _find_matching_manifest_job(manifest, harness="codex", sid=explicit_sid)
    else:
        codex_jobs = [
            j for j in (manifest.get("jobs") or [])
            if isinstance(j, dict) and j.get("harness") == "codex"
        ]
        latest_job = codex_jobs[-1] if codex_jobs else None

    if latest_job is not None and str(latest_job.get("workdir") or "").strip():
        matched_cx_wd = Path(str(latest_job["workdir"])).resolve()
        if explicit_wd and not _same_physical_dir(Path(explicit_wd).resolve(), matched_cx_wd):
            raise ValueError(
                f"Conflicting matched job ({latest_job.get('job_id')}: workdir={matched_cx_wd}) and --workdir ({Path(explicit_wd).resolve()})"
            )
        workdir = matched_cx_wd
    else:
        workdir = Path(explicit_wd).resolve() if explicit_wd else repo
    # Invariant (#1): when bound to ANY job (`latest_job is not None`), NEVER fall back to
    # `manifest["sessions"]["codex"]["session_id"]` — `sid` MUST come solely from explicit_sid,
    # `latest_job["session_id"]`, or `latest_job["stdout_jsonl"]`!
    if latest_job is not None:
        sid = explicit_sid or str(latest_job.get("session_id") or "").strip()
    else:
        sid = (
            explicit_sid
            or (manifest.get("sessions", {}).get("codex", {}).get("session_id") if manifest else "")
            or ""
        )
    job_alive = is_pid_alive(latest_job.get("pid")) if latest_job else False

    if not sid and latest_job and latest_job.get("stdout_jsonl"):
        log_path = Path(latest_job["stdout_jsonl"])
        ok_lp, _ = _validate_public_reply_path(log_path)
        if ok_lp and log_path.exists():
            try:
                _, extracted_sid = extract_reply_and_session("codex", _read_public_reply_text(log_path))
                if extracted_sid:
                    sid = extracted_sid
            except (OSError, RuntimeError):
                pass

    # Invariant (#1): when inspecting a specific bound Codex job (`latest_job is not None`) whose `sid` has NOT
    # been discovered from manifest or THIS job's own `stdout_jsonl`, NEVER fall back to scanning workdir rollouts!
    rollout_path = _safe_job_artifact_path(find_codex_rollout(workdir, sid or None)) if (sid or latest_job is None) else None
    min_off_cx = _job_log_min_offset(latest_job, rollout_path)
    max_off_cx, max_ts_incl_cx, max_ts_excl_cx = _job_log_upper_bounds(manifest, latest_job, rollout_path)
    rollout_info = (
        parse_codex_rollout_tail(
            rollout_path,
            args.tail_turns,
            min_offset=min_off_cx,
            max_offset=max_off_cx,
            max_ts_incl=max_ts_incl_cx,
            max_ts_excl=max_ts_excl_cx,
        )
        if rollout_path
        else None
    )
    if not sid and rollout_info and latest_job is None:
        sid = rollout_info.get("session_id") or ""
    # Re-bind to manifest job if resolved full rollout session_id / rollout_path belongs to a manifest job
    # (catches abbreviated `--session-id` prefixes that expanded via `find_codex_rollout`!)
    if latest_job is None and manifest and (sid or rollout_path):
        full_sid_cx = str((rollout_info or {}).get("session_id") or sid or "").strip()
        rebound_cx = _find_matching_manifest_job(
            manifest, harness="codex", sid=full_sid_cx, workdir=workdir, log_path=rollout_path
        )
        if rebound_cx is not None:
            latest_job = rebound_cx
            if full_sid_cx:
                sid = full_sid_cx
            job_alive = is_pid_alive(latest_job.get("pid"))
            min_off_cx = _job_log_min_offset(latest_job, rollout_path)
            max_off_cx, max_ts_incl_cx, max_ts_excl_cx = _job_log_upper_bounds(manifest, latest_job, rollout_path)
            if rollout_path:
                rollout_info = parse_codex_rollout_tail(
                    rollout_path,
                    args.tail_turns,
                    min_offset=min_off_cx,
                    max_offset=max_off_cx,
                    max_ts_incl=max_ts_incl_cx,
                    max_ts_excl=max_ts_excl_cx,
                )

    used_last_msg_fallback = False
    if latest_job and not rollout_info and latest_job.get("last_msg_file") and (not explicit_sid or str(latest_job.get("session_id") or "") == explicit_sid):
        lmf = Path(latest_job["last_msg_file"])
        ok_lmf, _ = _validate_public_reply_path(lmf)
        if ok_lmf and lmf.exists() and not job_alive:
            try:
                txt = pf.redact_secret_like_strings(_read_public_reply_text(lmf).strip())
            except (OSError, RuntimeError):
                txt = ""
            if txt:
                used_last_msg_fallback = True
                stable_lm_ts = _stable_artifact_reply_ts(latest_job, lmf)
                rollout_info = {
                    "rollout_path": str(lmf),
                    "session_id": sid,
                    "has_task_complete": True,
                    "has_aborted": False,
                    "last_assistant_message": {"role": "codex", "timestamp": stable_lm_ts, "text": txt},
                    "recent_turns": [],
                }

    cx_job_status = str((latest_job or {}).get("status") or "").upper()
    cx_terminal_failed = cx_job_status in _DELIVERY_SYNC_BLOCKED_STATUSES
    cx_has_exit_file = bool(latest_job and str(latest_job.get("exit_file") or "").strip())
    cx_exit_rec = _is_job_exit_recorded(latest_job) if cx_has_exit_file else None
    if cx_terminal_failed:
        normalized_state = cx_job_status
    elif cx_has_exit_file:
        # Invariant (#2): supervised jobs ALWAYS require a present, clean-completed `exit_file` regardless of manifest status!
        if cx_exit_rec is None:
            normalized_state = "RUNNING" if job_alive else "BLOCKED_OR_FAILED"
        elif not _exit_data_is_clean_completed(cx_exit_rec):
            normalized_state = "BLOCKED_OR_FAILED"
        else:
            normalized_state = classify_codex_state(job_alive, rollout_info)
    else:
        normalized_state = classify_codex_state(job_alive, rollout_info)
    eff_since_cx = _job_effective_since(latest_job) if (latest_job and not used_last_msg_fallback) else 0.0
    if latest_job and eff_since_cx > 0 and normalized_state == "IDLE_COMPLETED" and rollout_info:
        cx_tc_ep = parse_iso_epoch(rollout_info.get("task_complete_ts"))
        cx_msg = rollout_info.get("last_assistant_message")
        cx_msg_ep = parse_iso_epoch(cx_msg.get("timestamp")) if cx_msg else 0.0
        if max(cx_tc_ep, cx_msg_ep) < eff_since_cx:
            normalized_state = "RUNNING" if job_alive else "PENDING_REPLY"
    thread_name = lookup_codex_thread_names().get(sid, "") if sid else ""

    base = manifest.get("base_commit") or ""
    commits_since_base: list[str] = []
    if base and base != "NO_GIT":
        rc, out, _ = run_git(workdir if workdir.exists() else repo, ["log", f"{base}..HEAD", "--oneline"])
        if rc == 0 and out:
            commits_since_base = out.splitlines()

    synced = False
    if args.sync_ledger and run_dir is not None and normalized_state == "IDLE_COMPLETED" and rollout_info:
        last_msg = rollout_info.get("last_assistant_message")
        msg_ts = last_msg.get("timestamp") if last_msg else None
        cx_fresh_ok = (eff_since_cx <= 0) or (max(parse_iso_epoch(rollout_info.get("task_complete_ts")), parse_iso_epoch(msg_ts)) >= eff_since_cx)
        job_id = str(latest_job.get("job_id") or "") if latest_job else ""
        with _manifest_lock(run_dir):
            manifest = load_manifest(run_dir)
            j_auth_cx = (
                _find_job_in_manifest(manifest, job_id)
                if job_id
                else _find_matching_manifest_job(manifest, harness="codex", sid=sid, workdir=workdir, log_path=rollout_path)
            )
            eff_cx_jid = str(j_auth_cx.get("job_id") or "") if j_auth_cx else job_id
            allow_cx_sync = True
            if job_id and j_auth_cx is None:
                allow_cx_sync = False
            elif j_auth_cx is None and _has_unbound_starting_job(manifest, harness="codex", workdir=workdir):
                allow_cx_sync = False
            elif j_auth_cx is not None:
                if bool(j_auth_cx.get("delivery_synced")):
                    allow_cx_sync = False
                else:
                    allow_cx_sync, _ = _job_allows_delivery_sync(j_auth_cx, require_completed=False)
                if allow_cx_sync and msg_ts and not used_last_msg_fallback:
                    _, u_incl_cx, u_excl_cx = _job_log_upper_bounds(manifest, j_auth_cx, rollout_path)
                    ep_cx = parse_iso_epoch(str(msg_ts))
                    if ep_cx > 0.0 and ((u_excl_cx > 0.0 and ep_cx >= u_excl_cx) or (u_incl_cx > 0.0 and ep_cx > u_incl_cx)):
                        allow_cx_sync = False
            if allow_cx_sync and cx_fresh_ok and not _is_consult_job_or_session(run_dir, manifest, job=j_auth_cx or latest_job, job_id=eff_cx_jid, sid=sid):
                already = set(manifest.get("synced_codex_ts") or [])
                dedup_key = _delivery_dedup_key(str(msg_ts or ""), job_id=eff_cx_jid, sid=sid) if msg_ts else ""
                sid_key = f"{sid}:{msg_ts}" if (sid and msg_ts) else ""
                is_synced = bool(msg_ts) and (
                    dedup_key in already
                    or (not eff_cx_jid and ((sid_key and sid_key in already) or (not sid and msg_ts in already)))
                )
                if last_msg and msg_ts and not is_synced:
                    prev_ev_cx, prev_ev_cx_latest = _find_recorded_delivery_event(
                        run_dir, job_id=eff_cx_jid, sid=sid, body=str(last_msg.get("text") or ""), msg_ts=str(msg_ts or ""), manifest=manifest
                    )
                    if prev_ev_cx is not None:
                        _reconcile_manifest_from_recorded_delivery(
                            manifest,
                            prev_ev_cx,
                            job_id=eff_cx_jid,
                            ts_key="synced_codex_ts",
                            dedup_key=dedup_key,
                            sid_key=sid_key,
                            is_latest_event=prev_ev_cx_latest,
                        )
                        save_manifest(run_dir, manifest)
                    else:
                        first_line = last_msg["text"].splitlines()[0][:100] if last_msg["text"] else "Codex 已交卷"
                        cx_extra: dict[str, Any] = {"workdir": str(workdir), "reply_ts": str(msg_ts)}
                        if eff_cx_jid:
                            cx_extra["job_id"] = eff_cx_jid
                        if sid:
                            cx_extra["session_id"] = sid
                        # Invariant (#9 / R33 #3): commit delivery event + dedup key + delivery_synced atomically in ONE manifest save!
                        def _patch_cx_delivery(m_cx: dict[str, Any]) -> None:
                            sync_manifest_session(
                                m_cx,
                                "codex",
                                session_id=sid or None,
                                name=thread_name or None,
                                path=str(rollout_path) if rollout_path else None,
                            )
                            recorded = m_cx.setdefault("synced_codex_ts", [])
                            if dedup_key not in recorded:
                                recorded.append(dedup_key)
                            if sid_key and sid_key != dedup_key and sid_key not in recorded:
                                recorded.append(sid_key)
                            if eff_cx_jid:
                                j_done_cx = _find_job_in_manifest(m_cx, eff_cx_jid)
                                if j_done_cx is not None:
                                    j_done_cx["delivery_synced"] = True
                                    if msg_ts and not j_done_cx.get("completed_reply_ts"):
                                        j_done_cx["completed_reply_ts"] = str(msg_ts)
                        append_event(
                            repo,
                            run_dir,
                            role="codex",
                            event="delivery",
                            summary=first_line,
                            body=last_msg["text"],
                            phase="POST_VERIFIER",
                            commits=",".join(c.split()[0] for c in commits_since_base) if commits_since_base else None,
                            extra=cx_extra,
                            post_event_manifest_fn=_patch_cx_delivery,
                        )
                        synced = True

    result = {
        "harness": "codex",
        "repo": str(repo),
        "workdir": str(workdir),
        "job_id": latest_job.get("job_id") if latest_job else "",
        "normalized_state": normalized_state,
        "session_id": sid,
        "thread_name": thread_name,
        "job_alive": job_alive,
        "latest_job": latest_job,
        "rollout": rollout_info,
        "git_status_short": git_status_short(workdir) if workdir.exists() else [],
        "commits_since_base": commits_since_base,
        "synced_to_ledger": synced,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _read_agy_transcript_turns(transcript: Path, last_n: int) -> list[dict[str, Any]]:
    """Extract readable USER_INPUT and PLANNER_RESPONSE turns from an AGY transcript."""
    turns: list[dict[str, Any]] = []
    for raw in _read_tail_lines(transcript, max_bytes=8 * 1024 * 1024):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        rtype = rec.get("type")
        content = rec.get("content") or ""
        if rtype == "USER_INPUT" and content:
            turns.append({
                "step_index": rec.get("step_index"),
                "role": "user",
                "created_at": rec.get("created_at"),
                "text": clean_agy_user_text(content),
                "truncated": "content" in (rec.get("truncated_fields") or []),
            })
        elif rtype == "PLANNER_RESPONSE" and content:
            turns.append({
                "step_index": rec.get("step_index"),
                "role": "agy",
                "created_at": rec.get("created_at"),
                "text": content.strip(),
                "truncated": "content" in (rec.get("truncated_fields") or []),
            })
    return turns[-last_n:] if last_n > 0 else turns


def _resolve_agy_id(agy_id: str, repo: str | Path | None, run_id: str | None) -> str:
    """Resolve an AGY conversation ID from --agy-id or the repo run manifest."""
    if agy_id:
        return agy_id
    if repo:
        _, manifest = _try_load_run(Path(repo).resolve(), run_id)
        return str(manifest.get("agy_conversation_id") or "")
    return ""


def _print_agy_view(agy_id: str, last_n: int) -> int:
    """Print readable AGY conversation turns for terminal inspection."""
    if not agy_id:
        recent_dirs = list_recent_agy_sessions(limit=8)
        print("未指定或未绑定 AGY conversation ID，最近会话：", file=sys.stderr)
        for item in recent_dirs:
            print(f"  - {item['agy_id']} ({item['source']})", file=sys.stderr)
        return 1

    transcript = find_agy_transcript(agy_id)
    if not transcript:
        print(f"未找到 AGY 会话日志：{agy_id}", file=sys.stderr)
        return 1

    source = "cli" if AGY_CLI_BRAIN_ROOT in transcript.parents else "desktop"
    turns = _read_agy_transcript_turns(transcript, last_n)

    print("=== Antigravity (AGY) 对话记录 ===")
    print(f"Conversation ID: {agy_id} (source: {source})")
    print(f"URI: conversation://{agy_id}")
    print(f"Transcript: {transcript}")
    if source == "cli":
        print(f"CLI Resume: agy --conversation {agy_id}")
    if not turns:
        print("\n(暂无可读文本轮次)")
        return 0

    for t in turns:
        role_label = "USER" if t["role"] == "user" else "AGY"
        trunc_note = " [truncated]" if t.get("truncated") else ""
        print(f"\n--- [step_{t.get('step_index')}] [{role_label}] ({t.get('created_at') or ''}){trunc_note} ---")
        print(t.get("text") or "")
    return 0


def _print_claude_view(
    repo: Path | None,
    manifest: dict[str, Any] | None,
    *,
    claude_id: str = "",
    last_n: int = 10,
    full_text: bool = False,
    job: dict[str, Any] | None = None,
) -> int:
    """Print readable Claude Code JSONL turns and native attach/resume commands."""
    cc_slot = (manifest or {}).get("sessions", {}).get("claude", {}) if manifest else {}
    cid = (
        claude_id
        or (job.get("session_id") if job else "")
        or (job.get("bg_id") if job else "")
        or cc_slot.get("session_id")
        or cc_slot.get("bg_id")
        or ""
    )
    workdir = Path(job["workdir"]).resolve() if (job and job.get("workdir")) else repo

    jsonl_path: Path | None = None
    if job and job.get("stdout_jsonl"):
        jsonl_path = _safe_job_artifact_path(job["stdout_jsonl"])
    if not jsonl_path and workdir:
        jsonl_path = _safe_job_artifact_path(find_cc_jsonl(workdir, cid or None))
    if not jsonl_path and cid:
        jsonl_path = _safe_job_artifact_path(find_cc_jsonl_global(cid))
    if not jsonl_path and cc_slot.get("jsonl_path"):
        jsonl_path = _safe_job_artifact_path(cc_slot["jsonl_path"])

    meta = read_cc_session_meta(jsonl_path) if jsonl_path else {"session_id": cid, "cwd": "", "git_branch": ""}
    sid = meta.get("session_id") or cid
    cwd = meta.get("cwd") or (str(workdir) if workdir else "")
    branch = meta.get("git_branch") or (job.get("branch") if job else "") or ""

    all_agents = query_claude_agents(None) if cid else []
    agent = next(
        (a for a in all_agents if (sid and a.get("sessionId") == sid) or (cid and a.get("id") == cid)),
        None,
    )
    bg_id = (agent.get("id") if agent else "") or (job.get("bg_id") if job else "") or cc_slot.get("bg_id") or (cid if len(cid) == 8 else "")
    state = (agent.get("state") if agent else "") or (job.get("status") if job else "") or ""

    print("=== Claude Code 对话记录 ===")
    print(f"Session ID: {sid or '未绑定'}" + (f" (bg: {bg_id})" if bg_id else "") + (f" [state={state}]" if state else ""))
    if cwd:
        cwd_note = "" if Path(cwd).exists() else " [目录已清理]"
        br_note = f" | Branch: {branch}" if branch else ""
        print(f"Workdir: {cwd}{cwd_note}{br_note}")
    print(f"Log: {jsonl_path or '未找到'}")
    if bg_id:
        print(f"Terminal Quick View: claude logs {bg_id}  |  claude attach {bg_id}")
    if sid:
        if cwd and Path(cwd).exists():
            print(f'Interactive Resume: cd "{cwd}" && claude --resume {sid}')
        elif repo:
            print(f'Interactive Resume: cd "{repo}" && claude --resume {sid}')
        else:
            print(f"Interactive Resume: claude --resume {sid}")

    if not jsonl_path or not jsonl_path.exists():
        print("\n(未找到 Claude Code JSONL 日志)")
        return 0 if (sid or bg_id) else 1

    info = parse_cc_jsonl_tail(jsonl_path, last_n, include_full_text=True)
    turns = info.get("recent_turns") or []
    if not turns:
        print("\n(暂无可读文本轮次)")
        return 0

    for idx, t in enumerate(turns, 1):
        role_label = "USER" if t.get("role") == "user" else "CLAUDE"
        tools = t.get("tools") or []
        tools_tag = f" [tools: {', '.join(tools[:8])}{'...' if len(tools) > 8 else ''}]" if tools else ""
        print(f"\n--- [{idx}] [{role_label}] ({t.get('timestamp') or ''}){tools_tag} ---")
        body = (t.get("text") if full_text else (t.get("text_preview") or t.get("text"))) or ""
        if body:
            print(body)
        elif tools:
            print(f"(tool calls only: {', '.join(tools)})")
    return 0


def _print_codex_view(
    repo: Path | None,
    manifest: dict[str, Any] | None,
    last_n: int,
    *,
    codex_id: str = "",
    full_text: bool = False,
    job: dict[str, Any] | None = None,
) -> int:
    """Print readable Codex rollout turns and interactive resume command."""
    if manifest:
        ensure_manifest_v2(manifest)
    codex_slot = (manifest or {}).get("sessions", {}).get("codex", {})
    sid = (
        codex_id
        or (job.get("session_id") if job else "")
        or codex_slot.get("session_id")
        or ""
    )
    model = (job.get("model") if job else "") or codex_slot.get("model") or ""
    workdir = Path(job["workdir"]).resolve() if (job and job.get("workdir")) else repo

    rollout_str = codex_slot.get("rollout_path") or ""
    rollout_path: Path | None = None
    explicit_codex_id = bool(codex_id or (job and job.get("session_id")))
    if sid:
        rollout_path = find_codex_rollout(workdir or repo or Path.cwd(), sid)
    if not explicit_codex_id:
        if not rollout_path and rollout_str and Path(rollout_str).exists() and not job:
            rollout_path = Path(rollout_str)
        if not rollout_path and (workdir or repo):
            rollout_path = find_codex_rollout(workdir or repo or Path.cwd(), None)

    meta = read_codex_session_meta(rollout_path) if rollout_path else {}
    if not sid and meta.get("id"):
        sid = str(meta["id"])
    cwd = str(meta.get("cwd") or (workdir if workdir else repo or ""))

    print("=== Codex 对话记录 ===")
    print(f"Session ID: {sid or '未绑定'}")
    print(f"Model: {model or '继承全局默认'}")
    if cwd:
        cwd_note = "" if Path(cwd).exists() else " [原 worktree 已清理]"
        print(f"Workdir: {cwd}{cwd_note}")
    print(f"Rollout: {rollout_path or '未找到'}")
    if sid:
        if cwd and Path(cwd).exists():
            print(f'Interactive Resume: cd "{cwd}" && codex resume {sid}')
        else:
            fallback_dir = str(repo) if repo else str(Path.cwd())
            print(f'Interactive Resume: codex resume --all -C "{fallback_dir}" {sid}')
    if not rollout_path or not rollout_path.exists():
        if job and job.get("last_msg_file"):
            lmf_v = Path(str(job["last_msg_file"]))
            ok_v, _ = _validate_public_reply_path(lmf_v)
            if ok_v and lmf_v.exists():
                try:
                    safe_lm = pf.redact_secret_like_strings(_read_public_reply_text(lmf_v).strip())
                    if safe_lm:
                        print(f"\n--- [1] [CODEX last_msg] ---\n{safe_lm}")
                        return 0
                except (OSError, RuntimeError):
                    pass
        print("\n(未找到 Codex rollout 日志)")
        return 0 if sid else 1

    info = parse_codex_rollout_tail(rollout_path, last_n, include_full_text=True)
    turns = info.get("recent_turns") or []
    if not turns:
        last_msg = info.get("last_assistant_message")
        if last_msg and last_msg.get("text"):
            print(f"\n--- [1] [CODEX] ({last_msg.get('timestamp') or ''}) ---")
            print(last_msg["text"])
        else:
            print("\n(暂无可读文本轮次)")
        return 0

    for idx, t in enumerate(turns, 1):
        role_label = "USER" if t.get("role") == "user" else "CODEX"
        print(f"\n--- [{idx}] [{role_label}] ({t.get('timestamp') or ''}) ---")
        print((t.get("text") if full_text else (t.get("text_preview") or t.get("text"))) or "")
    return 0


def cmd_inspect_agy(args: argparse.Namespace) -> int:
    req_jid = str(getattr(args, "job_id", "") or "").strip()
    explicit_agy_id = (getattr(args, "agy_id", "") or getattr(args, "session_id", "") or "").strip()
    if req_jid and getattr(args, "repo", ""):
        repo = Path(args.repo).resolve()
        _, manifest = _try_load_run(repo, getattr(args, "run_id", None))
        job = _validate_inspect_job_selectors(
            manifest,
            job_id=req_jid,
            expected_harness="agy",
            explicit_sid=explicit_agy_id,
            explicit_workdir=str(getattr(args, "workdir", "") or ""),
        )
        agy_id = str((job or {}).get("session_id") or "").strip() or explicit_agy_id
    else:
        agy_id = _resolve_agy_id(explicit_agy_id, args.repo, args.run_id)
    if not agy_id:
        recent_dirs = list_recent_agy_sessions(limit=8)
        print(json.dumps({"ok": False, "error": "missing --agy-id", "recent_agy_sessions": recent_dirs}, ensure_ascii=False, indent=2))
        return 1

    transcript = find_agy_transcript(agy_id)
    if not transcript:
        print(json.dumps({"ok": False, "error": f"transcript not found for {agy_id}"}, ensure_ascii=False), file=sys.stderr)
        return 1

    last_n = getattr(args, "last", None)
    if last_n is None:
        last_n = getattr(args, "tail_turns", 6)

    out = {
        "ok": True,
        "harness": "agy",
        "agy_conversation_id": agy_id,
        "conversation_uri": f"conversation://{agy_id}",
        "transcript_path": str(transcript),
        "recent_messages": _read_agy_transcript_turns(transcript, last_n),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_view(args: argparse.Namespace) -> int:
    claude_id = (getattr(args, "claude_id", "") or "").strip()
    codex_id = (getattr(args, "codex_id", "") or "").strip()
    agy_arg = (getattr(args, "agy_id", "") or "").strip()
    job_id = (getattr(args, "job_id", "") or "").strip()
    full_text = bool(getattr(args, "full", False))

    repo = Path(args.repo).resolve() if args.repo else None
    manifest: dict[str, Any] = {}
    run_dir: Path | None = None
    if repo:
        try:
            run_dir = resolve_run_dir(repo, args.run_id)
            with _manifest_lock(run_dir, readonly=True):
                manifest = load_manifest(run_dir)
        except FileNotFoundError:
            manifest = {}

    if claude_id:
        return _print_claude_view(repo, manifest or None, claude_id=claude_id, last_n=args.last, full_text=full_text)
    if codex_id:
        return _print_codex_view(repo, manifest or None, args.last, codex_id=codex_id, full_text=full_text)

    if not repo:
        if agy_arg or args.target == "agy":
            return _print_agy_view(agy_arg, args.last)
        print("错误：--target all/dialogue 需要传入 --repo，或使用 --claude-id / --codex-id / --agy-id 直接查看指定会话", file=sys.stderr)
        return 1

    if args.target == "agy":
        agy_id = _resolve_agy_id(agy_arg, repo, args.run_id)
        return _print_agy_view(agy_id, args.last)

    if run_dir is None:
        run_dir = resolve_run_dir(repo, args.run_id)
        manifest = load_manifest(run_dir)

    if (getattr(args, "compact", False) or (getattr(args, "since", "") or "").strip()) and not job_id and args.target in ("all", "dialogue"):
        with _manifest_lock(run_dir, readonly=True):
            events = load_events(run_dir)
        raw_since = (getattr(args, "since", "") or "").strip()
        since_idx = perf_mod.parse_since_cursor(raw_since)
        out_ev = perf_mod.format_compact_events(
            events, since_cursor=since_idx, limit=args.last, forward_paginate=bool(raw_since)
        )
        print(json.dumps(out_ev, ensure_ascii=False, separators=(",", ":")))
        return 0

    if job_id:
        job = _find_job_in_manifest(manifest, job_id)
        if not job:
            raise ValueError(f"Job not found: {job_id}")
        print(f"=== Job 详情 · {job_id} ===")
        print(
            f"Wave: {job.get('wave') or '-'} | Harness: {job.get('harness')} ({job.get('model') or '默认'}) | "
            f"Workdir: {job.get('workdir')} | Tmux: {job.get('tmux_target') or '-'}\n"
        )
        jh = job.get("harness")
        if jh == "claude":
            return _print_claude_view(repo, manifest, last_n=args.last, full_text=full_text, job=job)
        if jh == "codex":
            return _print_codex_view(repo, manifest, args.last, full_text=full_text, job=job)
        job_sid = str(job.get("session_id") or "").strip()
        if job_sid and find_agy_transcript(job_sid):
            return _print_agy_view(job_sid, args.last)
        if job.get("stdout_jsonl"):
            ok_raw, raw_out = _safe_read_job_artifact_text(job["stdout_jsonl"])
            if ok_raw:
                reply_txt, parsed_sid = extract_reply_and_session(str(jh or "agy"), raw_out)
                if parsed_sid and find_agy_transcript(parsed_sid):
                    return _print_agy_view(parsed_sid, args.last)
                print(f"=== {str(jh or 'job').upper()} Job 输出 ===")
                if parsed_sid or job_sid:
                    print(f"Session ID: {parsed_sid or job_sid}")
                print(reply_txt or "(暂无输出)")
                return 0
        return _print_agy_view(_resolve_agy_id(agy_arg, repo, args.run_id), args.last)

    if args.target == "claude":
        return _print_claude_view(repo, manifest, last_n=args.last, full_text=full_text)
    if args.target == "codex":
        return _print_codex_view(repo, manifest, args.last, full_text=full_text)

    latest_md = repo / LOOP_DIR_NAME / LATEST_MD_FILE
    run_dialogue = run_dir / DIALOGUE_FILE
    dialogue_md = run_dialogue if args.run_id else (run_dialogue if run_dialogue.exists() else latest_md)
    if args.target == "dialogue":
        if not dialogue_md.exists():
            print(f"未找到台账文件：{dialogue_md}", file=sys.stderr)
            return 1
        print(dialogue_md.read_text(encoding="utf-8").rstrip())
        return 0

    # target == "all"
    cmds = format_all_harness_commands(manifest)
    roster = manifest.get("roster") or {}
    roster_parts = [
        f"{k}={v.get('harness')}{':' + v['model'] if v.get('model') else ''}"
        for k, v in roster.items()
        if isinstance(v, dict) and v.get("harness")
    ]
    for t_name, t_spec in (roster.get("tracks") or {}).items():
        if isinstance(t_spec, dict) and t_spec.get("harness"):
            roster_parts.append(f"track:{t_name}={t_spec['harness']}{':' + t_spec['model'] if t_spec.get('model') else ''}")

    print(f"=== Run 概览 · {manifest.get('run_id')} ({manifest.get('slug')}) ===")
    print(f"阶段: {manifest.get('phase')} | 结论: {manifest.get('verdict')} | 轮次: {manifest.get('round', 0)} | Git: {manifest.get('base_commit')} -> {perf_mod.fast_git_head_short(repo, fallback_fn=git_head_short)}")
    print(f"分工: {' · '.join(roster_parts)}")
    print("\n=== 终端直达命令 ===")
    if cmds.get("tmux", {}).get("attach"):
        print(f"Tmux 实时看全波: {cmds['tmux']['attach']}")
    if cmds.get("claude", {}).get("logs"):
        print(f"Claude Code 日志: {cmds['claude']['logs']}  |  {cmds['claude'].get('attach', '')}")
    if cmds.get("claude", {}).get("terminal_view"):
        print(f"Claude 只读回放: {cmds['claude']['terminal_view']}")
    if cmds.get("codex", {}).get("resume"):
        print(f"Codex 交互接入: {cmds['codex']['resume']}")
    if cmds.get("agy", {}).get("terminal_view"):
        print(f"AGY 终端只读查看: {cmds['agy']['terminal_view']}")
    if cmds.get("agy", {}).get("cli_resume"):
        print(f"AGY CLI 恢复: {cmds['agy']['cli_resume']}")
    if cmds.get("agy", {}).get("uri"):
        print(f"AGY IDE 协议链接: {cmds['agy']['uri']}")
    print(f"共享对话台账: {dialogue_md}")

    if manifest.get("jobs"):
        print("")
        _, table_text = _render_tmux_status_table(repo, manifest)
        print(table_text)

    if manifest.get("sessions", {}).get("claude", {}).get("session_id") or manifest.get("sessions", {}).get("claude", {}).get("bg_id"):
        print("")
        _print_claude_view(repo, manifest, last_n=args.last, full_text=full_text)
    if manifest.get("sessions", {}).get("codex", {}).get("session_id"):
        print("")
        _print_codex_view(repo, manifest, args.last, full_text=full_text)
    agy_id = _resolve_agy_id(agy_arg, repo, args.run_id)
    if agy_id:
        print("")
        _print_agy_view(agy_id, args.last)
    return 0


def cmd_inspect_generic(args: argparse.Namespace) -> int:
    """Inspect any extended/ACP/custom harness job with strict authoritative job-identity binding."""
    repo = Path(args.repo).resolve()
    harness = str(args.harness or "").strip().lower()
    run_dir = resolve_run_dir(repo, args.run_id)
    with _manifest_lock(run_dir, readonly=True):
        manifest = load_manifest(run_dir)
    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
    job: dict[str, Any] | None = None
    req_jid = str(getattr(args, "job_id", "") or "").strip()
    req_wd_raw = str(getattr(args, "workdir", "") or "").strip()
    req_sid = str(getattr(args, "session_id", "") or "").strip()
    if req_jid:
        job = _find_job_in_manifest(manifest, req_jid)
        if job is None:
            raise FileNotFoundError(f"Job not found: {req_jid}")
        job_h = str(job.get("harness") or "").strip().lower()
        if job_h and job_h != harness:
            raise ValueError(f"Conflicting --job-id ({req_jid}: harness={job_h}) and --harness ({harness})")
    else:
        matched = [j for j in jobs if str(j.get("harness") or "").strip().lower() == harness]
        if req_wd_raw:
            req_wd_p = Path(req_wd_raw).resolve()
            matched = [j for j in matched if _same_physical_dir(j.get("workdir"), req_wd_p)]
        if req_sid:
            matched = [j for j in matched if str(j.get("session_id") or "").strip() == req_sid]
        if matched:
            job = matched[-1]

    stdout_p = _safe_job_artifact_path((job or {}).get("stdout_jsonl"))
    lm_p = _safe_job_artifact_path((job or {}).get("last_msg_file"))
    ex_data = _is_job_exit_recorded(job) if job else None
    liveness, _ = _probe_job_liveness(job, repo=repo) if job else ("STOPPED", "")
    reply_txt = ""
    found_sid = ""
    if stdout_p is not None and stdout_p.exists():
        ok_rd, raw_txt = _safe_read_job_artifact_text(stdout_p)
        if ok_rd:
            reply_txt, found_sid = extract_reply_and_session(harness, raw_txt, reply_file=lm_p)
    elif lm_p is not None and lm_p.exists():
        ok_lm, raw_lm = _safe_read_job_artifact_text(lm_p)
        if ok_lm:
            reply_txt = raw_lm.strip()

    # Bind workdir & session_id authoritatively to `job` + its own log; reject conflicting overrides!
    if job is not None:
        job_wd_raw = str(job.get("workdir") or "").strip()
        workdir = Path(job_wd_raw).resolve() if job_wd_raw else repo
        if req_wd_raw and not _same_physical_dir(Path(req_wd_raw).resolve(), workdir):
            raise ValueError(f"Conflicting --workdir ({req_wd_raw}) and job {job.get('job_id')} workdir ({workdir})")
        job_sid = str(job.get("session_id") or "").strip()
        auth_job_sid = job_sid or found_sid
        if req_sid and auth_job_sid and req_sid != auth_job_sid:
            raise ValueError(
                f"Conflicting --session-id ({req_sid}) and job {job.get('job_id')} authoritative session_id ({auth_job_sid})"
            )
        # For --sync-ledger, NEVER bind an unverified caller-supplied --session-id absent from manifest/log!
        sid = auth_job_sid if bool(getattr(args, "sync_ledger", False)) else (auth_job_sid or req_sid)
    else:
        workdir = Path(req_wd_raw).resolve() if req_wd_raw else repo
        sid = req_sid or str((manifest.get("sessions") or {}).get(harness, {}).get("session_id") or "").strip()

    if liveness == "ALIVE":
        norm_state = "RUNNING"
    elif isinstance(ex_data, dict):
        norm_state = "IDLE_COMPLETED" if _exit_data_is_clean_completed(ex_data) else _exit_data_status(ex_data)
    elif job and str(job.get("status") or "").upper() == "COMPLETED":
        norm_state = "IDLE_COMPLETED"
    elif job:
        norm_state = str(job.get("status") or "UNKNOWN")
    else:
        norm_state = "NO_JOB"

    synced = False
    if bool(getattr(args, "sync_ledger", False)) and job is not None and norm_state == "IDLE_COMPLETED" and reply_txt:
        auth_harness = str(job.get("harness") or "").strip().lower()
        if auth_harness != harness:
            raise ValueError(f"Refusing delivery sync for mismatched harness ({harness} != {auth_harness})")
        allow_sync, _ = _job_allows_delivery_sync(job, require_completed=False)
        if allow_sync and not _is_consult_job_or_session(run_dir, manifest, job=job, job_id=str(job.get("job_id") or ""), sid=sid):
            msg_ts = _stable_artifact_reply_ts(job, stdout_p, lm_p)
            synced = _sync_watch_delivery(
                repo,
                run_dir,
                auth_harness,
                sid=sid,
                model=str(job.get("model") or ""),
                log_path=stdout_p,
                last_msg={"role": auth_harness, "timestamp": msg_ts, "text": reply_txt},
                commits_since_base=git_commits_since(workdir, manifest.get("base_commit_full") or manifest.get("base_commit") or ""),
                workdir=workdir,
                job_id=str(job.get("job_id") or ""),
            )

    out = {
        "harness": harness,
        "repo": str(repo),
        "workdir": str(workdir),
        "job_id": str((job or {}).get("job_id") or ""),
        "normalized_state": norm_state,
        "session_id": sid,
        "job_alive": liveness == "ALIVE",
        "latest_job": job,
        "reply_preview": reply_txt[:600],
        "git_status_short": git_status_short(workdir) if workdir.exists() else [],
        "synced_to_ledger": synced,
    }
    if getattr(args, "json", False):
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"[{harness}] state={norm_state} job={out['job_id'] or '-'} sid={sid or '-'}")
        if reply_txt:
            print(reply_txt[:600])
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    if args.harness == "agy":
        return cmd_inspect_agy(args)
    if args.harness == "claude":
        return cmd_inspect_cc(args)
    if args.harness == "codex":
        return cmd_inspect_codex(args)
    return cmd_inspect_generic(args)


def parse_iso_epoch(ts: str | None) -> float:
    """Parse an ISO-8601 timestamp into UNIX epoch seconds, or 0.0 on missing/invalid."""
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _has_active_child_process(pid: int | None) -> bool:
    """Best-effort check whether pid currently has live child processes."""
    if not pid or pid <= 0:
        return False
    try:
        r = subprocess.run(
            ["pgrep", "-P", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _discover_fresh_log(
    harness: str,
    workdir: Path,
    sid: str,
    since_epoch: float,
    latest_job: dict[str, Any] | None = None,
    *,
    bg_id: str = "",
) -> tuple[str, Path | None, dict[str, Any] | None]:
    """Discover session ID and active transcript/rollout log for harness since `since_epoch`."""
    resolved_sid = sid
    if harness == "codex":
        explicit_sid = bool(resolved_sid)
        if not resolved_sid and latest_job and latest_job.get("stdout_jsonl"):
            ok_lp, lp_txt = _safe_read_job_artifact_text(latest_job["stdout_jsonl"])
            if ok_lp and lp_txt:
                _, extracted_sid = extract_reply_and_session("codex", lp_txt)
                if extracted_sid:
                    resolved_sid = extracted_sid
                    explicit_sid = True
        if resolved_sid:
            rollout = find_codex_rollout(workdir, resolved_sid)
            if rollout:
                return resolved_sid, rollout, None
            # Strict explicit session identity: NEVER fall back to another thread's rollout when sid is explicit!
            if explicit_sid:
                return resolved_sid, None, None
        # Strict job identity: when tracking a bound job_meta whose sid hasn't appeared yet,
        # NEVER scan CODEX_SESSIONS_ROOT and steal another session's rollout!
        if latest_job is not None:
            return resolved_sid, None, None
        if CODEX_SESSIONS_ROOT.exists():
            repo_resolved = workdir.resolve()
            candidates = sorted(
                CODEX_SESSIONS_ROOT.rglob("rollout-*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in candidates[:40]:
                try:
                    if p.stat().st_mtime < since_epoch - 5.0:
                        break
                except OSError:
                    continue
                meta = read_codex_session_meta(p)
                cwd = meta.get("cwd")
                if not cwd:
                    continue
                try:
                    if _same_physical_dir(cwd, workdir):
                        return str(meta.get("id") or resolved_sid), p, None
                except OSError:
                    continue
        return resolved_sid, None, None

    if harness != "claude":
        if latest_job and latest_job.get("stdout_jsonl"):
            lp = Path(str(latest_job["stdout_jsonl"]))
            ok_lp, _ = _validate_public_reply_path(lp)
            if ok_lp and lp.exists():
                return resolved_sid, lp, None
        return resolved_sid, None, None

    agents = query_claude_agents(workdir)
    agent_entry = None
    selected_sid = resolved_sid
    has_explicit_identity = bool(resolved_sid or bg_id or latest_job is not None)
    if bg_id:
        agent_entry = next((a for a in agents if a.get("id") == bg_id), None)
        if agent_entry and agent_entry.get("sessionId"):
            selected_sid = str(agent_entry["sessionId"])
    if not agent_entry and (selected_sid or not has_explicit_identity):
        agent_entry, selected_sid = select_repo_agent(agents, selected_sid or None)

    if selected_sid:
        p = find_cc_jsonl(workdir, selected_sid)
        if p:
            meta_sid = read_cc_session_meta(p).get("session_id") or p.stem
            # Verify the discovered file actually belongs to selected_sid (exact or prefix match)
            if meta_sid == selected_sid or meta_sid.startswith(f"{selected_sid}-") or p.stem == selected_sid:
                is_busy = bool(agent_entry and (agent_entry.get("status") == "busy" or agent_entry.get("state") == "running"))
                try:
                    fresh = bool(p.stat().st_mtime >= since_epoch - 5.0)
                except OSError:
                    fresh = False
                if resolved_sid or is_busy or fresh:
                    return meta_sid, p, agent_entry
        # Explicit session_id or bg_id was requested: NEVER fall back to another session's JSONL!
        if has_explicit_identity:
            matched_agent = agent_entry if (agent_entry and ((resolved_sid and agent_entry.get("sessionId") == resolved_sid) or (bg_id and agent_entry.get("id") == bg_id))) else None
            return selected_sid or resolved_sid, None, matched_agent

    # Strict explicit identity invariant: if bg_id or session_id was explicitly provided and not resolved,
    # NEVER scan proj_dir for another session's recent JSONL!
    if has_explicit_identity:
        return selected_sid or resolved_sid, None, agent_entry

    proj_dir = encode_claude_project_dir(workdir)
    if proj_dir.exists():
        recent_jsonls: list[Path] = []
        for p in proj_dir.glob("*.jsonl"):
            if not p.is_file():
                continue
            try:
                if p.stat().st_mtime >= since_epoch - 5.0:
                    recent_jsonls.append(p)
            except OSError:
                continue
        if recent_jsonls:
            recent_jsonls.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            cand = recent_jsonls[0]
            cand_sid = read_cc_session_meta(cand).get("session_id") or cand.stem
            matched_agent = next((a for a in agents if a.get("sessionId") == cand_sid), None)
            return cand_sid, cand, matched_agent

    if agent_entry and selected_sid and agent_entry.get("sessionId") == selected_sid:
        return selected_sid, None, agent_entry
    return resolved_sid, None, None


def _synthesize_codex_rollout_from_job(
    latest_job: dict[str, Any] | None,
    sid: str,
    effective_since: float,
) -> dict[str, Any] | None:
    """Fallback reading latest_job.last_msg_file if fresh rollout was not captured yet.

    Invariant (#4): enforces `_validate_public_reply_path` + `_read_public_reply_text` (`O_NOFOLLOW`) so a
    symlinked `last_msg_file` (or symlinked ancestor) can NEVER exfiltrate external text or forge completion!
    """
    if not latest_job or not latest_job.get("last_msg_file"):
        return None
    lmf = Path(latest_job["last_msg_file"])
    ok_lmf, _ = _validate_public_reply_path(lmf)
    if not ok_lmf:
        return None
    try:
        st = os.lstat(str(lmf))
        if st.st_mtime < effective_since - 1.0:
            return None
        txt = pf.redact_secret_like_strings(_read_public_reply_text(lmf).strip())
    except (OSError, RuntimeError):
        return None
    if not txt:
        return None
    stable_syn_ts = _stable_artifact_reply_ts(latest_job, lmf)
    return {
        "rollout_path": str(lmf),
        "session_id": sid,
        "file_size_bytes": st.st_size,
        "last_event_ts": stable_syn_ts,
        "has_task_complete": True,
        "has_aborted": False,
        "last_assistant_message": {"role": "codex", "timestamp": stable_syn_ts, "text": txt},
        "recent_turns": [],
    }


def _read_job_stdout_tail(latest_job: dict[str, Any] | None, max_lines: int = 30) -> str:
    """Read tail lines from latest_job.stdout_jsonl for failure diagnostics (rejecting symlinks)."""
    if not latest_job or not latest_job.get("stdout_jsonl"):
        return ""
    p = Path(latest_job["stdout_jsonl"])
    ok_p, _ = _validate_public_reply_path(p)
    if not ok_p:
        return ""
    try:
        if not p.exists():
            return ""
        lines = _read_tail_lines(p, max_bytes=256 * 1024)
        return "\n".join(lines[-max_lines:]).strip()
    except OSError:
        return ""


def _delivery_dedup_key(msg_ts: str, *, job_id: str = "", sid: str = "") -> str:
    """Build a per-job/per-session delivery dedup key so same-second wave finishes never collide."""
    scope = (job_id or sid).strip()
    return f"{scope}:{msg_ts}" if scope else msg_ts


def _sync_watch_delivery(
    repo: Path,
    run_dir: Path | None,
    harness: str,
    *,
    sid: str,
    model: str,
    log_path: Path | None,
    last_msg: dict[str, Any] | None,
    commits_since_base: list[str],
    workdir: Path | None = None,
    job_id: str = "",
) -> bool:
    """Sync completed delivery message from watch into manifest + DIALOGUE.md once."""
    if run_dir is None or not last_msg or not str(last_msg.get("text") or "").strip():
        return False

    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        # Invariant (#8): read-only `consult` jobs and sessions MUST NEVER emit write delivery events,
        # invalidate PASS/UX evidence, or overwrite global write-session bindings (`manifest["sessions"]`)!
        if _is_consult_job_or_session(run_dir, manifest, job_id=job_id, sid=sid):
            return False
        # Invariant (#1/#2/#3): resolve authoritative job record (by `job_id` OR matching manifest job for
        # `sid`/`log_path`) under `_manifest_lock` and verify status, clean supervised `exit_file`, dedup, & upper bounds!
        j_auth: dict[str, Any] | None = (
            _find_job_in_manifest(manifest, job_id)
            if job_id
            else _find_matching_manifest_job(manifest, harness=harness, sid=sid, workdir=workdir, log_path=log_path)
        )
        eff_jid = str(j_auth.get("job_id") or "") if j_auth else job_id
        if job_id and j_auth is None:
            return False
        if j_auth is None and _has_unbound_starting_job(manifest, harness=harness, workdir=workdir):
            return False
        if j_auth is not None:
            if bool(j_auth.get("delivery_synced")):
                return False
            allow_sync, _ = _job_allows_delivery_sync(j_auth, require_completed=bool(job_id))
            if not allow_sync:
                return False
            msg_ts_chk = str(last_msg.get("timestamp") or "")
            if msg_ts_chk:
                _, u_incl_w, u_excl_w = _job_log_upper_bounds(manifest, j_auth, log_path)
                ep_w = parse_iso_epoch(msg_ts_chk)
                if ep_w > 0.0 and ((u_excl_w > 0.0 and ep_w >= u_excl_w) or (u_incl_w > 0.0 and ep_w > u_incl_w)):
                    return False
        ts_key = (
            "synced_codex_ts"
            if harness == "codex"
            else ("synced_cc_assistant_ts" if harness == "claude" else "synced_delivery_ts")
        )
        msg_ts = str(last_msg.get("timestamp") or "") or sha256_prefix(str(last_msg["text"]))
        already = set(manifest.get(ts_key) or [])
        dedup_key = _delivery_dedup_key(msg_ts, job_id=eff_jid, sid=sid)
        sid_key = f"{sid}:{msg_ts}" if sid else ""
        is_synced = dedup_key in already
        if not eff_jid:
            is_synced = is_synced or bool(sid_key and sid_key in already) or (not sid and msg_ts in already)
        prev_ev_w, prev_ev_w_latest = _find_recorded_delivery_event(
            run_dir, job_id=eff_jid, sid=sid, body=str(last_msg["text"]), msg_ts=msg_ts, manifest=manifest
        )
        if is_synced or prev_ev_w is not None:
            _sync_discovered_session(repo, manifest, harness, session_id=sid, model=model, run_dir=run_dir)
            if prev_ev_w is not None:
                _reconcile_manifest_from_recorded_delivery(
                    manifest,
                    prev_ev_w,
                    job_id=eff_jid,
                    ts_key=ts_key,
                    dedup_key=dedup_key,
                    sid_key=sid_key,
                    is_latest_event=prev_ev_w_latest,
                )
            else:
                recorded = manifest.setdefault(ts_key, [])
                if dedup_key and dedup_key not in recorded:
                    recorded.append(dedup_key)
                if eff_jid:
                    j_heal_w = _find_job_in_manifest(manifest, eff_jid)
                    if j_heal_w is not None:
                        j_heal_w["delivery_synced"] = True
            save_manifest(run_dir, manifest)
            return False

        ev_name = "cc_delivery" if harness == "claude" else "delivery"
        fallback_summary = f"{harness} 已交卷"
        first_line = str(last_msg["text"]).splitlines()[0][:100] if str(last_msg["text"]).strip() else fallback_summary
        extra: dict[str, Any] = {"source": "watch", "reply_ts": msg_ts}
        if model:
            extra["model"] = model
        if sid:
            extra["session_id"] = sid
        if workdir:
            extra["workdir"] = str(workdir)
        if eff_jid:
            extra["job_id"] = eff_jid
        # Invariant (#9 / R33 #3): commit delivery event + dedup key + delivery_synced atomically in ONE manifest save!
        extra_path = str(log_path) if log_path else None
        thread_name = lookup_codex_thread_names().get(sid, "") if (harness == "codex" and sid) else ""
        def _patch_watch_delivery(m_w: dict[str, Any]) -> None:
            sync_manifest_session(
                m_w,
                harness,
                session_id=sid or None,
                model=model or None,
                name=thread_name or None,
                path=extra_path,
            )
            recorded = m_w.setdefault(ts_key, [])
            if dedup_key not in recorded:
                recorded.append(dedup_key)
            if sid_key and sid_key != dedup_key and sid_key not in recorded:
                recorded.append(sid_key)
            if eff_jid:
                j_synced = _find_job_in_manifest(m_w, eff_jid)
                if j_synced is not None:
                    j_synced["delivery_synced"] = True
                    if last_msg.get("timestamp") and not j_synced.get("completed_reply_ts"):
                        j_synced["completed_reply_ts"] = str(last_msg["timestamp"])
        append_event(
            repo,
            run_dir,
            role=harness,
            event=ev_name,
            summary=first_line,
            body=str(last_msg["text"]),
            phase="POST_VERIFIER",
            commits=",".join(c.split()[0] for c in commits_since_base) if commits_since_base else None,
            extra=extra,
            post_event_manifest_fn=_patch_watch_delivery,
        )
        return True


def _update_job_terminal_state(
    repo: Path,
    run_dir: Path | None,
    job_id: str,
    *,
    reason: str,
    sid: str,
    log_path: Path | None,
    exit_code: int | None = None,
    keep_runtime: bool = False,
    last_msg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Monotonically update a job entry in manifest.json when it reaches terminal state.

    Returns `{"finalized": bool, "claim_released": bool, "worker_liveness": str}`.
    Invariant (#3): for `cmux` write jobs reaching `COMPLETED`, NEVER mark `COMPLETED` while `worker_liveness`
    is not positively confirmed `STOPPED` (so job status and writer lock stay consistent and `watch --all-active`
    can automatically retry finalization).
    """
    if not run_dir or not job_id:
        return {"finalized": True, "claim_released": False, "worker_liveness": "STOPPED"}
    rt_to_clean = ""
    release_wd: Path | None = None
    job_snap: dict[str, Any] | None = None
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        for j in manifest.get("jobs") or []:
            if isinstance(j, dict) and j.get("job_id") == job_id:
                job_snap = dict(j)
                break
    # Conservative 3-state liveness probe & atomic claim-locked HEAD capture OUTSIDE manifest lock
    # (preserves global lock hierarchy: `_writers_lock` NEVER acquired inside `_manifest_lock`!)
    worker_liveness = "STOPPED"
    fallback_locked_head = ""
    is_cmux_write_completion = bool(
        job_snap is not None
        and str(job_snap.get("backend") or "").strip().lower() == "cmux"
        and job_snap.get("mode", "write") == "write"
        and reason == "COMPLETED"
    )
    if job_snap is not None:
        if is_cmux_write_completion:
            # Invariant (#2/#3): when `watch` positively confirmed a fresh `end_turn` reply for a `cmux` delivery
            # AND the interactive session is not busy/running/blocked, finalize job AND release writer claim together!
            cm_wd = Path(str(job_snap.get("workdir") or repo or ".")).resolve()
            cm_sid = str(job_snap.get("session_id") or sid or "").strip()
            worker_liveness, _, _ = _probe_claude_bg_state(cm_wd, session_id=cm_sid)
        else:
            worker_liveness, _ = _probe_job_liveness(job_snap, repo=repo)
        # If `_run-job` just wrote exit_file with group_stopped=True and is in its final teardown ms,
        # wait briefly for wrapper exit so we still strictly verify STOPPED before releasing claim/runtime.
        if worker_liveness == "ALIVE":
            ex_snap = _is_job_exit_recorded(job_snap)
            if isinstance(ex_snap, dict) and ex_snap.get("group_stopped") is True:
                settle_dl = time.monotonic() + 1.0
                while time.monotonic() < settle_dl:
                    time.sleep(0.05)
                    worker_liveness, _ = _probe_job_liveness(job_snap, repo=repo)
                    if worker_liveness == "STOPPED":
                        break
        if (
            reason == "COMPLETED"
            and (not is_cmux_write_completion or worker_liveness == "STOPPED")
            and job_snap.get("mode", "write") == "write"
            and not job_snap.get("delivery_commit_full")
            and str(job_snap.get("workdir") or "").strip()
        ):
            wd_snap = Path(str(job_snap["workdir"]))
            ex_rec_snap = _is_job_exit_recorded(job_snap)
            if isinstance(ex_rec_snap, dict) and str(ex_rec_snap.get("head_commit_full") or "").strip():
                fallback_locked_head = str(ex_rec_snap["head_commit_full"]).strip()
            elif wd_snap.exists():
                fallback_locked_head = _read_head_if_claim_owned(
                    repo,
                    wd_snap,
                    job_id=job_id,
                    spawn_token=str(job_snap.get("spawn_token") or ""),
                )

    raw_reply_to_clean: tuple[Path, Path | None] | None = None
    finalized = True
    effective_reason = reason
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        m_base_term = str(manifest.get("base_commit_full") or manifest.get("base_commit") or "").strip()
        is_git_term_run = bool(m_base_term and m_base_term != "NO_GIT")
        for j in manifest.get("jobs") or []:
            if isinstance(j, dict) and j.get("job_id") == job_id:
                cur_status = str(j.get("status") or "")
                if cur_status in MONOTONIC_FINAL_JOB_STATUSES:
                    eff_mono = cur_status
                    if cur_status == "COMPLETED" and not _job_allows_delivery_sync(j, require_completed=True)[0]:
                        eff_mono = "BLOCKED_OR_FAILED"
                    return {
                        "finalized": True,
                        "claim_released": False,
                        "worker_liveness": worker_liveness,
                        "effective_reason": eff_mono,
                        "already_terminal_job": dict(j),
                    }
                if is_cmux_write_completion and worker_liveness != "STOPPED":
                    # Invariant (#3): do NOT commit `COMPLETED` while writer claim cannot be released!
                    # Keep non-terminal `COMPLETING` so watch retries and `watch --all-active` always recovers it.
                    j["status"] = "COMPLETING"
                    j["claim_release_pending"] = True
                    if sid:
                        j["session_id"] = sid
                    if log_path and not j.get("stdout_jsonl"):
                        j["stdout_jsonl"] = str(log_path)
                    finalized = False
                    effective_reason = "COMPLETING"
                    break
                j.pop("claim_release_pending", None)
                wd_str = str(j.get("workdir") or "")
                locked_head = ""
                if reason == "COMPLETED" and j.get("mode", "write") == "write" and wd_str:
                    locked_head = str(j.get("delivery_commit_full") or "").strip()
                    if not locked_head:
                        ex_rec = _is_job_exit_recorded(j)
                        if isinstance(ex_rec, dict) and str(ex_rec.get("head_commit_full") or "").strip():
                            locked_head = str(ex_rec["head_commit_full"]).strip()
                        elif fallback_locked_head:
                            locked_head = fallback_locked_head
                # Invariant (#4): in a Git-backed run, NEVER mark a write job `COMPLETED` without a verifiable
                # `delivery_commit_full` (e.g., if another run took over the writer claim before HEAD capture)!
                if reason == "COMPLETED" and j.get("mode", "write") == "write" and is_git_term_run and not locked_head:
                    effective_reason = "BLOCKED_OR_FAILED"
                    j["status"] = "BLOCKED_OR_FAILED"
                    j["delivery_commit_unverified"] = True
                    j["failure_reason"] = "missing_verified_delivery_commit"
                    j["finished_at"] = j.get("finished_at") or now_iso()
                    if sid:
                        j["session_id"] = sid
                    if log_path and not j.get("stdout_jsonl"):
                        j["stdout_jsonl"] = str(log_path)
                    j["exit_code"] = exit_code if (exit_code is not None and exit_code != 0) else 1
                else:
                    j["status"] = reason
                    j["finished_at"] = j.get("finished_at") or now_iso()
                    if sid:
                        j["session_id"] = sid
                    if log_path and not j.get("stdout_jsonl"):
                        j["stdout_jsonl"] = str(log_path)
                    if exit_code is not None:
                        j["exit_code"] = exit_code
                    if reason == "COMPLETED":
                        # Invariant (#3): pin completion log offset & reply timestamp so re-watching or late inspect
                        # on a shared session log can NEVER absorb a subsequent job's turns!
                        if log_path is not None and not j.get("completed_log_offset"):
                            safe_lp = _safe_job_artifact_path(log_path)
                            if safe_lp is not None:
                                try:
                                    lp_size = int(os.stat(str(safe_lp)).st_size)
                                    later_off, _, _ = _job_log_upper_bounds(manifest, j, safe_lp)
                                    if later_off is not None and later_off > 0:
                                        lp_size = min(lp_size, later_off)
                                    if lp_size > 0:
                                        j["completed_log_path"] = str(safe_lp.resolve())
                                        j["completed_log_offset"] = lp_size
                                except OSError:
                                    pass
                        if isinstance(last_msg, dict) and last_msg.get("timestamp") and not j.get("completed_reply_ts"):
                            j["completed_reply_ts"] = str(last_msg["timestamp"])
                    if reason == "COMPLETED" and j.get("mode", "write") == "write":
                        # Invariant (#5/#7): if this completed job was a failover replacement AND its failover coordinator
                        # is DEAD (e.g. crashed mid-probe before committing `old_job`), reconcile `old_job` now!
                        # NEVER revoke a LIVE failover coordinator's `IN_PROGRESS` token or overwrite a monotonic final status!
                        parent_fo_id = str(j.get("failover_from") or "").strip()
                        if parent_fo_id:
                            for pj in manifest.get("jobs") or []:
                                if (
                                    isinstance(pj, dict)
                                    and pj.get("job_id") == parent_fo_id
                                    and str(pj.get("status") or "").upper() not in MONOTONIC_FINAL_JOB_STATUSES
                                ):
                                    fo_pid_p = int(pj.get("failover_pid") or 0)
                                    coord_alive = bool(
                                        pj.get("failover_state") == "IN_PROGRESS"
                                        and fo_pid_p > 0
                                        and is_pid_alive(fo_pid_p)
                                    )
                                    if not coord_alive:
                                        pj["status"] = "FAILOVER_SWITCHED"
                                        pj["failover_state"] = "DONE"
                                        pj["failover_token"] = ""
                                        pj["failover_pid"] = 0
                                        pj["replaced_by_job_id"] = job_id
                                        pj["finished_at"] = pj.get("finished_at") or now_iso()
                                    break
                        # Invariant (#9/#6): atomically advance delivery_generation when write job completes,
                        # UNLESS the run has already reached a terminal/blocked phase (e.g. DONE/ABORTED)!
                        if cur_status != "COMPLETED" and str(manifest.get("phase") or "") not in BLOCKED_DISPATCH_PHASES:
                            _bump_delivery_generation(manifest)
                        if locked_head and not j.get("delivery_commit_full"):
                            j["delivery_commit_full"] = locked_head
                # ONLY release writer claim and runtime credentials when worker is positively confirmed STOPPED!
                if worker_liveness == "STOPPED":
                    if j.get("raw_reply_file"):
                        raw_reply_to_clean = (
                            Path(str(j["raw_reply_file"])),
                            Path(str(j["last_msg_file"])) if j.get("last_msg_file") else None,
                        )
                    if j.get("mode", "write") == "write" and wd_str:
                        if effective_reason in ("COMPLETED", "PROCESS_EXITED_FAILED", "STOPPED") or (
                            effective_reason == "BLOCKED_OR_FAILED" and not keep_runtime
                        ):
                            release_wd = Path(wd_str)
                    if (
                        effective_reason in ("COMPLETED", "PROCESS_EXITED_FAILED", "BLOCKED_OR_FAILED", "STOPPED")
                        and not keep_runtime
                        and j.get("runtime_dir")
                    ):
                        rt_to_clean = str(j["runtime_dir"])
                break
        save_manifest(run_dir, manifest)
        render_dialogue(repo, run_dir)
    if raw_reply_to_clean is not None:
        _publish_redacted_reply_file(raw_reply_to_clean[0], raw_reply_to_clean[1])
    if release_wd is not None:
        _release_workdir_writer_claim(repo, release_wd, job_id=job_id)
    if rt_to_clean:
        pf.release_runtime_lease(rt_to_clean, job_id=job_id)
        cleaned = False
        try:
            pf.cleanup_runtime_dir(rt_to_clean)
            cleaned = not Path(rt_to_clean).exists()
        except (OSError, ValueError):
            cleaned = False
        if cleaned:
            with _manifest_lock(run_dir):
                m2 = load_manifest(run_dir)
                for j2 in m2.get("jobs") or []:
                    if isinstance(j2, dict) and j2.get("job_id") == job_id:
                        j2["runtime_dir"] = ""
                        break
                save_manifest(run_dir, m2)
    return {
        "finalized": finalized,
        "claim_released": release_wd is not None,
        "worker_liveness": worker_liveness,
        "effective_reason": effective_reason,
    }


def _emit_watch_result(
    *,
    reason: str,
    exit_code: int,
    harness: str,
    repo: Path,
    run_dir: Path | None,
    manifest: dict[str, Any],
    sid: str,
    elapsed_sec: float,
    synced: bool,
    commits_since_base: list[str],
    last_msg: dict[str, Any] | None = None,
    diagnostic: dict[str, Any] | None = None,
    as_json: bool = False,
    workdir: Path | None = None,
    job_id: str = "",
    failover_history: list[dict[str, Any]] | None = None,
    failover_exhausted: bool = False,
    checkpoint_file: str = "",
) -> int:
    """Format and print standardized watch exit payload."""
    refreshed = load_manifest(run_dir) if run_dir else manifest
    cmds = format_all_harness_commands(refreshed) if refreshed else {}
    dialogue_md = str(run_dir / DIALOGUE_FILE) if run_dir else ""
    safe_last_msg = pf.redact_secrets_in_obj(last_msg) if last_msg is not None else None
    safe_diag = pf.redact_secrets_in_obj(diagnostic) if diagnostic is not None else None
    payload: dict[str, Any] = {
        "ok": reason == "COMPLETED",
        "reason": reason,
        "harness": harness,
        "repo": str(repo),
        "workdir": str(workdir or repo),
        "run_id": refreshed.get("run_id") or "",
        "job_id": job_id,
        "session_id": sid,
        "elapsed_sec": round(elapsed_sec, 2),
        "synced_to_ledger": synced,
        "git_head": git_head_short(workdir or repo),
        "git_status_short": git_status_short(workdir or repo),
        "commits_since_base": commits_since_base,
        "last_assistant_message": safe_last_msg,
        "dialogue_md": dialogue_md,
        "commands": cmds,
    }
    if safe_diag:
        payload["diagnostic"] = safe_diag
    if failover_history:
        payload["failover_history"] = failover_history
    if failover_exhausted:
        payload["failover_exhausted"] = True
    if checkpoint_file:
        payload["checkpoint_file"] = checkpoint_file
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        preview = ""
        if safe_last_msg and safe_last_msg.get("text"):
            preview = str(safe_last_msg["text"]).splitlines()[0][:120]
        print(f"[watch:{reason}] harness={harness} job={job_id or '-'} sid={sid or '-'} elapsed={payload['elapsed_sec']}s {preview}".strip())
    return exit_code


class _WatchTarget:
    """Per-job state tracker supporting both single-job and parallel wave monitoring."""

    def __init__(
        self,
        *,
        repo: Path,
        workdir: Path,
        harness: str,
        sid: str,
        bg_id: str,
        tracked_pid: int,
        effective_since: float,
        job_meta: dict[str, Any] | None,
        settle_sec: float,
        stall_timeout: int,
        overall_deadline: float | None = None,
        manifest: dict[str, Any] | None = None,
        run_dir: Path | None = None,
    ) -> None:
        self.repo = repo
        self.workdir = workdir
        self.harness = harness
        self.sid = sid
        self.bg_id = bg_id
        self.job_id = str(job_meta.get("job_id") or "") if job_meta else ""
        self.model = str(job_meta.get("model") or "") if job_meta else ""
        self.tracked_pid = tracked_pid
        self.ever_saw_pid_alive = is_pid_alive(tracked_pid) if tracked_pid else False
        self.effective_since = effective_since
        self.job_meta = job_meta
        self.manifest = manifest
        self.run_dir = run_dir
        self.baseline_log_path = str(job_meta.get("baseline_log_path") or "") if job_meta else ""
        self.baseline_log_offset = int(job_meta.get("baseline_log_offset") or 0) if job_meta else 0
        self.settle_sec = settle_sec
        self.stall_timeout = stall_timeout
        self.overall_deadline = overall_deadline

        self.start_mono = time.monotonic()
        self.last_activity_mono = self.start_mono
        self.last_git_check_mono = 0.0
        self.last_size = -1
        self.last_event_ts = ""
        self.last_git_sig = (perf_mod.fast_git_head_short(workdir, fallback_fn=git_head_short), tuple(git_status_short(workdir)))
        self._stdout_cursor: perf_mod.IncrementalFileCursor | None = (
            perf_mod.IncrementalFileCursor(Path(str(job_meta["stdout_jsonl"])))
            if (job_meta and job_meta.get("stdout_jsonl"))
            else None
        )
        self.terminal: dict[str, Any] | None = None

    def _clamped_wait(self, requested: float) -> float:
        """Bound settle/grace sleep by remaining overall_deadline so watch never overshoots timeout."""
        val = max(float(requested), 0.0)
        if self.overall_deadline is None:
            return val
        rem = max(self.overall_deadline - time.monotonic(), 0.0)
        return min(val, rem)

    def _log_min_offset(self, path: Path | None) -> int:
        if not path or self.baseline_log_offset <= 0 or not self.baseline_log_path:
            return 0
        try:
            if str(path.resolve()) == str(Path(self.baseline_log_path).resolve()):
                return self.baseline_log_offset
        except OSError:
            pass
        return 0

    def _log_upper_bounds(self, path: Path | None) -> tuple[int | None, float, float]:
        return _job_log_upper_bounds(self.manifest, self.job_meta, path)

    def _extract_job_completion_msg(self, log_path: Path | None) -> tuple[str, Path | None, dict[str, Any] | None]:
        cur_sid = self.sid
        chosen_path = log_path
        if self.harness == "codex":
            u_off, u_incl, u_excl = self._log_upper_bounds(chosen_path)
            info = (
                parse_codex_rollout_tail(
                    chosen_path,
                    5,
                    min_offset=self._log_min_offset(chosen_path),
                    max_offset=u_off,
                    max_ts_incl=u_incl,
                    max_ts_excl=u_excl,
                )
                if (chosen_path and chosen_path.exists())
                else None
            )
            if not info:
                info = _synthesize_codex_rollout_from_job(self.job_meta, cur_sid, self.effective_since)
                if info and info.get("rollout_path"):
                    chosen_path = Path(info["rollout_path"])
            if info and info.get("session_id"):
                cur_sid = str(info["session_id"])
            last_msg = info.get("last_assistant_message") if info else None
            if (not last_msg or not last_msg.get("text")) and self.job_meta and self.job_meta.get("stdout_jsonl"):
                jl_cx = Path(str(self.job_meta["stdout_jsonl"]))
                lm_cx = Path(str(self.job_meta["last_msg_file"])) if self.job_meta.get("last_msg_file") else None
                ok_jl, jl_txt = _safe_read_job_artifact_text(jl_cx)
                if ok_jl and (jl_txt or (lm_cx and lm_cx.exists())):
                    txt, found_sid = extract_reply_and_session("codex", jl_txt, reply_file=lm_cx)
                    if found_sid and not cur_sid:
                        cur_sid = found_sid
                    if txt:
                        last_msg = {
                            "role": "codex",
                            "timestamp": _stable_artifact_reply_ts(self.job_meta, jl_cx),
                            "text": txt,
                        }
            return cur_sid, chosen_path, last_msg
        if self.harness == "claude":
            u_off, u_incl, u_excl = self._log_upper_bounds(chosen_path)
            info = (
                parse_cc_jsonl_tail(
                    chosen_path,
                    5,
                    min_offset=self._log_min_offset(chosen_path),
                    max_offset=u_off,
                    max_ts_incl=u_incl,
                    max_ts_excl=u_excl,
                )
                if (chosen_path and chosen_path.exists())
                else None
            )
            if info and info.get("last_assistant_message"):
                return cur_sid, chosen_path, info["last_assistant_message"]
        if self.job_meta and self.job_meta.get("stdout_jsonl"):
            jl = Path(str(self.job_meta["stdout_jsonl"]))
            lm_p = Path(str(self.job_meta["last_msg_file"])) if self.job_meta.get("last_msg_file") else None
            ok_jl, jl_txt = _safe_read_job_artifact_text(jl)
            if ok_jl:
                txt, found_sid = extract_reply_and_session(
                    self.harness,
                    jl_txt,
                    reply_file=lm_p,
                )
                if found_sid and not cur_sid:
                    cur_sid = found_sid
                if txt:
                    return cur_sid, jl, {
                        "role": self.harness,
                        "timestamp": _stable_artifact_reply_ts(self.job_meta, jl, lm_p),
                        "text": txt,
                    }
        return cur_sid, chosen_path, None

    def _wait_for_exit_file(self, max_wait: float) -> dict[str, Any] | None:
        if not self.job_meta or not self.job_meta.get("exit_file"):
            return None
        bounded = self._clamped_wait(max_wait)
        deadline = time.monotonic() + bounded
        ex_p = Path(str(self.job_meta["exit_file"]))
        watch_paths = [ex_p.parent]
        watch_pids = [p for p in (int(self.job_meta.get("wrapper_pid") or 0), self.tracked_pid) if p > 0]
        with perf_mod.KQueueWaiter() as waiter:
            while True:
                ex = _is_job_exit_recorded(self.job_meta)
                if ex is not None:
                    return ex
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                waiter.wait(
                    min(rem, 0.25),
                    paths=watch_paths,
                    pids=watch_pids,
                    post_subscribe_ready_fn=lambda: _is_job_exit_recorded(self.job_meta) is not None,
                )

    def _terminal_from_exit_file(
        self,
        ex: dict[str, Any],
        log_path: Path | None,
        *,
        already_settled: bool = False,
    ) -> dict[str, Any]:
        rc = int(ex.get("exit_code", 1))
        clean_ok = _exit_data_is_clean_completed(ex)
        pre_msg: dict[str, Any] | None = None
        if clean_ok and not already_settled and ex.get("group_stopped") is True:
            # Fast path: supervised wrapper flushes stdout_jsonl & reply_file BEFORE atomically replacing
            # exit_file. If the completion message is already cleanly present, skip the blind settle sleep!
            p_sid, p_lp, p_msg = self._extract_job_completion_msg(log_path)
            if p_msg is not None:
                self.sid = p_sid
                log_path = p_lp
                pre_msg = p_msg
                already_settled = True
        if self.settle_sec > 0 and clean_ok and not already_settled:
            wait_s = self._clamped_wait(min(self.settle_sec, 0.5))
            if wait_s > 0:
                time.sleep(wait_s)
            d_sid, ref_path, _ = _discover_fresh_log(
                self.harness, self.workdir, self.sid, self.effective_since, latest_job=self.job_meta, bg_id=self.bg_id
            )
            if d_sid:
                self.sid = d_sid
            if ref_path:
                log_path = ref_path
        if clean_ok:
            if pre_msg is not None:
                final_msg = pre_msg
            else:
                self.sid, log_path, final_msg = self._extract_job_completion_msg(log_path)
            self.terminal = {
                "reason": "COMPLETED",
                "exit_code": 0,
                "proc_exit_code": 0,
                "sid": self.sid,
                "log_path": log_path,
                "last_msg": final_msg,
                "diagnostic": None,
            }
            return self.terminal
        term_reason = _exit_data_status(ex)
        self.terminal = {
            "reason": term_reason,
            "exit_code": 124 if term_reason == "TIMEOUT" else 1,
            "proc_exit_code": rc,
            "sid": self.sid,
            "log_path": log_path,
            "last_msg": None,
            "diagnostic": {
                "exit_code": rc,
                "outcome": ex.get("outcome") or "",
                "group_stopped": ex.get("group_stopped", True),
                "error": pf.redact_secret_like_strings(str(ex.get("error") or "")),
                "stdout_tail": pf.redact_secret_like_strings(_read_job_stdout_tail(self.job_meta)),
            },
        }
        return self.terminal

    def _refresh_starting_job_from_manifest(self) -> None:
        """Refresh a STARTING or handle-less job snapshot from live manifest (R31 #1).

        When `watch --all-active` or `watch --job-id` attaches while a `claude_bg` or wrapper job is still
        `STARTING`, `_commit_started_job` later writes `session_id`, `bg_id`, `pid`, `exit_file`, and `RUNNING`.
        Refreshing avoids stalling/timing out on a stale initial snapshot!
        """
        if self.run_dir is None or not self.job_id or self.job_meta is None:
            return
        cur_st = str(self.job_meta.get("status") or "").strip().upper()
        needs_refresh = (
            cur_st == "STARTING"
            or (not self.sid and not self.bg_id and cur_st not in MONOTONIC_FINAL_JOB_STATUSES)
        )
        if not needs_refresh:
            return
        try:
            fresh_m = load_manifest(self.run_dir)
        except (OSError, ValueError):
            return
        fresh_j = _find_job_in_manifest(fresh_m, self.job_id)
        if not isinstance(fresh_j, dict):
            return
        self.manifest = fresh_m
        self.job_meta = fresh_j
        new_st = str(fresh_j.get("status") or "").strip().upper()
        if not self.model and str(fresh_j.get("model") or "").strip():
            self.model = str(fresh_j["model"]).strip()
        if not self.sid and str(fresh_j.get("session_id") or "").strip():
            self.sid = str(fresh_j["session_id"]).strip()
        vbg = _verified_claude_bg_id(fresh_j)
        if not self.bg_id and vbg:
            self.bg_id = vbg
        if not self.tracked_pid and int(fresh_j.get("pid") or 0) > 0:
            self.tracked_pid = int(fresh_j["pid"])
            if is_pid_alive(self.tracked_pid):
                self.ever_saw_pid_alive = True
        if str(fresh_j.get("baseline_log_path") or "").strip() and (
            not self.baseline_log_path or int(fresh_j.get("baseline_log_offset") or 0) > self.baseline_log_offset
        ):
            self.baseline_log_path = str(fresh_j["baseline_log_path"]).strip()
            self.baseline_log_offset = int(fresh_j.get("baseline_log_offset") or 0)
        if fresh_j.get("dispatch_ts"):
            dts = float(fresh_j["dispatch_ts"])
            if self.effective_since <= 0:
                self.effective_since = dts
            elif cur_st == "STARTING" and (
                str(fresh_j.get("backend") or "").strip().lower() == "cmux"
                or int(fresh_j.get("baseline_log_offset") or 0) > 0
                or fresh_j.get("session_id")
                or fresh_j.get("resumed_from_job_id")
                or fresh_j.get("failover_from")
            ):
                self.effective_since = max(self.effective_since, dts)
        if cur_st == "STARTING" and new_st != "STARTING":
            self.last_activity_mono = time.monotonic()

    def poll_once(self) -> dict[str, Any] | None:
        if self.terminal is not None:
            return self.terminal

        self._refresh_starting_job_from_manifest()

        # Invariant (#2/#3): if the watched job ALREADY reached a monotonic final state in manifest,
        # short-circuit directly to its pinned state instead of polling a shared session log for newer turns!
        if self.job_meta:
            jm_st = str(self.job_meta.get("status") or "").strip().upper()
            if jm_st == "STARTING":
                # R32 #1: If a supervised wrapper was spawned and finished writing its dedicated atomic
                # `exit_file` before the launcher wrote `RUNNING` (e.g. launcher killed mid-commit),
                # honor this job's OWN `exit_file` + dedicated artifacts immediately so its delivery is never lost!
                ex_start = _is_job_exit_recorded(self.job_meta)
                if ex_start is not None:
                    own_jl = _safe_job_artifact_path(self.job_meta.get("stdout_jsonl"))
                    return self._terminal_from_exit_file(ex_start, own_jl, already_settled=True)
                # Track activity on this job's OWN stdout_jsonl (if present) so an orphaned live wrapper
                # still streaming output before exit_file does not falsely stall while `STARTING`.
                now_s = time.monotonic()
                own_jl = _safe_job_artifact_path(self.job_meta.get("stdout_jsonl"))
                if own_jl is not None and own_jl.exists():
                    try:
                        st_jl = own_jl.stat()
                        jl_sz = int(st_jl.st_size)
                        jl_ts = str(st_jl.st_mtime_ns)
                        if jl_sz != self.last_size or jl_ts != self.last_event_ts:
                            self.last_size = jl_sz
                            self.last_event_ts = jl_ts
                            self.last_activity_mono = now_s
                    except OSError:
                        pass
                # Still launching: do NOT bind unrelated workdir logs or complete prematurely; wait until promoted or stalled!
                if self.stall_timeout > 0 and (now_s - self.last_activity_mono) >= int(self.stall_timeout):
                    self.terminal = {
                        "reason": "STALLED",
                        "exit_code": 2,
                        "proc_exit_code": None,
                        "sid": self.sid,
                        "log_path": own_jl,
                        "last_msg": None,
                        "diagnostic": {
                            "idle_sec": round(now_s - self.last_activity_mono, 1),
                            "status": "STARTING",
                        },
                    }
                    return self.terminal
                return None
            if jm_st in MONOTONIC_FINAL_JOB_STATUSES:
                if jm_st != "COMPLETED":
                    self.terminal = {
                        "reason": jm_st,
                        "exit_code": 1,
                        "proc_exit_code": self.job_meta.get("exit_code"),
                        "sid": self.sid,
                        "log_path": _safe_job_artifact_path(self.job_meta.get("stdout_jsonl")),
                        "last_msg": None,
                        "diagnostic": {"reason": "job_already_terminal", "status": jm_st},
                    }
                    return self.terminal
                # Already COMPLETED: supervised jobs still require a clean exit_file!
                if str(self.job_meta.get("exit_file") or "").strip():
                    ex_pin = _is_job_exit_recorded(self.job_meta)
                    if ex_pin is None or not _exit_data_is_clean_completed(ex_pin):
                        self.terminal = {
                            "reason": "BLOCKED_OR_FAILED",
                            "exit_code": 1,
                            "proc_exit_code": int(ex_pin.get("exit_code", 1)) if isinstance(ex_pin, dict) else None,
                            "sid": self.sid,
                            "log_path": _safe_job_artifact_path(self.job_meta.get("stdout_jsonl")),
                            "last_msg": None,
                            "diagnostic": {"reason": "supervised_exit_file_missing_or_unclean"},
                        }
                        return self.terminal
                pinned_lp = _safe_job_artifact_path(self.job_meta.get("completed_log_path")) or _safe_job_artifact_path(self.job_meta.get("stdout_jsonl"))
                if pinned_lp is None and self.sid:
                    if self.harness == "claude":
                        pinned_lp = _safe_job_artifact_path(find_cc_jsonl(self.workdir, self.sid))
                    elif self.harness == "codex":
                        pinned_lp = _safe_job_artifact_path(find_codex_rollout(self.workdir, self.sid))
                self.sid, pinned_lp, pinned_msg = self._extract_job_completion_msg(pinned_lp)
                if pinned_msg and self.effective_since > 0:
                    p_ts_raw = str(pinned_msg.get("timestamp") or "").strip()
                    p_ep = parse_iso_epoch(p_ts_raw)
                    p_ceil = (p_ep + 0.999999) if (p_ep > 0 and "." not in p_ts_raw) else p_ep
                    if p_ep > 0 and p_ceil + 1e-3 < self.effective_since:
                        pinned_msg = None
                self.terminal = {
                    "reason": "COMPLETED",
                    "exit_code": 0,
                    "proc_exit_code": 0,
                    "sid": self.sid,
                    "log_path": pinned_lp,
                    "last_msg": pinned_msg,
                    "diagnostic": None,
                }
                return self.terminal

        discovered_sid, log_path, agent_entry = _discover_fresh_log(
            self.harness,
            self.workdir,
            self.sid,
            self.effective_since,
            latest_job=self.job_meta,
            bg_id=self.bg_id,
        )
        if discovered_sid:
            self.sid = discovered_sid

        # Signal 0: Atomic tmux runner exit_file (authoritative for codex/agy/sync workers)
        ex = _is_job_exit_recorded(self.job_meta) if self.job_meta else None
        if ex is not None:
            return self._terminal_from_exit_file(ex, log_path)

        pid_alive = is_pid_alive(self.tracked_pid) if self.tracked_pid else False
        if pid_alive:
            self.ever_saw_pid_alive = True

        now_mono = time.monotonic()
        cur_size = -1
        cur_event_ts = ""

        is_supervised_job = bool(self.job_meta and str(self.job_meta.get("exit_file") or "").strip())
        wrapper_pid_cur = int((self.job_meta or {}).get("wrapper_pid") or 0)

        if self.harness == "codex":
            u_off_cx, u_incl_cx, u_excl_cx = self._log_upper_bounds(log_path)
            rollout_info = (
                parse_codex_rollout_tail(
                    log_path,
                    5,
                    min_offset=self._log_min_offset(log_path),
                    max_offset=u_off_cx,
                    max_ts_incl=u_incl_cx,
                    max_ts_excl=u_excl_cx,
                )
                if (log_path and log_path.exists())
                else None
            )
            if rollout_info:
                if rollout_info.get("session_id"):
                    self.sid = str(rollout_info["session_id"])
                cur_size = int(rollout_info.get("file_size_bytes") or -1)
                cur_event_ts = str(rollout_info.get("last_event_ts") or "")
                last_msg = rollout_info.get("last_assistant_message")
                msg_epoch = parse_iso_epoch(last_msg.get("timestamp")) if last_msg else 0.0
                evt_epoch = parse_iso_epoch(cur_event_ts)
                tc_epoch = parse_iso_epoch(rollout_info.get("task_complete_ts"))

                if rollout_info.get("has_aborted") and not rollout_info.get("has_task_complete") and evt_epoch >= self.effective_since:
                    self.terminal = {
                        "reason": "BLOCKED_OR_FAILED",
                        "exit_code": 1,
                        "proc_exit_code": None,
                        "sid": self.sid,
                        "log_path": log_path,
                        "last_msg": last_msg,
                        "diagnostic": {"rollout": rollout_info},
                    }
                    return self.terminal

                if rollout_info.get("has_task_complete") and tc_epoch >= self.effective_since and not pid_alive:
                    ex = self._wait_for_exit_file(min(max(self.settle_sec, 1.5), 2.0))
                    if ex is not None:
                        return self._terminal_from_exit_file(ex, log_path, already_settled=True)
                    if is_supervised_job:
                        # Invariant (#3): supervised wrapper jobs MUST NOT bypass missing/failed supervisor
                        # `exit_file` (e.g. ENOSPC during stdout or exit_file write) via native rollout!
                        if wrapper_pid_cur > 0 and is_pid_alive(wrapper_pid_cur):
                            return None
                        self.terminal = {
                            "reason": "PROCESS_EXITED_FAILED",
                            "exit_code": 1,
                            "proc_exit_code": None,
                            "sid": self.sid,
                            "log_path": log_path,
                            "last_msg": None,
                            "diagnostic": {
                                "reason": "supervised_wrapper_missing_exit_file",
                                "pid": self.tracked_pid,
                                "stdout_tail": _read_job_stdout_tail(self.job_meta),
                            },
                        }
                        return self.terminal
                    wait_s = self._clamped_wait(self.settle_sec)
                    if wait_s > 0:
                        time.sleep(wait_s)
                    refreshed_path = (find_codex_rollout(self.workdir, self.sid) if self.sid else None) or log_path
                    ru_off, ru_incl, ru_excl = self._log_upper_bounds(refreshed_path)
                    refreshed_info = (
                        parse_codex_rollout_tail(
                            refreshed_path,
                            5,
                            min_offset=self._log_min_offset(refreshed_path),
                            max_offset=ru_off,
                            max_ts_incl=ru_incl,
                            max_ts_excl=ru_excl,
                        )
                        if (refreshed_path and refreshed_path.exists())
                        else rollout_info
                    )
                    final_msg = refreshed_info.get("last_assistant_message") or last_msg
                    self.terminal = {
                        "reason": "COMPLETED",
                        "exit_code": 0,
                        "proc_exit_code": 0,
                        "sid": self.sid,
                        "log_path": refreshed_path,
                        "last_msg": final_msg,
                        "diagnostic": None,
                    }
                    return self.terminal

            if self.tracked_pid and not pid_alive and (
                self.ever_saw_pid_alive or (self.job_meta and self.job_meta.get("stdout_jsonl") and not self.job_meta.get("attach_bg_id"))
            ):
                if is_supervised_job:
                    ex = self._wait_for_exit_file(min(max(self.settle_sec, 1.5), 2.5))
                    if ex is not None:
                        return self._terminal_from_exit_file(ex, log_path, already_settled=True)
                    if wrapper_pid_cur > 0 and is_pid_alive(wrapper_pid_cur):
                        return None
                    self.terminal = {
                        "reason": "PROCESS_EXITED_FAILED",
                        "exit_code": 1,
                        "proc_exit_code": None,
                        "sid": self.sid,
                        "log_path": log_path,
                        "last_msg": None,
                        "diagnostic": {
                            "reason": "supervised_wrapper_missing_exit_file",
                            "pid": self.tracked_pid,
                            "stdout_tail": _read_job_stdout_tail(self.job_meta),
                        },
                    }
                    return self.terminal
                flush_wait = self._clamped_wait(min(max(self.settle_sec, 0.5), 2.0))
                if flush_wait > 0:
                    time.sleep(flush_wait)
                _, flush_path, _ = _discover_fresh_log("codex", self.workdir, self.sid, self.effective_since, latest_job=self.job_meta)
                flush_path = flush_path or log_path
                fu_off, fu_incl, fu_excl = self._log_upper_bounds(flush_path)
                flush_info = (
                    parse_codex_rollout_tail(
                        flush_path,
                        5,
                        min_offset=self._log_min_offset(flush_path),
                        max_offset=fu_off,
                        max_ts_incl=fu_incl,
                        max_ts_excl=fu_excl,
                    )
                    if (flush_path and flush_path.exists())
                    else None
                )
                if not flush_info:
                    flush_info = _synthesize_codex_rollout_from_job(self.job_meta, self.sid, self.effective_since)
                    if flush_info and flush_info.get("rollout_path"):
                        flush_path = Path(flush_info["rollout_path"])
                if flush_info:
                    f_msg = flush_info.get("last_assistant_message")
                    f_tc_ep = parse_iso_epoch(flush_info.get("task_complete_ts"))
                    f_msg_ep = parse_iso_epoch(f_msg.get("timestamp")) if f_msg else 0.0
                    if flush_info.get("has_task_complete") and max(f_tc_ep, f_msg_ep) >= self.effective_since:
                        self.terminal = {
                            "reason": "COMPLETED",
                            "exit_code": 0,
                            "proc_exit_code": 0,
                            "sid": self.sid,
                            "log_path": flush_path,
                            "last_msg": f_msg,
                            "diagnostic": None,
                        }
                        return self.terminal
                self.terminal = {
                    "reason": "PROCESS_EXITED_FAILED",
                    "exit_code": 1,
                    "proc_exit_code": None,
                    "sid": self.sid,
                    "log_path": flush_path,
                    "last_msg": None,
                    "diagnostic": {"pid": self.tracked_pid, "stdout_tail": _read_job_stdout_tail(self.job_meta)},
                }
                return self.terminal

        elif self.harness == "claude":
            # Invariant (#2): NEVER attribute a shared session's reply or mark COMPLETED/cc_delivery for an
            # unverified `claude_bg` dispatch that has no confirmed fresh `bg_id`!
            jm_be = str((self.job_meta or {}).get("backend") or "").strip().lower()
            if (
                self.job_meta
                and jm_be != "cmux"
                and bool(self.job_meta.get("launch_identity_unverified"))
                and not self.bg_id
            ):
                self.terminal = {
                    "reason": "BLOCKED_OR_FAILED",
                    "exit_code": 1,
                    "proc_exit_code": None,
                    "sid": self.sid,
                    "log_path": log_path,
                    "last_msg": None,
                    "diagnostic": {
                        "reason": "unverified_claude_bg_launch_identity",
                        "detail": "unverified claude_bg launch without confirmed bg_id; refusing to attribute shared session reply or mark COMPLETED",
                    },
                }
                return self.terminal
            u_off_cc, u_incl_cc, u_excl_cc = self._log_upper_bounds(log_path)
            jsonl_info = (
                parse_cc_jsonl_tail(
                    log_path,
                    5,
                    min_offset=self._log_min_offset(log_path),
                    max_offset=u_off_cc,
                    max_ts_incl=u_incl_cc,
                    max_ts_excl=u_excl_cc,
                )
                if (log_path and log_path.exists())
                else None
            )
            if jsonl_info:
                cur_size = int(jsonl_info.get("file_size_bytes") or -1)
                cur_event_ts = str(jsonl_info.get("last_record_ts") or "")
            last_msg = jsonl_info.get("last_assistant_message") if jsonl_info else None
            msg_epoch = parse_iso_epoch(last_msg.get("timestamp")) if last_msg else 0.0
            rec_epoch = parse_iso_epoch(jsonl_info.get("last_record_ts")) if jsonl_info else 0.0
            agent_busy = bool(agent_entry and (agent_entry.get("status") == "busy" or agent_entry.get("state") == "running"))

            if agent_entry and agent_entry.get("state") in ("blocked", "failed"):
                self.terminal = {
                    "reason": "BLOCKED_OR_FAILED",
                    "exit_code": 1,
                    "proc_exit_code": None,
                    "sid": self.sid,
                    "log_path": log_path,
                    "last_msg": last_msg,
                    "diagnostic": {"agent_entry": agent_entry},
                }
                return self.terminal
            if jsonl_info and jsonl_info.get("has_stop_failure") and rec_epoch >= self.effective_since:
                self.terminal = {
                    "reason": "BLOCKED_OR_FAILED",
                    "exit_code": 1,
                    "proc_exit_code": None,
                    "sid": self.sid,
                    "log_path": log_path,
                    "last_msg": last_msg,
                    "diagnostic": {"jsonl": jsonl_info},
                }
                return self.terminal

            # Freshness invariant: require the assistant message ITSELF to be newer than effective_since
            # (never allow a newly written user prompt record's timestamp to validate an older assistant turn!)
            if (
                jsonl_info
                and jsonl_info.get("last_stop_reason") == "end_turn"
                and last_msg
                and msg_epoch >= self.effective_since
                and not agent_busy
                and not pid_alive
            ):
                ex = self._wait_for_exit_file(min(max(self.settle_sec, 1.5), 2.0))
                if ex is not None:
                    return self._terminal_from_exit_file(ex, log_path, already_settled=True)
                if is_supervised_job:
                    if wrapper_pid_cur > 0 and is_pid_alive(wrapper_pid_cur):
                        return None
                    self.terminal = {
                        "reason": "PROCESS_EXITED_FAILED",
                        "exit_code": 1,
                        "proc_exit_code": None,
                        "sid": self.sid,
                        "log_path": log_path,
                        "last_msg": None,
                        "diagnostic": {
                            "reason": "supervised_wrapper_missing_exit_file",
                            "pid": self.tracked_pid,
                            "stdout_tail": _read_job_stdout_tail(self.job_meta),
                        },
                    }
                    return self.terminal
                wait_s = self._clamped_wait(self.settle_sec)
                if wait_s > 0:
                    time.sleep(wait_s)
                re_agents = query_claude_agents(self.workdir)
                re_entry, _ = select_repo_agent(re_agents, self.sid or None)
                re_busy = bool(re_entry and (re_entry.get("status") == "busy" or re_entry.get("state") == "running"))
                re_path = (find_cc_jsonl(self.workdir, self.sid) if self.sid else None) or log_path
                reu_off, reu_incl, reu_excl = self._log_upper_bounds(re_path)
                re_info = (
                    parse_cc_jsonl_tail(
                        re_path,
                        5,
                        min_offset=self._log_min_offset(re_path),
                        max_offset=reu_off,
                        max_ts_incl=reu_incl,
                        max_ts_excl=reu_excl,
                    )
                    if (re_path and re_path.exists())
                    else jsonl_info
                )
                re_msg = re_info.get("last_assistant_message") if re_info else last_msg
                re_msg_ep = parse_iso_epoch(re_msg.get("timestamp")) if re_msg else 0.0
                if not re_busy and re_info.get("last_stop_reason") != "tool_use" and re_msg and re_msg_ep >= self.effective_since:
                    self.terminal = {
                        "reason": "COMPLETED",
                        "exit_code": 0,
                        "proc_exit_code": 0,
                        "sid": self.sid,
                        "log_path": re_path,
                        "last_msg": re_msg,
                        "diagnostic": None,
                    }
                    return self.terminal

            if self.tracked_pid and not pid_alive and (
                self.ever_saw_pid_alive or (self.job_meta and self.job_meta.get("stdout_jsonl") and not self.job_meta.get("attach_bg_id"))
            ):
                if is_supervised_job:
                    ex = self._wait_for_exit_file(min(max(self.settle_sec, 1.5), 2.5))
                    if ex is not None:
                        return self._terminal_from_exit_file(ex, log_path, already_settled=True)
                    if wrapper_pid_cur > 0 and is_pid_alive(wrapper_pid_cur):
                        return None
                    self.terminal = {
                        "reason": "PROCESS_EXITED_FAILED",
                        "exit_code": 1,
                        "proc_exit_code": None,
                        "sid": self.sid,
                        "log_path": log_path,
                        "last_msg": None,
                        "diagnostic": {
                            "reason": "supervised_wrapper_missing_exit_file",
                            "pid": self.tracked_pid,
                            "stdout_tail": _read_job_stdout_tail(self.job_meta),
                        },
                    }
                    return self.terminal
                flush_wait = self._clamped_wait(min(max(self.settle_sec, 0.5), 2.0))
                if flush_wait > 0:
                    time.sleep(flush_wait)
                f_sid, flush_path, _ = _discover_fresh_log("claude", self.workdir, self.sid, self.effective_since, latest_job=self.job_meta, bg_id=self.bg_id)
                if f_sid:
                    self.sid = f_sid
                flush_path = flush_path or log_path
                fcu_off, fcu_incl, fcu_excl = self._log_upper_bounds(flush_path)
                flush_info = (
                    parse_cc_jsonl_tail(
                        flush_path,
                        5,
                        min_offset=self._log_min_offset(flush_path),
                        max_offset=fcu_off,
                        max_ts_incl=fcu_incl,
                        max_ts_excl=fcu_excl,
                    )
                    if (flush_path and flush_path.exists())
                    else None
                )
                f_msg = flush_info.get("last_assistant_message") if flush_info else None
                f_msg_ep = parse_iso_epoch(f_msg.get("timestamp")) if f_msg else 0.0
                if flush_info and f_msg and f_msg_ep >= self.effective_since and not flush_info.get("has_stop_failure"):
                    self.terminal = {
                        "reason": "COMPLETED",
                        "exit_code": 0,
                        "proc_exit_code": 0,
                        "sid": self.sid,
                        "log_path": flush_path,
                        "last_msg": f_msg,
                        "diagnostic": None,
                    }
                    return self.terminal
                self.terminal = {
                    "reason": "PROCESS_EXITED_FAILED",
                    "exit_code": 1,
                    "proc_exit_code": None,
                    "sid": self.sid,
                    "log_path": flush_path,
                    "last_msg": None,
                    "diagnostic": {"pid": self.tracked_pid, "jsonl": flush_info, "stdout_tail": _read_job_stdout_tail(self.job_meta)},
                }
                return self.terminal

        else:  # agy or extended/ACP harness
            if self._stdout_cursor is not None:
                new_lines = self._stdout_cursor.read_new_lines()
                if new_lines:
                    cur_size = self._stdout_cursor.offset
                    cur_event_ts = f"inc:{cur_size}:{len(new_lines)}"
            if log_path and log_path.exists():
                try:
                    st = log_path.stat()
                    cur_size = max(cur_size, int(st.st_size))
                    if not cur_event_ts:
                        cur_event_ts = str(st.st_mtime)
                except OSError:
                    pass
            if self.tracked_pid and not pid_alive and (
                self.ever_saw_pid_alive or (self.job_meta and self.job_meta.get("stdout_jsonl") and not self.job_meta.get("attach_bg_id"))
            ):
                if self.job_meta and self.job_meta.get("exit_file"):
                    ex = self._wait_for_exit_file(min(max(self.settle_sec, 1.5), 2.5))
                    if ex is not None:
                        return self._terminal_from_exit_file(ex, log_path, already_settled=True)
                self.terminal = {
                    "reason": "PROCESS_EXITED_FAILED",
                    "exit_code": 1,
                    "proc_exit_code": None,
                    "sid": self.sid,
                    "log_path": log_path,
                    "last_msg": None,
                    "diagnostic": {"pid": self.tracked_pid, "stdout_tail": _read_job_stdout_tail(self.job_meta)},
                }
                return self.terminal

        # Activity trackers
        activity_detected = False
        if cur_size != self.last_size or cur_event_ts != self.last_event_ts:
            self.last_size = cur_size
            self.last_event_ts = cur_event_ts
            activity_detected = True
        if now_mono - self.last_git_check_mono >= 1.0:
            self.last_git_check_mono = now_mono
            cur_git_sig = (perf_mod.fast_git_head_short(self.workdir, fallback_fn=git_head_short), tuple(git_status_short(self.workdir)))
            if cur_git_sig != self.last_git_sig:
                self.last_git_sig = cur_git_sig
                activity_detected = True
        if self.tracked_pid and pid_alive and _has_active_child_process(self.tracked_pid):
            activity_detected = True
        if activity_detected:
            self.last_activity_mono = now_mono

        if self.stall_timeout > 0 and (now_mono - self.last_activity_mono) >= int(self.stall_timeout):
            self.terminal = {
                "reason": "STALLED",
                "exit_code": 2,
                "proc_exit_code": None,
                "sid": self.sid,
                "log_path": log_path,
                "last_msg": None,
                "diagnostic": {
                    "idle_sec": round(now_mono - self.last_activity_mono, 1),
                    "pid": self.tracked_pid,
                    "pid_alive": pid_alive,
                    "last_event_ts": self.last_event_ts,
                },
            }
            return self.terminal
        return None


def _build_tracker_from_job(
    repo: Path,
    manifest: dict[str, Any],
    job: dict[str, Any],
    args: argparse.Namespace,
    *,
    overall_deadline: float | None = None,
    from_failover: bool = False,
    run_dir: Path | None = None,
) -> _WatchTarget:
    job_h = str(job.get("harness") or "").strip().lower()
    if from_failover:
        harness = job_h
        workdir = Path(str(job.get("workdir") or repo)).resolve()
        sid = str(job.get("session_id") or "").strip()
        tracked_pid = int(job.get("pid") or 0)
    else:
        arg_h = str(getattr(args, "harness", "") or "").strip().lower()
        if arg_h and job_h and arg_h != job_h:
            raise ValueError(f"Conflicting --job-id ({job.get('job_id')}: harness={job_h}) and --harness ({arg_h})")
        harness = arg_h or job_h
        job_wd_raw = str(job.get("workdir") or "").strip()
        arg_wd_raw = str(getattr(args, "workdir", "") or "").strip()
        if arg_wd_raw and job_wd_raw:
            arg_wd_res = Path(arg_wd_raw).resolve()
            job_wd_res = Path(job_wd_raw).resolve()
            if not _same_physical_dir(arg_wd_res, job_wd_res):
                raise ValueError(
                    f"Conflicting --job-id ({job.get('job_id')}: workdir={job_wd_res}) and --workdir ({arg_wd_res})"
                )
        workdir = (
            Path(arg_wd_raw).resolve()
            if arg_wd_raw
            else Path(job_wd_raw or repo).resolve()
        )
        arg_sid = str(getattr(args, "session_id", "") or "").strip()
        job_sid = str(job.get("session_id") or "").strip()
        if arg_sid and arg_sid != job_sid:
            raise ValueError(
                f"Conflicting --job-id ({job.get('job_id')}: session_id={job_sid!r}) and --session-id ({arg_sid!r})"
            )
        sid = job_sid
        tracked_pid = int(getattr(args, "pid", 0) or job.get("pid") or 0)
    bg_id = _verified_claude_bg_id(job)
    started_ep = parse_iso_epoch(str(job.get("started_at") or ""))
    if not from_failover and args.since_epoch > 0:
        effective_since = float(args.since_epoch)
    elif job.get("dispatch_ts") and (
        str(job.get("backend") or "").strip().lower() == "cmux"
        or int(job.get("baseline_log_offset") or 0) > 0
        or job.get("session_id")
        or job.get("resumed_from_job_id")
        or job.get("failover_from")
    ):
        # Invariant (#1/#3): exact dispatch timestamp (ZERO negative grace window) for cmux and ALL resumed
        # dispatches so a previous turn finished milliseconds before dispatch can NEVER satisfy the new turn!
        effective_since = float(job["dispatch_ts"])
    elif started_ep > 0:
        effective_since = started_ep - 2.0
    else:
        effective_since = time.time() - 1.0
    return _WatchTarget(
        repo=repo,
        workdir=workdir,
        harness=harness,
        sid=sid,
        bg_id=bg_id,
        tracked_pid=tracked_pid,
        effective_since=effective_since,
        job_meta=job,
        settle_sec=max(float(args.settle_seconds), 0.0),
        stall_timeout=int(args.stall_timeout),
        overall_deadline=overall_deadline,
        manifest=manifest,
        run_dir=run_dir,
    )


def _select_wave_jobs(manifest: dict[str, Any], args: argparse.Namespace, *, repo: Path | None = None) -> list[dict[str, Any]]:
    jobs = [j for j in (manifest.get("jobs") or []) if isinstance(j, dict)]
    jobs_arg = (getattr(args, "jobs", "") or "").strip()
    wave_arg = (getattr(args, "wave", "") or "").strip()
    all_active = bool(getattr(args, "all_active", False))

    if jobs_arg:
        wanted = [x.strip() for x in jobs_arg.split(",") if x.strip()]
        selected: list[dict[str, Any]] = []
        for jid in wanted:
            found = next((j for j in jobs if j.get("job_id") == jid), None)
            if not found:
                raise ValueError(f"Job not found: {jid}")
            selected.append(found)
        return selected

    if wave_arg:
        matched = [j for j in jobs if str(j.get("wave") or "") == wave_arg]
        if not matched:
            raise ValueError(f"No jobs found for --wave {wave_arg!r}")
        # Skip historical superseded FAILOVER_SWITCHED jobs when active/replacement jobs exist in wave
        non_switched = [j for j in matched if str(j.get("status") or "") != "FAILOVER_SWITCHED"]
        return non_switched or matched

    if all_active:
        return [j for j in jobs if _is_job_unreconciled_or_active(j, repo=repo)]

    return []


def _attempt_watch_failover(
    *,
    repo: Path,
    run_dir: Path | None,
    tracker: _WatchTarget,
    res: dict[str, Any],
    commits_since_base: list[str],
    args: argparse.Namespace,
    failover_history: list[dict[str, Any]],
) -> tuple[_WatchTarget | None, bool]:
    """Try Tier-1 same-provider downgrade or next CC Switch fallback provider on failure/stall."""
    if not getattr(args, "auto_failover", False) or not run_dir:
        return None, False
    if res["reason"] not in ("STALLED", "BLOCKED_OR_FAILED", "PROCESS_EXITED_FAILED"):
        return None, False

    cur_manifest = load_manifest(run_dir)
    job = tracker.job_meta
    if not isinstance(job, dict) or not job.get("job_id"):
        return None, False
    if str(job.get("mode") or "").strip().lower() != "write" or str(job.get("sandbox") or "").strip().lower() == "read-only":
        return None, False
    harness = tracker.harness
    policy = (cur_manifest.get("failover") or {}).get(harness) or {}
    # Precedence: CLI flag > job-level recovery_mode > manifest failover policy > "auto"
    rec_mode = (
        getattr(args, "recovery_mode", "")
        or str(job.get("recovery_mode") or "")
        or str(policy.get("recovery_mode") or "auto")
    ).strip().lower()
    if rec_mode not in RECOVERY_MODES:
        rec_mode = "auto"
    cli_max = int(getattr(args, "max_failovers", 0) or 0)
    max_fo = cli_max if cli_max > 0 else int(policy.get("max_failovers") or DEFAULT_MAX_FAILOVERS)
    probe_sec = float(getattr(args, "resume_probe_seconds", 4.0))
    cli_fb = getattr(args, "fallback", "") or ""
    use_tmux = bool(tmux_bin() and job.get("tmux_session"))
    tmux_sess = str(job.get("tmux_session") or default_tmux_session_name(cur_manifest, repo))

    diag_txt = _collect_job_diagnostic_text(job, res)
    elapsed_j = time.monotonic() - tracker.start_mono
    cur_prov_id = str(job.get("provider_id") or "")
    same_provider_downgrade = bool(
        job.get("recovery_mode") == "native_resume"
        and not job.get("same_provider_downgraded")
        and cur_prov_id
        and rec_mode == "auto"
        and (
            pf.is_resume_incompatible_error(diag_txt)
            or (elapsed_j <= 30.0 and not commits_since_base and res["reason"] != "STALLED")
        )
    )

    if same_provider_downgrade:
        fo_res = _execute_failover(
            repo=repo,
            run_dir=run_dir,
            manifest=cur_manifest,
            old_job=job,
            harness=harness,
            workdir=tracker.workdir,
            session_id=res.get("sid") or tracker.sid,
            to_provider_spec=cur_prov_id,
            reason=f"Tier-1 resume 不兼容，同上游降级为断点交接 ({res['reason']})",
            recovery_mode="checkpoint",
            resume_probe_seconds=0.0,
            max_failovers=max_fo,
            use_tmux=use_tmux,
            tmux_sess=tmux_sess,
            same_provider_downgrade=True,
            cli_fallback=cli_fb,
            extra_diagnostic_tail=diag_txt,
        )
    else:
        fo_res = _execute_failover(
            repo=repo,
            run_dir=run_dir,
            manifest=cur_manifest,
            old_job=job,
            harness=harness,
            workdir=tracker.workdir,
            session_id=res.get("sid") or tracker.sid,
            to_provider_spec="",
            reason=f"watch 自动故障转移 ({res['reason']})",
            recovery_mode=rec_mode,
            resume_probe_seconds=probe_sec,
            max_failovers=max_fo,
            use_tmux=use_tmux,
            tmux_sess=tmux_sess,
            same_provider_downgrade=False,
            cli_fallback=cli_fb,
            extra_diagnostic_tail=diag_txt,
        )

    if not fo_res.get("ok"):
        failover_history.append(
            {
                "ok": False,
                "old_job_id": tracker.job_id,
                "reason": fo_res.get("reason") or "failover_failed",
                "trigger": res["reason"],
                "checkpoint_md": fo_res.get("checkpoint_md") or "",
            }
        )
        # If target provider failed immediately with non-incompatible error during Tier-1 probe,
        # continue failover chain on the remaining untried providers once!
        if fo_res.get("reason") == "target_provider_failed" and fo_res.get("failed_job"):
            next_tracker = _build_tracker_from_job(
                repo, load_manifest(run_dir), fo_res["failed_job"], args,
                overall_deadline=tracker.overall_deadline, from_failover=True,
            )
            fake_res = {"reason": "PROCESS_EXITED_FAILED", "sid": next_tracker.sid, "diagnostic": {"stdout_tail": fo_res.get("diagnostic") or ""}}
            return _attempt_watch_failover(
                repo=repo,
                run_dir=run_dir,
                tracker=next_tracker,
                res=fake_res,
                commits_since_base=commits_since_base,
                args=args,
                failover_history=failover_history,
            )
        exhausted = fo_res.get("reason") in ("max_failovers_reached", "no_fallback_provider_available")
        return None, exhausted

    new_job = fo_res["new_job"]
    failover_history.append(
        {
            "ok": True,
            "old_job_id": tracker.job_id,
            "new_job_id": new_job["job_id"],
            "from_provider": fo_res.get("from_provider") or "",
            "to_provider": (fo_res.get("to_provider") or {}).get("name") or "",
            "recovery_mode": fo_res.get("recovery_mode") or "",
            "downgraded_from_resume": bool(fo_res.get("downgraded_from_resume")),
            "trigger": res["reason"],
            "checkpoint_md": fo_res.get("checkpoint_md") or "",
        }
    )
    print(
        f"[watch:failover] {tracker.job_id} -> {new_job['job_id']} ({(fo_res.get('to_provider') or {}).get('name') or '-'}, {fo_res.get('recovery_mode')})",
        file=sys.stderr,
    )
    refreshed = load_manifest(run_dir)
    return _build_tracker_from_job(
        repo, refreshed, new_job, args,
        overall_deadline=tracker.overall_deadline, from_failover=True,
    ), False


def _apply_authoritative_watch_terminal(
    res: dict[str, Any],
    upd: dict[str, Any],
    *,
    repo: Path | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Converge polled watch result to the authoritative terminal state persisted by `_update_job_terminal_state`.

    Invariant (#3/#6):
    1. CLI return code and delivery ledger sync MUST reflect the reconciled manifest terminal state
       (e.g., `STOPPED`, `CANCELLED`, `FAILOVER_SWITCHED`, or `BLOCKED_OR_FAILED`) rather than a stale `COMPLETED` poll.
    2. When ANOTHER watcher already finalized this job as `COMPLETED` (`already_terminal_job` present), re-extract
       `last_msg` strictly within THAT authoritative completion record's pinned log offset & upper bounds so a stale
       watcher can NEVER return a subsequent job's reply on a reused session!
    """
    if not upd.get("finalized", True):
        return res
    eff_reason = str(upd.get("effective_reason") or "").strip()
    auth_job = upd.get("already_terminal_job")
    out = dict(res)
    if (
        isinstance(auth_job, dict)
        and eff_reason == "COMPLETED"
        and repo is not None
        and manifest is not None
    ):
        auth_h = str(auth_job.get("harness") or "").strip().lower()
        auth_wd = Path(str(auth_job.get("workdir") or repo)).resolve()
        auth_sid = str(auth_job.get("session_id") or res.get("sid") or "").strip()
        pinned_lp = _safe_job_artifact_path(auth_job.get("completed_log_path")) or _safe_job_artifact_path(auth_job.get("stdout_jsonl"))
        if pinned_lp is None and auth_sid:
            if auth_h == "claude":
                pinned_lp = _safe_job_artifact_path(find_cc_jsonl(auth_wd, auth_sid))
            elif auth_h == "codex":
                pinned_lp = _safe_job_artifact_path(find_codex_rollout(auth_wd, auth_sid))
        pin_tr = _WatchTarget(
            repo=repo,
            workdir=auth_wd,
            harness=auth_h,
            sid=auth_sid,
            bg_id=_verified_claude_bg_id(auth_job),
            tracked_pid=0,
            effective_since=_job_effective_since(auth_job),
            job_meta=auth_job,
            settle_sec=0.0,
            stall_timeout=0,
            manifest=manifest,
        )
        p_sid, p_lp, p_msg = pin_tr._extract_job_completion_msg(pinned_lp)
        if p_msg and pin_tr.effective_since > 0:
            p_ts_raw2 = str(p_msg.get("timestamp") or "").strip()
            p_ep = parse_iso_epoch(p_ts_raw2)
            p_ceil2 = (p_ep + 0.999999) if (p_ep > 0 and "." not in p_ts_raw2) else p_ep
            if p_ep > 0 and p_ceil2 + 1e-3 < pin_tr.effective_since:
                p_msg = None
        out["sid"] = p_sid or auth_sid
        out["log_path"] = p_lp
        out["last_msg"] = p_msg
    if not eff_reason or eff_reason == res.get("reason"):
        if eff_reason and eff_reason != "COMPLETED":
            out["last_msg"] = None
        return out
    out["reason"] = eff_reason
    if eff_reason != "COMPLETED":
        out["last_msg"] = None
    if eff_reason == "COMPLETED":
        out["exit_code"] = 0
    elif eff_reason == "TIMEOUT":
        out["exit_code"] = 124
    elif eff_reason == "STALLED":
        out["exit_code"] = 2
    else:
        out["exit_code"] = 1
    if eff_reason == "BLOCKED_OR_FAILED" and res.get("reason") == "COMPLETED":
        out["diagnostic"] = {
            "reason": "missing_verified_delivery_commit",
            "detail": "Git write job could not bind a verified delivery_commit_full (writer claim lost or HEAD unreadable)",
        }
    elif eff_reason != "COMPLETED":
        out["diagnostic"] = {
            "reason": "manifest_terminal_state_preceded_watch",
            "detail": f"manifest already finalized job as {eff_reason}; refusing to report {res.get('reason')}",
            "prior_polled_reason": res.get("reason"),
        }
    return out


def _collect_watch_kqueue_targets(
    trackers: list[_WatchTarget],
    run_dir: Path | None,
) -> tuple[list[Path], list[int]]:
    """Gather directories/files and PIDs for instant kqueue wakeup in cmd_watch."""
    paths: list[Path] = []
    seen_p: set[str] = set()
    pids: list[int] = []
    seen_pid: set[int] = set()

    def _add_path(p: Path | None) -> None:
        if p is None:
            return
        s = str(p)
        if s not in seen_p and p.exists():
            seen_p.add(s)
            paths.append(p)

    def _add_pid(v: int) -> None:
        if v > 0 and v not in seen_pid:
            seen_pid.add(v)
            pids.append(v)

    if run_dir is not None:
        _add_path(run_dir / MANIFEST_FILE)
        _add_path(run_dir / JOBS_DIR)
    for tr in trackers:
        jm = tr.job_meta or {}
        if jm.get("exit_file"):
            ep = Path(str(jm["exit_file"]))
            _add_path(ep.parent)
            _add_path(ep)
        if jm.get("stdout_jsonl"):
            _add_path(Path(str(jm["stdout_jsonl"])))
        if jm.get("pid_file"):
            _add_path(Path(str(jm["pid_file"])))
        _add_pid(int(tr.tracked_pid or 0))
        _add_pid(int(jm.get("wrapper_pid") or 0))
    return paths, pids


def cmd_watch(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir, manifest = _try_load_run(repo, args.run_id)
    if manifest:
        ensure_manifest_v2(manifest)

    job_id_arg = (getattr(args, "job_id", "") or "").strip()
    jobs_arg = (getattr(args, "jobs", "") or "").strip()
    wave_arg = (getattr(args, "wave", "") or "").strip()
    all_active = bool(getattr(args, "all_active", False))
    is_wave_mode = bool(jobs_arg or wave_arg or all_active)

    poll_interval = max(float(args.interval), 0.2)
    settle_sec = max(float(args.settle_seconds), 0.0)
    overall_deadline = time.monotonic() + max(int(args.timeout), 1)
    base = manifest.get("base_commit") or "" if manifest else ""

    def _repo_commits(target_dir: Path) -> list[str]:
        if base and base != "NO_GIT":
            rc, out_c, _ = run_git(target_dir, ["log", f"{base}..HEAD", "--oneline"])
            if rc == 0 and out_c:
                return out_c.splitlines()
        return []

    if is_wave_mode:
        if not manifest:
            raise FileNotFoundError(f"No active run manifest under {repo / LOOP_DIR_NAME}")
        wave_jobs = _select_wave_jobs(manifest, args, repo=repo)
        if not wave_jobs:
            out = {
                "ok": True,
                "reason": "NO_ACTIVE_JOBS",
                "wave": wave_arg or "-",
                "total": 0,
                "completed_count": 0,
                "failed_count": 0,
                "stalled_count": 0,
                "timeout_count": 0,
                "jobs": [],
                "dialogue_md": str(run_dir / DIALOGUE_FILE) if run_dir else "",
            }
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else "[watch:NO_ACTIVE_JOBS]")
            return 0

        trackers = [_build_tracker_from_job(repo, manifest, j, args, overall_deadline=overall_deadline, run_dir=run_dir) for j in wave_jobs]
        wave_start = time.monotonic()
        results_by_id: dict[str, dict[str, Any]] = {}
        wave_failover_history: list[dict[str, Any]] = []
        wave_failover_exhausted = False

        with perf_mod.KQueueWaiter() as kq_waiter:
            while True:
                all_done = True
                for idx_t, tr in enumerate(list(trackers)):
                    if tr.job_id in results_by_id:
                        continue
                    res = tr.poll_once()
                    if res is None:
                        all_done = False
                        continue

                    elapsed_j = round(time.monotonic() - tr.start_mono, 2)
                    commits_j = _repo_commits(tr.workdir)
                    if res["reason"] != "COMPLETED" and getattr(args, "auto_failover", False):
                        next_tr, is_exh = _attempt_watch_failover(
                            repo=repo,
                            run_dir=run_dir,
                            tracker=tr,
                            res=res,
                            commits_since_base=commits_j,
                            args=args,
                            failover_history=wave_failover_history,
                        )
                        if next_tr is not None:
                            trackers[idx_t] = next_tr
                            all_done = False
                            continue
                        if is_exh:
                            wave_failover_exhausted = True

                    upd_wave = _update_job_terminal_state(
                        repo,
                        run_dir,
                        tr.job_id,
                        reason=res["reason"],
                        sid=res["sid"],
                        log_path=res["log_path"],
                        exit_code=res.get("proc_exit_code"),
                        last_msg=res.get("last_msg"),
                        keep_runtime=bool(
                            res["reason"] == "BLOCKED_OR_FAILED"
                            and (
                                (res.get("diagnostic") or {}).get("agent_entry", {}).get("state") == "blocked"
                                or (res.get("diagnostic") or {}).get("reason") == "unverified_claude_bg_launch_identity"
                            )
                        ),
                    )
                    if res["reason"] == "COMPLETED" and not upd_wave.get("finalized", True):
                        # Invariant (#3): cmux job could not yet confirm idle/claim release; retry while time remains
                        # or leave for TIMEOUT handling (NEVER falsely emit COMPLETED while writer lock is still held!).
                        tr.terminal = None
                        if time.monotonic() < overall_deadline:
                            all_done = False
                        continue
                    res = _apply_authoritative_watch_terminal(
                        res, upd_wave, repo=repo, manifest=(load_manifest(run_dir) if run_dir else manifest)
                    )
                    synced_j = False
                    is_consult_j = bool(
                        ((tr.job_meta or {}).get("mode") == "consult") or str(tr.job_id or "").startswith("consult-")
                    )
                    if args.sync_ledger and not is_consult_j and res["reason"] == "COMPLETED" and run_dir is not None:
                        synced_j = _sync_watch_delivery(
                            repo,
                            run_dir,
                            tr.harness,
                            sid=res["sid"],
                            model=tr.model,
                            log_path=res["log_path"],
                            last_msg=res["last_msg"],
                            commits_since_base=commits_j,
                            workdir=tr.workdir,
                            job_id=tr.job_id,
                        )
                        if not synced_j and tr.job_id:
                            cur_jw_after = _find_job_in_manifest(load_manifest(run_dir), tr.job_id)
                            if cur_jw_after is not None:
                                st_w_after = str(cur_jw_after.get("status") or "").upper()
                                if st_w_after and st_w_after != "COMPLETED":
                                    res = _apply_authoritative_watch_terminal(res, {"finalized": True, "effective_reason": st_w_after})
                    results_by_id[tr.job_id] = {
                        "job_id": tr.job_id,
                        "harness": tr.harness,
                        "workdir": str(tr.workdir),
                        "reason": res["reason"],
                        "exit_code": res["exit_code"],
                        "session_id": res["sid"],
                        "elapsed_sec": elapsed_j,
                        "synced_to_ledger": synced_j,
                        "commits_since_base": commits_j,
                        "last_assistant_message": pf.redact_secrets_in_obj(res["last_msg"]),
                        "diagnostic": pf.redact_secrets_in_obj(res["diagnostic"]),
                    }
                    print(
                        f"[wave-watch] {tr.job_id} ({tr.harness}) -> {res['reason']} ({elapsed_j}s)",
                        file=sys.stderr,
                    )
                    if getattr(args, "fail_fast", False) and res["reason"] != "COMPLETED":
                        all_done = True
                        break

                if all_done or len(results_by_id) >= len(trackers):
                    break
                rem_w = overall_deadline - time.monotonic()
                if rem_w <= 0:
                    break
                active_trs = [t for t in trackers if t.job_id not in results_by_id]
                kq_paths, kq_pids = _collect_watch_kqueue_targets(active_trs, run_dir)
                kq_waiter.wait(
                    min(poll_interval, rem_w),
                    paths=kq_paths,
                    pids=kq_pids,
                    post_subscribe_ready_fn=lambda: any(
                        t.job_meta and _is_job_exit_recorded(t.job_meta) is not None for t in active_trs
                    ),
                )

        for tr in trackers:
            if tr.job_id not in results_by_id:
                status_left = "TIMEOUT" if time.monotonic() >= overall_deadline else "STILL_RUNNING"
                res_left: dict[str, Any] = {
                    "job_id": tr.job_id,
                    "harness": tr.harness,
                    "workdir": str(tr.workdir),
                    "reason": status_left,
                    "exit_code": 124 if status_left == "TIMEOUT" else 1,
                    "session_id": tr.sid,
                    "elapsed_sec": round(time.monotonic() - tr.start_mono, 2),
                    "synced_to_ledger": False,
                    "commits_since_base": _repo_commits(tr.workdir),
                    "last_assistant_message": None,
                    "diagnostic": {"pid": tr.tracked_pid},
                }
                if status_left == "TIMEOUT" and tr.job_id:
                    upd_to_w = _update_job_terminal_state(
                        repo,
                        run_dir,
                        tr.job_id,
                        reason="TIMEOUT",
                        sid=tr.sid,
                        log_path=None,
                        keep_runtime=True,
                    )
                    res_left = _apply_authoritative_watch_terminal(
                        res_left, upd_to_w, repo=repo, manifest=(load_manifest(run_dir) if run_dir else manifest)
                    )
                    if "last_msg" in res_left:
                        res_left["last_assistant_message"] = pf.redact_secrets_in_obj(res_left.pop("last_msg"))
                results_by_id[tr.job_id] = res_left

        ordered = [results_by_id[tr.job_id] for tr in trackers]
        completed_cnt = sum(1 for r in ordered if r["reason"] == "COMPLETED")
        stalled_cnt = sum(1 for r in ordered if r["reason"] == "STALLED")
        timeout_cnt = sum(1 for r in ordered if r["reason"] == "TIMEOUT")
        # Invariant (#4): EVERY non-COMPLETED/STALLED/TIMEOUT outcome (STOPPED, CANCELLED, STOP_FAILED,
        # FAILOVER_SWITCHED, BLOCKED_OR_FAILED, PROCESS_EXITED_FAILED, STILL_RUNNING) is a wave failure!
        failed_cnt = sum(1 for r in ordered if r["reason"] not in ("COMPLETED", "STALLED", "TIMEOUT"))

        if completed_cnt == len(ordered):
            overall_reason, exit_code = "WAVE_COMPLETED", 0
        elif failed_cnt > 0:
            overall_reason, exit_code = "WAVE_PARTIAL_FAILED", 1
        elif stalled_cnt > 0:
            overall_reason, exit_code = "STALLED", 2
        else:
            overall_reason, exit_code = "TIMEOUT", 124

        refreshed = load_manifest(run_dir) if run_dir else manifest
        sess = default_tmux_session_name(refreshed, repo)
        sock = (os.environ.get(TMUX_SOCKET_ENV) or "").strip()
        sock_flag = f"-L {sock} " if sock else ""
        summary_out = {
            "ok": overall_reason == "WAVE_COMPLETED",
            "reason": overall_reason,
            "wave": wave_arg or "-",
            "total": len(ordered),
            "completed_count": completed_cnt,
            "failed_count": failed_cnt,
            "stalled_count": stalled_cnt,
            "timeout_count": timeout_cnt,
            "elapsed_sec": round(time.monotonic() - wave_start, 2),
            "jobs": ordered,
            "tmux_session": sess,
            "tmux_attach_cmd": f"tmux {sock_flag}attach -t {sess}",
            "dialogue_md": str(run_dir / DIALOGUE_FILE) if run_dir else "",
        }
        if wave_failover_history:
            summary_out["failover_history"] = wave_failover_history
        if wave_failover_exhausted:
            summary_out["failover_exhausted"] = True
        if args.json:
            print(json.dumps(summary_out, ensure_ascii=False, indent=2))
        else:
            print(f"[watch:{overall_reason}] total={len(ordered)} ok={completed_cnt} failed={failed_cnt} stalled={stalled_cnt} timeout={timeout_cnt}")
        return exit_code

    # Single-job or legacy single-harness mode
    latest_job: dict[str, Any] | None = None
    if job_id_arg:
        if not manifest:
            raise FileNotFoundError(f"No run manifest found under {repo / LOOP_DIR_NAME}")
        latest_job = _find_job_in_manifest(manifest, job_id_arg)
        if not latest_job:
            raise ValueError(f"Job not found: {job_id_arg}")
        tracker = _build_tracker_from_job(repo, manifest, latest_job, args, overall_deadline=overall_deadline, run_dir=run_dir)
        harness = tracker.harness
        workdir = tracker.workdir
    else:
        harness = (args.harness or "").strip()
        if not harness:
            raise ValueError("Specify --harness <codex|claude|agy> or --job-id / --wave / --jobs / --all-active")
        explicit_wd_raw = str(getattr(args, "workdir", "") or "").strip()
        workdir = Path(explicit_wd_raw).resolve() if explicit_wd_raw else repo
        explicit_watch_sid = (args.session_id or "").strip()
        if manifest:
            if explicit_watch_sid:
                latest_job = _find_matching_manifest_job(manifest, harness=harness, sid=explicit_watch_sid)
            else:
                matching_jobs = [
                    j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and j.get("harness") == harness
                ]
                latest_job = matching_jobs[-1] if matching_jobs else None
        # Invariant (#5): when watch matches a specific job (e.g. a worktree job via --session-id),
        # ALWAYS bind tracker/failover workdir to that job's workdir and reject conflicting explicit --workdir!
        if latest_job is not None and str(latest_job.get("workdir") or "").strip():
            matched_job_wd = Path(str(latest_job["workdir"])).resolve()
            if explicit_wd_raw and not _same_physical_dir(workdir, matched_job_wd):
                raise ValueError(
                    f"Conflicting matched job ({latest_job.get('job_id')}: workdir={matched_job_wd}) and --workdir ({workdir})"
                )
            workdir = matched_job_wd
        if args.since_epoch > 0:
            effective_since = float(args.since_epoch)
        elif manifest and manifest.get("last_dispatch_epoch") and manifest.get("phase") in ("CC_EXECUTING", "CODEX_EXECUTING", "AGY_EXECUTING"):
            effective_since = float(manifest["last_dispatch_epoch"])
        else:
            effective_since = time.time() - 1.0
        if explicit_watch_sid:
            sid = explicit_watch_sid
        elif latest_job is not None:
            # Invariant (#5): when tracking a specific job entry, NEVER inherit another session (e.g. consult)
            # from the global manifest.sessions[harness] slot!
            sid = str(latest_job.get("session_id") or "").strip()
        elif args.since_epoch > 0:
            sid = ""
        elif manifest:
            sid = str(manifest.get("sessions", {}).get(harness, {}).get("session_id") or "")
        else:
            sid = ""
        bg_id = str(latest_job.get("bg_id") or "") if latest_job else ""
        tracked_pid = int(args.pid or (latest_job.get("pid") if latest_job and latest_job.get("pid") else 0))
        tracker = _WatchTarget(
            repo=repo,
            workdir=workdir,
            harness=harness,
            sid=sid,
            bg_id=bg_id,
            tracked_pid=tracked_pid,
            effective_since=effective_since,
            job_meta=latest_job,
            settle_sec=settle_sec,
            stall_timeout=int(args.stall_timeout),
            overall_deadline=overall_deadline,
            manifest=manifest,
            run_dir=run_dir,
        )

    failover_history: list[dict[str, Any]] = []
    failover_exhausted = False
    single_start_mono = tracker.start_mono

    with perf_mod.KQueueWaiter() as kq_single:
        while True:
            res = tracker.poll_once()
            if res is not None:
                commits_since_base = _repo_commits(workdir)
                if res["reason"] != "COMPLETED" and getattr(args, "auto_failover", False):
                    next_tracker, is_exh = _attempt_watch_failover(
                        repo=repo,
                        run_dir=run_dir,
                        tracker=tracker,
                        res=res,
                        commits_since_base=commits_since_base,
                        args=args,
                        failover_history=failover_history,
                    )
                    if next_tracker is not None:
                        tracker = next_tracker
                        latest_job = tracker.job_meta
                        workdir = tracker.workdir
                        continue
                    if is_exh:
                        failover_exhausted = True

                if latest_job and latest_job.get("job_id"):
                    upd_single = _update_job_terminal_state(
                        repo,
                        run_dir,
                        str(latest_job["job_id"]),
                        reason=res["reason"],
                        sid=res["sid"],
                        log_path=res["log_path"],
                        exit_code=res.get("proc_exit_code"),
                        last_msg=res.get("last_msg"),
                        keep_runtime=bool(
                            res["reason"] == "BLOCKED_OR_FAILED"
                            and (
                                (res.get("diagnostic") or {}).get("agent_entry", {}).get("state") == "blocked"
                                or (res.get("diagnostic") or {}).get("reason") == "unverified_claude_bg_launch_identity"
                            )
                        ),
                    )
                    if res["reason"] == "COMPLETED" and not upd_single.get("finalized", True):
                        # Invariant (#3): cmux job could not yet confirm idle/claim release; retry while time remains
                        # or exit TIMEOUT with job in `COMPLETING` (NEVER return COMPLETED while holding writer lock!).
                        if time.monotonic() < overall_deadline:
                            tracker.terminal = None
                            time.sleep(min(poll_interval, max(0.05, overall_deadline - time.monotonic())))
                            continue
                        res = dict(res)
                        res["reason"] = "TIMEOUT"
                        res["exit_code"] = 124
                        res["diagnostic"] = {
                            "detail": (
                                "cmux completion could not confirm session idle/claim release "
                                f"(worker_liveness={upd_single.get('worker_liveness')})"
                            )
                        }
                    else:
                        res = _apply_authoritative_watch_terminal(
                            res, upd_single, repo=repo, manifest=(load_manifest(run_dir) if run_dir else manifest)
                        )
                model = (
                    str(latest_job.get("model") or "")
                    if latest_job
                    else ""
                ) or (
                    str(manifest.get("sessions", {}).get(harness, {}).get("model") or "")
                    or str((manifest.get("roster") or {}).get("executor", {}).get("model") or "")
                    if manifest else ""
                )
                synced = False
                is_consult_single = bool(
                    ((latest_job or {}).get("mode") == "consult") or str(tracker.job_id or "").startswith("consult-")
                )
                if args.sync_ledger and not is_consult_single and res["reason"] == "COMPLETED" and run_dir is not None:
                    synced = _sync_watch_delivery(
                        repo,
                        run_dir,
                        harness,
                        sid=res["sid"],
                        model=model,
                        log_path=res["log_path"],
                        last_msg=res["last_msg"],
                        commits_since_base=commits_since_base,
                        workdir=workdir,
                        job_id=tracker.job_id,
                    )
                    if not synced and tracker.job_id:
                        cur_j_after = _find_job_in_manifest(load_manifest(run_dir), tracker.job_id)
                        if cur_j_after is not None:
                            st_after = str(cur_j_after.get("status") or "").upper()
                            if st_after and st_after != "COMPLETED":
                                res = _apply_authoritative_watch_terminal(res, {"finalized": True, "effective_reason": st_after})
                cp_file = str((latest_job or {}).get("checkpoint_file") or "")
                if not cp_file and failover_history:
                    cp_file = str(failover_history[-1].get("checkpoint_md") or "")
                return _emit_watch_result(
                    reason=res["reason"],
                    exit_code=res["exit_code"],
                    harness=harness,
                    repo=repo,
                    run_dir=run_dir,
                    manifest=manifest,
                    sid=res["sid"],
                    elapsed_sec=time.monotonic() - single_start_mono,
                    synced=synced,
                    commits_since_base=commits_since_base,
                    last_msg=res["last_msg"],
                    diagnostic=res["diagnostic"],
                    as_json=bool(args.json),
                    workdir=workdir,
                    job_id=tracker.job_id,
                    failover_history=failover_history,
                    failover_exhausted=failover_exhausted,
                    checkpoint_file=cp_file,
                )

            if time.monotonic() >= overall_deadline:
                commits_since_base = _repo_commits(workdir)
                to_res: dict[str, Any] = {
                    "reason": "TIMEOUT",
                    "exit_code": 124,
                    "diagnostic": {
                        "pid": tracker.tracked_pid,
                        "pid_alive": is_pid_alive(tracker.tracked_pid) if tracker.tracked_pid else False,
                        "last_event_ts": tracker.last_event_ts,
                    },
                }
                if latest_job and latest_job.get("job_id"):
                    upd_to_s = _update_job_terminal_state(
                        repo,
                        run_dir,
                        str(latest_job["job_id"]),
                        reason="TIMEOUT",
                        sid=tracker.sid,
                        log_path=None,
                        keep_runtime=True,
                    )
                    to_res = _apply_authoritative_watch_terminal(to_res, upd_to_s)
                return _emit_watch_result(
                    reason=to_res["reason"],
                    exit_code=to_res["exit_code"],
                    harness=harness,
                    repo=repo,
                    run_dir=run_dir,
                    manifest=manifest,
                    sid=tracker.sid,
                    elapsed_sec=time.monotonic() - tracker.start_mono,
                    synced=False,
                    commits_since_base=commits_since_base,
                    last_msg=None,
                    diagnostic=to_res.get("diagnostic"),
                    as_json=bool(args.json),
                    workdir=workdir,
                    job_id=tracker.job_id,
                )
            rem_s = max(overall_deadline - time.monotonic(), 0.0)
            if rem_s > 0:
                kq_p, kq_id = _collect_watch_kqueue_targets([tracker], run_dir)
                kq_single.wait(
                    min(poll_interval, rem_s),
                    paths=kq_p,
                    pids=kq_id,
                    post_subscribe_ready_fn=lambda: bool(
                        tracker.job_meta and _is_job_exit_recorded(tracker.job_meta) is not None
                    ),
                )


def cmd_status(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    # Invariant (#12): read manifest & events under shared `_manifest_lock(readonly=True)` so status NEVER
    # observes an unverified mid-commit signoff AND works cleanly on archived read-only (0o555) run directories!
    with _manifest_lock(run_dir, readonly=True):
        manifest = load_manifest(run_dir)
        events = load_events(run_dir)
        cur_head = perf_mod.fast_git_head_short(repo, fallback_fn=git_head_short)
    if getattr(args, "compact", False) or (getattr(args, "since", "") or "").strip():
        since_idx = perf_mod.parse_since_cursor(getattr(args, "since", ""))
        compact_out = perf_mod.format_compact_status(manifest, events, cur_head=cur_head, since_cursor=since_idx)
        print(json.dumps(compact_out, ensure_ascii=False, separators=(",", ":")))
        return 0
    out = {
        "run_id": manifest.get("run_id"),
        "slug": manifest.get("slug"),
        "complexity": manifest.get("complexity"),
        "phase": manifest.get("phase"),
        "verdict": manifest.get("verdict"),
        "delivery_generation": manifest.get("delivery_generation", 0),
        "signed_off_head_full": manifest.get("signed_off_head_full", ""),
        "round": manifest.get("round"),
        "max_rounds": manifest.get("max_rounds", DEFAULT_MAX_ROUNDS),
        "terminal_reason": manifest.get("terminal_reason", ""),
        "base_commit": manifest.get("base_commit"),
        "current_head": cur_head,
        "tmux_session": default_tmux_session_name(manifest, repo),
        "roster": manifest.get("roster"),
        "failover": manifest.get("failover") or {},
        "sessions": manifest.get("sessions"),
        "jobs": manifest.get("jobs"),
        "agy_conversation_id": manifest.get("agy_conversation_id"),
        "cc_session_id": manifest.get("cc_session_id"),
        "cc_commands": format_cc_commands(manifest),
        "harness_commands": format_all_harness_commands(manifest),
        "dialogue_md": str(run_dir / DIALOGUE_FILE),
        "latest_md": str(repo / LOOP_DIR_NAME / LATEST_MD_FILE),
        "event_count": len(events),
        "last_event": events[-1] if events else None,
        "exit_policy": ep_mod.ensure_exit_policy(manifest),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _parse_contract_check_spec(raw: str, default_timeout: int) -> dict[str, Any]:
    s = str(raw or "").strip()
    if "=" not in s:
        raise ValueError(f"Invalid --check spec (expected id=command): {raw!r}")
    cid, cmd = s.split("=", 1)
    return {"id": cid.strip(), "cmd": cmd.strip(), "timeout_sec": default_timeout}


def cmd_contract_arm(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    default_timeout = max(int(getattr(args, "timeout", 120) or 120), 1)
    raw_checks = list(getattr(args, "check", None) or [])
    checks = [_parse_contract_check_spec(c, default_timeout) for c in raw_checks]
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        res = ep_mod.arm_contract(run_dir, manifest, checks, default_timeout_sec=default_timeout)
        save_manifest(run_dir, manifest)
        append_event(
            repo,
            run_dir,
            role=str(getattr(args, "role", "agy") or "agy"),
            event="contract_arm",
            summary=f"冻结机器验收合约 ({res['checks_count']} 项检查, sha256={res['contract_sha256'][:12]})",
            body=json.dumps(res["checks"], ensure_ascii=False, indent=2),
            extra={"contract_sha256": res["contract_sha256"], "checks_count": res["checks_count"]},
        )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"[contract:armed] {res['checks_count']} checks sha256={res['contract_sha256'][:12]} -> {res['contract_path']}")
    return 0


def cmd_contract_verify(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    timeout_ov = int(getattr(args, "timeout", 0) or 0) or None
    cur_head_full = git_head_full(repo)
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        res = ep_mod.run_contract_verification(
            repo,
            run_dir,
            manifest,
            cur_head_full=cur_head_full,
            timeout_override=timeout_ov,
        )
        decision = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=cur_head_full)
        res["exit_decision"] = decision
        save_manifest(run_dir, manifest)
        if res.get("ok"):
            append_event(
                repo,
                run_dir,
                role=str(getattr(args, "role", "agy") or "agy"),
                event="contract_verify",
                summary=f"机器验收合约执行完毕 ({res['passed_count']}/{res['total_count']}, all_green={res['all_green']})",
                body=json.dumps(
                    {"all_green": res["all_green"], "results": res["results"], "exit_decision": decision},
                    ensure_ascii=False,
                    indent=2,
                ),
                extra={
                    "all_green": res["all_green"],
                    "passed_count": res["passed_count"],
                    "total_count": res["total_count"],
                    "contract_sha256": res.get("contract_sha256", ""),
                },
            )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if not res.get("ok"):
            print(f"[contract:error] {res.get('error')}", file=sys.stderr)
        else:
            tag = "ALL_GREEN" if res.get("all_green") else "FAILED"
            print(f"[contract:{tag}] {res['passed_count']}/{res['total_count']} -> {res['results_path']}")
    return 0 if (res.get("ok") and res.get("all_green")) else 2


def cmd_react(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    supersede = str(getattr(args, "supersede", "") or "").strip()
    category = str(getattr(args, "category", "") or "").strip()
    if not supersede and not category:
        raise ValueError("Must specify either --category or --supersede")

    cur_head_full = git_head_full(repo)
    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        if supersede:
            sup_res = ep_mod.apply_superseding_event(manifest, supersede)
            decision = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=cur_head_full)
            save_manifest(run_dir, manifest)
            append_event(
                repo,
                run_dir,
                role=str(getattr(args, "role", "agy") or "agy"),
                event="reaction",
                summary=f"恢复事件 [{supersede}] 覆盖清零: {', '.join(sup_res['cleared_categories']) or '无待清项'}",
                extra={"supersede": sup_res},
            )
            payload = {"ok": True, "supersede": sup_res, "exit_decision": decision}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"[react:supersede] {supersede} cleared={sup_res['cleared_categories']} cb={sup_res['circuit_state']}")
            return 0

        summary = str(getattr(args, "summary", "") or "").strip() or f"reaction:{category}"
        error_text = str(getattr(args, "error", "") or "").strip()
        scope = str(getattr(args, "scope", "") or "").strip()
        fingerprint = str(getattr(args, "fingerprint", "") or "").strip()
        rx = ep_mod.record_reaction(
            manifest,
            category=category,
            summary=summary,
            error_text=error_text or summary,
            scope=scope,
            fingerprint=fingerprint,
        )
        decision = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=cur_head_full)
        save_manifest(run_dir, manifest)
        if not rx.get("deduplicated"):
            append_event(
                repo,
                run_dir,
                role=str(getattr(args, "role", "agy") or "agy"),
                event="reaction",
                summary=f"Reaction [{category}] #{rx['attempts']} (tier={rx['tier']}, fp={rx['fingerprint']}): {summary}",
                body=error_text,
                extra={"reaction": rx},
            )
        auto_escalated = False
        if bool(getattr(args, "auto_escalate", False)) and decision.get("action") == "ESCALATE":
            erc = str(decision.get("exit_reason_code") or "REACTION_ESCALATED")
            esc_ctx = decision.get("escalation_context") or {}
            blockers_list = decision.get("blockers") or [summary]
            append_event(
                repo,
                run_dir,
                role=str(getattr(args, "role", "agy") or "agy"),
                event="escalate",
                summary=f"Reaction 自动升级停机 [{erc}]：{blockers_list[0]}",
                body=json.dumps(esc_ctx, ensure_ascii=False, indent=2),
                phase="ESCALATED",
                terminal_reason=f"{erc}: {blockers_list[0]}",
                extra={"exit_reason_code": erc, "escalation_context": esc_ctx},
            )
            auto_escalated = True
        payload = {
            "ok": True,
            "reaction": rx,
            "exit_decision": decision,
            "auto_escalated": auto_escalated,
        }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"[react:{category}] attempts={rx['attempts']} tier={rx['tier']} "
            f"dedup={rx['deduplicated']} action={decision['action']}"
        )
    return 2 if decision.get("action") == "ESCALATE" else 0


def cmd_evaluate_exit(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    run_dir = resolve_run_dir(repo, args.run_id)
    cur_head_full = git_head_full(repo)
    sample_progress = bool(getattr(args, "sample_progress", False))
    record_escalate = bool(getattr(args, "record_escalate", False))
    progress_info: dict[str, Any] | None = None
    recorded = False

    with _manifest_lock(run_dir):
        manifest = load_manifest(run_dir)
        if sample_progress:
            diff_hash = ep_mod.compute_worktree_diff_hash(repo)
            progress_info = ep_mod.record_progress_snapshot(
                manifest,
                head_full=cur_head_full,
                diff_hash=diff_hash,
            )
        decision = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=cur_head_full)
        if sample_progress:
            save_manifest(run_dir, manifest)
        if record_escalate and decision.get("action") == "ESCALATE" and str(manifest.get("phase") or "") not in TERMINAL_PHASES:
            erc = str(decision.get("exit_reason_code") or "CIRCUIT_OPEN")
            esc_ctx = decision.get("escalation_context") or {}
            blockers_list = decision.get("blockers") or [erc]
            ep_mod.ensure_exit_policy(manifest)["exit_reason_code"] = erc
            ep_mod.ensure_exit_policy(manifest)["escalation_context"] = esc_ctx
            save_manifest(run_dir, manifest)
            append_event(
                repo,
                run_dir,
                role=str(getattr(args, "role", "agy") or "agy"),
                event="escalate",
                summary=f"退出决策器触发停机 [{erc}]：{blockers_list[0]}",
                body=json.dumps(esc_ctx, ensure_ascii=False, indent=2),
                phase="ESCALATED",
                terminal_reason=f"{erc}: {blockers_list[0]}",
                extra={"exit_reason_code": erc, "escalation_context": esc_ctx},
            )
            recorded = True

    out: dict[str, Any] = {
        "ok": True,
        "decision": decision,
        "recorded_escalate": recorded,
    }
    if progress_info is not None:
        out["progress"] = progress_info
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(
            f"[evaluate-exit] action={decision['action']} code={decision.get('exit_reason_code') or '-'} "
            f"cb={decision['circuit_state']} tier={decision['tier']}"
        )
    return 2 if decision.get("action") == "ESCALATE" else 0


AGENTS_SNIPPET_START = "<!-- harness-loop:roles:start -->"
AGENTS_SNIPPET_END = "<!-- harness-loop:roles:end -->"

AGENTS_SNIPPET = f"""{AGENTS_SNIPPET_START}
## 多 Harness 协作角色（默认口径，均调用 `{SKILL_NAME}`）

- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。
- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。
- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级，按根因收口至阻断清零），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。
{AGENTS_SNIPPET_END}
"""


KNOWN_STOCK_SNIPPET_HEADINGS: frozenset[str] = frozenset(
    {
        f"## 多 Harness 协作角色（默认口径，均调用 `{SKILL_NAME}`）",
    }
)

# Exact verbatim shipped role bullets (baseline 92f44f0 + current AGENTS_SNIPPET) for zero-loss legacy migration.
KNOWN_STOCK_ROLE_BULLETS: dict[str, str] = {
    # Baseline 92f44f0 verbatim lines
    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。": "agy",
    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。": "claude",
    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。": "codex",
    # Current AGENTS_SNIPPET verbatim lines (if markers were manually removed)
    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级，按根因收口至阻断清零），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。": "codex",
}


def _split_cm_lines(text: str) -> list[str]:
    """Split text strictly on CommonMark §2.2 line endings (`\\r\\n`, `\\n`, `\\r`), NEVER on `\\u0085`/`\\u2028`/`\\x0c`."""
    if not text:
        return []
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = re.search(r"\r\n|\r|\n", text[pos:])
        if m is None:
            out.append(text[pos:])
            break
        end = pos + m.end()
        out.append(text[pos:end])
        pos = end
    return out


def _is_cm_blank_line(raw_no_eol: str) -> bool:
    """CommonMark §2.2 blank line: ONLY empty or ASCII space (`U+0020`) / tab (`U+0009`) — NEVER `U+00A0` NBSP!"""
    return raw_no_eol.strip(" \t") == ""


def _compute_top_level_markdown_mask(lines: list[str]) -> list[bool]:
    """Return per-line boolean mask: True ONLY for top-level Markdown lines outside ALL containers/code/HTML/comments.

    Invariant (#5/#7/#14): tracks CommonMark list-item continuation indentation columns, blockquotes (`>`),
    relative-indented fenced code blocks (`` ``` `` / `~~~`), relative-indented 4-column code blocks (with
    4-column tab stops), CommonMark raw HTML blocks (Type 1 `<pre>`/`<script>`/`<style>`/`<textarea>`,
    Type 2 `<!-- ... -->`, Type 3 `<? ... ?>`, Type 4 `<![A-Z]...>`, Type 5 `<![CDATA[...]]>`,
    Type 6 block HTML tags like `<details>`/`<div>`/`<table>`, and Type 7 standalone tags like `<span>` until
    ASCII blank line) plus §4.7 link reference definitions so archived examples are NEVER mistaken for active directives!
    """
    mask: list[bool] = [False] * len(lines)
    list_cols: list[int] = []
    in_fence = ""
    fence_list_depth = 0
    in_comment = False
    comment_list_depth = 0
    in_html_raw_close: re.Pattern[str] | None = None
    html_raw_depth = 0
    in_html_type6 = False
    html_type6_depth = 0
    list_marker_re = re.compile(r"^([-*+]|\d{1,9}[.)])([ \t]+|$)", re.ASCII)
    open_fence_re = re.compile(r"^(`{3,}|~{3,})(.*)$", re.ASCII)
    html_type1_re = re.compile(r"^<(pre|script|style|textarea)(?:[ \t>]|$)", re.IGNORECASE | re.ASCII)
    html_type3_re = re.compile(r"^<\?", re.ASCII)
    html_type4_re = re.compile(r"^<![A-Za-z]", re.ASCII)
    html_type5_re = re.compile(r"^<!\[CDATA\[", re.ASCII)
    html_type6_re = re.compile(
        r"^</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|"
        r"dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|"
        r"h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|"
        r"ol|optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|"
        r"title|tr|track|ul)(?:[ \t/>]|$)",
        re.IGNORECASE | re.ASCII,
    )
    # CommonMark §4.6 HTML Block Type 7: complete open tag or closing tag alone on a line (cannot interrupt a paragraph)
    html_type7_re = re.compile(
        r"^(?:"
        r"<[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*(?:[ \t]*=[ \t]*(?:[^ \t\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*[ \t]*/?>"
        r"|</[A-Za-z][A-Za-z0-9-]*[ \t]*>"
        r")[ \t]*$",
        re.ASCII,
    )
    atx_heading_re = re.compile(r"^#{1,6}(?:[ \t]|$)", re.ASCII)
    thematic_break_re = re.compile(r"^(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$", re.ASCII)
    setext_underline_re = re.compile(r"^(?:=+|-+)[ \t]*$", re.ASCII)
    prev_was_paragraph = False

    def _indent_cols(s: str, start_col: int = 0) -> tuple[int, int]:
        col = start_col
        idx = 0
        for ch in s:
            if ch == " ":
                col += 1
                idx += 1
            elif ch == "\t":
                col += 4 - (col % 4)
                idx += 1
            else:
                break
        return col, idx

    def _strip_cols(s: str, target_cols: int) -> tuple[str, int]:
        col = 0
        idx = 0
        n = len(s)
        while idx < n and col < target_cols:
            ch = s[idx]
            if ch == " ":
                col += 1
                idx += 1
            elif ch == "\t":
                nxt = col + (4 - (col % 4))
                if nxt > target_cols:
                    rem_spaces = nxt - target_cols
                    return (" " * rem_spaces) + s[idx + 1 :], target_cols
                col = nxt
                idx += 1
            else:
                break
        return s[idx:], col

    def _match_commonmark_link_ref_def(start_idx: int, container_col_cur: int, first_rest: str) -> int:
        """Exact CommonMark 0.31.2 §4.7 link reference definition parser starting at `start_idx`.

        Handles multiline labels (up to 999 chars), backslash escapes (`\\]`, `\\[`, `\\\\`),
        pointy/balanced-paren destinations, multiline quoted/parenthesized titles (`"..."`, `'...'`, `(...)`),
        and exact §4.7 next-line title backtracking. Returns number of lines consumed (>= 1), or 0 if invalid.
        """
        n_lines = len(lines)

        def _get_line(idx: int) -> str | None:
            if idx == start_idx:
                return first_rest if not _is_cm_blank_line(first_rest) else None
            if idx >= n_lines:
                return None
            r = lines[idx].rstrip("\r\n")
            if _is_cm_blank_line(r):
                return None
            if container_col_cur > 0:
                c_ind, _ = _indent_cols(r)
                if c_ind < container_col_cur:
                    return None
                r, _ = _strip_cols(r, container_col_cur)
            return r

        s0 = _get_line(start_idx)
        if s0 is None:
            return 0
        rcol0, p = _indent_cols(s0, start_col=container_col_cur)
        if (rcol0 - container_col_cur) > 3 or p >= len(s0) or s0[p] != "[":
            return 0
        p += 1

        # 1. Link label: 1..999 chars, >=1 non-ws, no unescaped '['/']', no blank line, followed by ':'
        cur_idx = start_idx
        cur_line = s0
        label_chars = 0
        has_non_ws = False
        closed_label = False
        while True:
            while p < len(cur_line):
                ch = cur_line[p]
                if ch == "\\":
                    has_non_ws = True
                    p += 1
                    label_chars += 1
                    if p < len(cur_line):
                        p += 1
                        label_chars += 1
                elif ch == "[":
                    return 0
                elif ch == "]":
                    p += 1
                    closed_label = True
                    break
                else:
                    if ch not in (" ", "\t"):
                        has_non_ws = True
                    p += 1
                    label_chars += 1
                if label_chars > 999:
                    return 0
            if closed_label:
                break
            cur_idx += 1
            nxt = _get_line(cur_idx)
            if nxt is None:
                return 0
            cur_line = nxt
            p = 0
            label_chars += 1
            if label_chars > 999:
                return 0

        if not has_non_ws or label_chars > 999:
            return 0
        if p >= len(cur_line) or cur_line[p] != ":":
            return 0
        p += 1

        # 2. Optional spaces/tabs and up to ONE line ending before destination
        while p < len(cur_line) and cur_line[p] in (" ", "\t"):
            p += 1
        if p >= len(cur_line):
            cur_idx += 1
            nxt = _get_line(cur_idx)
            if nxt is None:
                return 0
            cur_line = nxt
            p = 0
            while p < len(cur_line) and cur_line[p] in (" ", "\t"):
                p += 1
        if p >= len(cur_line):
            return 0

        # 3. Link destination (CommonMark §6.3)
        if cur_line[p] == "<":
            p += 1
            closed_dest = False
            while p < len(cur_line):
                ch = cur_line[p]
                if ch == "\\":
                    p += 1
                    if p < len(cur_line):
                        p += 1
                elif ch == "<":
                    return 0
                elif ch == ">":
                    p += 1
                    closed_dest = True
                    break
                else:
                    p += 1
            if not closed_dest:
                return 0
        else:
            dest_start = p
            paren_depth = 0
            while p < len(cur_line):
                ch = cur_line[p]
                oc = ord(ch)
                if oc <= 0x20 or oc == 0x7F:
                    break
                if ch == "\\":
                    p += 1
                    if p < len(cur_line) and 0x21 <= ord(cur_line[p]) <= 0x7E:
                        p += 1
                elif ch == "(":
                    paren_depth += 1
                    if paren_depth > 32:
                        return 0
                    p += 1
                elif ch == ")":
                    if paren_depth == 0:
                        return 0
                    paren_depth -= 1
                    p += 1
                else:
                    p += 1
            if p == dest_start or paren_depth != 0:
                return 0

        dest_end_idx = cur_idx
        dest_end_p = p
        dest_end_line = cur_line
        dest_rest_is_ws = dest_end_line[dest_end_p:].strip(" \t") == ""

        def _parse_title(t_idx: int, t_line: str, t_p: int) -> int | None:
            if t_p >= len(t_line):
                return None
            opener = t_line[t_p]
            if opener == '"':
                closer = '"'
            elif opener == "'":
                closer = "'"
            elif opener == "(":
                closer = ")"
            else:
                return None
            t_p += 1
            while True:
                while t_p < len(t_line):
                    ch = t_line[t_p]
                    if ch == "\\":
                        t_p += 1
                        if t_p < len(t_line):
                            t_p += 1
                    elif opener == "(" and ch == "(":
                        return None
                    elif ch == closer:
                        t_p += 1
                        return t_idx if t_line[t_p:].strip(" \t") == "" else None
                    else:
                        t_p += 1
                t_idx += 1
                nxt_t = _get_line(t_idx)
                if nxt_t is None:
                    return None
                t_line = nxt_t
                t_p = 0

        # 4. Optional link title with exact CommonMark §4.7 same-line vs next-line backtracking
        if not dest_rest_is_ws:
            if dest_end_line[dest_end_p] not in (" ", "\t"):
                return 0
            tp = dest_end_p
            while tp < len(dest_end_line) and dest_end_line[tp] in (" ", "\t"):
                tp += 1
            t_end = _parse_title(dest_end_idx, dest_end_line, tp)
            if t_end is None:
                return 0
            return (t_end - start_idx) + 1

        nxt_after_dest = _get_line(dest_end_idx + 1)
        if nxt_after_dest is not None:
            tp = 0
            while tp < len(nxt_after_dest) and nxt_after_dest[tp] in (" ", "\t"):
                tp += 1
            t_end = _parse_title(dest_end_idx + 1, nxt_after_dest, tp)
            if t_end is not None:
                return (t_end - start_idx) + 1
        return (dest_end_idx - start_idx) + 1

    def _advance_html_comment(text_seg: str, cur_in_comment: bool) -> bool:
        # Strip inline backtick code spans when outside an HTML comment so prose like `` `<!--` `` cannot open one.
        seg = text_seg if cur_in_comment else re.sub(r"(`+).*?\1", "", text_seg)
        pos = 0
        n = len(seg)
        cur = cur_in_comment
        while pos < n:
            if not cur:
                idx = seg.find("<!--", pos)
                if idx < 0:
                    break
                cur = True
                pos = idx + 4
            else:
                idx = seg.find("-->", pos)
                if idx < 0:
                    break
                cur = False
                pos = idx + 3
        return cur

    i = 0
    while i < len(lines):
        line = lines[i]
        raw = line.rstrip("\r\n")
        if _is_cm_blank_line(raw):
            # CommonMark §2.2: ONLY ASCII space/tab blank line terminates Type 6 & Type 7 HTML blocks (NOT U+00A0 NBSP!)
            in_html_type6 = False
            prev_was_paragraph = False
            i += 1
            continue

        col, _ = _indent_cols(raw)
        # Pop any list-item container whose required continuation column exceeds this non-blank line's indentation
        while list_cols and col < list_cols[-1]:
            list_cols.pop()
            if in_fence and len(list_cols) < fence_list_depth:
                in_fence = ""
            if in_comment and len(list_cols) < comment_list_depth:
                in_comment = False
            if in_html_raw_close is not None and len(list_cols) < html_raw_depth:
                in_html_raw_close = None
            if in_html_type6 and len(list_cols) < html_type6_depth:
                in_html_type6 = False

        container_col = list_cols[-1] if list_cols else 0
        rest, _ = _strip_cols(raw, container_col)
        rel_col, rest_idx = _indent_cols(rest, start_col=container_col)
        rel_indent = rel_col - container_col
        rest_trimmed = rest[rest_idx:]

        in_any_raw = bool(in_fence) or in_comment or (in_html_raw_close is not None) or in_html_type6

        # Blockquote lines (`>`) are never top-level and cannot leak fences/comments/HTML blocks out to top level
        if not in_any_raw and rel_indent <= 3 and rest_trimmed.startswith(">"):
            prev_was_paragraph = False
            i += 1
            continue

        # Nested or top-level list items: push continuation column and inspect inline remainder on the same line
        opened_list_on_line = False
        while not in_any_raw and rel_indent <= 3:
            m_list = list_marker_re.match(rest_trimmed)
            if not m_list:
                break
            opened_list_on_line = True
            prev_was_paragraph = False
            marker = m_list.group(1)
            ws_after = m_list.group(2)
            after_marker_col = rel_col + len(marker)
            if not ws_after:
                content_col = after_marker_col + 1
                rest = ""
            else:
                ws_end_col, _ = _indent_cols(ws_after, start_col=after_marker_col)
                ws_width = ws_end_col - after_marker_col
                if ws_width >= 5:
                    content_col = after_marker_col + 1
                    rest = (" " * (ws_width - 1)) + rest_trimmed[m_list.end() :]
                else:
                    content_col = after_marker_col + ws_width
                    rest = rest_trimmed[m_list.end() :]
            list_cols.append(content_col)
            container_col = content_col
            rel_col, rest_idx = _indent_cols(rest, start_col=container_col)
            rel_indent = rel_col - container_col
            rest_trimmed = rest[rest_idx:]

        # CommonMark §4.4: indented code block cannot interrupt a paragraph
        is_indented_code = (not in_any_raw) and (not prev_was_paragraph) and (rel_indent >= 4)

        # CommonMark §4.7: multi-line link reference definition cannot interrupt a paragraph and is NOT a paragraph itself!
        if (
            not in_any_raw
            and not is_indented_code
            and not prev_was_paragraph
            and rel_indent <= 3
            and rest_trimmed.startswith("[")
        ):
            lrd_consumed = _match_commonmark_link_ref_def(i, container_col, rest)
            if lrd_consumed > 0:
                prev_was_paragraph = False
                i += lrd_consumed
                continue

        # Check whether this line OPENS a CommonMark raw HTML block (Type 1, 3, 4, 5, 6, or 7) before setting mask!
        opened_raw_html = False
        if not in_any_raw and not is_indented_code and rel_indent <= 3 and rest_trimmed:
            m_t1 = html_type1_re.match(rest_trimmed)
            if m_t1:
                opened_raw_html = True
                close_re = re.compile(rf"</{re.escape(m_t1.group(1))}>", re.IGNORECASE)
                if not close_re.search(rest_trimmed[m_t1.end() :]):
                    in_html_raw_close = close_re
                    html_raw_depth = len(list_cols)
            elif html_type3_re.match(rest_trimmed):
                opened_raw_html = True
                if "?>" not in rest_trimmed[2:]:
                    in_html_raw_close = re.compile(r"\?>")
                    html_raw_depth = len(list_cols)
            elif html_type5_re.match(rest_trimmed):
                opened_raw_html = True
                if "]]>" not in rest_trimmed[9:]:
                    in_html_raw_close = re.compile(r"]]>")
                    html_raw_depth = len(list_cols)
            elif html_type4_re.match(rest_trimmed):
                opened_raw_html = True
                if ">" not in rest_trimmed[2:]:
                    in_html_raw_close = re.compile(r">")
                    html_raw_depth = len(list_cols)
            elif html_type6_re.match(rest_trimmed) or (not prev_was_paragraph and html_type7_re.match(rest_trimmed)):
                opened_raw_html = True
                in_html_type6 = True
                html_type6_depth = len(list_cols)

        if not opened_list_on_line and not list_cols and not in_any_raw and not is_indented_code and not opened_raw_html:
            mask[i] = True

        # Advance open raw-block states for subsequent lines
        if in_fence:
            prev_was_paragraph = False
            if rel_indent <= 3:
                m_close = open_fence_re.match(rest_trimmed)
                if (
                    m_close
                    and m_close.group(1)[0] == in_fence[0]
                    and len(m_close.group(1)) >= len(in_fence)
                    and _is_cm_blank_line(m_close.group(2))
                ):
                    in_fence = ""
        elif in_comment:
            prev_was_paragraph = False
            in_comment = _advance_html_comment(rest_trimmed, True)
        elif in_html_raw_close is not None and not opened_raw_html:
            prev_was_paragraph = False
            if in_html_raw_close.search(rest_trimmed):
                in_html_raw_close = None
        elif in_html_type6 or opened_raw_html:
            prev_was_paragraph = False
        elif not is_indented_code and rest_trimmed:
            m_open = open_fence_re.match(rest_trimmed)
            if rel_indent <= 3 and m_open and not (m_open.group(1)[0] == "`" and "`" in m_open.group(2)):
                in_fence = m_open.group(1)
                fence_list_depth = len(list_cols)
                prev_was_paragraph = False
            else:
                nxt_comment = _advance_html_comment(rest_trimmed, False)
                if nxt_comment:
                    in_comment = True
                    comment_list_depth = len(list_cols)
                    prev_was_paragraph = False
                elif prev_was_paragraph and rel_indent <= 3 and setext_underline_re.match(rest_trimmed):
                    # CommonMark §4.3 Setext heading underline closes the preceding paragraph!
                    prev_was_paragraph = False
                elif rel_indent <= 3 and (
                    atx_heading_re.match(rest_trimmed)
                    or thematic_break_re.match(rest_trimmed)
                    or rest_trimmed.startswith("<!--")
                ):
                    prev_was_paragraph = False
                else:
                    prev_was_paragraph = True
        else:
            prev_was_paragraph = False
        i += 1

    return mask


def _find_agents_snippet_span(text: str) -> tuple[int, int] | None:
    """Locate the exact line span `[start_line, end_line_exclusive)` of the owned AGENTS_SNIPPET block.

    Invariant (#5/#7/#14):
    - Uses CommonMark container/code/comment tracking (`_compute_top_level_markdown_mask`) so examples inside
      list items, blockquotes, fenced code blocks, indented code blocks, or HTML comments are NEVER mutated.
    - Prefers explicit `<!-- harness-loop:roles:start -->` .. `<!-- harness-loop:roles:end -->` markers.
    - For legacy unmarked blocks starting with `## 多 Harness 协作角色`, consumes ONLY the heading line plus
      exact verbatim shipped stock bullets (`KNOWN_STOCK_ROLE_BULLETS`), stopping immediately at ANY edited
      or user-authored line (even rules appended onto a stock bullet!), Setext heading, or subsection!
    """
    lines = _split_cm_lines(text)
    top_mask = _compute_top_level_markdown_mask(lines)

    def _is_top_indented_code(line: str) -> bool:
        col = 0
        for ch in line:
            if ch == " ":
                col += 1
            elif ch == "\t":
                col += 4 - (col % 4)
            else:
                break
        return col >= 4

    # Pass 1: explicit markers strictly at top-level Markdown context
    marker_start = -1
    for i, line in enumerate(lines):
        if not top_mask[i]:
            continue
        stripped = line.rstrip("\r\n").strip(" \t")
        if stripped == AGENTS_SNIPPET_START:
            marker_start = i
        elif marker_start >= 0 and stripped == AGENTS_SNIPPET_END:
            return marker_start, i + 1

    # Pass 2: legacy unmarked heading strictly at top-level Markdown context — match ONLY exact
    # verbatim shipped heading (`KNOWN_STOCK_SNIPPET_HEADINGS`) AND exact verbatim shipped stock bullets
    # (`KNOWN_STOCK_ROLE_BULLETS`), so archived list examples, comments, code blocks, or edited bullets survive!
    for i, line in enumerate(lines):
        if top_mask[i] and line.rstrip("\r\n").strip(" \t") in KNOWN_STOCK_SNIPPET_HEADINGS:
            end = i + 1
            seen_harnesses: set[str] = set()
            while end < len(lines):
                ln = lines[end]
                st = ln.rstrip("\r\n").strip(" \t")
                if not st:
                    nxt = end + 1
                    while nxt < len(lines) and _is_cm_blank_line(lines[nxt].rstrip("\r\n")):
                        nxt += 1
                    nxt_h = (
                        KNOWN_STOCK_ROLE_BULLETS.get(lines[nxt].rstrip("\r\n").strip(" \t"), "")
                        if (nxt < len(lines) and not _is_top_indented_code(lines[nxt]))
                        else ""
                    )
                    if nxt_h and nxt_h not in seen_harnesses:
                        end += 1
                        continue
                    break
                if _is_top_indented_code(ln):
                    break
                # Stop before any Setext heading (current non-empty line followed by `===` or `---`)
                if end + 1 < len(lines) and re.match(r"^[ ]{0,3}(=+|-+)[ \t]*(?:\r\n|\r|\n)?$", lines[end + 1]):
                    break
                cur_h = KNOWN_STOCK_ROLE_BULLETS.get(st, "")
                if cur_h and cur_h not in seen_harnesses:
                    seen_harnesses.add(cur_h)
                    end += 1
                    continue
                break
            return i, end
    return None


def cmd_snippet(args: argparse.Namespace) -> int:
    """Print or idempotently append/update the 3-line multi-harness AGENTS.md snippet."""
    append_target = (args.append or "").strip()
    if not append_target:
        if args.json:
            print(json.dumps({"ok": True, "snippet": AGENTS_SNIPPET}, ensure_ascii=False, indent=2))
        else:
            print(AGENTS_SNIPPET.rstrip())
        return 0

    target = Path(append_target).expanduser().resolve()
    if target.is_dir():
        agents_path = target / "AGENTS.md"
    elif target.exists() or target.suffix.lower() == ".md":
        agents_path = target
    else:
        raise FileNotFoundError(
            f"Target repository directory not found: {target} (pass an existing repo directory or a .md file path)"
        )
    if agents_path.is_symlink():
        agents_path = agents_path.resolve()
    if not agents_path.parent.exists():
        raise FileNotFoundError(f"Target directory not found: {agents_path.parent}")

    update_existing = bool(getattr(args, "update", False))
    with _path_advisory_lock(agents_path):
        if agents_path.exists():
            snap_stat = os.stat(str(agents_path))
            snap_bytes = agents_path.read_bytes()
            existing = snap_bytes.decode("utf-8", errors="replace")
            span = _find_agents_snippet_span(existing)
            if span is not None:
                if update_existing:
                    lines = _split_cm_lines(existing)
                    s_idx, e_idx = span
                    rep_block = AGENTS_SNIPPET
                    if e_idx < len(lines) and not _is_cm_blank_line(lines[e_idx].rstrip("\r\n")):
                        rep_block = AGENTS_SNIPPET + "\n"
                    new_text = "".join(lines[:s_idx]) + rep_block + "".join(lines[e_idx:])
                    _atomic_write_text(
                        agents_path,
                        new_text.rstrip(" \t\r\n") + "\n",
                        sync=True,
                        expected_stat=snap_stat,
                        expected_bytes=snap_bytes,
                    )
                    status = "updated"
                else:
                    status = "already_present"
            else:
                sep = "" if not existing or existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
                _atomic_write_text(
                    agents_path,
                    existing + sep + AGENTS_SNIPPET,
                    sync=True,
                    expected_stat=snap_stat,
                    expected_bytes=snap_bytes,
                )
                status = "appended"
        else:
            _atomic_write_text(agents_path, "# AGENTS.md\n\n" + AGENTS_SNIPPET, sync=True, exclusive=True)
            status = "created"

    out = {"ok": True, "status": status, "path": str(agents_path)}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"[{status}] {agents_path}")
    return 0


def _probe_bin_version(bin_path: str | None, flag: str = "--version") -> str:
    """Best-effort short version line for doctor checks."""
    if not bin_path:
        return ""
    try:
        r = subprocess.run([bin_path, flag], capture_output=True, text=True, timeout=4, check=False)
        raw = (r.stdout or "").strip() or (r.stderr or "").strip()
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("(node:") and not line.startswith("(Use "):
                return line[:120]
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def cmd_doctor(args: argparse.Namespace) -> int:
    """Read-only environment, binary, multi-harness, symlink, and brain-root self-check."""
    skill_root = Path(__file__).resolve().parent.parent
    canonical_real = os.path.realpath(str(skill_root))
    fresh = bool(getattr(args, "fresh", False))
    repo_arg = getattr(args, "repo", None)

    # Parallel fingerprint-cached probe across all registered harnesses!
    harness_probes = hreg.probe_harnesses(
        repo=repo_arg,
        trust_repo=bool(getattr(args, "trust_repo", False)),
        include_presets=True,
        fresh=fresh,
    )
    probe_by_id = {p["id"]: p for p in harness_probes}

    # Preserve exact `binaries` schema for agy/claude/codex/tmux/git/pgrep + add all local harnesses
    binaries: dict[str, dict[str, Any]] = {}
    for h_id in BUILTIN_HARNESSES:
        p = probe_by_id.get(h_id)
        if p:
            binaries[h_id] = {
                "installed": bool(p["installed"]),
                "path": p.get("path") or "",
                "version": p.get("version") or "",
                "acp_supported": bool(p.get("acp_supported")),
                "readonly_tier": p.get("readonly_tier") or "",
                "cached": bool(p.get("cached")),
            }

    # Probe system tools in parallel only on cache miss (lightweight)
    sys_tools = {
        "tmux": (tmux_bin(), "-V"),
        "git": (shutil.which("git"), "--version"),
        "pgrep": (shutil.which("pgrep"), ""),
        "acpx": (hreg.detect_acpx_binary(), "--version"),
        "sandbox-exec": (acp_mod.SANDBOX_EXEC_BIN if acp_mod.sandbox_exec_available() else None, ""),
    }
    sys_cache = {} if fresh else hreg._load_probe_cache()
    sys_updates: dict[str, dict[str, Any]] = {}
    for name, (path, vflag) in sys_tools.items():
        version = ""
        if path and vflag:
            fp = hreg._binary_fingerprint(path)
            ck = f"sys:{name}|{fp[0]}" if fp else ""
            cv = sys_cache.get(ck) if ck and not fresh else None
            if fp and isinstance(cv, dict) and cv.get("mtime_ns") == fp[1] and cv.get("ino") == fp[2] and cv.get("size") == fp[3]:
                version = str(cv.get("version") or "")
            else:
                version = _probe_bin_version(path, vflag)
                if fp and ck:
                    sys_updates[ck] = {"mtime_ns": fp[1], "ino": fp[2], "size": fp[3], "version": version}
        binaries[name] = {
            "installed": bool(path),
            "path": path or "",
            "version": version,
        }
    if sys_updates:
        merged_sc = hreg._load_probe_cache()
        merged_sc.update(sys_updates)
        hreg._save_probe_cache(merged_sc)

    mount_paths = {
        "canonical": Path.home() / ".agents" / "skills" / SKILL_NAME,
        "claude": Path.home() / ".claude" / "skills" / SKILL_NAME,
        "codex": Path.home() / ".codex" / "skills" / SKILL_NAME,
        "antigravity": Path.home() / ".gemini" / "config" / "skills" / SKILL_NAME,
        "antigravity_cli": Path.home() / ".gemini" / "antigravity-cli" / "skills" / SKILL_NAME,
    }
    skill_mounts: dict[str, dict[str, Any]] = {}
    for label, mp in mount_paths.items():
        try:
            exists = mp.exists()
            is_sym = mp.is_symlink()
            real = os.path.realpath(str(mp)) if exists else ""
        except OSError:
            exists = False
            is_sym = False
            real = ""
        skill_mounts[label] = {
            "path": str(mp),
            "exists": exists,
            "is_symlink": is_sym,
            "realpath": real,
            "matches_canonical": bool(exists and real == canonical_real),
        }

    def _safe_exists(p: Path) -> bool:
        try:
            return p.exists()
        except OSError:
            return False

    installed_harnesses = [p["id"] for p in harness_probes if p.get("installed")]
    report = {
        "ok": True,
        "python_version": sys.version.split()[0],
        "skill_root": str(skill_root),
        "installed_harnesses": installed_harnesses,
        "harnesses_count": len(harness_probes),
        "harnesses": harness_probes,
        "binaries": binaries,
        "skill_mounts": skill_mounts,
        "agy_brain_roots": {
            "desktop": {"path": str(AGY_BRAIN_ROOT), "exists": _safe_exists(AGY_BRAIN_ROOT)},
            "cli": {"path": str(AGY_CLI_BRAIN_ROOT), "exists": _safe_exists(AGY_CLI_BRAIN_ROOT)},
        },
    }

    if getattr(args, "compact", False):
        compact_doc = {
            "ok": True,
            "compact": True,
            "installed_harnesses": installed_harnesses,
            "acp_harnesses": [p["id"] for p in harness_probes if p.get("installed") and p.get("acp_supported")],
            "sandbox_exec": acp_mod.sandbox_exec_available(),
            "acpx": bool(hreg.detect_acpx_binary()),
        }
        print(json.dumps(compact_doc, ensure_ascii=False, separators=(",", ":")))
        return 0

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"=== {SKILL_NAME} doctor ===")
    print(f"Python: {report['python_version']}")
    print(f"Skill Root: {report['skill_root']}")
    print(f"Installed Harnesses ({len(installed_harnesses)}): {', '.join(installed_harnesses) or 'none'}")
    print("\n[Binaries]")
    for name, info in binaries.items():
        if info["installed"]:
            ver = f" ({info['version']})" if info["version"] else ""
            extra_tag = " [ACP]" if info.get("acp_supported") else ""
            print(f"  OK  {name}: {info['path']}{ver}{extra_tag}")
        else:
            print(f"  --  {name}: not found")
    print("\n[Skill Mounts]")
    for label, info in skill_mounts.items():
        mark = "OK" if info["matches_canonical"] else ("WARN" if info["exists"] else "--")
        print(f"  {mark:4s} {label}: {info['path']} -> {info['realpath'] or 'missing'}")
    print("\n[AGY Brain Roots]")
    for k, info in report["agy_brain_roots"].items():
        print(f"  {'OK' if info['exists'] else '--':4s} {k}: {info['path']}")
    return 0


def cmd_harnesses_list(args: argparse.Namespace) -> int:
    repo_arg = getattr(args, "repo", None)
    trust_repo = bool(getattr(args, "trust_repo", False))
    rows = hreg.probe_harnesses(
        repo=repo_arg,
        trust_repo=trust_repo,
        include_presets=not bool(getattr(args, "builtin_only", False)),
        fresh=bool(getattr(args, "fresh", False)),
    )
    if getattr(args, "installed_only", False):
        rows = [r for r in rows if r.get("installed")]
    if getattr(args, "compact", False):
        print(json.dumps(perf_mod.format_compact_harnesses(rows), ensure_ascii=False, separators=(",", ":")))
        return 0
    if args.json:
        print(json.dumps({"ok": True, "count": len(rows), "harnesses": rows}, ensure_ascii=False, indent=2))
        return 0
    for r in rows:
        mark = "OK" if r.get("installed") else "--"
        acp_tag = "ACP" if r.get("acp_supported") else "CLI"
        ver = (r.get("version") or "-") if r.get("installed") else (
            f"({r.get('identity_note')})" if r.get("identity_note") not in ("", "ok", "not_found") else "-"
        )
        print(f"  {mark}  {r['id']:14s} [{r['origin']:12s}] [{acp_tag:3s}] ro={r['readonly_tier']:26s} {ver[:48]}")
    return 0


def cmd_harnesses_probe(args: argparse.Namespace) -> int:
    repo_arg = getattr(args, "repo", None)
    trust_repo = bool(getattr(args, "trust_repo", False))
    h_ids = [h.strip().lower() for h in (getattr(args, "harness", "") or "").split(",") if h.strip()] or None
    rows = hreg.probe_harnesses(
        repo=repo_arg,
        trust_repo=trust_repo,
        harness_ids=h_ids,
        fresh=bool(getattr(args, "fresh", False)),
    )
    if getattr(args, "acp_handshake", False):
        wd = Path(repo_arg or ".").resolve()
        reg = hreg.load_harness_registry(repo=repo_arg, trust_repo=trust_repo)
        for r in rows:
            spec = reg.get(r["id"])
            if r.get("installed") and spec and spec.trusted and "acp" in spec.transports and r.get("path"):
                r["acp_handshake"] = acp_mod.probe_acp_handshake([r["path"], *spec.acp_argv], wd, timeout=10.0)
    if args.json:
        print(json.dumps({"ok": True, "count": len(rows), "harnesses": rows}, ensure_ascii=False, indent=2))
        return 0
    for r in rows:
        mark = "OK" if r.get("installed") else "--"
        hs = r.get("acp_handshake")
        hs_txt = f" acp_v{hs.get('protocol_version')} ({hs.get('elapsed_ms')}ms)" if isinstance(hs, dict) and hs.get("ok") else ""
        print(f"  {mark}  {r['id']:14s} path={r.get('path') or '-'} cached={r.get('cached')}{hs_txt}")
    return 0


def cmd_harnesses_show(args: argparse.Namespace) -> int:
    spec = hreg.resolve_harness_spec(
        args.harness_id,
        repo=getattr(args, "repo", None),
        trust_repo=bool(getattr(args, "trust_repo", False)),
    )
    probe = hreg.probe_single_harness(
        spec.id,
        repo=getattr(args, "repo", None),
        trust_repo=bool(getattr(args, "trust_repo", False)),
        fresh=bool(getattr(args, "fresh", False)),
    )
    out = {"ok": True, "spec": spec.to_dict(), "probe": probe}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_harnesses_sync_registry(args: argparse.Namespace) -> int:
    url = str(getattr(args, "url", "") or "").strip() or hreg.OFFICIAL_ACP_REGISTRY_URL
    res = hreg.sync_official_acp_registry(url=url)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_loopd(args: argparse.Namespace) -> int:
    sock = Path(args.socket).expanduser().resolve() if (getattr(args, "socket", "") or "").strip() else loopd_mod.get_daemon_socket_path()
    action = str(args.loopd_cmd or "").strip()
    if action == "start":
        res = loopd_mod.start_daemon_background(idle_timeout=float(args.idle_timeout), sock_path=sock)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if action == "stop":
        res = loopd_mod.stop_daemon(sock_path=sock)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    res = loopd_mod.daemon_status(sock_path=sock)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_build_fast(args: argparse.Namespace) -> int:
    import compileall

    scripts_dir = Path(__file__).resolve().parent
    src_c = scripts_dir / "fast_client.c"
    bin_dir = scripts_dir / "bin"
    out_bin = bin_dir / "loopctl-fast"
    cc_bin = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    pyc_ok = bool(compileall.compile_dir(str(scripts_dir), maxlevels=1, quiet=1))
    if not cc_bin:
        out = {
            "ok": False,
            "compiled_c": False,
            "pyc_compiled": pyc_ok,
            "error": "No C compiler (cc/clang/gcc) found in PATH; falling back to Python CLI",
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1
    bin_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [cc_bin, "-O2", "-Wall", "-Wextra", "-o", str(out_bin), str(src_c)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        out = {
            "ok": False,
            "compiled_c": False,
            "pyc_compiled": pyc_ok,
            "compiler": cc_bin,
            "stderr": (proc.stderr or "").strip(),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1
    try:
        os.chmod(str(out_bin), 0o755)
    except OSError:
        pass
    out = {
        "ok": True,
        "compiled_c": True,
        "pyc_compiled": pyc_ok,
        "compiler": cc_bin,
        "binary": str(out_bin),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Multi-harness traceable loop controller (Antigravity, Claude Code, Codex & extensible harnesses)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def _add_ultracode_args(p: argparse.ArgumentParser) -> None:
        group = p.add_mutually_exclusive_group()
        group.add_argument("--ultracode", dest="ultracode", action="store_true", default=None)
        group.add_argument("--no-ultracode", dest="ultracode", action="store_false")

    def _add_tmux_args(p: argparse.ArgumentParser) -> None:
        tgroup = p.add_mutually_exclusive_group()
        tgroup.add_argument("--tmux", dest="tmux", action="store_true", default=None)
        tgroup.add_argument("--no-tmux", dest="tmux", action="store_false")
        p.add_argument("--tmux-session", default="")

    p_init = sub.add_parser("init", help="Initialize a new traceable loop run")
    p_init.add_argument("--repo", default=".")
    p_init.add_argument("--slug", required=True)
    p_init.add_argument("--title", default="")
    p_init.add_argument("--complexity", choices=("complex", "simple"), default="complex")
    p_init.add_argument("--run-id", default="")
    p_init.add_argument("--agy-id", default="")
    p_init.add_argument("--base-commit", default="")
    p_init.add_argument("--docs", default="")
    p_init.add_argument("--architect", default="agy")
    p_init.add_argument("--executor", default="claude")
    p_init.add_argument("--verifier", default="agy")
    p_init.add_argument("--advisor", default="")
    p_init.add_argument("--track", action="append", default=None, help="Bind named track (<name>=<harness>[:<model>])")
    p_init.add_argument("--tmux-session", default="")
    p_init.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS)
    p_init.add_argument("--max-wall-seconds", type=int, default=ep_mod.DEFAULT_MAX_WALL_SECONDS)
    p_init.add_argument("--no-progress-limit", type=int, default=ep_mod.DEFAULT_NO_PROGRESS_THRESHOLD)
    p_init.add_argument("--same-error-limit", type=int, default=ep_mod.DEFAULT_SAME_ROOT_CAUSE_THRESHOLD)
    p_init.add_argument("--max-infra-retries", type=int, default=ep_mod.DEFAULT_MAX_INFRA_RETRIES)
    p_init.add_argument("--dedup-window-sec", type=int, default=ep_mod.DEFAULT_DEDUP_WINDOW_SEC)
    p_init.add_argument("--require-contract", action="store_true")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_roster = sub.add_parser("set-roster", help="Update dynamic role/track/harness/model assignments")
    p_roster.add_argument("--repo", default=".")
    p_roster.add_argument("--run-id", default=None)
    p_roster.add_argument("--role", type=_validate_role_arg_type, default="user")
    p_roster.add_argument("--architect", default="")
    p_roster.add_argument("--executor", default="")
    p_roster.add_argument("--verifier", default="")
    p_roster.add_argument("--advisor", default="")
    p_roster.add_argument("--track", action="append", default=None, help="Update named track (<name>=<harness>[:<model>])")
    p_roster.add_argument("--json", action="store_true")
    p_roster.set_defaults(func=cmd_set_roster)

    p_bind = sub.add_parser("bind-cc", help="Bind a Claude Code session to the current run")
    p_bind.add_argument("--repo", default=".")
    p_bind.add_argument("--run-id", default=None)
    p_bind.add_argument("--session-id", default="")
    p_bind.add_argument("--bg-id", default="")
    p_bind.add_argument("--name", default="")
    p_bind.add_argument("--kind", default="")
    p_bind.add_argument("--json", action="store_true")
    p_bind.set_defaults(func=cmd_bind_cc)

    p_bsess = sub.add_parser("bind-session", help="Bind any harness session to the run")
    p_bsess.add_argument("--repo", default=".")
    p_bsess.add_argument("--run-id", default=None)
    p_bsess.add_argument("--harness", type=_validate_harness_arg_type, required=True)
    p_bsess.add_argument("--session-id", default="")
    p_bsess.add_argument("--model", default="")
    p_bsess.add_argument("--bg-id", default="")
    p_bsess.add_argument("--name", default="")
    p_bsess.add_argument("--kind", default="")
    p_bsess.add_argument("--json", action="store_true")
    p_bsess.set_defaults(func=cmd_bind_session)

    p_rec = sub.add_parser("record", help="Record an event into the shared dialogue ledger")
    p_rec.add_argument("--repo", default=".")
    p_rec.add_argument("--run-id", default=None)
    p_rec.add_argument("--role", type=_validate_role_arg_type, required=True)
    p_rec.add_argument("--event", choices=VALID_EVENTS, required=True)
    p_rec.add_argument("--phase", default=None)
    p_rec.add_argument("--verdict", choices=("PENDING", "PASS", "NEEDS_FIX"), default=None)
    p_rec.add_argument("--summary", required=True)
    p_rec.add_argument("--body", default="")
    p_rec.add_argument("--body-file", default="")
    p_rec.add_argument("--commits", default="")
    p_rec.add_argument("--skip-ux", action="store_true")
    p_rec.add_argument("--allow-dirty", action="store_true")
    p_rec.add_argument("--allow-squashed", action="store_true")
    p_rec.add_argument("--audit-stage", choices=("auto", "full", "cui", "none"), default="auto")
    p_rec.add_argument("--no-stop-workers", action="store_true")
    p_rec.add_argument("--exit-reason-code", choices=ep_mod.EXIT_REASON_CODES, default="")
    p_rec.add_argument("--error-fingerprint", default="")
    p_rec.add_argument("--category", default="")
    p_rec.add_argument("--force", action="store_true")
    p_rec.add_argument("--json", action="store_true")
    p_rec.set_defaults(func=cmd_record)

    p_disp = sub.add_parser("dispatch-cc", help="Launch a Claude Code background session cleanly")
    p_disp.add_argument("--repo", default=".")
    p_disp.add_argument("--run-id", default=None)
    p_disp.add_argument("--prompt", default="")
    p_disp.add_argument("--prompt-file", default="")
    p_disp.add_argument("--name", default="")
    _add_ultracode_args(p_disp)
    p_disp.add_argument("--force", action="store_true")
    p_disp.add_argument("--dry-run", action="store_true")
    p_disp.add_argument("--json", action="store_true")
    p_disp.set_defaults(func=cmd_dispatch_cc)

    p_send = sub.add_parser("send-cc", help="Send rework/follow-up instructions to a Claude Code session")
    p_send.add_argument("--repo", default=".")
    p_send.add_argument("--run-id", default=None)
    p_send.add_argument("--session-id", default="")
    p_send.add_argument("--prompt", default="")
    p_send.add_argument("--prompt-file", default="")
    p_send.add_argument("--event", choices=("rework_to_cc", "handoff_to_cc"), default="rework_to_cc")
    p_send.add_argument("--summary", default="")
    p_send.add_argument("--cmux-target", default="")
    _add_ultracode_args(p_send)
    p_send.add_argument("--force", action="store_true")
    p_send.add_argument("--dry-run", action="store_true")
    p_send.add_argument("--json", action="store_true")
    p_send.set_defaults(func=cmd_send_cc)

    p_cons = sub.add_parser("consult", help="Cross-harness read-only consultation/review (supports comma-separated --to fanout)")
    p_cons.add_argument("--repo", default=".")
    p_cons.add_argument("--workdir", default="")
    p_cons.add_argument("--run-id", default=None)
    p_cons.add_argument("--from", dest="from_role", type=_validate_role_arg_type, required=True)
    p_cons.add_argument("--to", type=_validate_harness_or_list_arg_type, required=True)
    p_cons.add_argument("--transport", choices=("auto", "native_cli", "acp", "acpx"), default="auto", help="Execution transport (auto|native_cli|acp|acpx)")
    p_cons.add_argument("--pool", action="store_true", help="Opt-in warm ACPPool via loopd (requires explicit --session-id)")
    p_cons.add_argument("--concurrency", type=int, default=6, help="Max concurrency when --to lists multiple comma-separated harnesses")
    p_cons.add_argument("--compact", action="store_true", help="Compact JSON output for multi-target fanout")
    p_cons.add_argument("--trust-repo", action="store_true", help="Allow executing repo-defined custom harnesses in .agent-loop/harnesses.json")
    p_cons.add_argument("--allow-cooperative-readonly", action="store_true", help="Explicitly allow cooperative-only read-only consult if OS sandbox-exec is unavailable")
    p_cons.add_argument("--provider", default="", help="Optional CC Switch provider selector (ID or name)")
    p_cons.add_argument("--model", default=None)
    p_cons.add_argument(
        "--reasoning-effort",
        choices=CODEX_REASONING_EFFORTS,
        default="",
        help="Codex reasoning effort override (-c model_reasoning_effort=<level>)",
    )
    p_cons.add_argument("--session-id", default="")
    p_cons.add_argument("--label", default="")
    p_cons.add_argument("--prompt", default="")
    p_cons.add_argument("--prompt-file", default="")
    p_cons.add_argument("--summary", default="")
    p_cons.add_argument("--timeout", type=int, default=300)
    _add_tmux_args(p_cons)
    p_cons.add_argument("--blind-in-memory", action="store_true", help=argparse.SUPPRESS)
    p_cons.add_argument("--blind-scratch-dir", default="", help=argparse.SUPPRESS)
    p_cons.add_argument("--blind-deny-dir", action="append", default=[], help=argparse.SUPPRESS)
    p_cons.add_argument("--allow-nested", action="store_true")
    p_cons.add_argument("--dry-run", action="store_true")
    p_cons.add_argument("--json", action="store_true")
    p_cons.set_defaults(func=cmd_consult)

    p_fan = sub.add_parser("fanout", help="Parallel blind-isolated read-only consultation across multiple harnesses")
    p_fan.add_argument("--repo", default=".")
    p_fan.add_argument("--workdir", default="")
    p_fan.add_argument("--run-id", default=None)
    p_fan.add_argument("--from", dest="from_role", type=_validate_role_arg_type, required=True)
    p_fan.add_argument("--to", type=_validate_harness_or_list_arg_type, required=True, help="Comma-separated target harness IDs")
    p_fan.add_argument("--transport", choices=("auto", "native_cli", "acp", "acpx"), default="auto")
    p_fan.add_argument("--concurrency", type=int, default=6)
    p_fan.add_argument("--trust-repo", action="store_true")
    p_fan.add_argument("--allow-cooperative-readonly", action="store_true")
    p_fan.add_argument("--model", default=None)
    p_fan.add_argument("--reasoning-effort", choices=CODEX_REASONING_EFFORTS, default="")
    p_fan.add_argument("--prompt", default="")
    p_fan.add_argument("--prompt-file", default="")
    p_fan.add_argument("--summary", default="")
    p_fan.add_argument("--timeout", type=int, default=300)
    p_fan.add_argument("--no-tmux", dest="tmux", action="store_false", default=False, help="Fanout runs in-memory without tmux (accepted for compatibility)")
    p_fan.add_argument("--allow-nested", action="store_true")
    p_fan.add_argument("--dry-run", action="store_true")
    p_fan.add_argument("--compact", action="store_true")
    p_fan.add_argument("--json", action="store_true")
    p_fan.set_defaults(func=cmd_fanout)

    p_del = sub.add_parser("delegate", help="Cross-harness write/execution delegation")
    p_del.add_argument("--repo", default=".")
    p_del.add_argument("--workdir", default="")
    p_del.add_argument("--run-id", default=None)
    p_del.add_argument("--from", dest="from_role", type=_validate_role_arg_type, required=True)
    p_del.add_argument("--to", type=_validate_harness_arg_type, required=False, default="")
    p_del.add_argument("--transport", choices=("auto", "native_cli", "acp", "acpx"), default="auto", help="Execution transport (auto|native_cli|acp|acpx)")
    p_del.add_argument("--trust-repo", action="store_true", help="Allow executing repo-defined custom harnesses in .agent-loop/harnesses.json")
    p_del.add_argument("--role-name", default="executor")
    p_del.add_argument("--track", default="")
    p_del.add_argument("--wave", default="")
    p_del.add_argument("--label", default="")
    p_del.add_argument("--provider", default="", help="Optional CC Switch provider selector (ID or name)")
    p_del.add_argument("--fallback", default="", help="Comma-separated CC Switch fallback providers (supports @queue)")
    p_del.add_argument("--recovery-mode", choices=RECOVERY_MODES, default="", help="Session recovery mode on failover")
    p_del.add_argument("--model", default=None)
    p_del.add_argument(
        "--reasoning-effort",
        choices=CODEX_REASONING_EFFORTS,
        default="",
        help="Codex reasoning effort override (-c model_reasoning_effort=<level>)",
    )
    p_del.add_argument("--session-id", default="")
    p_del.add_argument("--name", default="")
    p_del.add_argument("--prompt", default="")
    p_del.add_argument("--prompt-file", default="")
    p_del.add_argument("--summary", default="")
    _add_ultracode_args(p_del)
    _add_tmux_args(p_del)
    mode_grp = p_del.add_mutually_exclusive_group()
    mode_grp.add_argument("--background", dest="sync", action="store_false", default=False)
    mode_grp.add_argument("--sync", dest="sync", action="store_true")
    p_del.add_argument("--sandbox", choices=("workspace-write", "danger-full-access"), default="workspace-write")
    p_del.add_argument("--timeout", type=int, default=600)
    p_del.add_argument("--rework", action="store_true")
    p_del.add_argument("--force", action="store_true")
    p_del.add_argument("--allow-nested", action="store_true")
    p_del.add_argument("--dry-run", action="store_true")
    p_del.add_argument("--json", action="store_true")
    p_del.set_defaults(func=cmd_delegate)

    p_icc = sub.add_parser("inspect-cc", help="Inspect Claude Code session progress (read-only by default)")
    p_icc.add_argument("--repo", default=".")
    p_icc.add_argument("--workdir", default="")
    p_icc.add_argument("--job-id", default="")
    p_icc.add_argument("--run-id", default=None)
    p_icc.add_argument("--session-id", default="")
    p_icc.add_argument("--tail-turns", type=int, default=5)
    p_icc.add_argument("--sync-ledger", action="store_true")
    p_icc.add_argument("--json", action="store_true")
    p_icc.set_defaults(func=cmd_inspect_cc)

    p_icodex = sub.add_parser("inspect-codex", help="Inspect Codex session/rollout progress (read-only by default)")
    p_icodex.add_argument("--repo", default=".")
    p_icodex.add_argument("--workdir", default="")
    p_icodex.add_argument("--job-id", default="")
    p_icodex.add_argument("--run-id", default=None)
    p_icodex.add_argument("--session-id", default="")
    p_icodex.add_argument("--tail-turns", type=int, default=5)
    p_icodex.add_argument("--sync-ledger", action="store_true")
    p_icodex.add_argument("--json", action="store_true")
    p_icodex.set_defaults(func=cmd_inspect_codex)

    p_iagy = sub.add_parser("inspect-agy", help="Inspect Antigravity conversation transcript (read-only)")
    p_iagy.add_argument("--repo", default=None)
    p_iagy.add_argument("--run-id", default=None)
    p_iagy.add_argument("--agy-id", default="")
    p_iagy.add_argument("--last", type=int, default=6)
    p_iagy.add_argument("--json", action="store_true")
    p_iagy.set_defaults(func=cmd_inspect_agy)

    p_insp = sub.add_parser("inspect", help="Unified inspect router for any registered harness")
    p_insp.add_argument("--harness", type=_validate_harness_arg_type, required=True)
    p_insp.add_argument("--repo", default=".")
    p_insp.add_argument("--workdir", default="")
    p_insp.add_argument("--job-id", default="")
    p_insp.add_argument("--run-id", default=None)
    p_insp.add_argument("--session-id", default="")
    p_insp.add_argument("--agy-id", default="")
    p_insp.add_argument("--tail-turns", type=int, default=5)
    p_insp.add_argument("--last", type=int, default=None)
    p_insp.add_argument("--sync-ledger", action="store_true")
    p_insp.add_argument("--json", action="store_true")
    p_insp.set_defaults(func=cmd_inspect)

    p_view = sub.add_parser("view", help="Print readable Claude/Codex/AGY conversations and terminal commands")
    p_view.add_argument("--repo", default=None)
    p_view.add_argument("--run-id", default=None)
    p_view.add_argument("--agy-id", default="")
    p_view.add_argument("--claude-id", default="")
    p_view.add_argument("--codex-id", default="")
    p_view.add_argument("--job-id", default="")
    p_view.add_argument("--target", choices=("all", "dialogue", "claude", "codex", "agy"), default="all")
    p_view.add_argument("--last", type=int, default=10)
    p_view.add_argument("--full", action="store_true")
    p_view.add_argument("--compact", action="store_true", help="Token-minimal delta JSON output")
    p_view.add_argument("--since", default="", help="Incremental event cursor (integer index or `ev:<N>`)")
    p_view.add_argument("--json", action="store_true")
    p_view.set_defaults(func=cmd_view)

    p_watch = sub.add_parser("watch", help="Zero-token local monitor waiting for single job or parallel wave completion")
    p_watch.add_argument("--repo", default=".")
    p_watch.add_argument("--workdir", default="")
    p_watch.add_argument("--run-id", default=None)
    p_watch.add_argument("--harness", type=_validate_harness_arg_type, required=False, default="")
    p_watch.add_argument("--job-id", default="")
    p_watch.add_argument("--jobs", default="")
    p_watch.add_argument("--wave", default="")
    p_watch.add_argument("--all-active", action="store_true")
    p_watch.add_argument("--fail-fast", action="store_true")
    p_watch.add_argument("--session-id", default="")
    p_watch.add_argument("--pid", type=int, default=0)
    p_watch.add_argument("--since-epoch", type=float, default=0.0)
    p_watch.add_argument("--interval", type=float, default=2.0)
    p_watch.add_argument("--settle-seconds", type=float, default=1.5)
    p_watch.add_argument("--stall-timeout", type=int, default=600)
    p_watch.add_argument("--timeout", type=int, default=7200)
    sync_grp = p_watch.add_mutually_exclusive_group()
    sync_grp.add_argument("--sync-ledger", dest="sync_ledger", action="store_true", default=True)
    sync_grp.add_argument("--no-sync-ledger", dest="sync_ledger", action="store_false")
    p_watch.add_argument("--auto-failover", action="store_true", help="Automatically fail over on stall/failure using fallback queue")
    p_watch.add_argument("--fallback", default="", help="Override fallback provider chain for auto-failover")
    p_watch.add_argument("--recovery-mode", choices=RECOVERY_MODES, default="", help="Session recovery mode (auto|resume|checkpoint)")
    p_watch.add_argument("--max-failovers", type=int, default=0, help="Max provider failovers (default from manifest or 2)")
    p_watch.add_argument("--resume-probe-seconds", type=float, default=4.0, help="Seconds to probe Tier-1 native resume before auto-downgrade")
    p_watch.add_argument("--json", action="store_true")
    p_watch.set_defaults(func=cmd_watch)

    p_prov = sub.add_parser("providers", help="Inspect CC Switch providers, manage fallback queue, or cleanup runtimes")
    prov_sub = p_prov.add_subparsers(dest="providers_cmd", required=True)

    p_plist = prov_sub.add_parser("list", help="List CC Switch providers (read-only, zero secrets)")
    p_plist.add_argument("--harness", choices=HARNESSES, default="")
    p_plist.add_argument("--queue-only", action="store_true")
    p_plist.add_argument("--json", action="store_true")
    p_plist.set_defaults(func=cmd_providers)

    p_pshow = prov_sub.add_parser("show", help="Show run failover policy and available CC Switch providers")
    p_pshow.add_argument("--repo", default=".")
    p_pshow.add_argument("--run-id", default=None)
    p_pshow.add_argument("--json", action="store_true")
    p_pshow.set_defaults(func=cmd_providers)

    p_pset = prov_sub.add_parser("set-fallback", help="Configure ordered fallback providers in manifest.json")
    p_pset.add_argument("--repo", default=".")
    p_pset.add_argument("--run-id", default=None)
    p_pset.add_argument("--harness", choices=HARNESSES, required=True)
    p_pset.add_argument("--primary", default="", help="Optional primary provider ID or name")
    p_pset.add_argument("--providers", required=True, help="Comma-separated CC Switch providers (supports @queue)")
    p_pset.add_argument("--recovery-mode", choices=RECOVERY_MODES, default="auto")
    p_pset.add_argument("--max-failovers", type=int, default=DEFAULT_MAX_FAILOVERS)
    p_pset.add_argument("--json", action="store_true")
    p_pset.set_defaults(func=cmd_providers)

    p_pclean = prov_sub.add_parser("cleanup", help="Securely remove isolated runtime config directories")
    p_pclean.add_argument("--repo", default=".")
    p_pclean.add_argument("--run-id", default=None)
    p_pclean.add_argument("--all", action="store_true")
    p_pclean.add_argument("--json", action="store_true")
    p_pclean.set_defaults(func=cmd_providers)

    p_fo = sub.add_parser("failover", help="Switch a job to another CC Switch provider with checkpoint recovery")
    p_fo.add_argument("--repo", default=".")
    p_fo.add_argument("--workdir", default="")
    p_fo.add_argument("--run-id", default=None)
    p_fo.add_argument("--job-id", default="")
    p_fo.add_argument("--harness", choices=HARNESSES, default="")
    p_fo.add_argument("--session-id", default="")
    p_fo.add_argument("--to-provider", default="", help="Target CC Switch provider ID or name (defaults to next fallback)")
    p_fo.add_argument("--fallback", default="", help="Optional fallback chain if --to-provider omitted")
    p_fo.add_argument("--reason", default="", help="Reason recorded in checkpoint and dialogue ledger")
    p_fo.add_argument("--recovery-mode", choices=RECOVERY_MODES, default="")
    p_fo.add_argument("--resume-probe-seconds", type=float, default=4.0)
    p_fo.add_argument("--max-failovers", type=int, default=0)
    _add_tmux_args(p_fo)
    p_fo.add_argument("--force", action="store_true")
    p_fo.add_argument("--dry-run", action="store_true")
    p_fo.add_argument("--json", action="store_true")
    p_fo.set_defaults(func=cmd_failover)

    p_tmux = sub.add_parser("tmux", help="Inspect, attach, tail, or stop tmux dashboard and worker windows")
    tmux_sub = p_tmux.add_subparsers(dest="tmux_cmd", required=True)

    p_ts = tmux_sub.add_parser("status", help="Show live tmux window and job status table")
    p_ts.add_argument("--repo", default=".")
    p_ts.add_argument("--run-id", default=None)
    p_ts.add_argument("--json", action="store_true")
    p_ts.set_defaults(func=cmd_tmux_status)

    p_td = tmux_sub.add_parser("dashboard", help="Auto-refreshing live overview dashboard for tmux Window 0")
    p_td.add_argument("--repo", default=".")
    p_td.add_argument("--run-id", default=None)
    p_td.add_argument("--interval", type=float, default=3.0)
    p_td.set_defaults(func=cmd_tmux_dashboard)

    p_ta = tmux_sub.add_parser("attach", help="Attach or switch into the run's tmux session")
    p_ta.add_argument("--repo", default=".")
    p_ta.add_argument("--run-id", default=None)
    p_ta.add_argument("--job-id", default="")
    p_ta.add_argument("--print-only", action="store_true")
    p_ta.add_argument("--json", action="store_true")
    p_ta.set_defaults(func=cmd_tmux_attach)

    p_tt = tmux_sub.add_parser("tail", help="Capture recent output lines from a tmux worker pane without attaching")
    p_tt.add_argument("--repo", default=".")
    p_tt.add_argument("--run-id", default=None)
    p_tt.add_argument("--job-id", default="")
    p_tt.add_argument("--lines", type=int, default=40)
    p_tt.add_argument("--json", action="store_true")
    p_tt.set_defaults(func=cmd_tmux_tail)

    p_tk = tmux_sub.add_parser("stop", help="Stop one job window or the whole run tmux session")
    p_tk.add_argument("--repo", default=".")
    p_tk.add_argument("--run-id", default=None)
    p_tk.add_argument("--job-id", default="")
    p_tk.add_argument("--all", action="store_true")
    p_tk.add_argument("--json", action="store_true")
    p_tk.set_defaults(func=cmd_tmux_stop)

    p_rjob = sub.add_parser("_run-job", help=argparse.SUPPRESS)
    p_rjob.add_argument("--spec", required=True)
    p_rjob.set_defaults(func=cmd__run_job)

    p_stat = sub.add_parser("status", help="Show current loop run status and traceable links")
    p_stat.add_argument("--repo", default=".")
    p_stat.add_argument("--run-id", default=None)
    p_stat.add_argument("--compact", action="store_true", help="Token-minimal delta JSON output (10x-30x smaller)")
    p_stat.add_argument("--since", default="", help="Incremental event cursor (integer index or `ev:<N>`)")
    p_stat.add_argument("--json", action="store_true")
    p_stat.set_defaults(func=cmd_status)

    p_snip = sub.add_parser("snippet", help="Print or append the 3-line AGENTS.md role snippet")
    p_snip.add_argument("--append", default="")
    p_snip.add_argument("--update", action="store_true", help="Upgrade existing harness-loop role section in place")
    p_snip.add_argument("--json", action="store_true")
    p_snip.set_defaults(func=cmd_snippet)

    p_contract = sub.add_parser("contract", help="Arm or verify SHA-256 hash-locked machine acceptance contracts")
    contract_sub = p_contract.add_subparsers(dest="contract_cmd", required=True)

    p_carm = contract_sub.add_parser("arm", help="Freeze acceptance check commands with a SHA-256 hash lock")
    p_carm.add_argument("--repo", default=".")
    p_carm.add_argument("--run-id", default=None)
    p_carm.add_argument("--role", choices=ROLES_WITH_USER, default="agy")
    p_carm.add_argument("--check", action="append", required=True, help="Check specification: id=command (repeatable)")
    p_carm.add_argument("--timeout", type=int, default=120)
    p_carm.add_argument("--json", action="store_true")
    p_carm.set_defaults(func=cmd_contract_arm)

    p_cver = contract_sub.add_parser("verify", help="Run frozen contract checks and write machine-signed verification_results.json")
    p_cver.add_argument("--repo", default=".")
    p_cver.add_argument("--run-id", default=None)
    p_cver.add_argument("--role", choices=ROLES_WITH_USER, default="agy")
    p_cver.add_argument("--timeout", type=int, default=0)
    p_cver.add_argument("--json", action="store_true")
    p_cver.set_defaults(func=cmd_contract_verify)

    p_react = sub.add_parser("react", help="Record fingerprinted failure/review/infra/boundary reactions or superseding recoveries")
    p_react.add_argument("--repo", default=".")
    p_react.add_argument("--run-id", default=None)
    p_react.add_argument("--role", choices=ROLES_WITH_USER, default="agy")
    p_react.add_argument("--category", choices=ep_mod.REACTION_CATEGORIES, default="")
    p_react.add_argument("--summary", default="")
    p_react.add_argument("--error", default="")
    p_react.add_argument("--scope", default="")
    p_react.add_argument("--fingerprint", default="")
    p_react.add_argument("--supersede", choices=ep_mod.SUPERSEDING_EVENT_NAMES, default="")
    p_react.add_argument("--auto-escalate", action="store_true")
    p_react.add_argument("--json", action="store_true")
    p_react.set_defaults(func=cmd_react)

    p_eval = sub.add_parser("evaluate-exit", help="Evaluate 6-rule exit policy, three-state circuit breaker, and escalation tier")
    p_eval.add_argument("--repo", default=".")
    p_eval.add_argument("--run-id", default=None)
    p_eval.add_argument("--role", choices=ROLES_WITH_USER, default="agy")
    p_eval.add_argument("--sample-progress", action="store_true", help="Sample HEAD + git diff hash into circuit breaker before evaluating")
    p_eval.add_argument("--record-escalate", action="store_true", help="Persist ESCALATED event automatically when decision is ESCALATE")
    p_eval.add_argument("--json", action="store_true")
    p_eval.set_defaults(func=cmd_evaluate_exit)

    p_har = sub.add_parser("harnesses", help="List, probe, inspect, or sync multi-harness & Official ACP Registry specs")
    har_sub = p_har.add_subparsers(dest="harnesses_cmd", required=True)

    p_hlist = har_sub.add_parser("list", help="List built-in, ACP preset, and configured harnesses")
    p_hlist.add_argument("--repo", default=None)
    p_hlist.add_argument("--trust-repo", action="store_true")
    p_hlist.add_argument("--installed-only", action="store_true")
    p_hlist.add_argument("--builtin-only", action="store_true")
    p_hlist.add_argument("--fresh", action="store_true")
    p_hlist.add_argument("--compact", action="store_true")
    p_hlist.add_argument("--json", action="store_true")
    p_hlist.set_defaults(func=cmd_harnesses_list)

    p_hprobe = har_sub.add_parser("probe", help="Probe installed harness binaries (parallel + fingerprint-cached) and optional ACP handshake")
    p_hprobe.add_argument("--repo", default=None)
    p_hprobe.add_argument("--trust-repo", action="store_true")
    p_hprobe.add_argument("--harness", default="", help="Optional comma-separated harness IDs")
    p_hprobe.add_argument("--fresh", action="store_true", help="Bypass binary-fingerprint probe cache")
    p_hprobe.add_argument("--acp-handshake", action="store_true", help="Run zero-model-cost ACP v1 initialize handshake")
    p_hprobe.add_argument("--json", action="store_true")
    p_hprobe.set_defaults(func=cmd_harnesses_probe)

    p_hshow = har_sub.add_parser("show", help="Show full merged spec and probe status for one harness")
    p_hshow.add_argument("harness_id", type=_validate_harness_arg_type)
    p_hshow.add_argument("--repo", default=None)
    p_hshow.add_argument("--trust-repo", action="store_true")
    p_hshow.add_argument("--fresh", action="store_true")
    p_hshow.set_defaults(func=cmd_harnesses_show)

    p_hsync = har_sub.add_parser("sync-registry", help="Explicitly sync Official ACP Registry JSON to local user cache")
    p_hsync.add_argument("--url", default=hreg.OFFICIAL_ACP_REGISTRY_URL)
    p_hsync.add_argument("--json", action="store_true")
    p_hsync.set_defaults(func=cmd_harnesses_sync_registry)

    p_doc = sub.add_parser("doctor", help="Check CLI binaries, multi-harness probes, tmux, skill symlinks, and AGY brain paths")
    p_doc.add_argument("--repo", default=None)
    p_doc.add_argument("--trust-repo", action="store_true")
    p_doc.add_argument("--fresh", action="store_true", help="Bypass binary-fingerprint probe cache")
    p_doc.add_argument("--compact", action="store_true", help="Token-minimal JSON summary")
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_ld = sub.add_parser("loopd", help="Manage stateless fingerprint-validated read-only query daemon (`loopd`)")
    ld_sub = p_ld.add_subparsers(dest="loopd_cmd", required=True)
    p_lds = ld_sub.add_parser("start", help="Start read-only `loopd` background daemon")
    p_lds.add_argument("--socket", default="")
    p_lds.add_argument("--idle-timeout", type=float, default=loopd_mod.DEFAULT_IDLE_TIMEOUT)
    p_lds.add_argument("--json", action="store_true")
    p_lds.set_defaults(func=cmd_loopd)
    p_ldp = ld_sub.add_parser("stop", help="Stop running `loopd` daemon")
    p_ldp.add_argument("--socket", default="")
    p_ldp.add_argument("--json", action="store_true")
    p_ldp.set_defaults(func=cmd_loopd)
    p_ldt = ld_sub.add_parser("status", help="Show `loopd` daemon status and cache metrics")
    p_ldt.add_argument("--socket", default="")
    p_ldt.add_argument("--json", action="store_true")
    p_ldt.set_defaults(func=cmd_loopd)

    p_bf = sub.add_parser("build-fast", help="Compile zero-dep C thin client (`scripts/bin/loopctl-fast`) and Python bytecode")
    p_bf.add_argument("--json", action="store_true")
    p_bf.set_defaults(func=cmd_build_fast)

    return parser


def main() -> int:
    parser = build_parser()
    # Accept client-side `--no-daemon` flag harmlessly so `loopctl.py` and `loopctl-fast` share identical CLI syntax!
    raw_argv = [a for a in sys.argv[1:] if a != "--no-daemon"]
    args = parser.parse_args(raw_argv)
    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
