#!/usr/bin/env python3
"""Zero-dependency Loopback Interactive Web Workbench Server, SSE Streamer,
Agent Hook receiver (Bearer + X-HL-Token auth + 250ms debounce), and
event notification dispatcher (macOS + Webhook/Lark).

Pure Python 3.9+ standard library. Binds strictly to 127.0.0.1.
Never performs top-level `import loopctl` (invokes loopctl.py via subprocess).
"""

from __future__ import annotations

import contextlib
import datetime
import hmac
import http.server
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator, Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

import coordinator_ops as cop_mod
import harness_registry as hr_mod
import scenes_handoff as sh_mod
import workbench_ui as ui_mod
import workflow_board as wb
import workspace_ops as wops


LIVE_HOOKS_FILE = "live-hooks.json"
LIVE_SERVER_FILE = "live-server.json"
LIVE_NOTIFY_FILE = "notify-config.json"
HOOK_STORE_VERSION = 2
MAX_RECENT_EVENTS = 200
HYDRATE_MAX_AGE_SECONDS = 7 * 24 * 3600
DEBOUNCE_SECONDS = 0.25
HEARTBEAT_SECONDS = 15.0
WATCHER_INTERVAL_SECONDS = 0.3
MAX_POST_BYTES = 1048576
MAX_DIFF_BYTES = 262144
LOOPCTL_PATH = Path(__file__).resolve().parent / "loopctl.py"
DEFAULT_NOTIFY_EVENTS: tuple[str, ...] = ("run_event", "hook_event", "ESCALATED")

_BOARD_LOCK_MUTEX = threading.Lock()
_BOARD_RLOCKS: dict[str, threading.RLock] = {}


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_optional_int(val: Any, default: Optional[int], field: str) -> Optional[int]:
    if val is None or (isinstance(val, str) and not val.strip()):
        return default
    if isinstance(val, bool):
        raise ValueError(f"{field} must be an integer")
    if isinstance(val, float):
        if not val.is_integer():
            raise ValueError(f"{field} must be an integer")
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError as exc:
            raise ValueError(f"{field} must be an integer") from exc
    raise ValueError(f"{field} must be an integer")


def _write_json_atomic(path: Path, data: Any, *, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".hl-live-", suffix=".json", dir=str(path.parent))
    try:
        if mode is not None and os.name == "posix":
            os.fchmod(fd, mode)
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


def _ensure_loop_gitignore(repo: Path) -> Path:
    """Ensure <repo>/.agent-loop/.gitignore exists and contains `*` before writing tokens."""
    root = repo / ".agent-loop"
    root.mkdir(parents=True, exist_ok=True)
    gitignore = root / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("*\n", encoding="utf-8")
    else:
        try:
            content = gitignore.read_text(encoding="utf-8", errors="replace")
            if "*" not in [ln.strip() for ln in content.splitlines()]:
                sep = "" if (not content or content.endswith("\n")) else "\n"
                gitignore.write_text(content + sep + "*\n", encoding="utf-8")
        except OSError:
            pass
    return root


@contextlib.contextmanager
def _board_lock(run_dir: Path) -> Iterator[None]:
    """Serialize all workflow_board read-modify-write mutations per run_dir."""
    resolved = run_dir.resolve()
    key = str(resolved)
    with _BOARD_LOCK_MUTEX:
        rlock = _BOARD_RLOCKS.setdefault(key, threading.RLock())
    rlock.acquire()
    fh = None
    try:
        resolved.mkdir(parents=True, exist_ok=True)
        if fcntl is not None:
            lock_path = resolved / ".board.lock"
            fh = open(lock_path, "a+b")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
        rlock.release()


def _detect_active_run_dir(repo: Path) -> Optional[Path]:
    loop_dir = repo / ".agent-loop"
    latest_file = loop_dir / "latest_run.txt"
    if not latest_file.is_file():
        return None
    try:
        rid = latest_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not rid:
        return None
    candidate = (loop_dir / rid).resolve()
    if (candidate / "manifest.json").is_file():
        return candidate
    return None


def _run_loopctl(args: list[str], *, cwd: Optional[Path] = None, timeout: int = 120) -> tuple[int, dict[str, Any], str]:
    cmd = [sys.executable, "-B", str(LOOPCTL_PATH)] + list(args)
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    parsed: dict[str, Any] = {}
    for blob in (stdout, stderr):
        if not blob:
            continue
        try:
            obj = json.loads(blob)
            if isinstance(obj, dict):
                parsed = obj
                break
        except ValueError:
            idx = blob.rfind("{")
            if idx != -1:
                try:
                    obj = json.loads(blob[idx:])
                    if isinstance(obj, dict):
                        parsed = obj
                        break
                except ValueError:
                    pass
    err_msg = str(parsed.get("error") or parsed.get("reason") or stderr or stdout or f"loopctl exited {proc.returncode}")
    return proc.returncode, parsed, err_msg


# ---------- Event Notification Dispatcher (macOS + Webhook / Lark) ----------


def dispatch_notification(
    title: str,
    message: str,
    *,
    level: str = "info",
    event: str = "status",
    webhook_url: str = "",
    enable_macos: bool = False,
    meta: Optional[dict[str, Any]] = None,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Send non-blocking/bounded notifications; failures degrade cleanly without throwing."""
    results: dict[str, Any] = {"ok": True, "channels": {}}
    url = (webhook_url or os.environ.get("HARNESS_LOOP_NOTIFY_WEBHOOK") or "").strip()

    if enable_macos and sys.platform == "darwin" and shutil.which("osascript"):
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')[:240]
        script = f'display notification "{safe_msg}" with title "{safe_title}"'
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            results["channels"]["macos"] = {"ok": proc.returncode == 0, "rc": proc.returncode}
        except Exception as exc:
            results["channels"]["macos"] = {"ok": False, "error": str(exc)[:200]}

    if url:
        low = url.lower()
        if "feishu.cn" in low or "larksuite.com" in low or "larkoffice.com" in low:
            payload: dict[str, Any] = {
                "msg_type": "text",
                "content": {"text": f"[{level.upper()}] {title}\n{message}"},
            }
        else:
            payload = {
                "title": title,
                "message": message,
                "text": f"[{level.upper()}] {title}: {message}",
                "level": level,
                "event": event,
                "timestamp": _now_iso(),
                "meta": meta or {},
            }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "harness-loop/2.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                results["channels"]["webhook"] = {"ok": 200 <= resp.status < 300, "status": resp.status}
        except Exception as exc:
            results["channels"]["webhook"] = {"ok": False, "error": str(exc)[:200]}
            results["ok"] = False

    return results


# ---------- Hook State Store (Versioned + Trailing-Edge Debounce + 7d Hydration Expiry) ----------


class HookStateStore:
    def __init__(self, run_dir: Path, debounce_sec: float = DEBOUNCE_SECONDS) -> None:
        self.run_dir = run_dir
        self.store_path = run_dir / LIVE_HOOKS_FILE
        self.debounce_sec = max(0.0, float(debounce_sec))
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self._state = self._hydrate()

    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": HOOK_STORE_VERSION,
            "updated_at": _now_iso(),
            "sessions": {},
            "recent_events": [],
        }

    def _hydrate(self) -> dict[str, Any]:
        if not self.store_path.exists():
            return self._empty_state()
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty_state()
        if not isinstance(raw, dict) or raw.get("version") != HOOK_STORE_VERSION:
            return self._empty_state()
        now_ts = time.time()
        sessions: dict[str, Any] = {}
        for sid, entry in (raw.get("sessions") or {}).items():
            if isinstance(entry, dict) and (now_ts - float(entry.get("received_epoch", 0.0))) <= HYDRATE_MAX_AGE_SECONDS:
                sessions[sid] = entry
        events = [
            ev
            for ev in (raw.get("recent_events") or [])
            if isinstance(ev, dict) and (now_ts - float(ev.get("received_epoch", 0.0))) <= HYDRATE_MAX_AGE_SECONDS
        ][-MAX_RECENT_EVENTS:]
        return {
            "version": HOOK_STORE_VERSION,
            "updated_at": str(raw.get("updated_at") or _now_iso()),
            "sessions": sessions,
            "recent_events": events,
        }

    def adopt_run_dir(self, new_run_dir: Path) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            old_sessions = dict(self._state.get("sessions") or {})
            old_events = list(self._state.get("recent_events") or [])
            self.run_dir = new_run_dir
            self.store_path = new_run_dir / LIVE_HOOKS_FILE
            hydrated = self._hydrate()
            merged_sessions = {**old_sessions, **(hydrated.get("sessions") or {})}
            merged_events = (list(hydrated.get("recent_events") or []) + old_events)[-MAX_RECENT_EVENTS:]
            self._state = {
                "version": HOOK_STORE_VERSION,
                "updated_at": _now_iso(),
                "sessions": merged_sessions,
                "recent_events": merged_events,
            }
            if merged_events or merged_sessions:
                self._flush_now_locked()

    def ingest(self, payload: dict[str, Any]) -> dict[str, Any]:
        now_epoch = time.time()
        now_iso = _now_iso()
        harness = str(payload.get("harness") or "unknown").strip()
        session_id = str(payload.get("session_id") or payload.get("job_id") or f"{harness}:default").strip()
        event_type = str(payload.get("event_type") or payload.get("hook_event_name") or "activity").strip()
        tool_name = str(payload.get("tool_name") or "").strip()
        status = str(payload.get("status") or _infer_status(event_type)).strip()
        message = str(payload.get("message") or payload.get("summary") or "").strip()[:400]

        entry = {
            "harness": harness,
            "session_id": session_id,
            "job_id": str(payload.get("job_id") or "").strip(),
            "event_type": event_type,
            "tool_name": tool_name,
            "status": status,
            "message": message,
            "received_at": now_iso,
            "received_epoch": now_epoch,
        }
        with self._lock:
            prev = self._state["sessions"].get(session_id) or {}
            state_started = prev.get("state_started_at") if prev.get("status") == status else now_iso
            entry["state_started_at"] = state_started or now_iso
            self._state["sessions"][session_id] = entry
            self._state["recent_events"].append(entry)
            if len(self._state["recent_events"]) > MAX_RECENT_EVENTS:
                self._state["recent_events"] = self._state["recent_events"][-MAX_RECENT_EVENTS:]
            self._state["updated_at"] = now_iso
            self._schedule_flush_locked()
        return entry

    def _schedule_flush_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self.debounce_sec <= 0:
            self._flush_now_locked()
            return
        self._timer = threading.Timer(self.debounce_sec, self.flush)
        self._timer.daemon = True
        self._timer.start()

    def _flush_now_locked(self) -> None:
        _write_json_atomic(self.store_path, self._state)

    def flush(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._flush_now_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state, ensure_ascii=False))


def _infer_status(event_type: str) -> str:
    low = (event_type or "").lower()
    if any(k in low for k in ("permission", "approval", "question", "wait")):
        return "waiting_input"
    if any(k in low for k in ("stop", "complete", "done", "idle")):
        return "idle"
    if any(k in low for k in ("error", "fail", "block")):
        return "error"
    return "running"


# ---------- Hook Setup Snippets (1.5s Dead-Endpoint Backstop) ----------


def generate_hook_snippets(endpoint_url: str, token: str) -> dict[str, Any]:
    curl_tpl = (
        f'curl -sS --max-time 1.5 -X POST "{endpoint_url}" '
        f'-H "Authorization: Bearer {token}" '
        f'-H "Content-Type: application/json" '
        f'-d \'{{"harness":"$HARNESS","event_type":"$EVENT","session_id":"$SID"}}\' >/dev/null 2>&1 || true'
    )
    claude_hook = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "timeout": 5,
                            "command": (
                                f'curl -sS --max-time 1.5 -X POST "{endpoint_url}" '
                                f'-H "Authorization: Bearer {token}" -H "Content-Type: application/json" '
                                f'-d \'{{"harness":"claude","event_type":"PreToolUse"}}\' >/dev/null 2>&1 || true'
                            ),
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "timeout": 5,
                            "command": (
                                f'curl -sS --max-time 1.5 -X POST "{endpoint_url}" '
                                f'-H "Authorization: Bearer {token}" -H "Content-Type: application/json" '
                                f'-d \'{{"harness":"claude","event_type":"Stop","status":"idle"}}\' >/dev/null 2>&1 || true'
                            ),
                        }
                    ]
                }
            ],
        }
    }
    codex_notify = (
        f'notify = ["sh", "-c", "curl -sS --max-time 1.5 -X POST {endpoint_url} '
        f"-H 'Authorization: Bearer {token}' -H 'Content-Type: application/json' "
        f'-d \'{{\\"harness\\":\\"codex\\",\\"event_type\\":\\"notify\\",\\"status\\":\\"idle\\"}}\' >/dev/null 2>&1 || true"]'
    )
    return {
        "endpoint_url": endpoint_url,
        "generic_shell": curl_tpl,
        "claude_settings_json": claude_hook,
        "codex_config_toml": codex_notify,
    }


# ---------- Unified Diff Parser & Log Helpers ----------


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


def _parse_unified_diff(raw_diff: str, *, untracked_paths: Optional[set[str]] = None) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    if not (raw_diff or "").strip():
        return files

    untracked = untracked_paths or set()
    cur_file: Optional[dict[str, Any]] = None
    cur_hunk: Optional[dict[str, Any]] = None
    old_ln = 0
    new_ln = 0

    def _flush_hunk() -> None:
        nonlocal cur_hunk
        if cur_file is not None and cur_hunk is not None:
            cur_file["hunks"].append(cur_hunk)
        cur_hunk = None

    def _flush_file() -> None:
        nonlocal cur_file
        _flush_hunk()
        if cur_file is not None:
            if not cur_file.get("path"):
                cur_file["path"] = cur_file.get("old_path") or ""
            if cur_file["path"] in untracked:
                cur_file["is_untracked"] = True
                cur_file["status"] = "untracked"
            files.append(cur_file)
        cur_file = None

    for line in raw_diff.splitlines():
        if line.startswith("diff --git "):
            _flush_file()
            m = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
            old_p = m.group(1) if m else ""
            new_p = m.group(2) if m else ""
            # Handle `diff --git a//dev/null b/<rel>` from `git diff --no-index /dev/null <rel>`
            if old_p == "/dev/null":
                old_p = ""
            cur_file = {
                "path": new_p,
                "old_path": old_p,
                "status": "modified",
                "is_untracked": False,
                "hunks": [],
            }
            continue
        if cur_file is None:
            continue
        if line.startswith("new file mode"):
            cur_file["status"] = "added"
            continue
        if line.startswith("deleted file mode"):
            cur_file["status"] = "deleted"
            continue
        if line.startswith("rename from "):
            cur_file["old_path"] = line[len("rename from "):].strip()
            cur_file["status"] = "renamed"
            continue
        if line.startswith("rename to "):
            cur_file["path"] = line[len("rename to "):].strip()
            cur_file["status"] = "renamed"
            continue
        if line.startswith("--- "):
            src = line[4:].strip()
            if src == "/dev/null":
                cur_file["status"] = "added"
                if cur_file["path"] in untracked:
                    cur_file["is_untracked"] = True
            elif src.startswith("a/"):
                cur_file["old_path"] = src[2:]
            continue
        if line.startswith("+++ "):
            dst = line[4:].strip()
            if dst == "/dev/null":
                cur_file["status"] = "deleted"
            elif dst.startswith("b/"):
                cur_file["path"] = dst[2:]
            continue
        hm = _HUNK_RE.match(line)
        if hm:
            _flush_hunk()
            old_ln = int(hm.group(1))
            new_ln = int(hm.group(3))
            cur_hunk = {
                "header": line,
                "old_start": old_ln,
                "new_start": new_ln,
                "lines": [],
            }
            continue
        if cur_hunk is not None:
            if line.startswith("+"):
                cur_hunk["lines"].append({"type": "add", "old_line": None, "new_line": new_ln, "text": line[1:]})
                new_ln += 1
            elif line.startswith("-"):
                cur_hunk["lines"].append({"type": "del", "old_line": old_ln, "new_line": None, "text": line[1:]})
                old_ln += 1
            elif line.startswith(" "):
                cur_hunk["lines"].append({"type": "ctx", "old_line": old_ln, "new_line": new_ln, "text": line[1:]})
                old_ln += 1
                new_ln += 1
            elif line.startswith("\\"):
                cur_hunk["lines"].append({"type": "ctx", "old_line": None, "new_line": None, "text": line})

    _flush_file()
    return files


def _extract_raw_diff_from_collect(diff_info: dict[str, Any]) -> str:
    temp_file = diff_info.get("temp_file")
    if temp_file and os.path.exists(temp_file):
        try:
            return Path(temp_file).read_text(encoding="utf-8", errors="replace")
        finally:
            try:
                os.unlink(temp_file)
            except OSError:
                pass
    block = str(diff_info.get("block") or "")
    if not block:
        return ""
    m = re.search(r"```diff\n(.*)\n```$", block, re.S)
    if m:
        return m.group(1)
    return block


def _list_untracked_set(folder: Path) -> set[str]:
    rc, out, _ = wops.run_git(folder, ["ls-files", "--others", "--exclude-standard", "-z"])
    if rc != 0 or not out:
        return set()
    return {p for p in out.split("\0") if p}


def _collect_diff_with_base(target_dir: Path, base_ref: str) -> str:
    """Collect tracked + uncommitted working-tree diff vs base_ref (handling unborn HEAD) plus untracked diffs."""
    rc_d, out_d, err_d = wops.run_git(target_dir, ["diff", base_ref])
    if rc_d != 0:
        rc_head, _, _ = wops.run_git(target_dir, ["rev-parse", "--verify", "HEAD"])
        if base_ref == "HEAD" and rc_head != 0:
            rc_c, cached, _ = wops.run_git(target_dir, ["diff", "--cached"])
            tracked = cached.rstrip() if rc_c == 0 else ""
        else:
            raise wops.WorkspaceError(f"git diff {base_ref} failed: {err_d.strip()[:240]}")
    else:
        tracked = out_d.rstrip()
    untracked = wops._collect_untracked_diffs(target_dir, wops.MAX_INLINE_DIFF_BYTES)
    return (tracked + "\n" + untracked).strip() if tracked and untracked else (tracked or untracked)


def _find_claude_bg_jsonl(job: dict[str, Any], repo: Path) -> Optional[Path]:
    recorded = str(job.get("jsonl_path") or "").strip()
    if recorded:
        p = Path(recorded).expanduser()
        if p.is_file():
            return p
    workdir = Path(str(job.get("workdir") or repo)).resolve()
    encoded = re.sub(r"[^A-Za-z0-9]", "-", str(workdir))
    c_root = Path.home() / ".claude" / "projects"
    proj_dir = c_root / encoded
    if not proj_dir.is_dir() and c_root.is_dir():
        tail = encoded.split("-")[-1]
        for cand in c_root.iterdir():
            if cand.is_dir() and (cand.name == encoded or (tail and cand.name.endswith(f"-{tail}"))):
                proj_dir = cand
                break
    if not proj_dir.is_dir():
        return None
    sid = str(job.get("session_id") or "").strip()
    if sid:
        exact = proj_dir / f"{sid}.jsonl"
        if exact.is_file():
            return exact
        for fp in proj_dir.glob(f"{sid}*.jsonl"):
            if fp.is_file():
                return fp
    bg_id = str(job.get("attach_bg_id") or job.get("bg_id") or "").strip()
    if bg_id:
        for fp in proj_dir.glob(f"*{bg_id}*.jsonl"):
            if fp.is_file():
                return fp
    return None


def _parse_log_line(raw_line: str) -> list[dict[str, Any]]:
    line = (raw_line or "").rstrip("\r\n")
    if not line.strip():
        return []
    stripped = line.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            entries: list[dict[str, Any]] = []
            # Codex JSONL events (`item.completed` / `agent_message` / `command_execution`)
            ev_type = str(obj.get("type") or "")
            item = obj.get("item") if isinstance(obj.get("item"), dict) else None
            if item is not None:
                it_type = str(item.get("type") or "")
                if it_type in ("command_execution", "tool_call", "mcp_tool_call"):
                    cmd_txt = item.get("command") or item.get("tool") or item.get("name") or it_type
                    entries.append({"kind": "tool_call", "line": f"[tool] {cmd_txt}"})
                elif item.get("text"):
                    entries.append({"kind": "output_chunk", "line": str(item["text"])})
                if entries:
                    return entries
            # Claude JSONL stream (`assistant` / `tool_use` / `result`)
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
            if msg is not None and isinstance(msg.get("content"), list):
                for blk in msg["content"]:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_use":
                        tname = blk.get("name") or "tool"
                        entries.append({"kind": "tool_call", "line": f"[tool:{tname}] {json.dumps(blk.get('input') or {}, ensure_ascii=False)[:220]}"})
                    elif btype == "text" and blk.get("text"):
                        entries.append({"kind": "output_chunk", "line": str(blk["text"])})
                if entries:
                    return entries
            if obj.get("result"):
                return [{"kind": "output_chunk", "line": str(obj["result"])}]
            if obj.get("text"):
                return [{"kind": "output_chunk", "line": str(obj["text"])}]
            if ev_type:
                return [{"kind": "output_chunk", "line": stripped[:400]}]
    kind = "tool_call" if ("[acp:tool]" in line or "[tool" in line.lower()) else "output_chunk"
    return [{"kind": kind, "line": line}]


def _read_entries_from_file(path: Path, limit: int = 200) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for raw in lines[-max(1, limit) * 2:]:
        entries.extend(_parse_log_line(raw))
    return entries[-limit:]


# ---------- Dashboard State Builder & Legacy Single-File HTML ----------


def _scan_runs(repo: Path, active_run_id: str) -> list[dict[str, Any]]:
    loop_dir = repo / ".agent-loop"
    if not loop_dir.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    for entry in sorted(loop_dir.iterdir(), reverse=True):
        if not entry.is_dir() or entry.name in ("live", "_restore_quarantine", ".writers"):
            continue
        m_path = entry / "manifest.json"
        if not m_path.is_file():
            continue
        try:
            m = json.loads(m_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict):
            continue
        rid = str(m.get("run_id") or entry.name)
        runs.append(
            {
                "run_id": rid,
                "slug": m.get("slug", entry.name),
                "phase": m.get("phase", "UNKNOWN"),
                "round": m.get("round", 0),
                "max_rounds": m.get("max_rounds", 2),
                "updated_at": m.get("updated_at", ""),
                "is_active": rid == active_run_id,
            }
        )
    return runs


def collect_dashboard_state(
    repo: Path,
    run_dir: Path,
    hook_store: Optional[HookStateStore] = None,
    *,
    server: Optional[LiveServer] = None,
) -> dict[str, Any]:
    manifest_path = run_dir / "manifest.json"
    has_active_run = manifest_path.is_file()
    manifest: dict[str, Any] = {}
    if has_active_run:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
            has_active_run = False

    if has_active_run:
        board = wb.list_board(run_dir)
    else:
        board = {
            "ok": True,
            "board_path": "",
            "counts": {col: 0 for col in wb.COLUMN_ORDER},
            "tasks": [],
            "by_column": {col: [] for col in wb.COLUMN_ORDER},
            "findings_total": 0,
            "open_blocking_findings": 0,
            "findings": [],
            "pending_decisions_count": 0,
            "decisions": [],
        }

    try:
        worktrees = wops.list_worktrees(repo)["worktrees"]
    except wops.WorkspaceError:
        worktrees = []
    try:
        checkpoints = wops.list_checkpoints(repo, run_id=str(manifest.get("run_id") or "") if has_active_run else None)["checkpoints"][:15]
    except wops.WorkspaceError:
        checkpoints = []

    hooks = hook_store.snapshot() if hook_store is not None else {}
    latest_md = ""
    latest_path = repo / ".agent-loop" / "LATEST.md"
    if latest_path.exists():
        try:
            latest_md = latest_path.read_text(encoding="utf-8", errors="replace")[:12000]
        except OSError:
            pass

    dialogue_tail = ""
    dialogue_path = run_dir / "DIALOGUE.md"
    if has_active_run and dialogue_path.is_file():
        try:
            dialogue_tail = dialogue_path.read_text(encoding="utf-8", errors="replace")[-8000:]
        except OSError:
            pass

    reg = {"members": {}, "tested": {}, "scenes": {}}
    try:
        reg = hr_mod.load_registry(auto_scan=False)
    except hr_mod.RegistryError:
        pass
    cooldowns: dict[str, Any] = {}
    for m_name in reg.get("members") or {}:
        cd = hr_mod.check_member_cooldown(m_name)
        if cd is not None:
            cooldowns[m_name] = cd

    scenes_out: list[dict[str, Any]] = []
    try:
        for sc in sh_mod.list_scenes():
            scenes_out.append(
                {
                    "id": sc["id"],
                    "name": sc["name"],
                    "access": "write" if sc["write"] else "read",
                    "write": bool(sc["write"]),
                    "exec": bool(sc["exec"]),
                    "diff": bool(sc["diff"]),
                    "effort": sc.get("effort", ""),
                    "max_rounds": sc.get("max_rounds"),
                }
            )
    except sh_mod.SceneHandoffError:
        scenes_out = []

    try:
        slots = cop_mod.slot_status(repo, reclaim=True)
    except Exception:
        slots = {"ok": True, "state": {"capacity": 1, "holders": [], "queue": []}}

    learnings = wb.load_learnings(repo)
    active_run_id = str(manifest.get("run_id") or (run_dir.name if has_active_run else ""))
    runs = _scan_runs(repo, active_run_id)
    live_runs = server.list_live_runs() if server is not None else []
    notify_config = server.get_notify_config() if server is not None else {}

    return {
        "ok": True,
        "generated_at": _now_iso(),
        "repo": str(repo),
        "has_active_run": has_active_run,
        "run_id": active_run_id if has_active_run else "",
        "slug": manifest.get("slug", repo.name) if has_active_run else repo.name,
        "phase": manifest.get("phase", "STANDALONE") if has_active_run else "STANDALONE",
        "round": manifest.get("round", 0) if has_active_run else 0,
        "max_rounds": manifest.get("max_rounds", 0) if has_active_run else 0,
        "jobs": (manifest.get("jobs") or []) if has_active_run else [],
        "exit_policy": (manifest.get("exit_policy") or {}) if has_active_run else {},
        "board": board,
        "worktrees": worktrees,
        "checkpoints": checkpoints,
        "hooks": hooks,
        "latest_md_preview": latest_md,
        "runs": runs,
        "scenes": scenes_out,
        "harnesses": {
            "me": hr_mod.detect_host_member(reg),
            "members": reg.get("members") or {},
            "tested": reg.get("tested") or {},
            "cooldowns": cooldowns,
        },
        "live_runs": live_runs,
        "slots": slots,
        "learnings": learnings,
        "dialogue_tail": dialogue_tail,
        "notify_config": notify_config,
    }


DASHBOARD_HTML = ui_mod.WORKBENCH_HTML


# ---------- LiveServer ----------


class LiveServer:
    """Thread-safe loopback HTTP server for Agent Hooks, SSE streaming & Interactive Workbench."""

    def __init__(
        self,
        repo: Path,
        run_dir: Optional[Path] = None,
        *,
        port: int = 0,
        token: str = "",
        debounce_sec: float = DEBOUNCE_SECONDS,
    ) -> None:
        self.repo = repo.resolve()
        _ensure_loop_gitignore(self.repo)
        self._pinned_run_dir = run_dir is not None
        if run_dir is not None:
            self.run_dir = run_dir.resolve()
        else:
            detected = _detect_active_run_dir(self.repo)
            self.run_dir = detected if detected is not None else (self.repo / ".agent-loop" / "live").resolve()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.token = token.strip() or secrets.token_urlsafe(24)
        self.ui_token = secrets.token_urlsafe(24)
        self.metadata_file: Optional[Path] = None

        self._state_lock = threading.RLock()
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._serve_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._sse_lock = threading.Lock()
        self._sse_subscribers: set[queue.Queue[Optional[str]]] = set()
        self._sse_seq = 0

        self._live_runs_lock = threading.Lock()
        self._live_runs: dict[str, dict[str, Any]] = {}

        self._notify_lock = threading.Lock()
        self._notify_config: dict[str, Any] = self._load_initial_notify_config()

        self.store = HookStateStore(self.run_dir, debounce_sec=debounce_sec)
        self._httpd = self._build_httpd(port)
        self.host, self.port = self._httpd.server_address[:2]
        self._thread: Optional[threading.Thread] = None
        self._watcher_thread: Optional[threading.Thread] = None

    @property
    def has_active_run(self) -> bool:
        return (self.run_dir / "manifest.json").is_file()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def hook_url(self) -> str:
        return f"{self.base_url}/api/hooks/event"

    def _load_initial_notify_config(self) -> dict[str, Any]:
        default_cfg = {
            "webhook_url": "",
            "enable_macos": False,
            "on_events": list(DEFAULT_NOTIFY_EVENTS),
        }
        m_path = self.run_dir / "manifest.json"
        if m_path.is_file():
            try:
                m = json.loads(m_path.read_text(encoding="utf-8"))
                if isinstance(m, dict) and isinstance(m.get("notify_config"), dict):
                    return {**default_cfg, **m["notify_config"]}
            except (OSError, ValueError):
                pass
        live_cfg = self.repo / ".agent-loop" / "live" / LIVE_NOTIFY_FILE
        if live_cfg.is_file():
            try:
                raw = json.loads(live_cfg.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return {**default_cfg, **raw}
            except (OSError, ValueError):
                pass
        return default_cfg

    def get_notify_config(self) -> dict[str, Any]:
        with self._notify_lock:
            return {
                "webhook_url": str(self._notify_config.get("webhook_url") or ""),
                "enable_macos": bool(self._notify_config.get("enable_macos", False)),
                "on_events": list(self._notify_config.get("on_events") or []),
            }

    def update_notify_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._notify_lock:
            cfg = dict(self._notify_config)
            if "webhook_url" in payload:
                cfg["webhook_url"] = str(payload.get("webhook_url") or "").strip()
            if "enable_macos" in payload:
                cfg["enable_macos"] = bool(payload.get("enable_macos"))
            if "on_events" in payload:
                raw_evs = payload.get("on_events")
                if isinstance(raw_evs, str):
                    cfg["on_events"] = [x.strip() for x in raw_evs.split(",") if x.strip()]
                elif isinstance(raw_evs, list):
                    cfg["on_events"] = [str(x).strip() for x in raw_evs if str(x).strip()]
            self._notify_config = cfg

        if self.has_active_run:
            m_path = self.run_dir / "manifest.json"
            try:
                m = json.loads(m_path.read_text(encoding="utf-8"))
                if isinstance(m, dict):
                    m["notify_config"] = cfg
                    _write_json_atomic(m_path, m)
            except (OSError, ValueError):
                pass
        else:
            _write_json_atomic(self.repo / ".agent-loop" / "live" / LIVE_NOTIFY_FILE, cfg)
        return self.get_notify_config()

    def _maybe_dispatch_event_notification(self, event_type: str, data: dict[str, Any]) -> None:
        cfg = self.get_notify_config()
        webhook_url = cfg.get("webhook_url", "")
        enable_macos = bool(cfg.get("enable_macos", False))
        if not webhook_url and not enable_macos:
            return
        on_events = {str(x) for x in (cfg.get("on_events") or [])}
        subtype = str(data.get("subtype") or "")
        is_escalated = (
            str(data.get("phase") or "") == "ESCALATED"
            or str((data.get("decision") or {}).get("action") or "") == "ESCALATE"
            or str((data.get("detail") or {}).get("phase") or "") == "ESCALATED"
            or str(((data.get("detail") or {}).get("decision") or {}).get("action") or "") == "ESCALATE"
        )
        matched = False
        level = "info"
        title = f"harness-loop · {event_type}"
        message = ""

        if event_type == "run_event" and "run_event" in on_events:
            if subtype in ("cast_completed", "cast_failed", "job_cancelled", "job_updated", "job_dispatched", "cast_started"):
                matched = True
                if subtype in ("cast_failed", "job_cancelled"):
                    level = "warning"
                title = f"harness-loop · {subtype}"
                message = f"job={data.get('job_id', '')} harness={data.get('harness', '')} status={data.get('status', '')}".strip()
        elif event_type == "hook_event" and "hook_event" in on_events:
            entry = data.get("entry") or {}
            matched = True
            title = f"harness-loop · hook ({entry.get('harness', 'agent')})"
            message = f"{entry.get('event_type', '')} {entry.get('tool_name', '')} -> {entry.get('status', '')}".strip()
        elif is_escalated and "ESCALATED" in on_events:
            matched = True
            level = "error"
            title = "harness-loop · ESCALATED"
            message = json.dumps(data.get("detail") or data, ensure_ascii=False)[:220]

        if not matched:
            return

        def _send() -> None:
            try:
                dispatch_notification(
                    title,
                    message or event_type,
                    level=level,
                    event=subtype or event_type,
                    webhook_url=webhook_url,
                    enable_macos=enable_macos,
                    meta=data,
                )
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def _emit_sse(self, event_type: str, data: dict[str, Any]) -> None:
        if self._stop_event.is_set():
            return
        with self._sse_lock:
            self._sse_seq += 1
            seq = self._sse_seq
            frame = f"id: {seq}\nevent: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            subs = list(self._sse_subscribers)
        for q in subs:
            try:
                q.put_nowait(frame)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(frame)
                except queue.Full:
                    pass
        self._maybe_dispatch_event_notification(event_type, data)

    def _unlink_owned_metadata(self, meta_path: Path) -> None:
        if not meta_path.is_file():
            return
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict) and raw.get("pid") == os.getpid():
            try:
                os.unlink(meta_path)
            except OSError:
                pass

    def adopt_active_run(self, target_run_dir: Optional[Path] = None) -> bool:
        with self._state_lock:
            if self._pinned_run_dir and self.has_active_run:
                return False
            candidate = target_run_dir.resolve() if target_run_dir else _detect_active_run_dir(self.repo)
            if candidate is None or not (candidate / "manifest.json").is_file():
                return False
            if candidate == self.run_dir:
                return False
            old_meta = self.run_dir / LIVE_SERVER_FILE
            live_meta = (self.repo / ".agent-loop" / "live" / LIVE_SERVER_FILE).resolve()
            self.run_dir = candidate
            self.store.adopt_run_dir(candidate)
            self._unlink_owned_metadata(old_meta)
            if live_meta != old_meta:
                self._unlink_owned_metadata(live_meta)
            # Persist existing live notify config if active manifest lacks one
            m_path = self.run_dir / "manifest.json"
            try:
                m = json.loads(m_path.read_text(encoding="utf-8"))
                if isinstance(m, dict):
                    if isinstance(m.get("notify_config"), dict):
                        with self._notify_lock:
                            self._notify_config = {**self._notify_config, **m["notify_config"]}
                    else:
                        cfg = self.get_notify_config()
                        if cfg.get("webhook_url") or cfg.get("enable_macos"):
                            m["notify_config"] = cfg
                            _write_json_atomic(m_path, m)
            except (OSError, ValueError):
                pass
            if self.metadata_file is not None or self._thread is not None:
                self.write_runtime_metadata()
            return True

    def list_live_runs(self) -> list[dict[str, Any]]:
        with self._live_runs_lock:
            out: list[dict[str, Any]] = []
            for entry in self._live_runs.values():
                out.append(
                    {
                        "run_key": entry["run_key"],
                        "job_id": entry["run_key"],
                        "kind": entry["kind"],
                        "scene": entry.get("scene", ""),
                        "harness": entry.get("harness", ""),
                        "targets": list(entry.get("targets") or []),
                        "status": entry.get("status", "RUNNING"),
                        "workdir": entry.get("workdir", ""),
                        "session_id": entry.get("session_id", ""),
                        "session_ref": entry.get("session_ref", ""),
                        "wave": entry.get("wave", ""),
                        "label": entry.get("label", ""),
                        "created_at": entry.get("created_at", ""),
                        "completed_at": entry.get("completed_at", ""),
                        "error": entry.get("error", ""),
                    }
                )
            return out

    def _get_live_run(self, key: str) -> Optional[dict[str, Any]]:
        with self._live_runs_lock:
            return self._live_runs.get(key)

    def _allowed_workdirs(self) -> set[Path]:
        allowed: set[Path] = {self.repo.resolve()}
        try:
            for wt in wops.list_worktrees(self.repo)["worktrees"]:
                p = wt.get("path")
                if p:
                    allowed.add(Path(p).resolve())
        except wops.WorkspaceError:
            pass
        return allowed

    def _validate_workdir(self, raw_workdir: str) -> tuple[Optional[Path], Optional[tuple[int, str, str]]]:
        cleaned = (raw_workdir or "").strip()
        if not cleaned:
            return self.repo.resolve(), None
        target = Path(cleaned).expanduser().resolve()
        if target not in self._allowed_workdirs():
            return None, (403, "forbidden_workdir", "forbidden_workdir")
        if not target.is_dir():
            return None, (400, f"Workdir does not exist: {target}", "invalid_workdir")
        return target, None

    def _load_manifest_safe(self) -> dict[str, Any]:
        m_path = self.run_dir / "manifest.json"
        if not m_path.is_file():
            return {}
        try:
            raw = json.loads(m_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def _spawn_cast_run(
        self,
        *,
        scene: str,
        task: str,
        to_members: Optional[list[str]],
        me: Optional[str],
        diff_base: Optional[str],
        model: str,
        effort: str,
        workdir: Path,
        allow_dirty: bool,
        with_learnings: bool,
        force: bool,
        resume_ref: str = "",
    ) -> tuple[int, dict[str, Any]]:
        try:
            scene_spec = sh_mod.load_scene(scene)
        except sh_mod.SceneHandoffError as exc:
            return 400, {"ok": False, "error": str(exc), "code": "invalid_scene"}
        if not task.strip():
            return 400, {"ok": False, "error": "Task prompt cannot be empty", "code": "empty_task"}

        reg = hr_mod.load_registry(auto_scan=True)
        host_me = hr_mod.detect_host_member(reg, me)
        if to_members:
            targets = list(to_members)
        elif resume_ref and ":" in resume_ref and resume_ref.partition(":")[0] in reg.get("members", {}):
            targets = [resume_ref.partition(":")[0]]
        else:
            ordered = sh_mod.member_order_for_scene(reg, scene_spec, host_me)
            if not ordered:
                return 409, {"ok": False, "error": f"No usable member available for scene {scene!r}", "code": "no_usable_member"}
            targets = [ordered[0]]

        if len(targets) > 1 and scene_spec["write"]:
            return 409, {"ok": False, "error": "Parallel execution on a write scene requires separate worktrees", "code": "parallel_write_forbidden"}
        if len(targets) > 1 and resume_ref:
            return 409, {"ok": False, "error": "Resume cannot be combined with multiple parallel targets", "code": "parallel_resume_forbidden"}

        for m in targets:
            if m not in reg.get("members", {}):
                return 400, {"ok": False, "error": f"Unknown member {m!r}", "code": "unknown_member"}
            if not hr_mod.is_member_usable(reg, m, write=scene_spec["write"]) and not force:
                return 409, {"ok": False, "error": f"Member {m!r} failed prior capability probe", "code": "member_unusable"}
            cool = hr_mod.check_member_cooldown(m, force=force)
            if cool is not None:
                return 409, {"ok": False, "error": f"Member {m!r} is in cooldown ({cool['remaining_sec']}s left)", "code": "member_cooldown"}

        if scene_spec["write"] and not allow_dirty:
            snap = wops.snapshot_workspace(workdir)
            if snap["is_git"] and snap["entries"]:
                return 409, {"ok": False, "error": f"Write scene requires a clean working tree ({len(snap['entries'])} dirty paths)", "code": "dirty_workspace"}

        learnings_block = ""
        if with_learnings:
            hits = wb.search_learnings(self.repo, task)
            learnings_block = wb.format_learnings_injection(hits)

        ts_tag = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        run_key = f"cast-{scene}-{ts_tag}-{secrets.token_hex(2)}"
        log_dir = self.run_dir / "live_runs" / run_key
        log_dir.mkdir(parents=True, exist_ok=True)
        cancel_event = threading.Event()
        log_paths = {m: str(log_dir / f"{m}.log") for m in targets}

        rec: dict[str, Any] = {
            "run_key": run_key,
            "kind": "cast",
            "scene": scene,
            "harness": ",".join(targets),
            "targets": targets,
            "task": task,
            "status": "RUNNING",
            "workdir": str(workdir),
            "log_dir": str(log_dir),
            "log_paths": log_paths,
            "cancel_event": cancel_event,
            "procs": {},
            "results": [],
            "reply": "",
            "session_id": "",
            "session_ref": "",
            "error": "",
            "created_at": _now_iso(),
            "completed_at": "",
        }
        with self._live_runs_lock:
            self._live_runs[run_key] = rec

        def _on_proc(member_name: str, proc: subprocess.Popen[Any]) -> None:
            with self._live_runs_lock:
                rec["procs"][member_name] = proc

        def _worker() -> None:
            try:
                res = sh_mod.run_cast(
                    scene,
                    workdir,
                    task,
                    to_members=targets,
                    me=me,
                    resume_ref=resume_ref,
                    diff_base=diff_base,
                    model=model,
                    effort=effort,
                    allow_dirty=allow_dirty,
                    force=force,
                    learnings_block=learnings_block,
                    log_dir=log_dir,
                    log_paths={m: Path(p) for m, p in log_paths.items()},
                    on_process=_on_proc,
                    cancel_event=cancel_event,
                )
                results = res.get("results") or []
                replies = [
                    f"[{r.get('member')}] {r.get('answer') or r.get('error') or ''}".strip()
                    for r in results
                    if r.get("answer") or r.get("error")
                ]
                first_ok = next((r for r in results if r.get("ok")), results[0] if results else {})
                cancelled = cancel_event.is_set() or any(r.get("cancelled") for r in results)
                final_status = "CANCELLED" if cancelled else ("COMPLETED" if res.get("ok") else "FAILED")
                with self._live_runs_lock:
                    rec["status"] = final_status
                    rec["results"] = results
                    rec["reply"] = "\n\n".join(replies)
                    rec["session_id"] = str(first_ok.get("session") or "")
                    rec["session_ref"] = str(first_ok.get("session_ref") or "")
                    rec["completed_at"] = _now_iso()
                    if not res.get("ok") and not cancelled:
                        rec["error"] = "; ".join(
                            str(r.get("error") or "") for r in results if r.get("error")
                        ) or "; ".join(res.get("guard_reasons") or [])
                subtype = "job_cancelled" if cancelled else ("cast_completed" if res.get("ok") else "cast_failed")
                self._emit_sse(
                    "run_event",
                    {
                        "ts": _now_iso(),
                        "subtype": subtype,
                        "job_id": run_key,
                        "harness": ",".join(targets),
                        "status": final_status,
                        "line": rec["reply"][:240] or rec["error"][:240],
                        "item": {"scene": scene, "results_count": len(results)},
                    },
                )
            except Exception as exc:
                cancelled = cancel_event.is_set()
                final_status = "CANCELLED" if cancelled else "FAILED"
                with self._live_runs_lock:
                    rec["status"] = final_status
                    rec["error"] = str(exc)
                    rec["completed_at"] = _now_iso()
                self._emit_sse(
                    "run_event",
                    {
                        "ts": _now_iso(),
                        "subtype": "job_cancelled" if cancelled else "cast_failed",
                        "job_id": run_key,
                        "harness": ",".join(targets),
                        "status": final_status,
                        "line": str(exc)[:240],
                        "item": {"scene": scene},
                    },
                )

        threading.Thread(target=_worker, daemon=True).start()
        self._emit_sse(
            "run_event",
            {
                "ts": _now_iso(),
                "subtype": "cast_started",
                "job_id": run_key,
                "harness": ",".join(targets),
                "status": "RUNNING",
                "line": f"[cast:{scene}] started on {', '.join(targets)}",
                "item": {"scene": scene, "targets": targets},
            },
        )
        return 202, {"ok": True, "run_key": run_key, "job_id": run_key, "status": "RUNNING", "targets": targets}

    def _spawn_delegate_run(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        prompt = str(payload.get("prompt") or "")
        if not prompt.strip():
            return 400, {"ok": False, "error": "Delegate prompt cannot be empty", "code": "empty_prompt"}

        workdir_raw = str(payload.get("workdir") or "")
        workdir, wd_err = self._validate_workdir(workdir_raw)
        if wd_err is not None or workdir is None:
            code_num, msg, mcode = wd_err or (400, "invalid workdir", "invalid_workdir")
            return code_num, {"ok": False, "error": msg, "code": mcode}

        if not self.has_active_run:
            slug = re.sub(r"[^A-Za-z0-9._-]+", "-", self.repo.name or "loop").strip(".-") or "loop"
            rc, init_res, err_msg = _run_loopctl(
                ["init", "--repo", str(self.repo), "--slug", slug, "--json"]
            )
            if rc != 0 or not init_res.get("ok"):
                return 500, {"ok": False, "error": f"Auto-init failed: {err_msg}", "code": "init_failed"}
            self.adopt_active_run(Path(str(init_res.get("run_dir") or "")))

        manifest = self._load_manifest_safe()
        to_harness = str(payload.get("to") or "").strip().lower()
        track = str(payload.get("track") or "").strip()
        if not to_harness and track:
            t_spec = (manifest.get("roster") or {}).get("tracks", {}).get(track)
            if isinstance(t_spec, dict) and t_spec.get("harness"):
                to_harness = str(t_spec["harness"]).lower()
        if not to_harness:
            r_spec = (manifest.get("roster") or {}).get("executor")
            if isinstance(r_spec, dict) and r_spec.get("harness"):
                to_harness = str(r_spec["harness"]).lower()
        if not to_harness:
            to_harness = "claude"

        if to_harness in ("agy", "claude", "codex"):
            run_id = str(manifest.get("run_id") or self.run_dir.name)
            args = [
                "delegate",
                "--repo",
                str(self.repo),
                "--run-id",
                run_id,
                "--from",
                "agy",
                "--to",
                to_harness,
                "--workdir",
                str(workdir),
                "--prompt",
                prompt,
                "--json",
            ]
            if payload.get("wave"):
                args += ["--wave", str(payload["wave"])]
            if track:
                args += ["--track", track]
            if payload.get("label"):
                args += ["--label", str(payload["label"])]
            if payload.get("model"):
                args += ["--model", str(payload["model"])]
            if payload.get("reasoning_effort"):
                args += ["--reasoning-effort", str(payload["reasoning_effort"])]
            if payload.get("session_id"):
                args += ["--session-id", str(payload["session_id"])]
            if payload.get("rework"):
                args.append("--rework")
            if payload.get("with_learnings"):
                args.append("--with-learnings")
            if payload.get("force"):
                args.append("--force")
            if payload.get("no_tmux"):
                args.append("--no-tmux")

            rc, res, err_msg = _run_loopctl(args)
            if rc != 0 or not res.get("ok"):
                http_code = 409 if rc == 2 else 400
                return http_code, {"ok": False, "error": err_msg, "code": str(res.get("reason") or "delegate_failed"), **res}
            jid = str(res.get("job_id") or "")
            self._emit_sse(
                "run_event",
                {
                    "ts": _now_iso(),
                    "subtype": "job_dispatched",
                    "job_id": jid,
                    "harness": to_harness,
                    "status": "RUNNING",
                    "line": f"[delegate] dispatched {jid} -> {to_harness}",
                    "item": res.get("job") or res,
                },
            )
            return 200, res

        # Extended member tracked background worker (202)
        reg = hr_mod.load_registry(auto_scan=True)
        if to_harness not in reg.get("members", {}):
            return 400, {"ok": False, "error": f"Unknown harness {to_harness!r}", "code": "unknown_member"}
        force = bool(payload.get("force"))
        cool = hr_mod.check_member_cooldown(to_harness, force=force)
        if cool is not None:
            return 409, {"ok": False, "error": f"Member {to_harness!r} in cooldown ({cool['remaining_sec']}s left)", "code": "member_cooldown"}

        full_prompt = prompt
        if payload.get("with_learnings"):
            hits = wb.search_learnings(self.repo, prompt)
            block = wb.format_learnings_injection(hits)
            if block:
                full_prompt = block + "\n\n" + prompt
        if not payload.get("raw_prompt"):
            full_prompt = sh_mod.apply_dispatch_discipline(full_prompt, "delegate", exec_allowed=True)

        ts_tag = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        run_key = f"job-{to_harness}-{ts_tag}-{secrets.token_hex(2)}"
        jobs_dir = self.run_dir / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        log_path = jobs_dir / f"{run_key}.log"
        reply_file = jobs_dir / f"{run_key}-reply.md"
        cancel_event = threading.Event()
        wave = str(payload.get("wave") or "")
        label = str(payload.get("label") or to_harness)
        model = str(payload.get("model") or "")
        effort = str(payload.get("reasoning_effort") or "")
        resume_sid = str(payload.get("session_id") or "").strip() or None

        rec: dict[str, Any] = {
            "run_key": run_key,
            "kind": "delegate",
            "harness": to_harness,
            "targets": [to_harness],
            "task": prompt,
            "status": "RUNNING",
            "workdir": str(workdir),
            "wave": wave,
            "label": label,
            "log_dir": str(jobs_dir),
            "log_paths": {to_harness: str(log_path)},
            "cancel_event": cancel_event,
            "procs": {},
            "reply": "",
            "session_id": resume_sid or "",
            "session_ref": "",
            "error": "",
            "created_at": _now_iso(),
            "completed_at": "",
        }
        with self._live_runs_lock:
            self._live_runs[run_key] = rec

        def _on_proc(proc: subprocess.Popen[Any]) -> None:
            with self._live_runs_lock:
                rec["procs"][to_harness] = proc

        def _worker() -> None:
            try:
                got = hr_mod.call_registered_member(
                    reg,
                    to_harness,
                    folder=str(workdir),
                    prompt=full_prompt,
                    write=True,
                    exec_allowed=True,
                    model=model,
                    effort=effort,
                    firm_effort=bool(effort),
                    resume=resume_sid,
                    log_path=log_path,
                    on_process=_on_proc,
                    cancel_event=cancel_event,
                )
                ans = str(got.get("answer") or "")
                reply_file.write_text(ans, encoding="utf-8")
                sid = str(got.get("session") or "")
                problems = list(got.get("problems") or [])
                cancelled = cancel_event.is_set()
                if not cancelled and not problems:
                    hr_mod.note_member_success(to_harness)
                with self._live_runs_lock:
                    if cancelled or rec.get("status") == "CANCELLED":
                        final_status = "CANCELLED"
                    elif problems:
                        final_status = "FAILED"
                        rec["error"] = "; ".join(problems)
                    else:
                        final_status = "COMPLETED"
                    rec["status"] = final_status
                    rec["reply"] = ans
                    rec["session_id"] = sid
                    rec["session_ref"] = f"{to_harness}:{sid}" if sid else ""
                    rec["completed_at"] = _now_iso()
                self._emit_sse(
                    "run_event",
                    {
                        "ts": _now_iso(),
                        "subtype": "job_cancelled" if final_status == "CANCELLED" else "job_updated",
                        "job_id": run_key,
                        "harness": to_harness,
                        "status": final_status,
                        "line": ans[:240],
                        "item": {"reply_file": str(reply_file), "session_id": sid},
                    },
                )
            except Exception as exc:
                cancelled = cancel_event.is_set()
                if not cancelled and isinstance(exc, hr_mod.RegistryError) and exc.code == 2:
                    hr_mod.note_member_failure(to_harness, str(exc))
                final_status = "CANCELLED" if cancelled else "FAILED"
                with self._live_runs_lock:
                    rec["status"] = final_status
                    rec["error"] = str(exc)
                    rec["completed_at"] = _now_iso()
                self._emit_sse(
                    "run_event",
                    {
                        "ts": _now_iso(),
                        "subtype": "job_cancelled" if cancelled else "job_updated",
                        "job_id": run_key,
                        "harness": to_harness,
                        "status": final_status,
                        "line": str(exc)[:240],
                        "item": {},
                    },
                )

        threading.Thread(target=_worker, daemon=True).start()
        self._emit_sse(
            "run_event",
            {
                "ts": _now_iso(),
                "subtype": "job_dispatched",
                "job_id": run_key,
                "harness": to_harness,
                "status": "RUNNING",
                "line": f"[delegate] started extended member {to_harness} ({run_key})",
                "item": {"run_key": run_key, "harness": to_harness},
            },
        )
        return 202, {"ok": True, "run_key": run_key, "job_id": run_key, "status": "RUNNING", "harness": to_harness}

    def _build_live_run_handoff(
        self,
        live_run: dict[str, Any],
        *,
        to_harness: str,
        instruction: str = "",
        workdir: Optional[Path] = None,
        token_budget: int = sh_mod.DEFAULT_HANDOFF_TOKEN_BUDGET,
    ) -> dict[str, Any]:
        target_dir = (workdir or Path(str(live_run.get("workdir") or self.repo))).resolve()
        from_h = str(live_run.get("harness") or "unknown")
        run_key = str(live_run.get("run_key") or "")
        budget = max(1024, min(int(token_budget), 64000))
        checkpoint_ref = ""
        try:
            chk = wops.save_checkpoint(
                self.repo,
                run_key or "handoff",
                f"handoff-{from_h}-to-{to_harness}",
                workdir=target_dir,
            )
            checkpoint_ref = chk["ref"]
        except wops.WorkspaceError:
            pass
        rc_st, st_out, _ = wops.run_git(target_dir, ["status", "--short"])
        lines = [
            f"# Portable Cross-Harness Handoff: `{from_h}` -> `{to_harness}`",
            "",
            f"- **Generated At**: `{_now_iso()}`",
            f"- **Source Thread**: `{run_key}` (kind=`{live_run.get('kind', '')}`, status=`{live_run.get('status', '')}`)",
            f"- **Target Workdir**: `{target_dir}`",
            f"- **Pre-Handoff Hidden Checkpoint**: `{checkpoint_ref or 'N/A'}`",
            f"- **Token Budget**: `{budget}`",
            "",
            "## 1. New Instruction (Authoritative — Never Truncated)",
            instruction.strip() or "Continue and complete the in-progress task cleanly, verify all checks, and summarize your changes.",
            "",
            sh_mod.build_dispatch_discipline("delegate", exec_allowed=True),
            "",
            "## 2. Prior Task",
            sh_mod.strip_dispatch_discipline(str(live_run.get("task") or "")),
            "",
            "## 3. Workspace Status",
            "```text\n" + (st_out.strip() if rc_st == 0 and st_out.strip() else "clean") + "\n```",
        ]
        reply = str(live_run.get("reply") or "").strip()
        if reply:
            trimmed, _ = sh_mod._trim_to_token_budget(reply, max(256, budget // 2), keep_tail=True)
            lines += ["", "## 4. Previous Output", trimmed]
        content = "\n".join(lines).strip() + "\n"
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        handoff_file = self.run_dir / f"HANDOFF-{ts}-{re.sub(r'[^A-Za-z0-9._-]+', '-', from_h)}-to-{to_harness}.md"
        handoff_file.parent.mkdir(parents=True, exist_ok=True)
        handoff_file.write_text(content, encoding="utf-8")
        return {
            "ok": True,
            "handoff_file": str(handoff_file),
            "from_harness": from_h,
            "to_harness": to_harness,
            "from_job_id": run_key,
            "workdir": str(target_dir),
            "checkpoint_ref": checkpoint_ref,
            "estimated_tokens": sh_mod._estimate_tokens(content),
            "token_budget": budget,
            "content_preview": content[:800],
        }

    def _watcher_loop(self) -> None:
        mtimes: dict[str, tuple[float, int]] = {}
        log_offsets: dict[str, int] = {}
        drained_terminal: set[str] = set()
        terminal_statuses = {
            "COMPLETED",
            "FAILED",
            "CANCELLED",
            "STOPPED",
            "TIMEOUT",
            "STALLED",
            "PROCESS_EXITED_FAILED",
            "BLOCKED_OR_FAILED",
            "FAILOVER_SWITCHED",
        }
        initial_m = self._load_manifest_safe()
        for j in initial_m.get("jobs") or []:
            if isinstance(j, dict) and str(j.get("status") or "").upper() in terminal_statuses:
                jid = str(j.get("job_id") or "")
                if jid:
                    drained_terminal.add(jid)

        def _changed(path: Path) -> bool:
            key = str(path)
            if not path.is_file():
                prev = mtimes.pop(key, None)
                return prev is not None
            try:
                st = path.stat()
            except OSError:
                return False
            sig = (st.st_mtime, st.st_size)
            prev = mtimes.get(key)
            mtimes[key] = sig
            return prev is not None and prev != sig

        def _tail_file(path: Path, job_id: str, harness: str, status: str) -> None:
            if not path.is_file():
                return
            key = str(path)
            try:
                size = path.stat().st_size
            except OSError:
                return
            offset = log_offsets.get(key, 0)
            if size < offset:
                offset = 0
            if size == offset:
                return
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(offset)
                    chunk = f.read(65536)
                    log_offsets[key] = f.tell()
            except OSError:
                return
            for raw_ln in chunk.splitlines():
                for parsed in _parse_log_line(raw_ln):
                    self._emit_sse(
                        "run_event",
                        {
                            "ts": _now_iso(),
                            "subtype": parsed["kind"],
                            "job_id": job_id,
                            "harness": harness,
                            "status": status,
                            "line": parsed["line"],
                            "item": {},
                        },
                    )

        # Prime initial mtimes & existing log offsets so connect doesn't replay noise
        while not self._stop_event.wait(WATCHER_INTERVAL_SECONDS):
            try:
                if self.adopt_active_run():
                    mtimes.clear()
                    self._emit_sse(
                        "coordinator_event",
                        {"ts": _now_iso(), "action": "run_adopted", "detail": {"run_dir": str(self.run_dir)}},
                    )

                manifest_path = self.run_dir / "manifest.json"
                board_path = self.run_dir / wb.BOARD_FILENAME
                slots_path = self.repo / ".agent-loop" / cop_mod.SLOTS_FILENAME

                if _changed(manifest_path):
                    m = self._load_manifest_safe()
                    self._emit_sse(
                        "run_event",
                        {
                            "ts": _now_iso(),
                            "subtype": "job_updated",
                            "job_id": "",
                            "harness": "",
                            "status": str(m.get("phase") or ""),
                            "line": f"manifest updated (phase={m.get('phase', '')})",
                            "item": {"phase": m.get("phase", ""), "round": m.get("round", 0)},
                        },
                    )
                if _changed(board_path):
                    self._emit_sse(
                        "board_event",
                        {"ts": _now_iso(), "action": "board_updated", "board": wb.list_board(self.run_dir)},
                    )
                if _changed(slots_path):
                    self._emit_sse(
                        "coordinator_event",
                        {"ts": _now_iso(), "action": "slots_updated", "detail": cop_mod.slot_status(self.repo, reclaim=False)},
                    )

                # Tail active manifest jobs (plus one final drain on transition to terminal)
                m = self._load_manifest_safe()
                for j in m.get("jobs") or []:
                    if not isinstance(j, dict):
                        continue
                    jid = str(j.get("job_id") or "")
                    st = str(j.get("status") or "")
                    h = str(j.get("harness") or "")
                    is_term = st.upper() in terminal_statuses
                    if is_term and jid in drained_terminal:
                        continue
                    stdout_jsonl = str(j.get("stdout_jsonl") or "").strip()
                    if stdout_jsonl:
                        _tail_file(Path(stdout_jsonl), jid, h, st)
                    elif h == "claude":
                        c_jsonl = _find_claude_bg_jsonl(j, self.repo)
                        if c_jsonl is not None:
                            _tail_file(c_jsonl, jid, h, st)
                    stderr_log = str(j.get("stderr_log") or "").strip()
                    if stderr_log:
                        _tail_file(Path(stderr_log), jid, h, st)
                    if is_term and jid:
                        drained_terminal.add(jid)

                # Tail active live_runs (plus one final drain on completion)
                with self._live_runs_lock:
                    live_items = [
                        (
                            k,
                            str(v.get("harness") or ""),
                            str(v.get("status") or ""),
                            dict(v.get("log_paths") or {}),
                        )
                        for k, v in self._live_runs.items()
                        if not (str(v.get("status") or "").upper() in terminal_statuses and k in drained_terminal)
                    ]
                for run_key, h, st, lpaths in live_items:
                    for member_name, lpath in lpaths.items():
                        _tail_file(Path(lpath), run_key, member_name or h, st)
                    if st.upper() in terminal_statuses:
                        drained_terminal.add(run_key)
            except Exception:
                continue

    def _build_httpd(self, port: int) -> http.server.ThreadingHTTPServer:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_error_json(self, code: int, error: str, machine_code: str) -> None:
                self._send_json(code, {"ok": False, "error": error, "code": machine_code})

            def _send_html(self, code: int, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def _check_host(self) -> bool:
                raw_host = (self.headers.get("Host") or "").strip()
                if not raw_host:
                    return True
                low = raw_host.lower()
                if low.startswith("[::1]"):
                    rest = low[5:]
                    if rest == "" or rest == f":{parent.port}":
                        return True
                    self._send_error_json(403, "forbidden_host", "forbidden_host")
                    return False
                host_only, _, port_part = low.partition(":")
                if host_only in ("127.0.0.1", "localhost") and (not port_part or port_part == str(parent.port)):
                    return True
                self._send_error_json(403, "forbidden_host", "forbidden_host")
                return False

            def _check_origin(self) -> bool:
                origin = (self.headers.get("Origin") or "").strip()
                if not origin:
                    return True
                allowed = {
                    f"http://127.0.0.1:{parent.port}",
                    f"http://localhost:{parent.port}",
                }
                if origin.lower() in allowed:
                    return True
                self._send_error_json(403, "forbidden_origin", "forbidden_origin")
                return False

            def _check_dual_auth(self) -> bool:
                auth = (self.headers.get("Authorization") or "").strip()
                expected_bearer = f"Bearer {parent.token}"
                if auth and hmac.compare_digest(auth.encode("utf-8"), expected_bearer.encode("utf-8")):
                    return True
                hl_tok = (self.headers.get("X-HL-Token") or "").strip()
                if hl_tok and hmac.compare_digest(hl_tok.encode("utf-8"), parent.ui_token.encode("utf-8")):
                    return True
                self._send_error_json(401, "unauthorized", "unauthorized")
                return False

            def _read_json_body(self) -> Optional[dict[str, Any]]:
                raw_len = (self.headers.get("Content-Length") or "").strip()
                if not raw_len:
                    return {}
                try:
                    length = int(raw_len)
                except ValueError:
                    self._send_error_json(400, "invalid_content_length", "invalid_content_length")
                    return None
                if length < 0 or length > MAX_POST_BYTES:
                    self._send_error_json(400, "invalid_content_length", "invalid_content_length")
                    return None
                if length == 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._send_error_json(400, "invalid_json", "invalid_json")
                    return None
                if not isinstance(payload, dict):
                    self._send_error_json(400, "payload_must_be_object", "invalid_payload")
                    return None
                return payload

            def _serve_sse(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                # Must be set AFTER send_header("Connection", "keep-alive") because
                # BaseHTTPRequestHandler.send_header resets close_connection = False.
                self.close_connection = True

                q: queue.Queue[Optional[str]] = queue.Queue(maxsize=512)
                with parent._sse_lock:
                    parent._sse_subscribers.add(q)
                try:
                    snap = collect_dashboard_state(parent.repo, parent.run_dir, parent.store, server=parent)
                    with parent._sse_lock:
                        parent._sse_seq += 1
                        seq = parent._sse_seq
                    init_frame = f"id: {seq}\nevent: snapshot\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
                    self.wfile.write(init_frame.encode("utf-8"))
                    self.wfile.flush()

                    while not parent._stop_event.is_set():
                        try:
                            item = q.get(timeout=HEARTBEAT_SECONDS)
                        except queue.Empty:
                            if parent._stop_event.is_set():
                                break
                            with parent._sse_lock:
                                parent._sse_seq += 1
                                hb_seq = parent._sse_seq
                            hb_frame = (
                                f"id: {hb_seq}\nevent: heartbeat\n"
                                f"data: {json.dumps({'ts': _now_iso()}, ensure_ascii=False)}\n\n"
                            )
                            self.wfile.write(hb_frame.encode("utf-8"))
                            self.wfile.flush()
                            continue
                        if item is None or parent._stop_event.is_set():
                            break
                        self.wfile.write(item.encode("utf-8"))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    self.close_connection = True
                    with parent._sse_lock:
                        parent._sse_subscribers.discard(q)

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_host():
                    return
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

                if path in ("/", "/index.html"):
                    self._send_html(200, ui_mod.render_workbench_html(parent.ui_token))
                    return
                if path == "/api/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "run_dir": str(parent.run_dir),
                            "has_active_run": parent.has_active_run,
                            "ts": _now_iso(),
                        },
                    )
                    return
                if path == "/api/state":
                    parent.adopt_active_run()
                    self._send_json(200, collect_dashboard_state(parent.repo, parent.run_dir, parent.store, server=parent))
                    return
                if path == "/api/events":
                    self._serve_sse()
                    return
                if path == "/api/hooks":
                    self._send_json(200, parent.store.snapshot())
                    return
                if path == "/api/hooks/snippets":
                    if not self._check_dual_auth():
                        return
                    self._send_json(200, generate_hook_snippets(parent.hook_url, parent.token))
                    return
                if path == "/api/harnesses":
                    reg = hr_mod.load_registry(auto_scan=False)
                    cds: dict[str, Any] = {}
                    for m_name in reg.get("members") or {}:
                        cd = hr_mod.check_member_cooldown(m_name)
                        if cd is not None:
                            cds[m_name] = cd
                    scenes_list = [
                        {
                            "id": s["id"],
                            "name": s["name"],
                            "access": "write" if s["write"] else "read",
                            "write": bool(s["write"]),
                            "diff": bool(s["diff"]),
                        }
                        for s in sh_mod.list_scenes()
                    ]
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "me": hr_mod.detect_host_member(reg),
                            "members": reg.get("members") or {},
                            "tested": reg.get("tested") or {},
                            "cooldowns": cds,
                            "scenes": scenes_list,
                        },
                    )
                    return
                if path.startswith("/api/harnesses/") and path.endswith("/models"):
                    raw_name = path[len("/api/harnesses/"):-len("/models")].strip("/")
                    member_name = urllib.parse.unquote(raw_name)
                    reg = hr_mod.load_registry(auto_scan=False)
                    if member_name not in reg.get("members", {}):
                        self._send_error_json(404, f"Unknown member: {member_name}", "member_not_found")
                        return
                    try:
                        res = hr_mod.query_member_models(reg, member_name)
                        self._send_json(200, res)
                    except hr_mod.RegistryError as exc:
                        self._send_error_json(400, str(exc), "registry_error")
                    return
                if path == "/api/coordinator/context":
                    raw_hours = (query.get("hours") or ["3"])[0]
                    raw_over = (query.get("over") or [""])[0].strip()
                    try:
                        hours = float(raw_hours or "3")
                    except ValueError:
                        self._send_error_json(400, "Invalid hours parameter", "invalid_param")
                        return
                    over: Optional[int] = None
                    if raw_over:
                        try:
                            over = int(raw_over)
                        except ValueError:
                            self._send_error_json(400, "Invalid over parameter", "invalid_param")
                            return
                    res = cop_mod.scan_context_sizes(parent.repo, hours=hours, over=over)
                    self._send_json(200, res)
                    return
                if path == "/api/coordinator/slots":
                    self._send_json(200, cop_mod.slot_status(parent.repo, reclaim=True))
                    return
                if path.startswith("/api/runs/") and path.endswith("/logs"):
                    raw_jid = path[len("/api/runs/"):-len("/logs")].strip("/")
                    job_id = urllib.parse.unquote(raw_jid)
                    try:
                        tail = max(1, min(2000, int((query.get("tail") or ["200"])[0])))
                    except ValueError:
                        tail = 200
                    self._handle_get_run_logs(job_id, tail)
                    return
                if path == "/api/diff":
                    self._handle_get_diff(query)
                    return

                self._send_error_json(404, "not_found", "not_found")

            def _handle_get_run_logs(self, job_id: str, tail: int) -> None:
                dialogue_tail = ""
                d_path = parent.run_dir / "DIALOGUE.md"
                if d_path.is_file():
                    try:
                        dialogue_tail = d_path.read_text(encoding="utf-8", errors="replace")[-6000:]
                    except OSError:
                        pass

                lr = parent._get_live_run(job_id)
                if lr is not None:
                    entries: list[dict[str, Any]] = []
                    for lpath in (lr.get("log_paths") or {}).values():
                        entries.extend(_read_entries_from_file(Path(lpath), limit=tail))
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "job_id": job_id,
                            "status": lr.get("status", "RUNNING"),
                            "entries": entries[-tail:],
                            "reply": lr.get("reply", ""),
                            "dialogue_tail": dialogue_tail,
                        },
                    )
                    return

                manifest = parent._load_manifest_safe()
                job = next((j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
                if job is None:
                    self._send_error_json(404, f"Job not found: {job_id}", "job_not_found")
                    return

                entries = []
                stdout_jsonl = str(job.get("stdout_jsonl") or "").strip()
                if stdout_jsonl:
                    entries.extend(_read_entries_from_file(Path(stdout_jsonl), limit=tail))
                elif str(job.get("harness") or "") == "claude":
                    c_jsonl = _find_claude_bg_jsonl(job, parent.repo)
                    if c_jsonl is not None:
                        entries.extend(_read_entries_from_file(c_jsonl, limit=tail))
                stderr_log = str(job.get("stderr_log") or "").strip()
                if stderr_log:
                    entries.extend(_read_entries_from_file(Path(stderr_log), limit=tail))

                reply_text = ""
                for key in ("reply_file", "last_msg_file", "raw_reply_file"):
                    rp = str(job.get(key) or "").strip()
                    if rp and Path(rp).is_file():
                        try:
                            reply_text = Path(rp).read_text(encoding="utf-8", errors="replace")
                            if reply_text.strip():
                                break
                        except OSError:
                            pass
                if not reply_text and job.get("last_message"):
                    reply_text = str(job["last_message"])

                self._send_json(
                    200,
                    {
                        "ok": True,
                        "job_id": job_id,
                        "status": str(job.get("status") or "UNKNOWN"),
                        "entries": entries[-tail:],
                        "reply": reply_text,
                        "dialogue_tail": dialogue_tail,
                    },
                )

            def _handle_get_diff(self, query: dict[str, list[str]]) -> None:
                scope = ((query.get("scope") or ["workspace"])[0] or "workspace").strip()
                name = ((query.get("name") or [""])[0] or "").strip()
                raw_workdir = ((query.get("workdir") or [""])[0] or "").strip()
                base = ((query.get("base") or [""])[0] or "").strip()
                from_ref = ((query.get("from_ref") or [""])[0] or "").strip()
                to_ref = ((query.get("to_ref") or [""])[0] or "").strip()

                target_dir, wd_err = parent._validate_workdir(raw_workdir)
                if wd_err is not None or target_dir is None:
                    code_num, msg, mcode = wd_err or (403, "forbidden_workdir", "forbidden_workdir")
                    self._send_error_json(code_num, msg, mcode)
                    return

                try:
                    untracked: set[str] = set()
                    if scope == "checkpoint":
                        if not from_ref or not to_ref:
                            self._send_error_json(400, "from_ref and to_ref are required for checkpoint diff", "missing_refs")
                            return
                        chk_res = wops.diff_checkpoints(parent.repo, from_ref, to_ref)
                        raw_diff = str(chk_res.get("diff") or "")
                    elif scope == "worktree":
                        if not name:
                            self._send_error_json(400, "Worktree name is required", "missing_worktree")
                            return
                        wt = wops._find_worktree(parent.repo, name)
                        wt_dir = Path(wt["path"]).resolve()
                        untracked = _list_untracked_set(wt_dir)
                        if base:
                            raw_diff = _collect_diff_with_base(wt_dir, base)
                        else:
                            d_info = wops.collect_complete_diff(wt_dir, diff_base=None)
                            raw_diff = _extract_raw_diff_from_collect(d_info)
                    elif scope == "workspace":
                        untracked = _list_untracked_set(target_dir)
                        if base:
                            raw_diff = _collect_diff_with_base(target_dir, base)
                        else:
                            d_info = wops.collect_complete_diff(target_dir, diff_base=None)
                            raw_diff = _extract_raw_diff_from_collect(d_info)
                    else:
                        self._send_error_json(400, f"Invalid diff scope: {scope!r}", "invalid_scope")
                        return
                except wops.WorkspaceError as exc:
                    self._send_error_json(400, str(exc), "workspace_error")
                    return

                raw_bytes = len(raw_diff.encode("utf-8", errors="replace"))
                truncated = False
                display_raw = raw_diff
                if raw_bytes > MAX_DIFF_BYTES:
                    truncated = True
                    display_raw = raw_diff.encode("utf-8", errors="replace")[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
                files = _parse_unified_diff(raw_diff, untracked_paths=untracked)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "scope": scope,
                        "files": files,
                        "raw_diff": display_raw,
                        "truncated": truncated,
                        "bytes": raw_bytes,
                    },
                )

            def _handle_hooks_event_post(self) -> None:
                auth = self.headers.get("Authorization") or ""
                expected = f"Bearer {parent.token}"
                if not hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8")):
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0 or length > 262144:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"ok": False, "error": "payload_must_be_object"})
                    return
                entry = parent.store.ingest(payload)
                snap = parent.store.snapshot()
                parent._emit_sse(
                    "hook_event",
                    {"ts": _now_iso(), "entry": entry, "sessions": snap.get("sessions") or {}},
                )
                self._send_json(200, {"ok": True, "entry": entry})

            def _handle_mutating_method(self) -> None:
                if not self._check_host():
                    return
                if not self._check_origin():
                    return
                path = urllib.parse.urlsplit(self.path).path
                if path == "/api/hooks/event":
                    self._handle_hooks_event_post()
                    return
                if not self._check_dual_auth():
                    return
                payload = self._read_json_body()
                if payload is None:
                    return

                # 1. Run & Thread Lifecycle
                if path == "/api/run/init":
                    slug = str(payload.get("slug") or "").strip()
                    if not slug:
                        self._send_error_json(400, "slug is required", "missing_slug")
                        return
                    args = ["init", "--repo", str(parent.repo), "--slug", slug, "--json"]
                    if payload.get("title"):
                        args += ["--title", str(payload["title"])]
                    if payload.get("complexity"):
                        args += ["--complexity", str(payload["complexity"])]
                    if payload.get("architect"):
                        args += ["--architect", str(payload["architect"])]
                    if payload.get("executor"):
                        args += ["--executor", str(payload["executor"])]
                    if payload.get("verifier"):
                        args += ["--verifier", str(payload["verifier"])]
                    try:
                        max_rounds = _parse_optional_int(payload.get("max_rounds"), None, "max_rounds")
                        if max_rounds is not None and max_rounds < 0:
                            raise ValueError("max_rounds must be >= 0")
                    except ValueError as exc:
                        self._send_error_json(400, str(exc), "invalid_input")
                        return
                    if max_rounds is not None:
                        args += ["--max-rounds", str(max_rounds)]
                    rc, res, err_msg = _run_loopctl(args)
                    if rc != 0 or not res.get("ok"):
                        self._send_error_json(400, err_msg, "init_failed")
                        return
                    if res.get("run_dir"):
                        parent.adopt_active_run(Path(str(res["run_dir"])))
                    parent._emit_sse(
                        "run_event",
                        {
                            "ts": _now_iso(),
                            "subtype": "job_updated",
                            "job_id": "",
                            "harness": "",
                            "status": "SPEC_AND_HANDOFF",
                            "line": f"Initialized run {res.get('run_id', '')}",
                            "item": res,
                        },
                    )
                    parent._emit_sse(
                        "coordinator_event",
                        {"ts": _now_iso(), "action": "run_initialized", "detail": {"run_id": res.get("run_id", "")}},
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/cast":
                    workdir, wd_err = parent._validate_workdir(str(payload.get("workdir") or ""))
                    if wd_err is not None or workdir is None:
                        code_num, msg, mcode = wd_err or (403, "forbidden_workdir", "forbidden_workdir")
                        self._send_error_json(code_num, msg, mcode)
                        return
                    raw_to = payload.get("to")
                    if isinstance(raw_to, list):
                        to_list = [str(x).strip() for x in raw_to if str(x).strip()]
                    elif isinstance(raw_to, str) and raw_to.strip():
                        to_list = [x.strip() for x in raw_to.split(",") if x.strip()]
                    else:
                        to_list = None
                    status_code, body = parent._spawn_cast_run(
                        scene=str(payload.get("scene") or "").strip(),
                        task=str(payload.get("task") or ""),
                        to_members=to_list,
                        me=str(payload.get("me")).strip() if payload.get("me") else None,
                        diff_base=str(payload.get("diff_base")).strip() if payload.get("diff_base") else None,
                        model=str(payload.get("model") or "").strip(),
                        effort=str(payload.get("effort") or "").strip(),
                        workdir=workdir,
                        allow_dirty=bool(payload.get("allow_dirty")),
                        with_learnings=bool(payload.get("with_learnings")),
                        force=bool(payload.get("force")),
                    )
                    self._send_json(status_code, body)
                    return

                if path == "/api/jobs/delegate":
                    status_code, body = parent._spawn_delegate_run(payload)
                    self._send_json(status_code, body)
                    return

                if path.startswith("/api/jobs/") and path.endswith("/reply"):
                    raw_jid = path[len("/api/jobs/"):-len("/reply")].strip("/")
                    job_id = urllib.parse.unquote(raw_jid)
                    prompt = str(payload.get("prompt") or "")
                    if not prompt.strip():
                        self._send_error_json(400, "Reply prompt cannot be empty", "empty_prompt")
                        return
                    lr = parent._get_live_run(job_id)
                    if lr is not None:
                        if lr.get("kind") == "cast":
                            targets = list(lr.get("targets") or [])
                            if len(targets) > 1:
                                self._send_error_json(409, "Cannot reply/resume multi-target cast thread", "parallel_resume_forbidden")
                                return
                            sref = str(lr.get("session_ref") or "")
                            if not sref and lr.get("session_id") and targets:
                                sref = f"{targets[0]}:{lr['session_id']}"
                            if not sref:
                                self._send_error_json(409, "Session has no resumable session_id yet", "missing_session_id")
                                return
                            sc_code, sc_body = parent._spawn_cast_run(
                                scene=str(lr.get("scene") or "ask"),
                                task=prompt,
                                to_members=targets or None,
                                me=None,
                                diff_base=None,
                                model=str(payload.get("model") or ""),
                                effort=str(payload.get("reasoning_effort") or ""),
                                workdir=Path(str(lr.get("workdir") or parent.repo)),
                                allow_dirty=True,
                                with_learnings=False,
                                force=bool(payload.get("force")),
                                resume_ref=sref,
                            )
                            self._send_json(sc_code, sc_body)
                            return
                        sid = str(lr.get("session_id") or "")
                        if not sid:
                            self._send_error_json(409, "Thread has no resumable session_id yet", "missing_session_id")
                            return
                        sc_code, sc_body = parent._spawn_delegate_run(
                            {
                                "to": lr.get("harness"),
                                "prompt": prompt,
                                "workdir": lr.get("workdir"),
                                "session_id": sid,
                                "model": payload.get("model") or "",
                                "reasoning_effort": payload.get("reasoning_effort") or "",
                                "force": bool(payload.get("force")),
                            }
                        )
                        self._send_json(sc_code, sc_body)
                        return

                    if job_id.startswith("consult-"):
                        self._send_error_json(409, "Cannot reply to read-only consult session", "consult_reply_forbidden")
                        return
                    if not parent.has_active_run:
                        self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                        return
                    manifest = parent._load_manifest_safe()
                    job = next((j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
                    if job is None:
                        self._send_error_json(404, f"Job not found: {job_id}", "job_not_found")
                        return
                    if str(job.get("mode") or "").lower() == "consult":
                        self._send_error_json(409, "Cannot reply to read-only consult session", "consult_reply_forbidden")
                        return
                    sid = str(job.get("session_id") or "").strip()
                    if not sid:
                        self._send_error_json(409, f"Job {job_id} has no session_id to resume", "missing_session_id")
                        return
                    sc_code, sc_body = parent._spawn_delegate_run(
                        {
                            "to": job.get("harness"),
                            "prompt": prompt,
                            "workdir": job.get("workdir") or str(parent.repo),
                            "session_id": sid,
                            "model": payload.get("model") or "",
                            "reasoning_effort": payload.get("reasoning_effort") or "",
                            "force": bool(payload.get("force")),
                        }
                    )
                    self._send_json(sc_code, sc_body)
                    return

                if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                    raw_jid = path[len("/api/jobs/"):-len("/cancel")].strip("/")
                    job_id = urllib.parse.unquote(raw_jid)
                    lr = parent._get_live_run(job_id)
                    if lr is not None:
                        with parent._live_runs_lock:
                            cur_status = str(lr.get("status") or "")
                            if cur_status in ("COMPLETED", "FAILED", "CANCELLED"):
                                self._send_json(
                                    200,
                                    {
                                        "ok": True,
                                        "job_id": job_id,
                                        "status": cur_status,
                                        "already_terminal": True,
                                    },
                                )
                                return
                            lr["cancel_event"].set()
                            procs = list((lr.get("procs") or {}).values())
                            lr["status"] = "CANCELLED"
                            lr["completed_at"] = _now_iso()
                        for proc in procs:
                            try:
                                hr_mod._terminate_process(proc)
                            except Exception:
                                pass
                        parent._emit_sse(
                            "run_event",
                            {
                                "ts": _now_iso(),
                                "subtype": "job_cancelled",
                                "job_id": job_id,
                                "harness": str(lr.get("harness") or ""),
                                "status": "CANCELLED",
                                "line": f"Cancelled {job_id}",
                                "item": {},
                            },
                        )
                        self._send_json(200, {"ok": True, "job_id": job_id, "status": "CANCELLED"})
                        return

                    if not parent.has_active_run:
                        self._send_error_json(404, f"Job not found: {job_id}", "job_not_found")
                        return
                    manifest = parent._load_manifest_safe()
                    job = next((j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
                    if job is None:
                        self._send_error_json(404, f"Job not found: {job_id}", "job_not_found")
                        return
                    run_id = str(manifest.get("run_id") or parent.run_dir.name)
                    rc, res, err_msg = _run_loopctl(
                        ["tmux", "stop", "--repo", str(parent.repo), "--run-id", run_id, "--job-id", job_id, "--json"]
                    )
                    if rc != 0 and not res.get("ok"):
                        self._send_error_json(400, err_msg, "cancel_failed")
                        return
                    parent._emit_sse(
                        "run_event",
                        {
                            "ts": _now_iso(),
                            "subtype": "job_cancelled",
                            "job_id": job_id,
                            "harness": str(job.get("harness") or ""),
                            "status": "STOPPED",
                            "line": f"Stopped job {job_id}",
                            "item": res,
                        },
                    )
                    self._send_json(200, res or {"ok": True, "job_id": job_id, "status": "STOPPED"})
                    return

                if path.startswith("/api/jobs/") and path.endswith("/switch"):
                    raw_jid = path[len("/api/jobs/"):-len("/switch")].strip("/")
                    job_id = urllib.parse.unquote(raw_jid)
                    mode = str(payload.get("mode") or "handoff").strip().lower()
                    if mode == "failover":
                        if not parent.has_active_run:
                            self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                            return
                        manifest = parent._load_manifest_safe()
                        run_id = str(manifest.get("run_id") or parent.run_dir.name)
                        args = ["failover", "--repo", str(parent.repo), "--run-id", run_id, "--job-id", job_id, "--json"]
                        if payload.get("to_provider"):
                            args += ["--to-provider", str(payload["to_provider"])]
                        if payload.get("instruction"):
                            args += ["--reason", str(payload["instruction"])]
                        rc, res, err_msg = _run_loopctl(args)
                        if rc != 0 or not res.get("ok"):
                            http_code = 409 if rc == 2 else 400
                            self._send_error_json(http_code, err_msg, str(res.get("reason") or "failover_failed"))
                            return
                        parent._emit_sse(
                            "run_event",
                            {
                                "ts": _now_iso(),
                                "subtype": "job_updated",
                                "job_id": job_id,
                                "harness": str(res.get("harness") or ""),
                                "status": "FAILOVER_SWITCHED",
                                "line": f"Failover {job_id} -> {res.get('to_provider', '')}",
                                "item": res,
                            },
                        )
                        parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "job_failover", "detail": res})
                        self._send_json(200, res)
                        return

                    if mode != "handoff":
                        self._send_error_json(400, f"Invalid switch mode: {mode!r}", "invalid_mode")
                        return
                    payload_ho = dict(payload)
                    payload_ho["from_job_id"] = job_id
                    self._handle_portable_handoff(payload_ho)
                    return

                if path == "/api/handoff":
                    self._handle_portable_handoff(payload)
                    return

                # 2. Board, Findings, Decisions & Retro (Require Active Run + Per-run_dir Lock)
                if path.startswith("/api/board/"):
                    self._handle_board_post(path, payload)
                    return

                # 3. Worktrees & Checkpoints
                if path == "/api/worktrees/create":
                    name = str(payload.get("name") or "").strip()
                    if not name:
                        self._send_error_json(400, "Worktree name is required", "missing_name")
                        return
                    try:
                        res = wops.create_worktree(
                            parent.repo,
                            name,
                            base_ref=str(payload.get("base_ref") or "HEAD"),
                            branch=str(payload.get("branch") or "").strip() or None,
                            slug=str(payload.get("slug") or "loop"),
                        )
                        parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "worktree_created", "detail": res})
                        self._send_json(200, res)
                    except wops.WorkspaceError as exc:
                        self._send_error_json(400, str(exc), "worktree_error")
                    return

                if path == "/api/worktrees/compare":
                    names = payload.get("names") or []
                    if isinstance(names, str):
                        names = [x.strip() for x in names.split(",") if x.strip()]
                    if not isinstance(names, list) or not names:
                        self._send_error_json(400, "names list is required", "missing_names")
                        return
                    try:
                        check_timeout = _parse_optional_int(payload.get("check_timeout"), 120, "check_timeout")
                        assert check_timeout is not None
                        if check_timeout < 1:
                            raise ValueError("check_timeout must be >= 1")
                    except ValueError as exc:
                        self._send_error_json(400, str(exc), "invalid_input")
                        return
                    try:
                        res = wops.compare_worktrees(
                            parent.repo,
                            [str(n) for n in names],
                            base_ref=str(payload.get("base_ref") or "").strip() or None,
                            check_cmd=str(payload.get("check_cmd") or ""),
                            check_timeout=check_timeout,
                        )
                        parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "worktrees_compared", "detail": {"names": names}})
                        self._send_json(200, res)
                    except wops.WorkspaceError as exc:
                        self._send_error_json(400, str(exc), "worktree_error")
                    return

                if path == "/api/worktrees/merge":
                    name = str(payload.get("name") or "").strip()
                    if not name:
                        self._send_error_json(400, "Worktree name is required", "missing_name")
                        return
                    try:
                        res = wops.merge_worktree(
                            parent.repo,
                            name,
                            strategy=str(payload.get("strategy") or "merge"),
                            commit_message=str(payload.get("commit_message") or ""),
                        )
                        parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "worktree_merged", "detail": res})
                        self._send_json(200, res)
                    except wops.WorkspaceError as exc:
                        msg = str(exc)
                        low = msg.lower()
                        is_conflict = any(k in low for k in ("dirty", "uncommitted", "conflict", "detached", "merge"))
                        self._send_error_json(409 if is_conflict else 400, msg, "merge_conflict" if is_conflict else "worktree_error")
                    return

                if path == "/api/worktrees/cleanup":
                    name = str(payload.get("name") or "").strip()
                    if not name:
                        self._send_error_json(400, "Worktree name is required", "missing_name")
                        return
                    try:
                        res = wops.cleanup_worktree(
                            parent.repo,
                            name,
                            force=bool(payload.get("force")),
                            delete_branch=bool(payload.get("delete_branch")),
                        )
                        parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "worktree_cleaned", "detail": res})
                        self._send_json(200, res)
                    except wops.WorkspaceError as exc:
                        self._send_error_json(400, str(exc), "worktree_error")
                    return

                if path == "/api/checkpoints/save":
                    workdir, wd_err = parent._validate_workdir(str(payload.get("workdir") or ""))
                    if wd_err is not None or workdir is None:
                        code_num, msg, mcode = wd_err or (403, "forbidden_workdir", "forbidden_workdir")
                        self._send_error_json(code_num, msg, mcode)
                        return
                    manifest = parent._load_manifest_safe()
                    run_id = str(payload.get("run_id") or manifest.get("run_id") or "manual")
                    label = str(payload.get("label") or "manual")
                    try:
                        res = wops.save_checkpoint(parent.repo, run_id, label, workdir=workdir)
                        parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "checkpoint_saved", "detail": res})
                        self._send_json(200, res)
                    except wops.WorkspaceError as exc:
                        self._send_error_json(400, str(exc), "checkpoint_error")
                    return

                if path == "/api/checkpoints/restore":
                    ref = str(payload.get("ref") or "").strip()
                    if not ref:
                        self._send_error_json(400, "Checkpoint ref is required", "missing_ref")
                        return
                    workdir, wd_err = parent._validate_workdir(str(payload.get("workdir") or ""))
                    if wd_err is not None or workdir is None:
                        code_num, msg, mcode = wd_err or (403, "forbidden_workdir", "forbidden_workdir")
                        self._send_error_json(code_num, msg, mcode)
                        return
                    manifest = parent._load_manifest_safe()
                    run_id = str(payload.get("run_id") or manifest.get("run_id") or "restore")
                    safety = True if "safety_backup" not in payload else bool(payload.get("safety_backup"))
                    try:
                        res = wops.restore_checkpoint(
                            parent.repo,
                            ref,
                            run_id=run_id,
                            workdir=workdir,
                            safety_backup=safety,
                        )
                        parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "checkpoint_restored", "detail": res})
                        self._send_json(200, res)
                    except wops.WorkspaceError as exc:
                        self._send_error_json(400, str(exc), "checkpoint_error")
                    return

                # 4. Coordinator, Exit Policy, Harnesses & Notifications
                if path == "/api/coordinator/slots/request":
                    owner = str(payload.get("owner") or "").strip()
                    if not owner:
                        self._send_error_json(400, "slot owner is required", "missing_owner")
                        return
                    try:
                        pid_val = _parse_optional_int(payload.get("pid"), 0, "pid")
                        ttl_val = _parse_optional_int(payload.get("ttl_sec"), 1800, "ttl_sec")
                        cap_val = _parse_optional_int(payload.get("capacity"), None, "capacity")
                        assert pid_val is not None and ttl_val is not None
                        if pid_val < 0:
                            raise ValueError("pid must be >= 0")
                        if ttl_val < 1:
                            raise ValueError("ttl_sec must be >= 1")
                        if cap_val is not None and cap_val < 1:
                            raise ValueError("capacity must be >= 1")
                    except ValueError as exc:
                        self._send_error_json(400, str(exc), "invalid_input")
                        return
                    res = cop_mod.slot_request(
                        parent.repo,
                        owner,
                        command=str(payload.get("command") or ""),
                        pid=pid_val,
                        ttl_sec=ttl_val,
                        capacity=cap_val,
                    )
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "slot_requested", "detail": res})
                    self._send_json(200, res)
                    return

                if path == "/api/coordinator/slots/release":
                    owner = str(payload.get("owner") or "").strip()
                    if not owner:
                        self._send_error_json(400, "slot owner is required", "missing_owner")
                        return
                    res = cop_mod.slot_release(parent.repo, owner, result=str(payload.get("result") or ""))
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "slot_released", "detail": res})
                    self._send_json(200, res)
                    return

                if path == "/api/coordinator/handoff":
                    if not parent.has_active_run:
                        self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                        return
                    manifest = parent._load_manifest_safe()
                    res = cop_mod.build_coordinator_handover(
                        parent.repo,
                        parent.run_dir,
                        manifest,
                        doing_now=str(payload.get("doing_now") or ""),
                        from_window=str(payload.get("from_window") or "coordinator"),
                    )
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "coordinator_handoff", "detail": res})
                    self._send_json(200, res)
                    return

                if path == "/api/coordinator/wrapup":
                    workdir, wd_err = parent._validate_workdir(str(payload.get("workdir") or ""))
                    if wd_err is not None or workdir is None:
                        code_num, msg, mcode = wd_err or (403, "forbidden_workdir", "forbidden_workdir")
                        self._send_error_json(code_num, msg, mcode)
                        return
                    allow_raw = payload.get("allowlist")
                    allowlist: Optional[list[str]] = None
                    if isinstance(allow_raw, list):
                        allowlist = [str(x).strip() for x in allow_raw if str(x).strip()]
                    elif isinstance(allow_raw, str) and allow_raw.strip():
                        allowlist = [x.strip() for x in allow_raw.split(",") if x.strip()]
                    res = cop_mod.run_wrapup_check(
                        parent.repo,
                        parent.run_dir if parent.has_active_run else None,
                        workdir=workdir,
                        base_ref=str(payload.get("base_ref") or ""),
                        allowlist=allowlist,
                    )
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "wrapup_checked", "detail": res})
                    self._send_json(200, res)
                    return

                if path == "/api/exit/evaluate":
                    if not parent.has_active_run:
                        self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                        return
                    manifest = parent._load_manifest_safe()
                    run_id = str(manifest.get("run_id") or parent.run_dir.name)
                    args = ["evaluate-exit", "--repo", str(parent.repo), "--run-id", run_id, "--json"]
                    if payload.get("sample_progress"):
                        args.append("--sample-progress")
                    rc, res, err_msg = _run_loopctl(args)
                    if rc not in (0, 2) or not res.get("ok"):
                        self._send_error_json(400, err_msg, "evaluate_exit_failed")
                        return
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "exit_evaluated", "detail": res})
                    self._send_json(200, res)
                    return

                if path == "/api/exit/react":
                    if not parent.has_active_run:
                        self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                        return
                    manifest = parent._load_manifest_safe()
                    run_id = str(manifest.get("run_id") or parent.run_dir.name)
                    cat = str(payload.get("category") or "").strip()
                    sup = str(payload.get("supersede") or "").strip()
                    if not cat and not sup:
                        self._send_error_json(400, "Must specify category or supersede", "missing_reaction")
                        return
                    args = ["react", "--repo", str(parent.repo), "--run-id", run_id, "--json"]
                    if cat:
                        args += ["--category", cat]
                    if sup:
                        args += ["--supersede", sup]
                    if payload.get("summary"):
                        args += ["--summary", str(payload["summary"])]
                    if payload.get("error"):
                        args += ["--error", str(payload["error"])]
                    if payload.get("scope"):
                        args += ["--scope", str(payload["scope"])]
                    if payload.get("auto_escalate"):
                        args.append("--auto-escalate")
                    rc, res, err_msg = _run_loopctl(args)
                    if rc not in (0, 2) or not res.get("ok"):
                        self._send_error_json(400, err_msg, "react_failed")
                        return
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "exit_reacted", "detail": res})
                    self._send_json(200, res)
                    return

                if path == "/api/harnesses/scan":
                    res = hr_mod.scan_local_harnesses()
                    clean = {k: v for k, v in res.items() if k != "registry"}
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "harnesses_scanned", "detail": {"discovered": clean.get("discovered") or []}})
                    self._send_json(200, clean)
                    return

                if path == "/api/harnesses/test":
                    reg = hr_mod.load_registry(auto_scan=True)
                    raw_members = payload.get("members")
                    members: Optional[list[str]] = None
                    if isinstance(raw_members, list) and raw_members:
                        members = [str(x).strip() for x in raw_members if str(x).strip()]
                    elif isinstance(raw_members, str) and raw_members.strip():
                        members = [x.strip() for x in raw_members.split(",") if x.strip()]
                    if members:
                        unknown = [m for m in members if m not in reg.get("members", {})]
                        if unknown:
                            self._send_error_json(400, f"Unknown member(s): {', '.join(unknown)}", "unknown_member")
                            return

                    def _probe_bg() -> None:
                        try:
                            probed = hr_mod.probe_members(reg, members)
                            parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "harnesses_tested", "detail": probed})
                        except Exception as exc:
                            parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "harnesses_test_failed", "detail": {"error": str(exc)}})

                    threading.Thread(target=_probe_bg, daemon=True).start()
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "harnesses_test_started", "detail": {"members": members or "untested"}})
                    self._send_json(202, {"ok": True, "status": "RUNNING", "targets": members or "untested"})
                    return

                if path == "/api/harnesses/reset-cooldown":
                    target_member = str(payload.get("member") or "").strip()
                    with hr_mod.registry_lock():
                        st = hr_mod.load_runtime_state()
                        if target_member:
                            cleared = [target_member] if st["failed"].pop(target_member, None) is not None else []
                        else:
                            cleared = sorted(st["failed"].keys())
                            st["failed"] = {}
                        hr_mod.save_runtime_state(st)
                    res = {"ok": True, "cleared": cleared}
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "cooldown_reset", "detail": res})
                    self._send_json(200, res)
                    return

                if path == "/api/notify/config":
                    cfg = parent.update_notify_config(payload)
                    parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "notify_config_updated", "detail": cfg})
                    self._send_json(200, {"ok": True, "notify_config": cfg})
                    return

                if path == "/api/notify/test":
                    cfg = parent.get_notify_config()
                    title = str(payload.get("title") or "harness-loop 测试通知")
                    message = str(payload.get("message") or "来自实时控制台的连通性测试")
                    wh_url = str(payload.get("webhook_url") if "webhook_url" in payload else cfg.get("webhook_url") or "")
                    use_macos = bool(payload.get("macos") if "macos" in payload else cfg.get("enable_macos", False))
                    res = dispatch_notification(
                        title,
                        message,
                        level="info",
                        event="manual_test",
                        webhook_url=wh_url,
                        enable_macos=use_macos,
                    )
                    self._send_json(200, res)
                    return

                self._send_error_json(404, "not_found", "not_found")

            def _handle_portable_handoff(self, payload: dict[str, Any]) -> None:
                to_harness = str(payload.get("to_harness") or payload.get("to") or "").strip().lower()
                if not to_harness:
                    self._send_error_json(400, "to_harness is required", "missing_to_harness")
                    return
                from_job_id = str(payload.get("from_job_id") or "").strip()
                instruction = str(payload.get("instruction") or "")
                raw_wd = str(payload.get("workdir") or "").strip()
                workdir: Optional[Path] = None
                if raw_wd:
                    wd_ok, wd_err = parent._validate_workdir(raw_wd)
                    if wd_err is not None or wd_ok is None:
                        code_num, msg, mcode = wd_err or (403, "forbidden_workdir", "forbidden_workdir")
                        self._send_error_json(code_num, msg, mcode)
                        return
                    workdir = wd_ok
                try:
                    token_budget = _parse_optional_int(
                        payload.get("token_budget"),
                        sh_mod.DEFAULT_HANDOFF_TOKEN_BUDGET,
                        "token_budget",
                    )
                    assert token_budget is not None
                    if token_budget < 1:
                        raise ValueError("token_budget must be >= 1")
                except ValueError as exc:
                    self._send_error_json(400, str(exc), "invalid_input")
                    return
                with_learnings = bool(payload.get("with_learnings"))

                lr = parent._get_live_run(from_job_id) if from_job_id else None
                if lr is not None:
                    res = parent._build_live_run_handoff(
                        lr,
                        to_harness=to_harness,
                        instruction=instruction,
                        workdir=workdir,
                        token_budget=token_budget,
                    )
                else:
                    if not parent.has_active_run:
                        self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                        return
                    manifest = parent._load_manifest_safe()
                    open_findings = wb.list_open_findings(parent.run_dir)
                    learnings = wb.search_learnings(parent.repo, instruction or str(manifest.get("slug") or "")) if with_learnings else []
                    try:
                        res = sh_mod.build_portable_handoff(
                            parent.repo,
                            parent.run_dir,
                            manifest,
                            to_harness=to_harness,
                            from_job_id=from_job_id,
                            instruction=instruction,
                            workdir=workdir,
                            token_budget=token_budget,
                            open_findings=open_findings,
                            learnings=learnings,
                        )
                    except sh_mod.SceneHandoffError as exc:
                        self._send_error_json(404 if "not found" in str(exc).lower() else 400, str(exc), "handoff_error")
                        return

                parent._emit_sse("coordinator_event", {"ts": _now_iso(), "action": "portable_handoff", "detail": res})
                if payload.get("dispatch"):
                    ho_path = Path(str(res["handoff_file"]))
                    ho_text = ho_path.read_text(encoding="utf-8", errors="replace") if ho_path.is_file() else instruction
                    d_code, d_body = parent._spawn_delegate_run(
                        {
                            "to": to_harness,
                            "prompt": ho_text,
                            "workdir": res.get("workdir") or str(parent.repo),
                            "with_learnings": with_learnings,
                        }
                    )
                    res["dispatch_result"] = d_body
                    self._send_json(d_code if d_code in (200, 202) else 200, res)
                    return
                self._send_json(200, res)

            def _handle_board_post(self, path: str, payload: dict[str, Any]) -> None:
                if not parent.has_active_run:
                    self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                    return

                if path == "/api/board/tasks":
                    deps_raw = payload.get("depends_on") or []
                    if isinstance(deps_raw, str):
                        deps = [d.strip() for d in deps_raw.split(",") if d.strip()]
                    elif isinstance(deps_raw, list):
                        deps = [str(d).strip() for d in deps_raw if str(d).strip()]
                    else:
                        deps = []
                    try:
                        with _board_lock(parent.run_dir):
                            res = wb.add_task(
                                parent.run_dir,
                                str(payload.get("title") or ""),
                                task_id=str(payload.get("task_id") or ""),
                                description=str(payload.get("description") or ""),
                                depends_on=deps,
                                assignee=str(payload.get("assignee") or ""),
                                track=str(payload.get("track") or ""),
                                wave=str(payload.get("wave") or ""),
                                column=str(payload.get("column") or "todo"),
                                worktree=str(payload.get("worktree") or ""),
                            )
                            board_snap = wb.list_board(parent.run_dir)
                        parent._emit_sse("board_event", {"ts": _now_iso(), "action": "task_added", "board": board_snap})
                        self._send_json(200, res)
                    except wb.BoardError as exc:
                        self._send_error_json(400, str(exc), "board_error")
                    return

                if path.startswith("/api/board/tasks/") and path.endswith("/move"):
                    raw_tid = path[len("/api/board/tasks/"):-len("/move")].strip("/")
                    task_id = urllib.parse.unquote(raw_tid)
                    to_col = str(payload.get("to_column") or "").strip()
                    if not to_col:
                        self._send_error_json(400, "to_column is required", "missing_to_column")
                        return
                    assignee = str(payload["assignee"]) if "assignee" in payload and payload["assignee"] is not None else None
                    try:
                        with _board_lock(parent.run_dir):
                            res = wb.move_task(
                                parent.run_dir,
                                task_id,
                                to_col,
                                note=str(payload.get("note") or ""),
                                assignee=assignee,
                                job_id=str(payload.get("job_id") or ""),
                                blocked_reason=str(payload.get("blocked_reason") or ""),
                                force=bool(payload.get("force")),
                            )
                            board_snap = wb.list_board(parent.run_dir)
                        parent._emit_sse("board_event", {"ts": _now_iso(), "action": "task_moved", "board": board_snap})
                        self._send_json(200, res)
                    except wb.BoardError as exc:
                        if exc.code == 2:
                            self._send_error_json(409, str(exc), "board_gate_blocked")
                        elif "not found" in str(exc).lower():
                            self._send_error_json(404, str(exc), "task_not_found")
                        else:
                            self._send_error_json(400, str(exc), "board_error")
                    return

                if path == "/api/board/findings":
                    file_val = str(payload.get("file") or payload.get("file_path") or "").strip()
                    try:
                        line_val = int(payload.get("line") or 0)
                    except (TypeError, ValueError):
                        self._send_error_json(400, "line must be an integer", "invalid_line")
                        return
                    try:
                        with _board_lock(parent.run_dir):
                            res = wb.add_finding(
                                parent.run_dir,
                                file_path=file_val,
                                line=line_val,
                                severity=str(payload.get("severity") or "BLOCKING"),
                                summary=str(payload.get("summary") or ""),
                                root_cause=str(payload.get("root_cause") or ""),
                                task_id=str(payload.get("task_id") or ""),
                                reviewer=str(payload.get("reviewer") or ""),
                            )
                            board_snap = wb.list_board(parent.run_dir)
                        parent._emit_sse("board_event", {"ts": _now_iso(), "action": "finding_added", "board": board_snap})
                        self._send_json(200, res)
                    except wb.BoardError as exc:
                        self._send_error_json(400, str(exc), "board_error")
                    return

                if path.startswith("/api/board/findings/") and path.endswith("/resolve"):
                    raw_fid = path[len("/api/board/findings/"):-len("/resolve")].strip("/")
                    finding_id = urllib.parse.unquote(raw_fid)
                    try:
                        with _board_lock(parent.run_dir):
                            res = wb.resolve_finding(
                                parent.run_dir,
                                finding_id,
                                status=str(payload.get("status") or "fixed"),
                                resolution=str(payload.get("resolution") or ""),
                            )
                            board_snap = wb.list_board(parent.run_dir)
                        parent._emit_sse("board_event", {"ts": _now_iso(), "action": "finding_resolved", "board": board_snap})
                        self._send_json(200, res)
                    except wb.BoardError as exc:
                        status_c = 404 if "not found" in str(exc).lower() else 400
                        self._send_error_json(status_c, str(exc), "board_error")
                    return

                if path == "/api/board/rework-brief":
                    task_id = str(payload.get("task_id") or "").strip()
                    with _board_lock(parent.run_dir):
                        res = wb.build_rework_brief(parent.run_dir, task_id=task_id)
                    if payload.get("dispatch"):
                        if int(res.get("open_count") or 0) == 0:
                            self._send_error_json(409, "No open findings to dispatch rework for", "no_open_findings")
                            return
                        manifest = parent._load_manifest_safe()
                        cur_round = int(manifest.get("round") or 0)
                        max_rounds = int(manifest.get("max_rounds") or 2)
                        force = bool(payload.get("force"))
                        if cur_round >= max_rounds and not force:
                            self._send_error_json(409, f"max_rounds={max_rounds} reached (pass force=true to override)", "max_rounds_reached")
                            return
                        d_code, d_body = parent._spawn_delegate_run(
                            {
                                "to": str(payload.get("to_harness") or "").strip(),
                                "prompt": res["brief"],
                                "workdir": str(payload.get("workdir") or ""),
                                "rework": True,
                                "force": force,
                            }
                        )
                        if d_code not in (200, 202):
                            self._send_json(d_code, d_body)
                            return
                        res["dispatched_job"] = d_body
                    self._send_json(200, res)
                    return

                if path == "/api/board/decisions":
                    opts_raw = payload.get("options") or []
                    if isinstance(opts_raw, str):
                        opts = [o.strip() for o in re.split(r"[,，\n]+", opts_raw) if o.strip()]
                    elif isinstance(opts_raw, list):
                        opts = [str(o).strip() for o in opts_raw if str(o).strip()]
                    else:
                        opts = []
                    try:
                        with _board_lock(parent.run_dir):
                            res = wb.add_decision(
                                parent.run_dir,
                                str(payload.get("question") or ""),
                                options=opts,
                                recommended=str(payload.get("recommended") or ""),
                                raised_by=str(payload.get("raised_by") or ""),
                                task_id=str(payload.get("task_id") or ""),
                            )
                            board_snap = wb.list_board(parent.run_dir)
                        parent._emit_sse("board_event", {"ts": _now_iso(), "action": "decision_added", "board": board_snap})
                        self._send_json(200, res)
                    except wb.BoardError as exc:
                        self._send_error_json(400, str(exc), "board_error")
                    return

                if path.startswith("/api/board/decisions/") and path.endswith("/resolve"):
                    raw_did = path[len("/api/board/decisions/"):-len("/resolve")].strip("/")
                    decision_id = urllib.parse.unquote(raw_did)
                    try:
                        with _board_lock(parent.run_dir):
                            res = wb.resolve_decision(
                                parent.run_dir,
                                decision_id,
                                choice=str(payload.get("choice") or ""),
                            )
                            board_snap = wb.list_board(parent.run_dir)
                        parent._emit_sse("board_event", {"ts": _now_iso(), "action": "decision_resolved", "board": board_snap})
                        self._send_json(200, res)
                    except wb.BoardError as exc:
                        status_c = 404 if "not found" in str(exc).lower() else 400
                        self._send_error_json(status_c, str(exc), "board_error")
                    return

                if path == "/api/board/retro":
                    manual_raw = payload.get("manual_lessons") or []
                    if isinstance(manual_raw, str):
                        manual_lessons = [x.strip() for x in manual_raw.splitlines() if x.strip()]
                    elif isinstance(manual_raw, list):
                        manual_lessons = [str(x).strip() for x in manual_raw if str(x).strip()]
                    else:
                        manual_lessons = []
                    tags_raw = payload.get("tags") or []
                    if isinstance(tags_raw, str):
                        tags = [x.strip() for x in tags_raw.split(",") if x.strip()]
                    elif isinstance(tags_raw, list):
                        tags = [str(x).strip() for x in tags_raw if str(x).strip()]
                    else:
                        tags = []
                    manifest = parent._load_manifest_safe()
                    with _board_lock(parent.run_dir):
                        res = wb.run_retro(parent.repo, parent.run_dir, manifest, manual_lessons=manual_lessons, tags=tags)
                        board_snap = wb.list_board(parent.run_dir)
                    parent._emit_sse("board_event", {"ts": _now_iso(), "action": "retro_completed", "board": board_snap})
                    self._send_json(200, res)
                    return

                self._send_error_json(404, "not_found", "not_found")

            def do_POST(self) -> None:  # noqa: N802
                self._handle_mutating_method()

            def do_PUT(self) -> None:  # noqa: N802
                self._handle_mutating_method()

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle_mutating_method()

            def do_PATCH(self) -> None:  # noqa: N802
                self._handle_mutating_method()

        class _ReuseThreadingServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        return _ReuseThreadingServer(("127.0.0.1", port), Handler)

    def write_runtime_metadata(self) -> Path:
        _ensure_loop_gitignore(self.repo)
        meta_path = self.run_dir / LIVE_SERVER_FILE
        _write_json_atomic(
            meta_path,
            {
                "pid": os.getpid(),
                "host": self.host,
                "port": self.port,
                "dashboard_url": self.base_url,
                "hook_url": self.hook_url,
                "token": self.token,
                "run_dir": str(self.run_dir),
                "has_active_run": self.has_active_run,
                "started_at": _now_iso(),
            },
            mode=0o600,
        )
        self.metadata_file = meta_path
        return meta_path

    def _start_watcher(self) -> None:
        if self._stop_event.is_set():
            return
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            return
        self._watcher_thread = threading.Thread(target=self._watcher_loop, daemon=True)
        self._watcher_thread.start()

    def start_background(self) -> dict[str, Any]:
        meta_path = self.write_runtime_metadata()
        self._start_watcher()
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._serve_thread = self._thread
        self._thread.start()
        return {
            "ok": True,
            "dashboard_url": self.base_url,
            "hook_url": self.hook_url,
            "token": self.token,
            "metadata_file": str(meta_path),
            "has_active_run": self.has_active_run,
        }

    def serve_forever(self) -> None:
        try:
            self.write_runtime_metadata()
            self._start_watcher()
            self._serve_thread = threading.current_thread()
            try:
                self._httpd.serve_forever(poll_interval=0.25)
            finally:
                self._serve_thread = None
        finally:
            self.stop()

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        self._stop_event.set()
        with self._sse_lock:
            for q in list(self._sse_subscribers):
                try:
                    q.put_nowait(None)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass
        serve_thread = self._serve_thread
        if serve_thread is not None and serve_thread.is_alive() and serve_thread is not threading.current_thread():
            try:
                self._httpd.shutdown()
            except OSError:
                pass
            if serve_thread is self._thread:
                serve_thread.join(timeout=2.0)
        try:
            self._httpd.server_close()
        except OSError:
            pass
        watcher = self._watcher_thread
        if watcher is not None and watcher.is_alive() and watcher is not threading.current_thread():
            watcher.join(timeout=1.0)
        try:
            self.store.flush()
        except OSError:
            pass
        self._unlink_owned_metadata(self.run_dir / LIVE_SERVER_FILE)
        live_meta = (self.repo / ".agent-loop" / "live" / LIVE_SERVER_FILE).resolve()
        if live_meta != (self.run_dir / LIVE_SERVER_FILE).resolve():
            self._unlink_owned_metadata(live_meta)
