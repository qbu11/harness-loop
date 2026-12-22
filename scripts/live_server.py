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
import math
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

from _common import now_iso as _now_iso, parse_str_list, read_json_dict, read_json_dict_checked, write_json_atomic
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
_TERMINAL_STATUSES = frozenset({
    "COMPLETED", "FAILED", "CANCELLED", "STOPPED", "TIMEOUT",
    "STALLED", "PROCESS_EXITED_FAILED", "BLOCKED_OR_FAILED", "FAILOVER_SWITCHED",
})

_BOARD_LOCK_MUTEX = threading.Lock()
_BOARD_RLOCKS: dict[str, threading.RLock] = {}


def _parse_optional_int(
    val: Any, default: Optional[int], field: str, *, min_val: Optional[int] = None
) -> Optional[int]:
    if val is None or (isinstance(val, str) and not val.strip()):
        parsed = default
    elif isinstance(val, bool):
        raise ValueError(f"{field} must be an integer")
    elif isinstance(val, float) and val.is_integer():
        parsed = int(val)
    elif isinstance(val, int):
        parsed = val
    elif isinstance(val, str):
        try:
            parsed = int(val.strip())
        except ValueError as exc:
            raise ValueError(f"{field} must be an integer") from exc
    else:
        raise ValueError(f"{field} must be an integer")
    if parsed is not None and min_val is not None and parsed < min_val:
        raise ValueError(f"{field} must be >= {min_val}")
    return parsed


def _read_text_safe(path: Path, *, limit: int = 0, tail: bool = False) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if limit > 0:
        return text[-limit:] if tail else text[:limit]
    return text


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
    with _BOARD_LOCK_MUTEX:
        rlock = _BOARD_RLOCKS.setdefault(str(resolved), threading.RLock())
    rlock.acquire()
    fh = None
    try:
        resolved.mkdir(parents=True, exist_ok=True)
        if fcntl is not None:
            fh = open(resolved / ".board.lock", "a+b")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fh is not None:
            for op in (lambda: fcntl.flock(fh.fileno(), fcntl.LOCK_UN), fh.close):
                try:
                    op()
                except OSError:
                    pass
        rlock.release()


def _detect_active_run_dir(repo: Path) -> Optional[Path]:
    loop_dir = repo / ".agent-loop"
    rid = _read_text_safe(loop_dir / "latest_run.txt").strip()
    if not rid:
        return None
    candidate = (loop_dir / rid).resolve()
    return candidate if (candidate / "manifest.json").is_file() else None


def _run_loopctl(args: list[str], *, cwd: Optional[Path] = None, timeout: int = 120) -> tuple[int, dict[str, Any], str]:
    proc = subprocess.run(
        [sys.executable, "-B", str(LOOPCTL_PATH), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
    )
    stdout, stderr = (proc.stdout or "").strip(), (proc.stderr or "").strip()
    parsed: dict[str, Any] = {}
    for blob in (stdout, stderr):
        if not blob:
            continue
        for candidate in (blob, blob[blob.rfind("{"):] if "{" in blob else ""):
            if not candidate:
                continue
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except ValueError:
                pass
        if parsed:
            break
    err_msg = str(parsed.get("error") or parsed.get("reason") or stderr or stdout or f"loopctl exited {proc.returncode}")
    return proc.returncode, parsed, err_msg


def _enqueue_sse(q: queue.Queue[Optional[str]], item: Optional[str]) -> None:
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(item)
        except queue.Full:
            pass


# ---------- Event Notification Dispatcher (macOS + Webhook / Lark) ----------


def dispatch_notification(
    title: str, message: str, *, level: str = "info", event: str = "status",
    webhook_url: str = "", enable_macos: bool = False, meta: Optional[dict[str, Any]] = None, timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Send non-blocking/bounded notifications; failures degrade cleanly without throwing."""
    results: dict[str, Any] = {"ok": True, "channels": {}}
    url = (webhook_url or os.environ.get("HARNESS_LOOP_NOTIFY_WEBHOOK") or "").strip()

    if enable_macos and sys.platform == "darwin" and shutil.which("osascript"):
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')[:240]
        try:
            proc = subprocess.run(
                ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
                capture_output=True, text=True, timeout=timeout_sec,
            )
            results["channels"]["macos"] = {"ok": proc.returncode == 0, "rc": proc.returncode}
        except Exception as exc:
            results["channels"]["macos"] = {"ok": False, "error": str(exc)[:200]}

    if url:
        low = url.lower()
        if any(dom in low for dom in ("feishu.cn", "larksuite.com", "larkoffice.com")):
            payload: dict[str, Any] = {"msg_type": "text", "content": {"text": f"[{level.upper()}] {title}\n{message}"}}
        else:
            payload = {
                "title": title, "message": message, "text": f"[{level.upper()}] {title}: {message}",
                "level": level, "event": event, "timestamp": _now_iso(), "meta": meta or {},
            }
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "harness-loop/2.0"}, method="POST",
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
        self._persist_error: str = ""
        # Pending entries carry `origin`: +1 for live events ingested on healthy store, -1 for migrated/pre-recovery entries.
        # Disk entries have origin 0, giving one unified total order `(received_epoch, origin)` across events and sessions.
        self._pending_events: list[tuple[int, dict[str, Any]]] = []
        self._pending_sessions: dict[str, tuple[int, dict[str, Any]]] = {}
        self._state = self._hydrate()

    @property
    def persist_error(self) -> str:
        with self._lock:
            return self._persist_error

    def _empty_state(self) -> dict[str, Any]:
        return {"version": HOOK_STORE_VERSION, "updated_at": _now_iso(), "sessions": {}, "recent_events": []}

    @staticmethod
    def _event_epoch(ev: Any) -> float:
        if not isinstance(ev, dict):
            return 0.0
        try:
            return float(ev.get("received_epoch") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _event_dedup_key(ev: dict[str, Any]) -> tuple[Any, ...]:
        return (
            HookStateStore._event_epoch(ev),
            str(ev.get("session_id") or ""),
            str(ev.get("job_id") or ""),
            str(ev.get("harness") or ""),
            str(ev.get("event_type") or ""),
            str(ev.get("status") or ""),
            str(ev.get("tool_name") or ""),
            str(ev.get("message") or ""),
            str(ev.get("received_at") or ""),
        )

    def _hydrate_from_raw(self, raw: dict[str, Any]) -> dict[str, Any]:
        if raw.get("version") != HOOK_STORE_VERSION:
            return self._empty_state()
        now_ts = time.time()
        fresh = lambda e: isinstance(e, dict) and (now_ts - self._event_epoch(e)) <= HYDRATE_MAX_AGE_SECONDS
        sessions = {sid: entry for sid, entry in (raw.get("sessions") or {}).items() if fresh(entry)}
        events = [ev for ev in (raw.get("recent_events") or []) if fresh(ev)][-MAX_RECENT_EVENTS:]
        return {
            "version": HOOK_STORE_VERSION, "updated_at": str(raw.get("updated_at") or _now_iso()),
            "sessions": sessions, "recent_events": events,
        }

    def _merge_states(
        self,
        disk_state: dict[str, Any],
        pending_events: list[tuple[int, dict[str, Any]]],
        pending_sessions: Optional[dict[str, tuple[int, dict[str, Any]]]] = None,
    ) -> dict[str, Any]:
        disk_events = [ev for ev in (disk_state.get("recent_events") or []) if isinstance(ev, dict)]
        disk_counts: Counter[tuple[Any, ...]] = Counter(self._event_dedup_key(ev) for ev in disk_events)
        indexed: list[tuple[float, int, int, dict[str, Any]]] = [
            (self._event_epoch(ev), 0, idx, ev) for idx, ev in enumerate(disk_events)
        ]
        new_pending_events: list[tuple[int, dict[str, Any]]] = []
        for idx, (origin, ev) in enumerate(pending_events):
            if not isinstance(ev, dict):
                continue
            if origin < 0:
                key = self._event_dedup_key(ev)
                if disk_counts[key] > 0:
                    disk_counts[key] -= 1
                    continue
            new_pending_events.append((origin, ev))
            indexed.append((self._event_epoch(ev), origin, idx, ev))
        indexed.sort(key=lambda t: (t[0], t[1], t[2]))
        merged_events = [t[3] for t in indexed][-MAX_RECENT_EVENTS:]

        # Track each session's `(epoch, origin)` so `sessions` and `recent_events` share the exact same total order.
        sess_rank: dict[str, tuple[float, int]] = {}
        merged_sessions: dict[str, Any] = {}
        for sid, entry in (disk_state.get("sessions") or {}).items():
            if isinstance(entry, dict):
                merged_sessions[sid] = entry
                sess_rank[sid] = (self._event_epoch(entry), 0)

        def _consider_session(sid: str, origin: int, entry: dict[str, Any]) -> None:
            if not sid or not isinstance(entry, dict):
                return
            rank = (self._event_epoch(entry), origin)
            cur_rank = sess_rank.get(sid)
            if cur_rank is None or rank >= cur_rank:
                merged_sessions[sid] = entry
                sess_rank[sid] = rank

        for origin, ev in new_pending_events:
            _consider_session(str(ev.get("session_id") or "").strip(), origin, ev)
        for sid, (origin, entry) in (pending_sessions or {}).items():
            _consider_session(sid, origin, entry)
        return {
            "version": HOOK_STORE_VERSION, "updated_at": _now_iso(),
            "sessions": merged_sessions, "recent_events": merged_events,
        }

    def _mark_pending_pre_recovery_locked(self) -> None:
        self._pending_events = [(-1, ev) for _, ev in self._pending_events]
        self._pending_sessions = {sid: (-1, entry) for sid, (_, entry) in self._pending_sessions.items()}

    def _hydrate(self) -> dict[str, Any]:
        st, raw = read_json_dict_checked(self.store_path, strict_utf8=True)
        if st == "UNREADABLE":
            self._persist_error = f"Corrupted/unreadable hooks file: {self.store_path} (refusing to overwrite)"
            return self._empty_state()
        self._persist_error = ""
        return self._hydrate_from_raw(raw) if st == "OK" else self._empty_state()

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def adopt_run_dir(self, new_run_dir: Path) -> None:
        with self._lock:
            self._cancel_timer_locked()
            old_sessions: dict[str, tuple[int, dict[str, Any]]] = {
                sid: (-1, entry) for sid, entry in (self._state.get("sessions") or {}).items() if isinstance(entry, dict)
            }
            for sid, (origin, entry) in self._pending_sessions.items():
                cur = old_sessions.get(sid)
                if cur is None or (self._event_epoch(entry), origin) >= (self._event_epoch(cur[1]), 0):
                    old_sessions[sid] = (-1, entry)
            old_events = [(-1, ev) for ev in (self._state.get("recent_events") or []) if isinstance(ev, dict)][-MAX_RECENT_EVENTS:]
            self.run_dir = new_run_dir
            self.store_path = new_run_dir / LIVE_HOOKS_FILE
            hydrated = self._hydrate()
            self._pending_sessions = old_sessions
            self._pending_events = old_events
            self._state = self._merge_states(hydrated, self._pending_events, pending_sessions=self._pending_sessions)
            if self._state["recent_events"] or self._state["sessions"]:
                self._flush_now_locked()

    def ingest_with_status(self, payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        now_epoch, now_iso = time.time(), _now_iso()
        harness = str(payload.get("harness") or "unknown").strip()
        session_id = str(payload.get("session_id") or payload.get("job_id") or f"{harness}:default").strip()
        event_type = str(payload.get("event_type") or payload.get("hook_event_name") or "activity").strip()
        status = str(payload.get("status") or _infer_status(event_type)).strip()
        entry = {
            "harness": harness, "session_id": session_id, "job_id": str(payload.get("job_id") or "").strip(),
            "event_type": event_type, "tool_name": str(payload.get("tool_name") or "").strip(),
            "status": status, "message": str(payload.get("message") or payload.get("summary") or "").strip()[:400],
            "received_at": now_iso, "received_epoch": now_epoch,
        }
        with self._lock:
            disk_st, disk_raw = read_json_dict_checked(self.store_path, strict_utf8=True)
            if disk_st == "UNREADABLE":
                self._mark_pending_pre_recovery_locked()
                self._persist_error = f"Corrupted/unreadable hooks file: {self.store_path} (refusing to overwrite)"
                entry_origin = -1
            else:
                if disk_st == "OK" and self._persist_error:
                    self._state = self._merge_states(
                        self._hydrate_from_raw(disk_raw), self._pending_events, pending_sessions=self._pending_sessions
                    )
                self._persist_error = ""
                entry_origin = 1
            prev = self._state["sessions"].get(session_id) or {}
            entry["state_started_at"] = (prev.get("state_started_at") if prev.get("status") == status else now_iso) or now_iso
            if not isinstance(prev, dict) or self._event_epoch(entry) >= self._event_epoch(prev):
                self._state["sessions"][session_id] = entry
            prev_pend = self._pending_sessions.get(session_id)
            if prev_pend is None or (self._event_epoch(entry), entry_origin) >= (self._event_epoch(prev_pend[1]), prev_pend[0]):
                self._pending_sessions[session_id] = (entry_origin, entry)
            self._state["recent_events"] = (self._state["recent_events"] + [entry])[-MAX_RECENT_EVENTS:]
            self._pending_events = (self._pending_events + [(entry_origin, entry)])[-MAX_RECENT_EVENTS:]
            self._state["updated_at"] = now_iso
            if not self._persist_error:
                self._schedule_flush_locked()
            return entry, self._persist_error

    def ingest(self, payload: dict[str, Any]) -> dict[str, Any]:
        entry, _ = self.ingest_with_status(payload)
        return entry

    def _schedule_flush_locked(self) -> None:
        self._cancel_timer_locked()
        if self.debounce_sec <= 0:
            self._flush_now_locked()
            return
        self._timer = threading.Timer(self.debounce_sec, self.flush)
        self._timer.daemon = True
        self._timer.start()

    def _flush_now_locked(self) -> bool:
        disk_st, disk_raw = read_json_dict_checked(self.store_path, strict_utf8=True)
        if disk_st == "UNREADABLE":
            self._mark_pending_pre_recovery_locked()
            self._persist_error = f"Corrupted/unreadable hooks file: {self.store_path} (refusing to overwrite)"
            return False
        if disk_st == "OK" and (self._persist_error or self._pending_events or self._pending_sessions):
            self._state = self._merge_states(
                self._hydrate_from_raw(disk_raw), self._pending_events, pending_sessions=self._pending_sessions
            )
        try:
            write_json_atomic(self.store_path, self._state)
        except OSError as exc:
            self._persist_error = f"Failed to persist hooks file {self.store_path}: {exc}"
            return False
        self._persist_error = ""
        self._pending_events = []
        self._pending_sessions = {}
        return True

    def flush(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            self._flush_now_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = json.loads(json.dumps(self._state, ensure_ascii=False))
            if self._persist_error:
                snap["persist_error"] = self._persist_error
            return snap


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
    def _curl_cmd(data_json: str) -> str:
        return (
            f'curl -sS --max-time 1.5 -X POST "{endpoint_url}" '
            f'-H "Authorization: Bearer {token}" -H "Content-Type: application/json" '
            f"-d '{data_json}' >/dev/null 2>&1 || true"
        )

    claude_hook = {
        "hooks": {
            "PreToolUse": [{
                "matcher": "*",
                "hooks": [{"type": "command", "timeout": 5, "command": _curl_cmd('{"harness":"claude","event_type":"PreToolUse"}')}],
            }],
            "Stop": [{
                "hooks": [{"type": "command", "timeout": 5, "command": _curl_cmd('{"harness":"claude","event_type":"Stop","status":"idle"}')}],
            }],
        }
    }
    codex_notify = (
        f'notify = ["sh", "-c", "curl -sS --max-time 1.5 -X POST {endpoint_url} '
        f"-H 'Authorization: Bearer {token}' -H 'Content-Type: application/json' "
        f'-d \'{{\\"harness\\":\\"codex\\",\\"event_type\\":\\"notify\\",\\"status\\":\\"idle\\"}}\' >/dev/null 2>&1 || true"]'
    )
    return {
        "endpoint_url": endpoint_url,
        "generic_shell": _curl_cmd('{"harness":"$HARNESS","event_type":"$EVENT","session_id":"$SID"}'),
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
    old_ln = new_ln = 0

    def _flush_hunk() -> None:
        nonlocal cur_hunk
        if cur_file is not None and cur_hunk is not None:
            cur_file["hunks"].append(cur_hunk)
        cur_hunk = None

    def _flush_file() -> None:
        nonlocal cur_file
        _flush_hunk()
        if cur_file is not None:
            cur_file["path"] = cur_file.get("path") or cur_file.get("old_path") or ""
            if cur_file["path"] in untracked:
                cur_file["is_untracked"] = True
                cur_file["status"] = "untracked"
            files.append(cur_file)
        cur_file = None

    for line in raw_diff.splitlines():
        if line.startswith("diff --git "):
            _flush_file()
            m = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
            old_p = "" if (not m or m.group(1) == "/dev/null") else m.group(1)
            new_p = m.group(2) if m else ""
            cur_file = {"path": new_p, "old_path": old_p, "status": "modified", "is_untracked": False, "hunks": []}
            continue
        if cur_file is None:
            continue
        if line.startswith("new file mode"):
            cur_file["status"] = "added"
        elif line.startswith("deleted file mode"):
            cur_file["status"] = "deleted"
        elif line.startswith("rename from "):
            cur_file["old_path"], cur_file["status"] = line[12:].strip(), "renamed"
        elif line.startswith("rename to "):
            cur_file["path"], cur_file["status"] = line[10:].strip(), "renamed"
        elif line.startswith("--- "):
            src = line[4:].strip()
            if src == "/dev/null":
                cur_file["status"] = "added"
                if cur_file["path"] in untracked:
                    cur_file["is_untracked"] = True
            elif src.startswith("a/"):
                cur_file["old_path"] = src[2:]
        elif line.startswith("+++ "):
            dst = line[4:].strip()
            if dst == "/dev/null":
                cur_file["status"] = "deleted"
            elif dst.startswith("b/"):
                cur_file["path"] = dst[2:]
        elif (hm := _HUNK_RE.match(line)) is not None:
            _flush_hunk()
            old_ln, new_ln = int(hm.group(1)), int(hm.group(3))
            cur_hunk = {"header": line, "old_start": old_ln, "new_start": new_ln, "lines": []}
        elif cur_hunk is not None:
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
    m = re.search(r"```diff\n(.*)\n```$", block, re.S) if block else None
    return m.group(1) if m else block


def _list_untracked_set(folder: Path) -> set[str]:
    rc, out, _ = wops.run_git(folder, ["ls-files", "--others", "--exclude-standard", "-z"])
    return {p for p in out.split("\0") if p} if (rc == 0 and out) else set()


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


def _collect_diff_for_dir(target_dir: Path, base: str) -> tuple[str, set[str]]:
    untracked = _list_untracked_set(target_dir)
    raw = _collect_diff_with_base(target_dir, base) if base else _extract_raw_diff_from_collect(wops.collect_complete_diff(target_dir, diff_base=None))
    return raw, untracked


def _find_claude_bg_jsonl(job: dict[str, Any], repo: Path) -> Optional[Path]:
    recorded = str(job.get("jsonl_path") or "").strip()
    if recorded and Path(recorded).expanduser().is_file():
        return Path(recorded).expanduser()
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
    bg_id = str(job.get("attach_bg_id") or job.get("bg_id") or "").strip()
    if sid and (exact := proj_dir / f"{sid}.jsonl").is_file():
        return exact
    for pat in (([f"{sid}*.jsonl"] if sid else []) + ([f"*{bg_id}*.jsonl"] if bg_id else [])):
        match = next((fp for fp in proj_dir.glob(pat) if fp.is_file()), None)
        if match is not None:
            return match
    return None


def _collect_job_log_paths(job: dict[str, Any], repo: Path) -> list[Path]:
    paths: list[Path] = []
    stdout_jsonl = str(job.get("stdout_jsonl") or "").strip()
    if stdout_jsonl:
        paths.append(Path(stdout_jsonl))
    elif str(job.get("harness") or "") == "claude":
        c_jsonl = _find_claude_bg_jsonl(job, repo)
        if c_jsonl is not None:
            paths.append(c_jsonl)
    stderr_log = str(job.get("stderr_log") or "").strip()
    if stderr_log:
        paths.append(Path(stderr_log))
    return paths


def _parse_log_line(raw_line: str) -> list[dict[str, Any]]:
    line = (raw_line or "").rstrip("\r\n")
    stripped = line.strip()
    if not stripped:
        return []
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            entries: list[dict[str, Any]] = []
            item = obj.get("item") if isinstance(obj.get("item"), dict) else None
            if item is not None:
                it_type = str(item.get("type") or "")
                if it_type in ("command_execution", "tool_call", "mcp_tool_call"):
                    entries.append({"kind": "tool_call", "line": f"[tool] {item.get('command') or item.get('tool') or item.get('name') or it_type}"})
                elif item.get("text"):
                    entries.append({"kind": "output_chunk", "line": str(item["text"])})
                if entries:
                    return entries
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
            if msg is not None and isinstance(msg.get("content"), list):
                for blk in msg["content"]:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "tool_use":
                        entries.append({"kind": "tool_call", "line": f"[tool:{blk.get('name') or 'tool'}] {json.dumps(blk.get('input') or {}, ensure_ascii=False)[:220]}"})
                    elif blk.get("type") == "text" and blk.get("text"):
                        entries.append({"kind": "output_chunk", "line": str(blk["text"])})
                if entries:
                    return entries
            for key in ("result", "text"):
                if obj.get(key):
                    return [{"kind": "output_chunk", "line": str(obj[key])}]
            if obj.get("type"):
                return [{"kind": "output_chunk", "line": stripped[:400]}]
    kind = "tool_call" if ("[acp:tool]" in line or "[tool" in line.lower()) else "output_chunk"
    return [{"kind": kind, "line": line}]


def _read_entries_from_file(path: Path, limit: int = 200) -> list[dict[str, Any]]:
    text = _read_text_safe(path)
    if not text:
        return []
    entries: list[dict[str, Any]] = []
    for raw in text.splitlines()[-max(1, limit) * 2:]:
        entries.extend(_parse_log_line(raw))
    return entries[-limit:]


# ---------- Dashboard State Builder & Workbench HTML ----------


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
        runs.append({
            "run_id": rid, "slug": m.get("slug", entry.name), "phase": m.get("phase", "UNKNOWN"),
            "round": m.get("round", 0), "max_rounds": m.get("max_rounds", 2),
            "updated_at": m.get("updated_at", ""), "is_active": rid == active_run_id,
        })
    return runs


def _harness_snapshot(*, auto_scan: bool = False) -> dict[str, Any]:
    reg: dict[str, Any] = {"members": {}, "tested": {}, "scenes": {}}
    try:
        reg = hr_mod.load_registry(auto_scan=auto_scan)
    except hr_mod.RegistryError:
        pass
    state_error = ""
    try:
        hr_mod.load_runtime_state()
        cooldowns = {
            m_name: cd
            for m_name in (reg.get("members") or {})
            if (cd := hr_mod.check_member_cooldown(m_name)) is not None
        }
    except hr_mod.RegistryError as exc:
        cooldowns = {}
        state_error = str(exc)
    out_hs: dict[str, Any] = {
        "me": hr_mod.detect_host_member(reg),
        "members": reg.get("members") or {},
        "tested": reg.get("tested") or {},
        "cooldowns": cooldowns,
    }
    if state_error:
        out_hs["state_error"] = state_error
    return out_hs


def collect_dashboard_state(
    repo: Path, run_dir: Path, hook_store: Optional[HookStateStore] = None, *, server: Optional[LiveServer] = None,
) -> dict[str, Any]:
    manifest_path = run_dir / "manifest.json"
    manifest: dict[str, Any] = {}
    has_active_run = manifest_path.is_file()
    if has_active_run:
        try:
            raw_m = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest, has_active_run = (raw_m, True) if isinstance(raw_m, dict) else ({}, False)
        except (OSError, ValueError):
            has_active_run = False

    empty_board = {
        "ok": True, "board_path": "", "counts": {col: 0 for col in wb.COLUMN_ORDER},
        "tasks": [], "by_column": {col: [] for col in wb.COLUMN_ORDER},
        "findings_total": 0, "open_blocking_findings": 0, "findings": [], "pending_decisions_count": 0, "decisions": [],
    }
    if has_active_run:
        try:
            board = wb.list_board(run_dir)
        except wb.BoardError as exc:
            board = {**empty_board, "ok": False, "error": str(exc)}
    else:
        board = empty_board
    try:
        worktrees = wops.list_worktrees(repo)["worktrees"]
    except wops.WorkspaceError:
        worktrees = []
    try:
        checkpoints = wops.list_checkpoints(repo, run_id=str(manifest.get("run_id") or "") if has_active_run else None)["checkpoints"][:15]
    except wops.WorkspaceError:
        checkpoints = []
    try:
        scenes_out = [
            {
                "id": sc["id"], "name": sc["name"], "access": "write" if sc["write"] else "read",
                "write": bool(sc["write"]), "exec": bool(sc["exec"]), "diff": bool(sc["diff"]),
                "effort": sc.get("effort", ""), "max_rounds": sc.get("max_rounds"),
                "timeout_minutes": sc.get("timeout_minutes"),
            }
            for sc in sh_mod.list_scenes()
        ]
    except sh_mod.SceneHandoffError:
        scenes_out = []
    try:
        slots = cop_mod.slot_status(repo, reclaim=True)
    except Exception as exc:
        slots = {"ok": False, "error": str(exc), "state": {"capacity": 1, "holders": [], "queue": []}}

    active_run_id = str(manifest.get("run_id") or (run_dir.name if has_active_run else ""))
    return {
        "ok": True, "generated_at": _now_iso(), "repo": str(repo), "has_active_run": has_active_run,
        "run_id": active_run_id if has_active_run else "",
        "slug": manifest.get("slug", repo.name) if has_active_run else repo.name,
        "phase": manifest.get("phase", "STANDALONE") if has_active_run else "STANDALONE",
        "round": manifest.get("round", 0) if has_active_run else 0,
        "max_rounds": manifest.get("max_rounds", 0) if has_active_run else 0,
        "jobs": (manifest.get("jobs") or []) if has_active_run else [],
        "exit_policy": (manifest.get("exit_policy") or {}) if has_active_run else {},
        "board": board, "worktrees": worktrees, "checkpoints": checkpoints,
        "hooks": hook_store.snapshot() if hook_store is not None else {},
        "latest_md_preview": _read_text_safe(repo / ".agent-loop" / "LATEST.md", limit=12000),
        "runs": _scan_runs(repo, active_run_id), "scenes": scenes_out,
        "harnesses": _harness_snapshot(auto_scan=False),
        "live_runs": server.list_live_runs() if server is not None else [],
        "slots": slots, "learnings": wb.load_learnings(repo),
        "dialogue_tail": _read_text_safe(run_dir / "DIALOGUE.md", limit=8000, tail=True) if has_active_run else "",
        "notify_config": server.get_notify_config() if server is not None else {},
    }


# ---------- Interactive Web Workbench SPA (loaded lazily from workbench_ui) ----------


# ---------- LiveServer ----------


class LiveServer:
    """Thread-safe loopback HTTP server for Agent Hooks, SSE streaming & Interactive Workbench."""

    def __init__(
        self, repo: Path, run_dir: Optional[Path] = None, *,
        port: int = 0, token: str = "", debounce_sec: float = DEBOUNCE_SECONDS,
    ) -> None:
        self.repo = repo.resolve()
        _ensure_loop_gitignore(self.repo)
        self._pinned_run_dir = run_dir is not None
        self.run_dir = run_dir.resolve() if run_dir is not None else (_detect_active_run_dir(self.repo) or (self.repo / ".agent-loop" / "live").resolve())
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.token = token.strip() or secrets.token_urlsafe(24)
        self.ui_token = secrets.token_urlsafe(24)
        self.metadata_file: Optional[Path] = None
        self._state_lock, self._stop_lock = threading.RLock(), threading.Lock()
        self._stopped, self._stop_event = False, threading.Event()
        self._serve_thread: Optional[threading.Thread] = None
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
        default_cfg = {"webhook_url": "", "enable_macos": False, "on_events": list(DEFAULT_NOTIFY_EVENTS)}
        m = read_json_dict(self.run_dir / "manifest.json")
        if isinstance(m.get("notify_config"), dict):
            return {**default_cfg, **m["notify_config"]}
        live_raw = read_json_dict(self.repo / ".agent-loop" / "live" / LIVE_NOTIFY_FILE)
        return {**default_cfg, **live_raw} if live_raw else default_cfg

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
            if "on_events" in payload and isinstance(payload.get("on_events"), (str, list)):
                cfg["on_events"] = parse_str_list(payload["on_events"])
            self._notify_config = cfg

        if self.has_active_run:
            m_path = self.run_dir / "manifest.json"
            m_status, m = read_json_dict_checked(m_path, strict_utf8=True)
            if m_status == "OK":
                m["notify_config"] = cfg
                try:
                    write_json_atomic(m_path, m)
                except (OSError, ValueError):
                    pass
        else:
            write_json_atomic(self.repo / ".agent-loop" / "live" / LIVE_NOTIFY_FILE, cfg)
        return self.get_notify_config()

    def _maybe_dispatch_event_notification(self, event_type: str, data: dict[str, Any]) -> None:
        cfg = self.get_notify_config()
        webhook_url, enable_macos = cfg.get("webhook_url", ""), bool(cfg.get("enable_macos", False))
        if not webhook_url and not enable_macos:
            return
        on_events = {str(x) for x in (cfg.get("on_events") or [])}
        subtype = str(data.get("subtype") or "")
        detail = data.get("detail") if isinstance(data.get("detail"), dict) else {}
        is_escalated = any(
            str(d.get("phase") or "") == "ESCALATED" or str((d.get("decision") or {}).get("action") or "") == "ESCALATE"
            for d in (data, detail)
        )
        matched, level, title, message = False, "info", f"harness-loop · {event_type}", ""
        if event_type == "run_event" and "run_event" in on_events and subtype in (
            "cast_completed", "cast_failed", "job_cancelled", "job_updated", "job_dispatched", "cast_started"
        ):
            matched = True
            level = "warning" if subtype in ("cast_failed", "job_cancelled") else "info"
            title = f"harness-loop · {subtype}"
            message = f"job={data.get('job_id', '')} harness={data.get('harness', '')} status={data.get('status', '')}".strip()
        elif event_type == "hook_event" and "hook_event" in on_events:
            entry = data.get("entry") or {}
            matched = True
            title = f"harness-loop · hook ({entry.get('harness', 'agent')})"
            message = f"{entry.get('event_type', '')} {entry.get('tool_name', '')} -> {entry.get('status', '')}".strip()
        elif is_escalated and "ESCALATED" in on_events:
            matched, level, title = True, "error", "harness-loop · ESCALATED"
            message = json.dumps(data.get("detail") or data, ensure_ascii=False)[:220]
        if not matched:
            return

        def _send() -> None:
            try:
                dispatch_notification(
                    title, message or event_type, level=level, event=subtype or event_type,
                    webhook_url=webhook_url, enable_macos=enable_macos, meta=data,
                )
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def _format_sse_frame(self, event_type: str, data: dict[str, Any]) -> str:
        payload = json.dumps(data, ensure_ascii=False)
        with self._sse_lock:
            self._sse_seq += 1
            seq = self._sse_seq
        return f"id: {seq}\nevent: {event_type}\ndata: {payload}\n\n"

    def _next_sse_frame(self, event_type: str, data: dict[str, Any]) -> tuple[str, list[queue.Queue[Optional[str]]]]:
        payload = json.dumps(data, ensure_ascii=False)
        with self._sse_lock:
            self._sse_seq += 1
            seq = self._sse_seq
            subs = list(self._sse_subscribers)
        return f"id: {seq}\nevent: {event_type}\ndata: {payload}\n\n", subs

    def _emit_sse(self, event_type: str, data: dict[str, Any]) -> None:
        if self._stop_event.is_set():
            return
        frame, subs = self._next_sse_frame(event_type, data)
        for q in subs:
            _enqueue_sse(q, frame)
        self._maybe_dispatch_event_notification(event_type, data)

    def _emit_run_event(
        self, subtype: str, job_id: str, harness: str, status: str, line: str, item: Optional[dict[str, Any]] = None
    ) -> None:
        self._emit_sse(
            "run_event",
            {"ts": _now_iso(), "subtype": subtype, "job_id": job_id, "harness": harness, "status": status, "line": line, "item": item if item is not None else {}},
        )

    def _emit_coord(self, action: str, detail: Any) -> None:
        self._emit_sse("coordinator_event", {"ts": _now_iso(), "action": action, "detail": detail})

    def _unlink_owned_metadata(self, meta_path: Path) -> None:
        if read_json_dict(meta_path).get("pid") == os.getpid():
            try:
                os.unlink(meta_path)
            except OSError:
                pass

    def adopt_active_run(self, target_run_dir: Optional[Path] = None) -> bool:
        with self._state_lock:
            if self._pinned_run_dir and self.has_active_run:
                return False
            candidate = target_run_dir.resolve() if target_run_dir else _detect_active_run_dir(self.repo)
            if candidate is None or not (candidate / "manifest.json").is_file() or candidate == self.run_dir:
                return False
            old_meta = self.run_dir / LIVE_SERVER_FILE
            live_meta = (self.repo / ".agent-loop" / "live" / LIVE_SERVER_FILE).resolve()
            self.run_dir = candidate
            self.store.adopt_run_dir(candidate)
            self._unlink_owned_metadata(old_meta)
            if live_meta != old_meta:
                self._unlink_owned_metadata(live_meta)
            m_path = self.run_dir / "manifest.json"
            m_status, m = read_json_dict_checked(m_path, strict_utf8=True)
            if m_status == "OK":
                if isinstance(m.get("notify_config"), dict):
                    with self._notify_lock:
                        self._notify_config = {**self._notify_config, **m["notify_config"]}
                else:
                    cfg = self.get_notify_config()
                    if cfg.get("webhook_url") or cfg.get("enable_macos"):
                        m["notify_config"] = cfg
                        try:
                            write_json_atomic(m_path, m)
                        except (OSError, ValueError):
                            pass
            if self.metadata_file is not None or self._thread is not None:
                self.write_runtime_metadata()
            return True

    def list_live_runs(self) -> list[dict[str, Any]]:
        with self._live_runs_lock:
            return [
                {
                    "run_key": e["run_key"], "job_id": e["run_key"], "kind": e["kind"],
                    "scene": e.get("scene", ""), "harness": e.get("harness", ""),
                    "targets": list(e.get("targets") or []), "status": e.get("status", "RUNNING"),
                    "workdir": e.get("workdir", ""), "session_id": e.get("session_id", ""),
                    "session_ref": e.get("session_ref", ""), "wave": e.get("wave", ""),
                    "label": e.get("label", ""), "created_at": e.get("created_at", ""),
                    "completed_at": e.get("completed_at", ""), "error": e.get("error", ""),
                }
                for e in self._live_runs.values()
            ]

    def _get_live_run(self, key: str) -> Optional[dict[str, Any]]:
        with self._live_runs_lock:
            return self._live_runs.get(key)

    def _allowed_workdirs(self) -> set[Path]:
        allowed: set[Path] = {self.repo.resolve()}
        try:
            for wt in wops.list_worktrees(self.repo)["worktrees"]:
                if wt.get("path"):
                    allowed.add(Path(wt["path"]).resolve())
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
        return read_json_dict(self.run_dir / "manifest.json")

    def _active_run_id(self) -> str:
        return str(self._load_manifest_safe().get("run_id") or self.run_dir.name)

    def _find_manifest_job(self, job_id: str) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        manifest = self._load_manifest_safe()
        job = next((j for j in (manifest.get("jobs") or []) if isinstance(j, dict) and j.get("job_id") == job_id), None)
        return manifest, job

    def _make_run_key(self, prefix: str, tag: str) -> str:
        return f"{prefix}-{tag}-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"

    def _start_live_worker(
        self, run_key: str, kind: str, harness: str, targets: list[str], task: str, workdir: Path,
        log_dir: Path, log_paths: dict[str, str],
        start_event: tuple[str, str, dict[str, Any]],
        fail_event: tuple[str, dict[str, Any]],
        worker_fn: Callable[[dict[str, Any], threading.Event, Callable[[str, subprocess.Popen[Any]], None]], tuple[str, str, str, dict[str, Any]]],
        *, on_error: Optional[Callable[[Exception, bool], None]] = None, extra_rec: Optional[dict[str, Any]] = None,
    ) -> None:
        cancel_event = threading.Event()
        rec: dict[str, Any] = {
            "run_key": run_key, "kind": kind, "harness": harness, "targets": targets, "task": task,
            "status": "RUNNING", "workdir": str(workdir), "log_dir": str(log_dir), "log_paths": log_paths,
            "cancel_event": cancel_event, "procs": {}, "reply": "", "session_id": "", "session_ref": "",
            "error": "", "created_at": _now_iso(), "completed_at": "", **(extra_rec or {}),
        }
        with self._live_runs_lock:
            self._live_runs[run_key] = rec

        def _register_proc(member_name: str, proc: subprocess.Popen[Any]) -> None:
            with self._live_runs_lock:
                rec["procs"][member_name] = proc

        def _runner() -> None:
            try:
                final_status, subtype, line, item = worker_fn(rec, cancel_event, _register_proc)
                self._emit_run_event(subtype, run_key, harness, final_status, line, item)
            except Exception as exc:
                cancelled = cancel_event.is_set()
                if on_error is not None:
                    try:
                        on_error(exc, cancelled)
                    except Exception:
                        pass
                final_status = "CANCELLED" if cancelled else "FAILED"
                with self._live_runs_lock:
                    rec["status"], rec["error"], rec["completed_at"] = final_status, str(exc), _now_iso()
                self._emit_run_event("job_cancelled" if cancelled else fail_event[0], run_key, harness, final_status, str(exc)[:240], fail_event[1])

        threading.Thread(target=_runner, daemon=True).start()
        self._emit_run_event(start_event[0], run_key, harness, "RUNNING", start_event[1], start_event[2])

    def _spawn_cast_run(
        self, *, scene: str, task: str, to_members: Optional[list[str]], me: Optional[str],
        diff_base: Optional[str], model: str, effort: str, workdir: Path,
        allow_dirty: bool, with_learnings: bool, force: bool, resume_ref: str = "",
        timeout_minutes: Optional[float] = None,
    ) -> tuple[int, dict[str, Any]]:
        try:
            scene_spec = sh_mod.load_scene(scene)
        except sh_mod.SceneHandoffError as exc:
            return 400, {"ok": False, "error": str(exc), "code": "invalid_scene"}
        if not task.strip():
            return 400, {"ok": False, "error": "Task prompt cannot be empty", "code": "empty_task"}

        try:
            reg = hr_mod.load_registry(auto_scan=True)
            hr_mod.load_runtime_state()
        except hr_mod.RegistryError as exc:
            return 500, {"ok": False, "error": str(exc), "code": "registry_error"}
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

        learnings_block = wb.format_learnings_injection(wb.search_learnings(self.repo, task)) if with_learnings else ""
        run_key = self._make_run_key("cast", scene)
        log_dir = self.run_dir / "live_runs" / run_key
        log_dir.mkdir(parents=True, exist_ok=True)
        log_paths = {m: str(log_dir / f"{m}.log") for m in targets}

        def _worker(rec: dict[str, Any], cancel_event: threading.Event, reg_proc: Callable[[str, subprocess.Popen[Any]], None]) -> tuple[str, str, str, dict[str, Any]]:
            res = sh_mod.run_cast(
                scene, workdir, task, to_members=targets, me=me, resume_ref=resume_ref, diff_base=diff_base,
                model=model, effort=effort, allow_dirty=allow_dirty, force=force, timeout_minutes=timeout_minutes,
                learnings_block=learnings_block, log_dir=log_dir, log_paths={m: Path(p) for m, p in log_paths.items()},
                on_process=reg_proc, cancel_event=cancel_event,
            )
            results = res.get("results") or []
            replies = [f"[{r.get('member')}] {r.get('answer') or r.get('error') or ''}".strip() for r in results if r.get("answer") or r.get("error")]
            first_ok = next((r for r in results if r.get("ok")), results[0] if results else {})
            cancelled = cancel_event.is_set() or any(r.get("cancelled") for r in results)
            final_status = "CANCELLED" if cancelled else ("COMPLETED" if res.get("ok") else "FAILED")
            with self._live_runs_lock:
                rec["status"], rec["results"], rec["reply"] = final_status, results, "\n\n".join(replies)
                rec["session_id"], rec["session_ref"] = str(first_ok.get("session") or ""), str(first_ok.get("session_ref") or "")
                rec["completed_at"] = _now_iso()
                if not res.get("ok") and not cancelled:
                    rec["error"] = "; ".join(str(r.get("error") or "") for r in results if r.get("error")) or "; ".join(res.get("guard_reasons") or [])
            subtype = "job_cancelled" if cancelled else ("cast_completed" if res.get("ok") else "cast_failed")
            return final_status, subtype, rec["reply"][:240] or rec["error"][:240], {"scene": scene, "results_count": len(results)}

        self._start_live_worker(
            run_key, "cast", ",".join(targets), targets, task, workdir, log_dir, log_paths,
            ("cast_started", f"[cast:{scene}] started on {', '.join(targets)}", {"scene": scene, "targets": targets}),
            ("cast_failed", {"scene": scene}), _worker, extra_rec={"scene": scene, "results": []},
        )
        return 202, {"ok": True, "run_key": run_key, "job_id": run_key, "status": "RUNNING", "targets": targets}

    def _spawn_delegate_run(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        prompt = str(payload.get("prompt") or "")
        if not prompt.strip():
            return 400, {"ok": False, "error": "Delegate prompt cannot be empty", "code": "empty_prompt"}
        workdir, wd_err = self._validate_workdir(str(payload.get("workdir") or ""))
        if wd_err is not None or workdir is None:
            code_num, msg, mcode = wd_err or (400, "invalid workdir", "invalid_workdir")
            return code_num, {"ok": False, "error": msg, "code": mcode}

        if not self.has_active_run:
            slug = re.sub(r"[^A-Za-z0-9._-]+", "-", self.repo.name or "loop").strip(".-") or "loop"
            rc, init_res, err_msg = _run_loopctl(["init", "--repo", str(self.repo), "--slug", slug, "--json"])
            if rc != 0 or not init_res.get("ok"):
                return 500, {"ok": False, "error": f"Auto-init failed: {err_msg}", "code": "init_failed"}
            self.adopt_active_run(Path(str(init_res.get("run_dir") or "")))

        manifest = self._load_manifest_safe()
        roster = manifest.get("roster") or {}
        to_harness = str(payload.get("to") or "").strip().lower()
        track = str(payload.get("track") or "").strip()
        if not to_harness and track:
            t_spec = (roster.get("tracks") or {}).get(track)
            if isinstance(t_spec, dict) and t_spec.get("harness"):
                to_harness = str(t_spec["harness"]).lower()
        if not to_harness and isinstance(roster.get("executor"), dict) and roster["executor"].get("harness"):
            to_harness = str(roster["executor"]["harness"]).lower()
        to_harness = to_harness or "claude"

        if to_harness in ("agy", "claude", "codex"):
            args = ["delegate", "--repo", str(self.repo), "--run-id", self._active_run_id(), "--from", "claude", "--to", to_harness, "--workdir", str(workdir), "--prompt", prompt, "--json"]
            if track:
                args += ["--track", track]
            for key, flag in (("wave", "--wave"), ("label", "--label"), ("model", "--model"), ("reasoning_effort", "--reasoning-effort"), ("session_id", "--session-id")):
                if payload.get(key):
                    args += [flag, str(payload[key])]
            for key, flag in (("rework", "--rework"), ("with_learnings", "--with-learnings"), ("force", "--force"), ("no_tmux", "--no-tmux")):
                if payload.get(key):
                    args.append(flag)
            rc, res, err_msg = _run_loopctl(args)
            if rc != 0 or not res.get("ok"):
                return (409 if rc == 2 else 400), {"ok": False, "error": err_msg, "code": str(res.get("reason") or "delegate_failed"), **res}
            jid = str(res.get("job_id") or "")
            self._emit_run_event("job_dispatched", jid, to_harness, "RUNNING", f"[delegate] dispatched {jid} -> {to_harness}", res.get("job") or res)
            return 200, res

        # Extended member tracked background worker (202)
        try:
            reg = hr_mod.load_registry(auto_scan=True)
            hr_mod.load_runtime_state()
        except hr_mod.RegistryError as exc:
            return 500, {"ok": False, "error": str(exc), "code": "registry_error"}
        if to_harness not in reg.get("members", {}):
            return 400, {"ok": False, "error": f"Unknown harness {to_harness!r}", "code": "unknown_member"}
        try:
            cool = hr_mod.check_member_cooldown(to_harness, force=bool(payload.get("force")))
        except hr_mod.RegistryError as exc:
            return 500, {"ok": False, "error": str(exc), "code": "registry_error"}
        if cool is not None:
            return 409, {"ok": False, "error": f"Member {to_harness!r} in cooldown ({cool['remaining_sec']}s left)", "code": "member_cooldown"}

        try:
            wops.require_work_branch(workdir)
        except wops.WorkspaceError as exc:
            return 409, {"ok": False, "error": str(exc), "code": "protected_branch"}

        full_prompt = prompt
        if payload.get("with_learnings"):
            block = wb.format_learnings_injection(wb.search_learnings(self.repo, prompt))
            if block:
                full_prompt = block + "\n\n" + prompt
        if not payload.get("raw_prompt"):
            full_prompt = sh_mod.apply_dispatch_discipline(full_prompt, "delegate", exec_allowed=True)

        run_key = self._make_run_key("job", to_harness)
        jobs_dir = self.run_dir / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        log_path, reply_file = jobs_dir / f"{run_key}.log", jobs_dir / f"{run_key}-reply.md"
        model, effort = str(payload.get("model") or ""), str(payload.get("reasoning_effort") or "")
        resume_sid = str(payload.get("session_id") or "").strip() or None

        def _worker(rec: dict[str, Any], cancel_event: threading.Event, reg_proc: Callable[[str, subprocess.Popen[Any]], None]) -> tuple[str, str, str, dict[str, Any]]:
            got = hr_mod.call_registered_member(
                reg, to_harness, folder=str(workdir), prompt=full_prompt, write=True, exec_allowed=True,
                model=model, effort=effort, firm_effort=bool(effort), resume=resume_sid,
                log_path=log_path, on_process=lambda p: reg_proc(to_harness, p), cancel_event=cancel_event,
            )
            ans, sid, problems = str(got.get("answer") or ""), str(got.get("session") or ""), list(got.get("problems") or [])
            reply_file.write_text(ans, encoding="utf-8")
            cancelled = cancel_event.is_set()
            if not cancelled and not problems:
                try:
                    hr_mod.note_member_success(to_harness)
                except hr_mod.RegistryError:
                    pass
            with self._live_runs_lock:
                if cancelled or rec.get("status") == "CANCELLED":
                    final_status = "CANCELLED"
                elif problems:
                    final_status, rec["error"] = "FAILED", "; ".join(problems)
                else:
                    final_status = "COMPLETED"
                rec["status"], rec["reply"], rec["session_id"] = final_status, ans, sid
                rec["session_ref"] = f"{to_harness}:{sid}" if sid else ""
                rec["completed_at"] = _now_iso()
            subtype = "job_cancelled" if final_status == "CANCELLED" else "job_updated"
            return final_status, subtype, ans[:240], {"reply_file": str(reply_file), "session_id": sid}

        def _on_err(exc: Exception, cancelled: bool) -> None:
            if not cancelled and isinstance(exc, hr_mod.RegistryError) and exc.code == 2:
                try:
                    hr_mod.note_member_failure(to_harness, str(exc))
                except hr_mod.RegistryError:
                    pass

        self._start_live_worker(
            run_key, "delegate", to_harness, [to_harness], prompt, workdir, jobs_dir, {to_harness: str(log_path)},
            ("job_dispatched", f"[delegate] started extended member {to_harness} ({run_key})", {"run_key": run_key, "harness": to_harness}),
            ("job_updated", {}), _worker, on_error=_on_err,
            extra_rec={"wave": str(payload.get("wave") or ""), "label": str(payload.get("label") or to_harness), "session_id": resume_sid or ""},
        )
        return 202, {"ok": True, "run_key": run_key, "job_id": run_key, "status": "RUNNING", "harness": to_harness}

    def _build_live_run_handoff(
        self, live_run: dict[str, Any], *, to_harness: str, instruction: str = "",
        workdir: Optional[Path] = None, token_budget: int = sh_mod.DEFAULT_HANDOFF_TOKEN_BUDGET,
    ) -> dict[str, Any]:
        target_dir = (workdir or Path(str(live_run.get("workdir") or self.repo))).resolve()
        from_h, run_key = str(live_run.get("harness") or "unknown"), str(live_run.get("run_key") or "")
        budget = max(1024, min(int(token_budget), 64000))
        checkpoint_ref = ""
        try:
            checkpoint_ref = wops.save_checkpoint(self.repo, run_key or "handoff", f"handoff-{from_h}-to-{to_harness}", workdir=target_dir)["ref"]
        except wops.WorkspaceError:
            pass
        rc_st, st_out, _ = wops.run_git(target_dir, ["status", "--short"])
        lines = [
            f"# Portable Cross-Harness Handoff: `{from_h}` -> `{to_harness}`", "",
            f"- **Generated At**: `{_now_iso()}`",
            f"- **Source Thread**: `{run_key}` (kind=`{live_run.get('kind', '')}`, status=`{live_run.get('status', '')}`)",
            f"- **Target Workdir**: `{target_dir}`",
            f"- **Pre-Handoff Hidden Checkpoint**: `{checkpoint_ref or 'N/A'}`",
            f"- **Token Budget**: `{budget}`", "",
            "## 1. New Instruction (Authoritative — Never Truncated)",
            instruction.strip() or "Continue and complete the in-progress task cleanly, verify all checks, and summarize your changes.",
            "", sh_mod.build_dispatch_discipline("delegate", exec_allowed=True), "",
            "## 2. Prior Task", sh_mod.strip_dispatch_discipline(str(live_run.get("task") or "")), "",
            "## 3. Workspace Status", "```text\n" + (st_out.strip() if rc_st == 0 and st_out.strip() else "clean") + "\n```",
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
            "ok": True, "handoff_file": str(handoff_file), "from_harness": from_h, "to_harness": to_harness,
            "from_job_id": run_key, "workdir": str(target_dir), "checkpoint_ref": checkpoint_ref,
            "estimated_tokens": sh_mod._estimate_tokens(content), "token_budget": budget, "content_preview": content[:800],
        }

    def _watcher_loop(self) -> None:
        mtimes: dict[str, tuple[float, int]] = {}
        log_offsets: dict[str, int] = {}
        drained_terminal: set[str] = {
            str(j.get("job_id") or "")
            for j in (self._load_manifest_safe().get("jobs") or [])
            if isinstance(j, dict) and str(j.get("status") or "").upper() in _TERMINAL_STATUSES and j.get("job_id")
        }

        def _changed(path: Path) -> bool:
            key = str(path)
            if not path.is_file():
                return mtimes.pop(key, None) is not None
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
                    self._emit_run_event(parsed["kind"], job_id, harness, status, parsed["line"])

        while not self._stop_event.wait(WATCHER_INTERVAL_SECONDS):
            try:
                if self.adopt_active_run():
                    mtimes.clear()
                    self._emit_coord("run_adopted", {"run_dir": str(self.run_dir)})
                if _changed(self.run_dir / "manifest.json"):
                    m = self._load_manifest_safe()
                    self._emit_run_event(
                        "job_updated", "", "", str(m.get("phase") or ""),
                        f"manifest updated (phase={m.get('phase', '')})",
                        {"phase": m.get("phase", ""), "round": m.get("round", 0)},
                    )
                if _changed(self.run_dir / wb.BOARD_FILENAME):
                    try:
                        b_snap = wb.list_board(self.run_dir)
                    except wb.BoardError as exc:
                        b_snap = {"ok": False, "error": str(exc), "tasks": [], "by_column": {}, "findings": [], "decisions": []}
                    self._emit_sse("board_event", {"ts": _now_iso(), "action": "board_updated", "board": b_snap})
                if _changed(self.repo / ".agent-loop" / cop_mod.SLOTS_FILENAME):
                    try:
                        s_snap = cop_mod.slot_status(self.repo, reclaim=False)
                    except cop_mod.CoordinatorOpsError as exc:
                        s_snap = {"ok": False, "error": str(exc), "state": {"capacity": 1, "holders": [], "queue": []}}
                    self._emit_coord("slots_updated", s_snap)

                for j in (self._load_manifest_safe().get("jobs") or []):
                    if not isinstance(j, dict):
                        continue
                    jid, st, h = str(j.get("job_id") or ""), str(j.get("status") or ""), str(j.get("harness") or "")
                    is_term = st.upper() in _TERMINAL_STATUSES
                    if is_term and jid in drained_terminal:
                        continue
                    for lp in _collect_job_log_paths(j, self.repo):
                        _tail_file(lp, jid, h, st)
                    if is_term and jid:
                        drained_terminal.add(jid)

                with self._live_runs_lock:
                    live_items = [
                        (k, str(v.get("harness") or ""), str(v.get("status") or ""), dict(v.get("log_paths") or {}))
                        for k, v in self._live_runs.items()
                        if not (str(v.get("status") or "").upper() in _TERMINAL_STATUSES and k in drained_terminal)
                    ]
                for run_key, h, st, lpaths in live_items:
                    for member_name, lpath in lpaths.items():
                        _tail_file(Path(lpath), run_key, member_name or h, st)
                    if st.upper() in _TERMINAL_STATUSES:
                        drained_terminal.add(run_key)
            except Exception:
                continue

    def _build_httpd(self, port: int) -> http.server.ThreadingHTTPServer:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_bytes(self, code: int, body: bytes, content_type: str, extra_headers: tuple[tuple[str, str], ...] = ()) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for hk, hv in extra_headers:
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, payload: Any) -> None:
                self._send_bytes(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

            def _send_error_json(self, code: int, error: str, machine_code: str) -> None:
                self._send_json(code, {"ok": False, "error": error, "code": machine_code})

            def _send_html(self, code: int, html: str) -> None:
                self._send_bytes(code, html.encode("utf-8"), "text/html; charset=utf-8", (("X-Content-Type-Options", "nosniff"),))

            def _require_run(self) -> bool:
                if parent.has_active_run:
                    return True
                self._send_error_json(409, "No active run; initialize a run first", "no_active_run")
                return False

            def _require_workdir(self, raw: Any) -> Optional[Path]:
                target, wd_err = parent._validate_workdir(str(raw or ""))
                if wd_err is not None or target is None:
                    code_num, msg, mcode = wd_err or (403, "forbidden_workdir", "forbidden_workdir")
                    self._send_error_json(code_num, msg, mcode)
                    return None
                return target

            def _require_str(self, payload: dict[str, Any], key: str, msg: str, err_code: str) -> Optional[str]:
                val = str(payload.get(key) or "").strip()
                if not val:
                    self._send_error_json(400, msg, err_code)
                    return None
                return val

            def _ok_coord(self, action: str, res: Any, detail: Any = None) -> bool:
                parent._emit_coord(action, res if detail is None else detail)
                self._send_json(200, res)
                return True

            def _qval(self, query: dict[str, list[str]], key: str, default: str = "") -> str:
                return ((query.get(key) or [default])[0] or default).strip()

            def _route_id(self, path: str, prefix: str, suffix: str) -> Optional[str]:
                if path.startswith(prefix) and path.endswith(suffix) and len(path) >= len(prefix) + len(suffix):
                    return urllib.parse.unquote(path[len(prefix):-len(suffix)].strip("/"))
                return None

            def _parse_int_field(
                self, payload: dict[str, Any], field: str, default: Optional[int], *, min_val: Optional[int] = None
            ) -> tuple[bool, Optional[int]]:
                try:
                    return True, _parse_optional_int(payload.get(field), default, field, min_val=min_val)
                except ValueError as exc:
                    self._send_error_json(400, str(exc), "invalid_input")
                    return False, None

            def _board_mut(
                self, action: str, fn: Callable[[], dict[str, Any]], *,
                not_found_code: Optional[str] = None, gate_blocked: bool = False,
            ) -> None:
                try:
                    with _board_lock(parent.run_dir):
                        res = fn()
                        board_snap = wb.list_board(parent.run_dir)
                    parent._emit_sse("board_event", {"ts": _now_iso(), "action": action, "board": board_snap})
                    self._send_json(200, res)
                except wb.BoardError as exc:
                    msg = str(exc)
                    if gate_blocked and exc.code == 2:
                        self._send_error_json(409, msg, "board_gate_blocked")
                    elif not_found_code and "not found" in msg.lower():
                        self._send_error_json(404, msg, not_found_code)
                    else:
                        self._send_error_json(400, msg, "board_error")

            def _wops_call(
                self, action: str, fn: Callable[[], dict[str, Any]], *,
                err_code: str = "worktree_error", conflict_check: bool = False, sse_detail: Any = None,
            ) -> None:
                try:
                    res = fn()
                except wops.WorkspaceError as exc:
                    msg = str(exc)
                    if conflict_check and any(k in msg.lower() for k in ("dirty", "uncommitted", "conflict", "detached", "merge")):
                        self._send_error_json(409, msg, "merge_conflict")
                    else:
                        self._send_error_json(400, msg, err_code)
                    return
                self._ok_coord(action, res, sse_detail)

            def _check_host(self) -> bool:
                raw_host = (self.headers.get("Host") or "").strip()
                if not raw_host:
                    return True
                low = raw_host.lower()
                if low.startswith("[::1]"):
                    if low[5:] in ("", f":{parent.port}"):
                        return True
                else:
                    host_only, _, port_part = low.partition(":")
                    if host_only in ("127.0.0.1", "localhost") and (not port_part or port_part == str(parent.port)):
                        return True
                self._send_error_json(403, "forbidden_host", "forbidden_host")
                return False

            def _check_origin(self) -> bool:
                origin = (self.headers.get("Origin") or "").strip()
                if not origin or origin.lower() in (f"http://127.0.0.1:{parent.port}", f"http://localhost:{parent.port}"):
                    return True
                self._send_error_json(403, "forbidden_origin", "forbidden_origin")
                return False

            def _check_dual_auth(self) -> bool:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth and hmac.compare_digest(auth.encode("utf-8"), f"Bearer {parent.token}".encode("utf-8")):
                    return True
                hl_tok = (self.headers.get("X-HL-Token") or "").strip()
                if hl_tok and hmac.compare_digest(hl_tok.encode("utf-8"), parent.ui_token.encode("utf-8")):
                    return True
                self._send_error_json(401, "unauthorized", "unauthorized")
                return False

            def _read_json_body(
                self, *, max_bytes: int = MAX_POST_BYTES, allow_empty: bool = True, with_code: bool = True
            ) -> Optional[dict[str, Any]]:
                def _bad(msg: str, mcode: str) -> None:
                    self._send_error_json(400, msg, mcode) if with_code else self._send_json(400, {"ok": False, "error": msg})

                raw_len = (self.headers.get("Content-Length") or "").strip()
                if not raw_len:
                    if allow_empty:
                        return {}
                    _bad("invalid_content_length", "invalid_content_length")
                    return None
                try:
                    length = int(raw_len)
                except ValueError:
                    _bad("invalid_content_length", "invalid_content_length")
                    return None
                if (length <= 0 if not allow_empty else length < 0) or length > max_bytes:
                    _bad("invalid_content_length", "invalid_content_length")
                    return None
                if length == 0:
                    return {}
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except ValueError:
                    _bad("invalid_json", "invalid_json")
                    return None
                if not isinstance(payload, dict):
                    _bad("payload_must_be_object", "invalid_payload")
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
                    self.wfile.write(parent._format_sse_frame("snapshot", snap).encode("utf-8"))
                    self.wfile.flush()
                    while not parent._stop_event.is_set():
                        try:
                            item = q.get(timeout=HEARTBEAT_SECONDS)
                        except queue.Empty:
                            if parent._stop_event.is_set():
                                break
                            self.wfile.write(parent._format_sse_frame("heartbeat", {"ts": _now_iso()}).encode("utf-8"))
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
                    self._send_json(200, {"ok": True, "run_dir": str(parent.run_dir), "has_active_run": parent.has_active_run, "ts": _now_iso()})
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
                    if self._check_dual_auth():
                        self._send_json(200, generate_hook_snippets(parent.hook_url, parent.token))
                    return
                if path == "/api/harnesses":
                    scenes_list = [
                        {"id": s["id"], "name": s["name"], "access": "write" if s["write"] else "read", "write": bool(s["write"]), "diff": bool(s["diff"])}
                        for s in sh_mod.list_scenes()
                    ]
                    self._send_json(200, {"ok": True, **_harness_snapshot(auto_scan=False), "scenes": scenes_list})
                    return
                if (member_name := self._route_id(path, "/api/harnesses/", "/models")) is not None:
                    reg = hr_mod.load_registry(auto_scan=False)
                    if member_name not in reg.get("members", {}):
                        self._send_error_json(404, f"Unknown member: {member_name}", "member_not_found")
                        return
                    try:
                        self._send_json(200, hr_mod.query_member_models(reg, member_name))
                    except hr_mod.RegistryError as exc:
                        self._send_error_json(400, str(exc), "registry_error")
                    return
                if path == "/api/coordinator/context":
                    try:
                        hours = float(self._qval(query, "hours", "3"))
                    except ValueError:
                        self._send_error_json(400, "Invalid hours parameter", "invalid_param")
                        return
                    raw_over = self._qval(query, "over")
                    try:
                        over: Optional[int] = int(raw_over) if raw_over else None
                    except ValueError:
                        self._send_error_json(400, "Invalid over parameter", "invalid_param")
                        return
                    self._send_json(200, cop_mod.scan_context_sizes(parent.repo, hours=hours, over=over))
                    return
                if path == "/api/coordinator/slots":
                    try:
                        self._send_json(200, cop_mod.slot_status(parent.repo, reclaim=True))
                    except cop_mod.CoordinatorOpsError as exc:
                        self._send_error_json(500, str(exc), "slots_error")
                    return
                if (job_id := self._route_id(path, "/api/runs/", "/logs")) is not None:
                    try:
                        tail = max(1, min(2000, int(self._qval(query, "tail", "200"))))
                    except ValueError:
                        tail = 200
                    self._handle_get_run_logs(job_id, tail)
                    return
                if path == "/api/diff":
                    self._handle_get_diff(query)
                    return
                self._send_error_json(404, "not_found", "not_found")

            def _handle_get_run_logs(self, job_id: str, tail: int) -> None:
                dialogue_tail = _read_text_safe(parent.run_dir / "DIALOGUE.md", limit=6000, tail=True)
                lr = parent._get_live_run(job_id)
                if lr is not None:
                    entries: list[dict[str, Any]] = []
                    for lpath in (lr.get("log_paths") or {}).values():
                        entries.extend(_read_entries_from_file(Path(lpath), limit=tail))
                    self._send_json(200, {"ok": True, "job_id": job_id, "status": lr.get("status", "RUNNING"), "entries": entries[-tail:], "reply": lr.get("reply", ""), "dialogue_tail": dialogue_tail})
                    return

                _, job = parent._find_manifest_job(job_id)
                if job is None:
                    self._send_error_json(404, f"Job not found: {job_id}", "job_not_found")
                    return
                entries = []
                for lp in _collect_job_log_paths(job, parent.repo):
                    entries.extend(_read_entries_from_file(lp, limit=tail))
                reply_text = ""
                for key in ("reply_file", "last_msg_file", "raw_reply_file"):
                    rp = str(job.get(key) or "").strip()
                    if rp:
                        txt = _read_text_safe(Path(rp))
                        if txt.strip():
                            reply_text = txt
                            break
                if not reply_text and job.get("last_message"):
                    reply_text = str(job["last_message"])
                self._send_json(200, {"ok": True, "job_id": job_id, "status": str(job.get("status") or "UNKNOWN"), "entries": entries[-tail:], "reply": reply_text, "dialogue_tail": dialogue_tail})

            def _handle_get_diff(self, query: dict[str, list[str]]) -> None:
                scope, name, base = self._qval(query, "scope", "workspace"), self._qval(query, "name"), self._qval(query, "base")
                from_ref, to_ref = self._qval(query, "from_ref"), self._qval(query, "to_ref")
                target_dir = self._require_workdir(self._qval(query, "workdir"))
                if target_dir is None:
                    return
                try:
                    untracked: set[str] = set()
                    if scope == "checkpoint":
                        if not from_ref or not to_ref:
                            self._send_error_json(400, "from_ref and to_ref are required for checkpoint diff", "missing_refs")
                            return
                        raw_diff = str(wops.diff_checkpoints(parent.repo, from_ref, to_ref).get("diff") or "")
                    elif scope == "worktree":
                        if not name:
                            self._send_error_json(400, "Worktree name is required", "missing_worktree")
                            return
                        raw_diff, untracked = _collect_diff_for_dir(Path(wops._find_worktree(parent.repo, name)["path"]).resolve(), base)
                    elif scope == "workspace":
                        raw_diff, untracked = _collect_diff_for_dir(target_dir, base)
                    else:
                        self._send_error_json(400, f"Invalid diff scope: {scope!r}", "invalid_scope")
                        return
                except wops.WorkspaceError as exc:
                    self._send_error_json(400, str(exc), "workspace_error")
                    return

                raw_encoded = raw_diff.encode("utf-8", errors="replace")
                raw_bytes = len(raw_encoded)
                truncated = raw_bytes > MAX_DIFF_BYTES
                display_raw = raw_encoded[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore") if truncated else raw_diff
                self._send_json(200, {
                    "ok": True, "scope": scope, "files": _parse_unified_diff(raw_diff, untracked_paths=untracked),
                    "raw_diff": display_raw, "truncated": truncated, "bytes": raw_bytes,
                })

            def _handle_hooks_event_post(self) -> None:
                auth = self.headers.get("Authorization") or ""
                if not hmac.compare_digest(auth.encode("utf-8"), f"Bearer {parent.token}".encode("utf-8")):
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                payload = self._read_json_body(max_bytes=262144, allow_empty=False, with_code=False)
                if payload is None:
                    return
                entry, persist_err = parent.store.ingest_with_status(payload)
                snap = parent.store.snapshot()
                parent._emit_sse("hook_event", {"ts": _now_iso(), "entry": entry, "sessions": snap.get("sessions") or {}})
                if persist_err:
                    self._send_json(500, {"ok": False, "error": persist_err, "code": "hooks_store_corrupt", "entry": entry})
                    return
                self._send_json(200, {"ok": True, "entry": entry})

            def _handle_mutating_method(self) -> None:
                if not self._check_host() or not self._check_origin():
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

                try:
                    # 1. Run & Thread Lifecycle
                    if path == "/api/run/init":
                        self._handle_run_init(payload)
                    elif path == "/api/cast":
                        workdir = self._require_workdir(payload.get("workdir"))
                        if workdir is None:
                            return
                        raw_tm = payload.get("timeout_minutes")
                        timeout_minutes: Optional[float] = None
                        if raw_tm is not None and raw_tm != "":
                            try:
                                if isinstance(raw_tm, bool):
                                    raise ValueError("bool")
                                timeout_minutes = float(raw_tm)
                                if not (math.isfinite(timeout_minutes) and timeout_minutes > 0):
                                    raise ValueError("non-positive")
                            except (TypeError, ValueError):
                                self._send_json(400, {"ok": False, "error": "timeout_minutes must be a positive number", "code": "invalid_timeout_minutes"})
                                return
                        sc_code, body = parent._spawn_cast_run(
                            scene=str(payload.get("scene") or "").strip(), task=str(payload.get("task") or ""),
                            to_members=parse_str_list(payload.get("to")) or None,
                            me=str(payload["me"]).strip() if payload.get("me") else None,
                            diff_base=str(payload["diff_base"]).strip() if payload.get("diff_base") else None,
                            model=str(payload.get("model") or "").strip(), effort=str(payload.get("effort") or "").strip(),
                            workdir=workdir, allow_dirty=bool(payload.get("allow_dirty")),
                            with_learnings=bool(payload.get("with_learnings")), force=bool(payload.get("force")),
                            timeout_minutes=timeout_minutes,
                        )
                        self._send_json(sc_code, body)
                    elif path == "/api/jobs/delegate":
                        sc_code, body = parent._spawn_delegate_run(payload)
                        self._send_json(sc_code, body)
                    elif (job_id := self._route_id(path, "/api/jobs/", "/reply")) is not None:
                        self._handle_job_reply(job_id, payload)
                    elif (job_id := self._route_id(path, "/api/jobs/", "/cancel")) is not None:
                        self._handle_job_cancel(job_id)
                    elif (job_id := self._route_id(path, "/api/jobs/", "/switch")) is not None:
                        self._handle_job_switch(job_id, payload)
                    elif path == "/api/handoff":
                        self._handle_portable_handoff(payload)
                    # 2. Board, Findings, Decisions & Retro
                    elif path.startswith("/api/board/"):
                        self._handle_board_post(path, payload)
                    # 3. Worktrees & Checkpoints
                    elif self._handle_worktree_checkpoint_post(path, payload):
                        return
                    # 4. Coordinator, Exit Policy, Harnesses & Notifications
                    elif self._handle_coordinator_post(path, payload):
                        return
                    else:
                        self._send_error_json(404, "not_found", "not_found")
                except (cop_mod.CoordinatorOpsError, hr_mod.RegistryError, wb.BoardError, sh_mod.SceneHandoffError) as exc:
                    msg_l = str(exc).lower()
                    status_code = 500 if ("corrupt" in msg_l or "unreadable" in msg_l) else 400
                    self._send_error_json(status_code, str(exc), type(exc).__name__.lower())

            def _handle_run_init(self, payload: dict[str, Any]) -> None:
                slug = self._require_str(payload, "slug", "slug is required", "missing_slug")
                if slug is None:
                    return
                ok_mr, max_rounds = self._parse_int_field(payload, "max_rounds", None, min_val=0)
                if not ok_mr:
                    return
                args = ["init", "--repo", str(parent.repo), "--slug", slug, "--json"]
                for key in ("title", "complexity", "architect", "executor", "verifier"):
                    if payload.get(key):
                        args += [f"--{key}", str(payload[key])]
                if max_rounds is not None:
                    args += ["--max-rounds", str(max_rounds)]
                rc, res, err_msg = _run_loopctl(args)
                if rc != 0 or not res.get("ok"):
                    self._send_error_json(400, err_msg, "init_failed")
                    return
                if res.get("run_dir"):
                    parent.adopt_active_run(Path(str(res["run_dir"])))
                parent._emit_run_event("job_updated", "", "", "SPEC_AND_HANDOFF", f"Initialized run {res.get('run_id', '')}", res)
                self._ok_coord("run_initialized", res, {"run_id": res.get("run_id", "")})

            def _handle_job_reply(self, job_id: str, payload: dict[str, Any]) -> None:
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
                        sref = str(lr.get("session_ref") or "") or (f"{targets[0]}:{lr['session_id']}" if lr.get("session_id") and targets else "")
                        if not sref:
                            self._send_error_json(409, "Session has no resumable session_id yet", "missing_session_id")
                            return
                        sc_code, sc_body = parent._spawn_cast_run(
                            scene=str(lr.get("scene") or "ask"), task=prompt, to_members=targets or None, me=None, diff_base=None,
                            model=str(payload.get("model") or ""), effort=str(payload.get("reasoning_effort") or ""),
                            workdir=Path(str(lr.get("workdir") or parent.repo)), allow_dirty=True, with_learnings=False,
                            force=bool(payload.get("force")), resume_ref=sref,
                        )
                        self._send_json(sc_code, sc_body)
                        return
                    sid = str(lr.get("session_id") or "")
                    if not sid:
                        self._send_error_json(409, "Thread has no resumable session_id yet", "missing_session_id")
                        return
                    target_h, wd_str = lr.get("harness"), lr.get("workdir")
                else:
                    if job_id.startswith("consult-"):
                        self._send_error_json(409, "Cannot reply to read-only consult session", "consult_reply_forbidden")
                        return
                    if not self._require_run():
                        return
                    _, job = parent._find_manifest_job(job_id)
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
                    target_h, wd_str = job.get("harness"), job.get("workdir") or str(parent.repo)

                sc_code, sc_body = parent._spawn_delegate_run({
                    "to": target_h, "prompt": prompt, "workdir": wd_str, "session_id": sid,
                    "model": payload.get("model") or "", "reasoning_effort": payload.get("reasoning_effort") or "",
                    "force": bool(payload.get("force")),
                })
                self._send_json(sc_code, sc_body)

            def _handle_job_cancel(self, job_id: str) -> None:
                lr = parent._get_live_run(job_id)
                if lr is not None:
                    with parent._live_runs_lock:
                        cur_status = str(lr.get("status") or "")
                        if cur_status in ("COMPLETED", "FAILED", "CANCELLED"):
                            self._send_json(200, {"ok": True, "job_id": job_id, "status": cur_status, "already_terminal": True})
                            return
                        lr["cancel_event"].set()
                        procs = list((lr.get("procs") or {}).values())
                        lr["status"], lr["completed_at"] = "CANCELLED", _now_iso()
                    for proc in procs:
                        try:
                            hr_mod._terminate_process(proc)
                        except Exception:
                            pass
                    parent._emit_run_event("job_cancelled", job_id, str(lr.get("harness") or ""), "CANCELLED", f"Cancelled {job_id}")
                    self._send_json(200, {"ok": True, "job_id": job_id, "status": "CANCELLED"})
                    return

                manifest, job = parent._find_manifest_job(job_id) if parent.has_active_run else ({}, None)
                if job is None:
                    self._send_error_json(404, f"Job not found: {job_id}", "job_not_found")
                    return
                rc, res, err_msg = _run_loopctl(["tmux", "stop", "--repo", str(parent.repo), "--run-id", str(manifest.get("run_id") or parent.run_dir.name), "--job-id", job_id, "--json"])
                if rc != 0 and not res.get("ok"):
                    self._send_error_json(400, err_msg, "cancel_failed")
                    return
                parent._emit_run_event("job_cancelled", job_id, str(job.get("harness") or ""), "STOPPED", f"Stopped job {job_id}", res)
                self._send_json(200, res or {"ok": True, "job_id": job_id, "status": "STOPPED"})

            def _handle_job_switch(self, job_id: str, payload: dict[str, Any]) -> None:
                mode = str(payload.get("mode") or "handoff").strip().lower()
                if mode == "failover":
                    if not self._require_run():
                        return
                    args = ["failover", "--repo", str(parent.repo), "--run-id", parent._active_run_id(), "--job-id", job_id, "--json"]
                    if payload.get("to_provider"):
                        args += ["--to-provider", str(payload["to_provider"])]
                    if payload.get("instruction"):
                        args += ["--reason", str(payload["instruction"])]
                    rc, res, err_msg = _run_loopctl(args)
                    if rc != 0 or not res.get("ok"):
                        self._send_error_json(409 if rc == 2 else 400, err_msg, str(res.get("reason") or "failover_failed"))
                        return
                    parent._emit_run_event("job_updated", job_id, str(res.get("harness") or ""), "FAILOVER_SWITCHED", f"Failover {job_id} -> {res.get('to_provider', '')}", res)
                    self._ok_coord("job_failover", res)
                    return
                if mode != "handoff":
                    self._send_error_json(400, f"Invalid switch mode: {mode!r}", "invalid_mode")
                    return
                self._handle_portable_handoff({**payload, "from_job_id": job_id})

            def _handle_worktree_checkpoint_post(self, path: str, payload: dict[str, Any]) -> bool:
                if path in ("/api/worktrees/create", "/api/worktrees/merge", "/api/worktrees/cleanup"):
                    name = self._require_str(payload, "name", "Worktree name is required", "missing_name")
                    if name is None:
                        return True
                    if path == "/api/worktrees/create":
                        self._wops_call("worktree_created", lambda: wops.create_worktree(
                            parent.repo, name, base_ref=str(payload.get("base_ref") or "HEAD"),
                            branch=str(payload.get("branch") or "").strip() or None, slug=str(payload.get("slug") or "loop"),
                        ))
                    elif path == "/api/worktrees/merge":
                        self._wops_call("worktree_merged", lambda: wops.merge_worktree(
                            parent.repo, name, strategy=str(payload.get("strategy") or "merge"), commit_message=str(payload.get("commit_message") or ""),
                        ), conflict_check=True)
                    else:
                        self._wops_call("worktree_cleaned", lambda: wops.cleanup_worktree(
                            parent.repo, name, force=bool(payload.get("force")), delete_branch=bool(payload.get("delete_branch")),
                        ))
                    return True

                if path == "/api/worktrees/compare":
                    names = parse_str_list(payload.get("names"))
                    if not names:
                        self._send_error_json(400, "names list is required", "missing_names")
                        return True
                    ok_ct, check_timeout = self._parse_int_field(payload, "check_timeout", 120, min_val=1)
                    if not ok_ct or check_timeout is None:
                        return True
                    self._wops_call("worktrees_compared", lambda: wops.compare_worktrees(
                        parent.repo, names, base_ref=str(payload.get("base_ref") or "").strip() or None,
                        check_cmd=str(payload.get("check_cmd") or ""), check_timeout=check_timeout,
                    ), sse_detail={"names": names})
                    return True

                if path in ("/api/checkpoints/save", "/api/checkpoints/restore"):
                    ref = self._require_str(payload, "ref", "Checkpoint ref is required", "missing_ref") if path.endswith("/restore") else ""
                    if ref is None:
                        return True
                    workdir = self._require_workdir(payload.get("workdir"))
                    if workdir is None:
                        return True
                    default_rid = "restore" if path.endswith("/restore") else "manual"
                    run_id = str(payload.get("run_id") or parent._load_manifest_safe().get("run_id") or default_rid)
                    if path.endswith("/save"):
                        self._wops_call("checkpoint_saved", lambda: wops.save_checkpoint(
                            parent.repo, run_id, str(payload.get("label") or "manual"), workdir=workdir,
                        ), err_code="checkpoint_error")
                    else:
                        safety = True if "safety_backup" not in payload else bool(payload.get("safety_backup"))
                        self._wops_call("checkpoint_restored", lambda: wops.restore_checkpoint(
                            parent.repo, ref, run_id=run_id, workdir=workdir, safety_backup=safety,
                        ), err_code="checkpoint_error")
                    return True

                return False

            def _run_exit_cmd(self, subcmd: str, extra: list[str], err_code: str, coord_action: str) -> bool:
                rc, res, err_msg = _run_loopctl([subcmd, "--repo", str(parent.repo), "--run-id", parent._active_run_id(), "--json", *extra])
                if rc not in (0, 2) or not res.get("ok"):
                    self._send_error_json(400, err_msg, err_code)
                    return True
                return self._ok_coord(coord_action, res)

            def _handle_coordinator_post(self, path: str, payload: dict[str, Any]) -> bool:
                if path == "/api/coordinator/slots/request":
                    owner = self._require_str(payload, "owner", "slot owner is required", "missing_owner")
                    if owner is None:
                        return True
                    ok_p, pid_val = self._parse_int_field(payload, "pid", 0, min_val=0)
                    ok_t, ttl_val = self._parse_int_field(payload, "ttl_sec", 1800, min_val=1) if ok_p else (False, None)
                    ok_c, cap_val = self._parse_int_field(payload, "capacity", None, min_val=1) if ok_t else (False, None)
                    if not ok_c or pid_val is None or ttl_val is None:
                        return True
                    return self._ok_coord("slot_requested", cop_mod.slot_request(
                        parent.repo, owner, command=str(payload.get("command") or ""), pid=pid_val, ttl_sec=ttl_val, capacity=cap_val,
                    ))

                if path == "/api/coordinator/slots/release":
                    owner = self._require_str(payload, "owner", "slot owner is required", "missing_owner")
                    if owner is None:
                        return True
                    return self._ok_coord("slot_released", cop_mod.slot_release(parent.repo, owner, result=str(payload.get("result") or "")))

                if path == "/api/coordinator/handoff":
                    if not self._require_run():
                        return True
                    return self._ok_coord("coordinator_handoff", cop_mod.build_coordinator_handover(
                        parent.repo, parent.run_dir, parent._load_manifest_safe(),
                        doing_now=str(payload.get("doing_now") or ""), from_window=str(payload.get("from_window") or "coordinator"),
                    ))

                if path == "/api/coordinator/wrapup":
                    workdir = self._require_workdir(payload.get("workdir"))
                    if workdir is None:
                        return True
                    allow_raw = payload.get("allowlist")
                    allowlist: Optional[list[str]] = parse_str_list(allow_raw) if isinstance(allow_raw, list) else (parse_str_list(allow_raw) or None if isinstance(allow_raw, str) else None)
                    return self._ok_coord("wrapup_checked", cop_mod.run_wrapup_check(
                        parent.repo, parent.run_dir if parent.has_active_run else None,
                        workdir=workdir, base_ref=str(payload.get("base_ref") or ""), allowlist=allowlist,
                    ))

                if path == "/api/exit/evaluate":
                    if not self._require_run():
                        return True
                    return self._run_exit_cmd("evaluate-exit", ["--sample-progress"] if payload.get("sample_progress") else [], "evaluate_exit_failed", "exit_evaluated")

                if path == "/api/exit/react":
                    if not self._require_run():
                        return True
                    cat, sup = str(payload.get("category") or "").strip(), str(payload.get("supersede") or "").strip()
                    if not cat and not sup:
                        self._send_error_json(400, "Must specify category or supersede", "missing_reaction")
                        return True
                    extra: list[str] = []
                    for val, flag in ((cat, "--category"), (sup, "--supersede"), (payload.get("summary"), "--summary"), (payload.get("error"), "--error"), (payload.get("scope"), "--scope")):
                        if val:
                            extra += [flag, str(val)]
                    if payload.get("auto_escalate"):
                        extra.append("--auto-escalate")
                    return self._run_exit_cmd("react", extra, "react_failed", "exit_reacted")

                if path == "/api/harnesses/scan":
                    clean = {k: v for k, v in hr_mod.scan_local_harnesses().items() if k != "registry"}
                    return self._ok_coord("harnesses_scanned", clean, {"discovered": clean.get("discovered") or []})

                if path == "/api/harnesses/test":
                    reg = hr_mod.load_registry(auto_scan=True)
                    members = parse_str_list(payload.get("members")) or None
                    if members:
                        unknown = [m for m in members if m not in reg.get("members", {})]
                        if unknown:
                            self._send_error_json(400, f"Unknown member(s): {', '.join(unknown)}", "unknown_member")
                            return True

                    def _probe_bg() -> None:
                        try:
                            parent._emit_coord("harnesses_tested", hr_mod.probe_members(reg, members))
                        except Exception as exc:
                            parent._emit_coord("harnesses_test_failed", {"error": str(exc)})

                    threading.Thread(target=_probe_bg, daemon=True).start()
                    parent._emit_coord("harnesses_test_started", {"members": members or "untested"})
                    self._send_json(202, {"ok": True, "status": "RUNNING", "targets": members or "untested"})
                    return True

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
                    return self._ok_coord("cooldown_reset", {"ok": True, "cleared": cleared})

                if path == "/api/notify/config":
                    cfg = parent.update_notify_config(payload)
                    return self._ok_coord("notify_config_updated", {"ok": True, "notify_config": cfg}, cfg)

                if path == "/api/notify/test":
                    cfg = parent.get_notify_config()
                    self._send_json(200, dispatch_notification(
                        str(payload.get("title") or "harness-loop 测试通知"),
                        str(payload.get("message") or "来自实时控制台的连通性测试"),
                        level="info", event="manual_test",
                        webhook_url=str(payload.get("webhook_url") if "webhook_url" in payload else cfg.get("webhook_url") or ""),
                        enable_macos=bool(payload.get("macos") if "macos" in payload else cfg.get("enable_macos", False)),
                    ))
                    return True

                return False

            def _handle_portable_handoff(self, payload: dict[str, Any]) -> None:
                to_harness = str(payload.get("to_harness") or payload.get("to") or "").strip().lower()
                if not to_harness:
                    self._send_error_json(400, "to_harness is required", "missing_to_harness")
                    return
                from_job_id, instruction = str(payload.get("from_job_id") or "").strip(), str(payload.get("instruction") or "")
                raw_wd = str(payload.get("workdir") or "").strip()
                workdir: Optional[Path] = self._require_workdir(raw_wd) if raw_wd else None
                if raw_wd and workdir is None:
                    return
                ok_tb, token_budget = self._parse_int_field(payload, "token_budget", sh_mod.DEFAULT_HANDOFF_TOKEN_BUDGET, min_val=1)
                if not ok_tb or token_budget is None:
                    return
                with_learnings = bool(payload.get("with_learnings"))

                lr = parent._get_live_run(from_job_id) if from_job_id else None
                if lr is not None:
                    res = parent._build_live_run_handoff(lr, to_harness=to_harness, instruction=instruction, workdir=workdir, token_budget=token_budget)
                else:
                    if not self._require_run():
                        return
                    manifest = parent._load_manifest_safe()
                    learnings = wb.search_learnings(parent.repo, instruction or str(manifest.get("slug") or "")) if with_learnings else []
                    try:
                        res = sh_mod.build_portable_handoff(
                            parent.repo, parent.run_dir, manifest, to_harness=to_harness, from_job_id=from_job_id,
                            instruction=instruction, workdir=workdir, token_budget=token_budget,
                            open_findings=wb.list_open_findings(parent.run_dir), learnings=learnings,
                        )
                    except sh_mod.SceneHandoffError as exc:
                        self._send_error_json(404 if "not found" in str(exc).lower() else 400, str(exc), "handoff_error")
                        return

                parent._emit_coord("portable_handoff", res)
                if payload.get("dispatch"):
                    ho_text = _read_text_safe(Path(str(res["handoff_file"]))) or instruction
                    d_code, d_body = parent._spawn_delegate_run({
                        "to": to_harness, "prompt": ho_text, "workdir": res.get("workdir") or str(parent.repo), "with_learnings": with_learnings,
                    })
                    res["dispatch_result"] = d_body
                    self._send_json(d_code if d_code in (200, 202) else 200, res)
                    return
                self._send_json(200, res)

            def _handle_board_post(self, path: str, payload: dict[str, Any]) -> None:
                if not self._require_run():
                    return
                if path == "/api/board/tasks":
                    self._board_mut("task_added", lambda: wb.add_task(
                        parent.run_dir, str(payload.get("title") or ""),
                        task_id=str(payload.get("task_id") or ""), description=str(payload.get("description") or ""),
                        depends_on=parse_str_list(payload.get("depends_on")), assignee=str(payload.get("assignee") or ""),
                        track=str(payload.get("track") or ""), wave=str(payload.get("wave") or ""),
                        column=str(payload.get("column") or "todo"), worktree=str(payload.get("worktree") or ""),
                    ))
                    return
                if (task_id := self._route_id(path, "/api/board/tasks/", "/move")) is not None:
                    to_col = self._require_str(payload, "to_column", "to_column is required", "missing_to_column")
                    if to_col is None:
                        return
                    assignee = str(payload["assignee"]) if payload.get("assignee") is not None else None
                    self._board_mut("task_moved", lambda: wb.move_task(
                        parent.run_dir, task_id, to_col, note=str(payload.get("note") or ""), assignee=assignee,
                        job_id=str(payload.get("job_id") or ""), blocked_reason=str(payload.get("blocked_reason") or ""),
                        force=bool(payload.get("force")),
                    ), gate_blocked=True, not_found_code="task_not_found")
                    return
                if path == "/api/board/findings":
                    try:
                        line_val = int(payload.get("line") or 0)
                    except (TypeError, ValueError):
                        self._send_error_json(400, "line must be an integer", "invalid_line")
                        return
                    self._board_mut("finding_added", lambda: wb.add_finding(
                        parent.run_dir, file_path=str(payload.get("file") or payload.get("file_path") or "").strip(),
                        line=line_val, severity=str(payload.get("severity") or "BLOCKING"),
                        summary=str(payload.get("summary") or ""), root_cause=str(payload.get("root_cause") or ""),
                        task_id=str(payload.get("task_id") or ""), reviewer=str(payload.get("reviewer") or ""),
                    ))
                    return
                if (finding_id := self._route_id(path, "/api/board/findings/", "/resolve")) is not None:
                    self._board_mut("finding_resolved", lambda: wb.resolve_finding(
                        parent.run_dir, finding_id, status=str(payload.get("status") or "fixed"), resolution=str(payload.get("resolution") or ""),
                    ), not_found_code="board_error")
                    return
                if path == "/api/board/rework-brief":
                    with _board_lock(parent.run_dir):
                        res = wb.build_rework_brief(parent.run_dir, task_id=str(payload.get("task_id") or "").strip())
                    if payload.get("dispatch"):
                        if int(res.get("open_count") or 0) == 0:
                            self._send_error_json(409, "No open findings to dispatch rework for", "no_open_findings")
                            return
                        manifest = parent._load_manifest_safe()
                        cur_round, max_rounds = int(manifest.get("round") or 0), int(manifest.get("max_rounds") or 2)
                        force = bool(payload.get("force"))
                        if cur_round >= max_rounds and not force:
                            self._send_error_json(409, f"max_rounds={max_rounds} reached (pass force=true to override)", "max_rounds_reached")
                            return
                        d_code, d_body = parent._spawn_delegate_run({
                            "to": str(payload.get("to_harness") or "").strip(), "prompt": res["brief"],
                            "workdir": str(payload.get("workdir") or ""), "rework": True, "force": force,
                        })
                        if d_code not in (200, 202):
                            self._send_json(d_code, d_body)
                            return
                        res["dispatched_job"] = d_body
                    self._send_json(200, res)
                    return
                if path == "/api/board/decisions":
                    self._board_mut("decision_added", lambda: wb.add_decision(
                        parent.run_dir, str(payload.get("question") or ""),
                        options=parse_str_list(payload.get("options"), sep_re=r"[,，\n]+"),
                        recommended=str(payload.get("recommended") or ""), raised_by=str(payload.get("raised_by") or ""),
                        task_id=str(payload.get("task_id") or ""),
                    ))
                    return
                if (decision_id := self._route_id(path, "/api/board/decisions/", "/resolve")) is not None:
                    self._board_mut("decision_resolved", lambda: wb.resolve_decision(
                        parent.run_dir, decision_id, choice=str(payload.get("choice") or ""),
                    ), not_found_code="board_error")
                    return
                if path == "/api/board/retro":
                    manifest = parent._load_manifest_safe()
                    self._board_mut("retro_completed", lambda: wb.run_retro(
                        parent.repo, parent.run_dir, manifest,
                        manual_lessons=parse_str_list(payload.get("manual_lessons"), sep_re=r"[\r\n]+"),
                        tags=parse_str_list(payload.get("tags")),
                    ))
                    return
                self._send_error_json(404, "not_found", "not_found")

            do_POST = do_PUT = do_DELETE = do_PATCH = _handle_mutating_method

        class _ReuseThreadingServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        return _ReuseThreadingServer(("127.0.0.1", port), Handler)

    def write_runtime_metadata(self) -> Path:
        _ensure_loop_gitignore(self.repo)
        meta_path = self.run_dir / LIVE_SERVER_FILE
        write_json_atomic(
            meta_path,
            {
                "pid": os.getpid(), "host": self.host, "port": self.port,
                "dashboard_url": self.base_url, "hook_url": self.hook_url, "token": self.token,
                "run_dir": str(self.run_dir), "has_active_run": self.has_active_run, "started_at": _now_iso(),
            },
            mode=0o600 if os.name == "posix" else None,
        )
        self.metadata_file = meta_path
        return meta_path

    def _start_watcher(self) -> None:
        if self._stop_event.is_set() or (self._watcher_thread is not None and self._watcher_thread.is_alive()):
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
            "ok": True, "dashboard_url": self.base_url, "hook_url": self.hook_url,
            "token": self.token, "metadata_file": str(meta_path), "has_active_run": self.has_active_run,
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
                _enqueue_sse(q, None)
        cur = threading.current_thread()
        if self._serve_thread is not None and self._serve_thread.is_alive() and self._serve_thread is not cur:
            try:
                self._httpd.shutdown()
            except OSError:
                pass
            if self._serve_thread is self._thread:
                self._serve_thread.join(timeout=2.0)
        try:
            self._httpd.server_close()
        except OSError:
            pass
        if self._watcher_thread is not None and self._watcher_thread.is_alive() and self._watcher_thread is not cur:
            self._watcher_thread.join(timeout=1.0)
        try:
            self.store.flush()
        except OSError:
            pass
        self._unlink_owned_metadata(self.run_dir / LIVE_SERVER_FILE)
        live_meta = (self.repo / ".agent-loop" / "live" / LIVE_SERVER_FILE).resolve()
        if live_meta != (self.run_dir / LIVE_SERVER_FILE).resolve():
            self._unlink_owned_metadata(live_meta)


def __getattr__(name: str) -> Any:
    if name == "DASHBOARD_HTML":
        return ui_mod._load_workbench_html()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
