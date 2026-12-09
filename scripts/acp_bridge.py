#!/usr/bin/env python3
"""Zero-dependency ACP v1 JSON-RPC 2.0 stdio client, macOS sandbox-exec read-only wrapper,
optional `acpx` delegation, and opt-in lease-managed warm ACP worker pool.

Implements the Agent Client Protocol (ACP v1, https://agentclientprotocol.com) using only
the Python 3 standard library. Can be imported by `loopctl.py` / `harness_adapters.py` OR
executed standalone as a supervised `_run-job` child command so ACP jobs stream live into
tmux worker panes and produce normalized JSONL logs.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import platform
import queue
import secrets
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

ACP_SUCCESS_STOP_REASONS = frozenset({"end_turn", "completed", "stop", ""})


def _dumps_jsonl(obj: Any) -> str:
    """Serialize JSON to a single LF-safe JSONL line (escaping U+2028/U+2029)."""
    return (
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

SANDBOX_EXEC_BIN = "/usr/bin/sandbox-exec"
GIT_INJECTION_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)

# Tool kinds/names unconditionally denied during read-only ACP consults
ACP_WRITE_TOOL_KINDS = frozenset({"edit", "delete", "move", "execute", "switch_mode", "write", "terminal"})
ACP_READ_TOOL_KINDS = frozenset({"read", "search", "think", "fetch"})
ACP_WRITE_TITLE_KEYWORDS = (
    "write", "edit", "patch", "delete", "remove", "unlink", "rename", "move",
    "mkdir", "shell", "bash", "exec", "command", "terminal", "run_", "apply_patch",
    "create_file", "replace_file", "git commit", "git push", "git checkout",
)


def _sbpl_escape(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def _collect_git_paths_for_dir(target_dir: Path) -> list[Path]:
    """Return enclosing git root + worktree gitdir/commondir paths (if any) for `target_dir`."""
    out: list[Path] = []
    try:
        cur = target_dir.resolve()
    except OSError:
        cur = target_dir
    for parent in (cur, *cur.parents):
        git_entry = parent / ".git"
        if git_entry.exists():
            out.append(parent)
            if git_entry.is_file():
                try:
                    txt = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                    if txt.startswith("gitdir:"):
                        gd = Path(txt.split(":", 1)[1].strip())
                        if not gd.is_absolute():
                            gd = (parent / gd).resolve()
                        out.append(gd)
                        cm = gd / "commondir"
                        if cm.exists():
                            cd = Path(cm.read_text(encoding="utf-8", errors="replace").strip())
                            if not cd.is_absolute():
                                cd = (gd / cd).resolve()
                            out.append(cd)
                except OSError:
                    pass
            break
    return out


def _endpoint_sidecars(sock_path: Path) -> tuple[Path, Path, Path, Path]:
    """Return exact `(sock, token, pid, lock)` paths for a daemon socket endpoint."""
    stem = sock_path.stem
    parent = sock_path.parent
    return (
        sock_path,
        parent / f"{stem}.token",
        parent / f"{stem}.pid",
        parent / f"{stem}.lock",
    )


def _parse_active_socket_line(raw_line: str) -> tuple[Path, list[Path]] | None:
    """Parse one `active_sockets.txt` record losslessly (JSONL primary; legacy single-path & pipe formats supported)."""
    line = raw_line.rstrip("\r\n")
    if not line:
        return None
    if line.startswith("{"):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None
        sock_s = obj.get("sock")
        if not isinstance(sock_s, str) or not os.path.isabs(sock_s):
            return None
        sp = Path(sock_s)
        _, def_tok, def_pid, def_lock = _endpoint_sidecars(sp)
        sidecars: list[Path] = []
        for key, fallback in (("token", def_tok), ("pid", def_pid), ("lock", def_lock)):
            val = obj.get(key)
            sidecars.append(Path(val) if isinstance(val, str) and os.path.isabs(val) else fallback)
        return sp, sidecars

    # Legacy `sock|token` format (handle even if paths contain `|` via `.sock|/` + `.token` boundary)
    if "|" in line:
        sock_sep = line.find(".sock|/")
        if sock_sep >= 0:
            p0 = line[: sock_sep + 5]
            p1 = line[sock_sep + 6 :]
            if os.path.isabs(p0) and os.path.isabs(p1) and p1.endswith(".token"):
                sp = Path(p0)
                _, _, def_pid, def_lock = _endpoint_sidecars(sp)
                return sp, [Path(p1), def_pid, def_lock]
        if line.count("|") == 1:
            p0, p1 = line.split("|", 1)
            if os.path.isabs(p0) and os.path.isabs(p1) and p1.endswith(".token"):
                sp = Path(p0)
                _, _, def_pid, def_lock = _endpoint_sidecars(sp)
                return sp, [Path(p1), def_pid, def_lock]

    # Legacy single-path format (rolling upgrade from older running daemon, including paths with spaces or `|`)
    if os.path.isabs(line):
        sp = Path(line)
        _, def_tok, def_pid, def_lock = _endpoint_sidecars(sp)
        return sp, [def_tok, def_pid, def_lock]
    return None


def _collect_daemon_endpoints() -> tuple[list[Path], list[Path], list[Path]]:
    """Return `(canon_daemon_dirs, exact_sock_paths, exact_sidecar_paths)` to protect in Seatbelt & ACP.

    Canonical cache daemon dirs are denied by `subpath`, whereas custom `--socket` endpoints are denied
    by exact `literal` path (`sock`, `token`, `pid`, `lock`) so sibling sockets stay protected independently
    and placing a custom socket near a repo NEVER blocks reading unrelated repo files!
    """
    canon_dirs: list[Path] = []
    exact_socks: list[Path] = []
    exact_sidecars: list[Path] = []
    cache_roots: list[Path] = []
    cache_env = (os.environ.get("HARNESS_LOOP_CACHE_DIR") or "").strip()
    if cache_env:
        cache_roots.append(Path(cache_env).expanduser())
    cache_roots.append(Path.home() / ".cache" / "harness-loop")
    for cr in cache_roots:
        dd = cr / "daemon"
        canon_dirs.append(dd)
        reg_file = dd / "active_sockets.txt"
        try:
            st = os.lstat(str(reg_file))
            if (st.st_mode & 0o170000) == 0o100000 and st.st_uid == os.getuid():
                for raw_line in reg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    parsed = _parse_active_socket_line(raw_line)
                    if parsed is not None:
                        sp, scs = parsed
                        exact_socks.append(sp)
                        exact_sidecars.extend(scs)
        except OSError:
            pass
    sock_env = (os.environ.get("HARNESS_LOOP_DAEMON_SOCK") or "").strip()
    if sock_env:
        sp, tok, pid_p, lock_p = _endpoint_sidecars(Path(sock_env).expanduser())
        exact_socks.append(sp)
        exact_sidecars.extend([tok, pid_p, lock_p])
    return canon_dirs, exact_socks, exact_sidecars


def build_readonly_sbpl_profile(
    workdir: Path,
    *,
    extra_deny_write_paths: list[Path] | None = None,
    extra_deny_read_paths: list[Path] | None = None,
) -> str:
    """Build a macOS Seatbelt (SBPL) profile denying all writes to target repo/workdir & sensitive dirs,
    and denying read/write/Unix-socket access to canonical daemon dirs & registered custom `loopd` endpoints.
    """
    deny_write: list[str] = []
    seen_w: set[str] = set()
    deny_read: list[str] = []
    seen_r: set[str] = set()
    deny_unix_sub: list[str] = []
    seen_us: set[str] = set()
    deny_lit_rw: list[str] = []
    seen_lrw: set[str] = set()
    deny_lit_unix: list[str] = []
    seen_lu: set[str] = set()

    def _add_unique(p: Path, target: list[str], seen: set[str]) -> None:
        for cand in (str(p), os.path.realpath(str(p))):
            c = cand.rstrip("/") or "/"
            if c not in seen:
                seen.add(c)
                target.append(c)

    protected_roots = [workdir, *(extra_deny_write_paths or ())]
    for root in protected_roots:
        _add_unique(root, deny_write, seen_w)
        for gp in _collect_git_paths_for_dir(root):
            _add_unique(gp, deny_write, seen_w)

    home = Path.home()
    for sensitive in (home / ".ssh", home / ".aws", home / ".gnupg"):
        if sensitive.exists():
            _add_unique(sensitive, deny_write, seen_w)

    # Block canonical daemon dirs by subpath and custom sockets/sidecars (.token/.pid/.lock) by exact literal path!
    canon_dirs, exact_socks, exact_sidecars = _collect_daemon_endpoints()
    for ddir in canon_dirs:
        _add_unique(ddir, deny_write, seen_w)
        _add_unique(ddir, deny_read, seen_r)
        _add_unique(ddir, deny_unix_sub, seen_us)
    for sp in exact_socks:
        _add_unique(sp, deny_lit_rw, seen_lrw)
        _add_unique(sp, deny_lit_unix, seen_lu)
    for sc in exact_sidecars:
        _add_unique(sc, deny_lit_rw, seen_lrw)

    for rp in extra_deny_read_paths or ():
        _add_unique(rp, deny_read, seen_r)

    lines = [
        "(version 1)",
        "(allow default)",
    ]
    for dp in deny_write:
        esc = _sbpl_escape(dp)
        lines.append(f'(deny file-write* (subpath "{esc}"))')
    for rp in deny_read:
        esc = _sbpl_escape(rp)
        lines.append(f'(deny file-read* (subpath "{esc}"))')
    for up in deny_unix_sub:
        esc = _sbpl_escape(up)
        lines.append(f'(deny network-outbound (remote unix-socket (subpath "{esc}")))')
    for lp in deny_lit_rw:
        esc = _sbpl_escape(lp)
        lines.append(f'(deny file-read* (literal "{esc}"))')
        lines.append(f'(deny file-write* (literal "{esc}"))')
    for lup in deny_lit_unix:
        esc = _sbpl_escape(lup)
        lines.append(f'(deny network-outbound (remote unix-socket (literal "{esc}")))')
    return "\n".join(lines) + "\n"


def sandbox_exec_available() -> bool:
    return platform.system() == "Darwin" and Path(SANDBOX_EXEC_BIN).exists()


def wrap_readonly_sandbox_argv(
    argv: list[str],
    workdir: Path,
    *,
    allow_cooperative_readonly: bool = False,
    extra_deny_write_paths: list[Path] | None = None,
    extra_deny_read_paths: list[Path] | None = None,
) -> tuple[list[str], str]:
    """Wrap `argv` in macOS `/usr/bin/sandbox-exec` SBPL read-only protection.

    Returns `(wrapped_argv, enforcement_mode)`.
    On platforms without `/usr/bin/sandbox-exec`, fails closed unless `allow_cooperative_readonly=True`.
    """
    if sandbox_exec_available():
        profile = build_readonly_sbpl_profile(
            workdir,
            extra_deny_write_paths=extra_deny_write_paths,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        return [SANDBOX_EXEC_BIN, "-p", profile, *argv], "macos_sandbox_exec"
    if allow_cooperative_readonly:
        return list(argv), "cooperative_only_explicit"
    raise RuntimeError(
        "Read-only consult requires OS-level sandbox (`/usr/bin/sandbox-exec` on macOS) for this harness; "
        "pass `--allow-cooperative-readonly` only if you explicitly accept cooperative-only isolation."
    )


def sanitize_readonly_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip Git repo/index injection variables so read-only consults cannot redirect git writes."""
    cleaned = dict(os.environ if env is None else env)
    for key in GIT_INJECTION_ENV_VARS:
        cleaned.pop(key, None)
    return cleaned


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


def _terminate_process_group(
    proc: subprocess.Popen[Any],
    grace_sec: float = 2.0,
    *,
    pgid_hint: int = 0,
    total_budget_sec: float | None = None,
) -> None:
    """Terminate the ENTIRE process group within a strict total wall-clock budget."""
    budget = total_budget_sec if total_budget_sec is not None else max(float(grace_sec) + 0.35, 0.2)
    overall_deadline = time.monotonic() + max(float(budget), 0.1)
    pgid = pgid_hint
    if pgid <= 0:
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid if proc.pid > 1 else 0

    try:
        if pgid > 1 and _pgid_alive(pgid):
            os.killpg(pgid, signal.SIGTERM)
        elif proc.poll() is None:
            proc.terminate()
    except OSError:
        pass

    sigterm_deadline = min(time.monotonic() + max(float(grace_sec), 0.05), overall_deadline - 0.12)
    while time.monotonic() < sigterm_deadline:
        leader_done = proc.poll() is not None
        group_gone = (pgid <= 1) or (not _pgid_alive(pgid))
        if leader_done and group_gone:
            return
        time.sleep(0.025)

    try:
        if pgid > 1 and _pgid_alive(pgid):
            os.killpg(pgid, signal.SIGKILL)
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    wait_rem = max(overall_deadline - time.monotonic(), 0.05)
    try:
        proc.wait(timeout=wait_rem)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _iter_pipe_lines_interruptible(stream: Any, stop_event: threading.Event):
    """Yield decoded text lines from a binary pipe without holding BufferedReader locks during close()."""
    try:
        fd = stream.fileno()
        os.set_blocking(fd, False)
    except (OSError, ValueError):
        return
    buf = bytearray()
    while not stop_event.is_set():
        try:
            rlist, _, _ = select.select([fd], [], [], 0.03)
        except (OSError, ValueError):
            break
        if not rlist:
            continue
        try:
            chunk = os.read(fd, 8192)
        except BlockingIOError:
            continue
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            yield raw_line.decode("utf-8", errors="replace")
    if buf:
        yield bytes(buf).decode("utf-8", errors="replace")


def _is_safe_readonly_permission(params: dict[str, Any]) -> bool:
    """Strictly decide if an ACP `session/request_permission` tool request is provably read-only."""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    kind = str(tool_call.get("kind") or params.get("kind") or "").strip().lower()
    if kind in ACP_WRITE_TOOL_KINDS:
        return False
    title = str(tool_call.get("title") or params.get("title") or "").strip().lower()
    if any(kw in title for kw in ACP_WRITE_TITLE_KEYWORDS):
        return False
    # Fail closed unless tool explicitly declares a known read-only kind!
    return kind in ACP_READ_TOOL_KINDS


def _choose_permission_option(options: list[dict[str, Any]], *, allow: bool) -> dict[str, Any]:
    """Select an ACP permission response outcome from server-offered options."""
    if not allow:
        for pref in ("reject_once", "reject_always"):
            for opt in options:
                if isinstance(opt, dict) and str(opt.get("kind") or "") == pref and opt.get("optionId"):
                    return {"outcome": {"outcome": "selected", "optionId": str(opt["optionId"])}}
        return {"outcome": {"outcome": "cancelled"}}
    for pref in ("allow_once", "allow_always"):
        for opt in options:
            if isinstance(opt, dict) and str(opt.get("kind") or "") == pref and opt.get("optionId"):
                return {"outcome": {"outcome": "selected", "optionId": str(opt["optionId"])}}
    if options and isinstance(options[0], dict) and options[0].get("optionId"):
        return {"outcome": {"outcome": "selected", "optionId": str(options[0]["optionId"])}}
    return {"outcome": {"outcome": "cancelled"}}


def _extract_acp_update_text(update: dict[str, Any]) -> str:
    content = update.get("content")
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
    elif isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    if isinstance(update.get("text"), str):
        return update["text"]
    return ""


class ACPClient:
    """Persistent JSON-RPC 2.0 over stdio client for ACP v1 compliant agents."""

    def __init__(
        self,
        argv: list[str],
        workdir: Path,
        *,
        readonly: bool = True,
        env: dict[str, str] | None = None,
        allow_cooperative_readonly: bool = False,
        use_sandbox: bool = True,
        extra_deny_write_paths: list[Path] | None = None,
        extra_deny_read_paths: list[Path] | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.raw_argv = list(argv)
        self.workdir = Path(workdir).resolve()
        self.readonly = bool(readonly)
        self.on_update = on_update
        self.enforcement_mode = "write"
        self._pgid = 0
        canon_dirs, exact_socks, exact_sidecars = _collect_daemon_endpoints()
        self._deny_read_subpaths: tuple[str, ...] = tuple(
            os.path.realpath(str(p)).rstrip("/") or "/"
            for p in [*canon_dirs, *(extra_deny_read_paths or ())]
        )
        self._deny_read_literals: frozenset[str] = frozenset(
            os.path.realpath(str(p)) for p in [*exact_socks, *exact_sidecars]
        )

        if self.readonly and use_sandbox:
            self.argv, self.enforcement_mode = wrap_readonly_sandbox_argv(
                self.raw_argv,
                self.workdir,
                allow_cooperative_readonly=allow_cooperative_readonly,
                extra_deny_write_paths=extra_deny_write_paths,
                extra_deny_read_paths=extra_deny_read_paths,
            )
            self.env = sanitize_readonly_env(env)
        else:
            self.argv = list(self.raw_argv)
            self.env = dict(os.environ if env is None else env)
            if self.readonly:
                self.env = sanitize_readonly_env(self.env)
                self.enforcement_mode = "acp_permission_only"

        self.proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stop_readers = threading.Event()
        self._stderr_lines: list[str] = []
        self._write_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._closed = False
        self._text_chunks: list[str] = []
        self._thought_chunks: list[str] = []
        self._updates: list[dict[str, Any]] = []
        self._denied_permissions: list[dict[str, Any]] = []
        self.agent_info: dict[str, Any] = {}
        self.agent_capabilities: dict[str, Any] = {}
        self.protocol_version: int = 1
        self.session_id: str = ""
        self.session_modes: list[dict[str, Any]] = []
        self.config_options: list[dict[str, Any]] = []

    def start(self) -> None:
        if self.proc is not None:
            return
        self._stop_readers.clear()
        self.proc = subprocess.Popen(
            self.argv,
            cwd=str(self.workdir),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self._pgid = int(self.proc.pid)
        if self.proc.stdin is not None:
            try:
                os.set_blocking(self.proc.stdin.fileno(), False)
            except OSError:
                pass
        self._reader_thread = threading.Thread(target=self._read_stdout_loop, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr_loop, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and not self._closed

    def _send_json(self, obj: dict[str, Any], *, timeout: float = 10.0) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("ACP process stdin unavailable")
        raw_bytes = (_dumps_jsonl(obj) + "\n").encode("utf-8")
        deadline = time.monotonic() + max(float(timeout), 0.01)
        acquired = self._write_lock.acquire(timeout=max(min(float(timeout), 2.0), 0.01))
        if not acquired:
            raise TimeoutError(f"ACP stdin write lock busy after {timeout}s")
        try:
            fd = self.proc.stdin.fileno()
            view = memoryview(raw_bytes)
            sent = 0
            while sent < len(raw_bytes):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"ACP stdin write timed out after {timeout}s")
                _, wlist, _ = select.select([], [fd], [], min(rem, 0.25))
                if not wlist:
                    if self.proc.poll() is not None:
                        raise BrokenPipeError("ACP process exited during stdin write")
                    continue
                try:
                    n = os.write(fd, view[sent:])
                except BlockingIOError:
                    continue
                if n <= 0:
                    raise BrokenPipeError("ACP stdin closed during write")
                sent += n
        finally:
            self._write_lock.release()

    def _read_stderr_loop(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        try:
            for line in _iter_pipe_lines_interruptible(self.proc.stderr, self._stop_readers):
                s = line.rstrip("\r\n")
                if s:
                    self._stderr_lines.append(s)
                    if len(self._stderr_lines) > 200:
                        del self._stderr_lines[:50]
        except OSError:
            pass

    def _read_stdout_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for raw in _iter_pipe_lines_interruptible(self.proc.stdout, self._stop_readers):
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                # Response to a client request
                if "id" in msg and "method" not in msg:
                    rid = msg.get("id")
                    with self._pending_lock:
                        q = self._pending.pop(rid, None) if isinstance(rid, int) else None
                    if q is not None:
                        q.put(msg)
                    continue
                # Server-to-client notification or request
                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if "id" in msg:
                    self._handle_server_request(msg["id"], method, params)
                else:
                    self._handle_notification(method, params)
        except OSError:
            pass
        finally:
            # Wake any pending RPC calls if stdout closed early
            with self._pending_lock:
                for q in self._pending.values():
                    q.put({"error": {"code": -32099, "message": "ACP server closed stdout unexpectedly"}})
                self._pending.clear()

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        upd_type = str(update.get("sessionUpdate") or update.get("type") or "")
        if upd_type == "agent_message_chunk":
            txt = _extract_acp_update_text(update)
            if txt:
                self._text_chunks.append(txt)
        elif upd_type == "agent_thought_chunk":
            txt = _extract_acp_update_text(update)
            if txt:
                self._thought_chunks.append(txt)
        elif upd_type in ("config_option_update", "config_options_update"):
            opts = update.get("configOptions")
            if isinstance(opts, list):
                self.config_options = opts
        self._updates.append({"type": "acp_update", "sessionUpdate": upd_type, "update": update})
        if self.on_update is not None:
            try:
                self.on_update({"type": "acp_update", "sessionUpdate": upd_type, "update": update})
            except Exception:
                pass

    def _handle_server_request(self, req_id: Any, method: str, params: dict[str, Any]) -> None:
        try:
            if method == "session/request_permission":
                options = params.get("options") if isinstance(params.get("options"), list) else []
                if self.readonly:
                    allow = _is_safe_readonly_permission(params)
                    if not allow:
                        self._denied_permissions.append(
                            {
                                "toolCall": params.get("toolCall"),
                                "reason": "readonly_consult_denied",
                            }
                        )
                else:
                    allow = True
                result = _choose_permission_option(options, allow=allow)
                self._send_json({"jsonrpc": "2.0", "id": req_id, "result": result})
                return

            if method == "fs/read_text_file":
                raw_path = str(params.get("path") or "").strip()
                if not raw_path:
                    raise ValueError("Missing path")
                target = Path(raw_path)
                if not target.is_absolute():
                    target = (self.workdir / target).resolve()
                else:
                    target = target.resolve()
                # Prevent path traversal outside workdir AND block reading daemon credentials/sockets/blind dirs!
                wd_real = self.workdir.resolve()
                t_real_str = os.path.realpath(str(target))
                if self.readonly and wd_real not in (target, *target.parents):
                    raise PermissionError(f"Read outside workdir denied: {target}")
                for d_block in self._deny_read_subpaths:
                    if t_real_str == d_block or t_real_str.startswith(d_block + "/"):
                        raise PermissionError(f"Read of protected path denied: {target}")
                # Refresh active daemon endpoints dynamically so long-lived pooled workers also block newly started daemons!
                live_dirs, live_socks, live_sidecars = _collect_daemon_endpoints()
                for ld_p in live_dirs:
                    ld_real = os.path.realpath(str(ld_p)).rstrip("/") or "/"
                    if t_real_str == ld_real or t_real_str.startswith(ld_real + "/"):
                        raise PermissionError(f"Read of protected path denied: {target}")
                live_literals = {os.path.realpath(str(p)) for p in (*live_socks, *live_sidecars)}
                if t_real_str in self._deny_read_literals or t_real_str in live_literals:
                    raise PermissionError(f"Read of daemon credential/endpoint denied: {target}")
                content = target.read_text(encoding="utf-8", errors="replace")
                line_start = params.get("line")
                limit = params.get("limit")
                if isinstance(line_start, int) or isinstance(limit, int):
                    all_lines = content.splitlines(keepends=True)
                    start_idx = max(int(line_start or 1) - 1, 0)
                    end_idx = start_idx + int(limit) if isinstance(limit, int) and limit > 0 else len(all_lines)
                    content = "".join(all_lines[start_idx:end_idx])
                self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"content": content}})
                return

            if method == "fs/write_text_file":
                if self.readonly:
                    self._denied_permissions.append({"method": method, "path": params.get("path"), "reason": "readonly_denied"})
                    self._send_json(
                        {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Write denied in read-only mode"}}
                    )
                    return
                raw_path = str(params.get("path") or "").strip()
                target = Path(raw_path)
                if not target.is_absolute():
                    target = (self.workdir / target).resolve()
                else:
                    target = target.resolve()
                wd_real = self.workdir.resolve()
                if wd_real not in (target, *target.parents):
                    self._send_json(
                        {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Write outside workdir denied"}}
                    )
                    return
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(params.get("content") or ""), encoding="utf-8")
                self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {}})
                return

            # Deny terminal/* and unknown write-capable methods in read-only mode
            self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not supported by client: {method}"},
                }
            )
        except Exception as exc:
            try:
                self._send_json(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}
                )
            except Exception:
                pass

    def call(self, method: str, params: dict[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        if self.proc is None:
            self.start()
        call_deadline = time.monotonic() + max(float(timeout), 0.01)
        with self._pending_lock:
            rid = self._next_id
            self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[rid] = q
        try:
            send_budget = min(max(call_deadline - time.monotonic(), 0.01), 15.0)
            self._send_json(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
                timeout=send_budget,
            )
        except BaseException:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise
        rem_wait = call_deadline - time.monotonic()
        if rem_wait <= 0:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise TimeoutError(f"ACP RPC `{method}` timed out after {timeout}s")
        try:
            resp = q.get(timeout=rem_wait)
        except queue.Empty as exc:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise TimeoutError(f"ACP RPC `{method}` timed out after {timeout}s") from exc
        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = err.get("code") if isinstance(err, dict) else -1
            raise RuntimeError(f"ACP RPC `{method}` failed ({code}): {msg}")
        res = resp.get("result")
        return res if isinstance(res, dict) else {"value": res}

    def notify(self, method: str, params: dict[str, Any], *, timeout: float = 1.0) -> None:
        if self.is_alive():
            try:
                self._send_json({"jsonrpc": "2.0", "method": method, "params": params}, timeout=timeout)
            except (OSError, TimeoutError):
                pass

    def initialize(self, *, timeout: float = 20.0) -> dict[str, Any]:
        caps: dict[str, Any] = {
            "fs": {"readTextFile": True, "writeTextFile": not self.readonly},
            "terminal": False,
        }
        res = self.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "harness-loop", "version": "2.0.0"},
                "clientCapabilities": caps,
            },
            timeout=timeout,
        )
        self.protocol_version = int(res.get("protocolVersion") or 1)
        self.agent_info = res.get("agentInfo") if isinstance(res.get("agentInfo"), dict) else {}
        self.agent_capabilities = res.get("agentCapabilities") if isinstance(res.get("agentCapabilities"), dict) else {}
        return res

    def open_session(
        self,
        *,
        session_id: str = "",
        readonly_modes: tuple[str, ...] = ("plan", "ask", "architect", "read-only", "readonly"),
        model: str = "",
        reasoning_effort: str = "",
        timeout: float = 30.0,
        deadline: float | None = None,
        on_session_opened: Callable[[str], None] | None = None,
    ) -> str:
        def _step_timeout(cap: float) -> float:
            if deadline is None:
                return min(timeout, cap)
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("ACP session setup exceeded total turn timeout")
            return min(rem, cap)

        res: dict[str, Any]
        if session_id:
            sess_caps = self.agent_capabilities.get("sessionCapabilities") if isinstance(self.agent_capabilities.get("sessionCapabilities"), dict) else {}
            if isinstance(sess_caps.get("resume"), dict) or sess_caps.get("resume") is True:
                res = self.call("session/resume", {"sessionId": session_id, "cwd": str(self.workdir), "mcpServers": []}, timeout=_step_timeout(timeout))
                self.session_id = str(res.get("sessionId") or session_id)
            elif self.agent_capabilities.get("loadSession"):
                res = self.call("session/load", {"sessionId": session_id, "cwd": str(self.workdir), "mcpServers": []}, timeout=_step_timeout(timeout))
                self.session_id = str(res.get("sessionId") or session_id)
            else:
                raise RuntimeError(f"ACP agent does not advertise session/resume or loadSession for session {session_id!r}")
        else:
            res = self.call("session/new", {"cwd": str(self.workdir), "mcpServers": []}, timeout=_step_timeout(timeout))
            self.session_id = str(res.get("sessionId") or "")
            if not self.session_id:
                raise RuntimeError("ACP session/new returned empty sessionId")

        # Immediately announce discovered session_id BEFORE set_mode / config option calls that could fail or time out!
        if on_session_opened is not None and self.session_id:
            try:
                on_session_opened(self.session_id)
            except Exception:
                pass

        modes_obj = res.get("modes") if isinstance(res.get("modes"), dict) else {}
        avail_modes = modes_obj.get("availableModes") if isinstance(modes_obj.get("availableModes"), list) else []
        self.session_modes = [m for m in avail_modes if isinstance(m, dict)]
        cfg_opts = res.get("configOptions") if isinstance(res.get("configOptions"), list) else []
        self.config_options = [c for c in cfg_opts if isinstance(c, dict)]

        if self.readonly and self.session_modes:
            for desired in readonly_modes:
                matched = next(
                    (
                        m for m in self.session_modes
                        if str(m.get("id") or "").strip().lower() == desired.lower()
                        or str(m.get("name") or "").strip().lower() == desired.lower()
                    ),
                    None,
                )
                if matched and matched.get("id"):
                    try:
                        self.call(
                            "session/set_mode",
                            {"sessionId": self.session_id, "modeId": str(matched["id"])},
                            timeout=_step_timeout(10.0),
                        )
                    except RuntimeError:
                        pass
                    break

        if model:
            self._apply_config_option("model", model, timeout=_step_timeout(10.0))
        if reasoning_effort:
            self._apply_config_option("thought_level", reasoning_effort, timeout=_step_timeout(10.0))
        return self.session_id

    def _apply_config_option(self, category: str, value: str, *, timeout: float = 10.0) -> None:
        opt = next(
            (
                c for c in self.config_options
                if str(c.get("category") or "").strip().lower() == category
                or str(c.get("id") or "").strip().lower() == category
            ),
            None,
        )
        if not opt or not opt.get("id"):
            raise ValueError(f"ACP agent does not expose config option `{category}` (requested {value!r})")
        self.call(
            "session/set_config_option",
            {"sessionId": self.session_id, "configId": str(opt["id"]), "value": value},
            timeout=timeout,
        )

    def prompt(self, prompt_text: str, *, timeout: float = 300.0) -> dict[str, Any]:
        self._text_chunks = []
        self._thought_chunks = []
        self._updates = []
        try:
            res = self.call(
                "session/prompt",
                {"sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                timeout=timeout,
            )
        except TimeoutError:
            self.cancel()
            raise
        reply_text = "".join(self._text_chunks).strip()
        if not reply_text and isinstance(res.get("text"), str):
            reply_text = res["text"].strip()
        stop_reason = str(res.get("stopReason") or "end_turn").strip()
        stop_norm = stop_reason.lower()
        ok = stop_norm in ACP_SUCCESS_STOP_REASONS
        out: dict[str, Any] = {
            "ok": ok,
            "session_id": self.session_id,
            "stop_reason": stop_reason,
            "reply": reply_text,
            "thought": "".join(self._thought_chunks).strip(),
            "denied_permissions": list(self._denied_permissions),
            "enforcement_mode": self.enforcement_mode,
            "agent_info": self.agent_info,
            "stderr_tail": "\n".join(self._stderr_lines[-20:]),
        }
        if not ok:
            out["error"] = f"acp_stop_reason:{stop_reason}"
        return out

    def cancel(self, *, timeout: float = 0.25) -> None:
        if self.session_id and self.is_alive():
            self.notify("session/cancel", {"sessionId": self.session_id}, timeout=timeout)

    def close(self, *, grace_sec: float = 1.2, total_budget_sec: float | None = None) -> None:
        self._closed = True
        close_dl = time.monotonic() + (
            max(float(total_budget_sec), 0.15)
            if total_budget_sec is not None
            else max(float(grace_sec) + 0.5, 0.4)
        )
        if self.proc is not None:
            proc = self.proc
            self.proc = None
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            pg_budget = max(close_dl - time.monotonic() - 0.15, 0.12)
            _terminate_process_group(
                proc,
                grace_sec=min(float(grace_sec), max(pg_budget - 0.1, 0.05)),
                pgid_hint=self._pgid,
                total_budget_sec=pg_budget,
            )
            # Wake select-based pipe reader threads immediately even if an external-PGID helper keeps pipes open!
            self._stop_readers.set()
            for th, stream in ((self._reader_thread, proc.stdout), (self._stderr_thread, proc.stderr)):
                if th is not None and th.is_alive() and th is not threading.current_thread():
                    th.join(timeout=max(min(close_dl - time.monotonic(), 0.2), 0.06))
                if stream is not None and (th is None or not th.is_alive()):
                    try:
                        stream.close()
                    except OSError:
                        pass


def probe_acp_handshake(
    argv: list[str],
    workdir: Path,
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Perform a zero-model-cost ACP v1 `initialize` handshake inside Seatbelt read-only sandbox and close immediately."""
    t0 = time.monotonic()
    client = ACPClient(
        argv,
        workdir,
        readonly=True,
        use_sandbox=sandbox_exec_available(),
        allow_cooperative_readonly=True,
    )
    try:
        client.start()
        init_res = client.initialize(timeout=timeout)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "protocol_version": client.protocol_version,
            "agent_info": client.agent_info,
            "agent_capabilities": client.agent_capabilities,
            "elapsed_ms": elapsed_ms,
            "raw": init_res,
        }
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "ok": False,
            "error": str(exc),
            "stderr_tail": "\n".join(client._stderr_lines[-10:]),
            "elapsed_ms": elapsed_ms,
        }
    finally:
        client.close()


def _parse_acpx_lines(lines: list[str], initial_sid: str = "") -> tuple[str, str, str, str, bool]:
    reply_parts: list[str] = []
    plain_parts: list[str] = []
    discovered_sid = ""
    stop_reason = ""
    err_detail = ""
    saw_json = False
    for raw_line in lines:
        s = raw_line.rstrip("\r").strip()
        if not s:
            continue
        if not s.startswith("{"):
            plain_parts.append(s)
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            err_detail = err_detail or "malformed_acpx_json_frame"
            continue
        saw_json = True
        if isinstance(obj, dict):
            sid_v = obj.get("sessionId") or obj.get("session_id")
            if isinstance(sid_v, str) and sid_v.strip():
                discovered_sid = sid_v.strip()
            sr = obj.get("stopReason") or obj.get("stop_reason")
            if isinstance(sr, str) and sr.strip():
                stop_reason = sr.strip()
            if obj.get("error"):
                err_detail = str(obj["error"])
            if isinstance(obj.get("text"), str):
                reply_parts.append(obj["text"])
            elif isinstance(obj.get("result"), str):
                reply_parts.append(obj["result"])
    final_reply = "\n".join(reply_parts).strip()
    if not final_reply and not saw_json:
        final_reply = "\n".join(plain_parts).strip()
    return final_reply, (discovered_sid or initial_sid), stop_reason, err_detail, saw_json


def run_acpx_turn(
    acpx_bin: str,
    agent_name: str,
    workdir: Path,
    prompt_text: str,
    *,
    readonly: bool = True,
    session_id: str = "",
    timeout: float = 300.0,
    allow_cooperative_readonly: bool = False,
    extra_deny_write_paths: list[Path] | None = None,
    extra_deny_read_paths: list[Path] | None = None,
    stream_to_stdout: bool = False,
) -> dict[str, Any]:
    """Delegate an ACP turn to optional external `acpx` CLI with signal-safe PGID cleanup and partial SID retention."""
    argv = [acpx_bin, agent_name]
    if session_id:
        argv.extend(["prompt", "-s", session_id, "--format", "json", prompt_text])
    else:
        argv.extend(["exec", "--format", "json", prompt_text])
    enforcement = "write"
    env = dict(os.environ)
    if readonly:
        argv, enforcement = wrap_readonly_sandbox_argv(
            argv,
            workdir,
            allow_cooperative_readonly=allow_cooperative_readonly,
            extra_deny_write_paths=extra_deny_write_paths,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        env = sanitize_readonly_env(env)

    stop_readers = threading.Event()
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    emitted_sid: list[str] = [session_id] if session_id else []

    def _emit_sid_once(sid_val: str) -> None:
        if stream_to_stdout and sid_val and sid_val not in emitted_sid:
            emitted_sid.append(sid_val)
            sys.stdout.write(_dumps_jsonl({"type": "acp_session", "session_id": sid_val}) + "\n")
            sys.stdout.flush()

    prev_sigterm = None
    prev_sigint = None
    can_sig = threading.current_thread() is threading.main_thread()
    interrupted_sig = 0
    if can_sig:
        # Pure flag handler (never raises inside subprocess.Popen!) so proc is ALWAYS bound and cleaned up!
        def _on_sig(signum: int, _frame: Any) -> None:
            nonlocal interrupted_sig
            if interrupted_sig == 0:
                interrupted_sig = signum

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sig)
        prev_sigint = signal.signal(signal.SIGINT, _on_sig)

    proc: subprocess.Popen[bytes] | None = None
    pgid = 0
    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None
    timed_out = False
    deadline = time.monotonic() + max(float(timeout), 0.1)
    try:
        if not interrupted_sig:
            proc = subprocess.Popen(
                argv,
                cwd=str(workdir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            pgid = int(proc.pid)

            def _read_out() -> None:
                assert proc is not None and proc.stdout is not None
                for line in _iter_pipe_lines_interruptible(proc.stdout, stop_readers):
                    stdout_lines.append(line)
                    s = line.strip()
                    if s.startswith("{"):
                        try:
                            obj = json.loads(s)
                            if isinstance(obj, dict):
                                sv = obj.get("sessionId") or obj.get("session_id")
                                if isinstance(sv, str) and sv.strip():
                                    _emit_sid_once(sv.strip())
                        except json.JSONDecodeError:
                            pass

            def _read_err() -> None:
                assert proc is not None and proc.stderr is not None
                for line in _iter_pipe_lines_interruptible(proc.stderr, stop_readers):
                    stderr_lines.append(line)

            th_out = threading.Thread(target=_read_out, daemon=True)
            th_err = threading.Thread(target=_read_err, daemon=True)
            th_out.start()
            t_out = th_out
            th_err.start()
            t_err = th_err

            while proc.poll() is None:
                if interrupted_sig:
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    break
                time.sleep(min(rem, 0.05))
    except KeyboardInterrupt:
        if interrupted_sig == 0:
            interrupted_sig = signal.SIGINT
    finally:
        if can_sig:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        if proc is not None:
            if proc.poll() is None or timed_out or interrupted_sig:
                # 0.75s TERM grace lets `acpx` forward cancellation & clean up its own child PGID before SIGKILL!
                _terminate_process_group(proc, grace_sec=0.75, pgid_hint=pgid, total_budget_sec=1.05)
                if t_out is not None and t_out.is_alive():
                    t_out.join(timeout=0.1)
                if t_err is not None and t_err.is_alive():
                    t_err.join(timeout=0.1)
            else:
                if t_out is not None and t_out.is_alive():
                    t_out.join(timeout=0.2)
                if t_err is not None and t_err.is_alive():
                    t_err.join(timeout=0.2)
                if (t_out is not None and t_out.is_alive()) or (t_err is not None and t_err.is_alive()) or _pgid_alive(pgid):
                    _terminate_process_group(proc, grace_sec=0.75, pgid_hint=pgid, total_budget_sec=1.05)
                    if t_out is not None and t_out.is_alive():
                        t_out.join(timeout=0.1)
                    if t_err is not None and t_err.is_alive():
                        t_err.join(timeout=0.1)
            stop_readers.set()
            for th, st in ((t_out, proc.stdout), (t_err, proc.stderr)):
                if th is not None and th.is_alive():
                    th.join(timeout=0.2)
                if st is not None and (th is None or not th.is_alive()):
                    try:
                        st.close()
                    except OSError:
                        pass
        if can_sig:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)

    final_reply, found_sid, stop_reason, err_detail, _ = _parse_acpx_lines(stdout_lines, initial_sid=session_id)
    if found_sid:
        _emit_sid_once(found_sid)
    stderr_s = "\n".join(stderr_lines).strip()
    if interrupted_sig:
        return {
            "ok": False,
            "returncode": 128 + interrupted_sig,
            "interrupted_signal": interrupted_sig,
            "session_id": found_sid,
            "stop_reason": "interrupted",
            "reply": final_reply,
            "stderr": stderr_s,
            "enforcement_mode": enforcement,
            "transport": "acpx",
            "error": f"acpx interrupted by signal {interrupted_sig}",
        }
    if timed_out:
        return {
            "ok": False,
            "returncode": 124,
            "timed_out": True,
            "session_id": found_sid,
            "stop_reason": "timeout",
            "reply": final_reply,
            "stderr": stderr_s,
            "enforcement_mode": enforcement,
            "transport": "acpx",
            "error": f"acpx timed out after {timeout}s",
        }
    stop_ok = (not stop_reason) or (stop_reason.lower() in ACP_SUCCESS_STOP_REASONS)
    ok = (proc.returncode == 0) and stop_ok and (not err_detail)
    out: dict[str, Any] = {
        "ok": ok,
        "returncode": proc.returncode,
        "session_id": found_sid,
        "stop_reason": stop_reason or ("end_turn" if ok else "error"),
        "reply": final_reply,
        "stderr": stderr_s,
        "enforcement_mode": enforcement,
        "transport": "acpx",
    }
    if not ok:
        out["error"] = err_detail or (f"acp_stop_reason:{stop_reason}" if not stop_ok else f"acpx_exit:{proc.returncode}")
    return out


class ACPPool:
    """Opt-in warm ACP worker pool STRICTLY restricted to explicit multi-turn session resume.

    Safety invariants:
    - NEVER shared across blind reviews (requires explicit `session_id` key).
    - NEVER shared across concurrent jobs (single active lease per exact full config key).
    - Strict per-lease authorization & config-key parity (argv, modes, model, effort, sandbox, deny paths).
    - Strict idle TTL + closed gate + process-group PID reclamation on eviction or pool shutdown.
    """

    def __init__(self, *, idle_ttl_sec: float = 180.0, max_workers: int = 4) -> None:
        self.idle_ttl_sec = max(float(idle_ttl_sec), 5.0)
        self.max_workers = max(int(max_workers), 1)
        self._lock = threading.Lock()
        self._closed = False
        self._entries: dict[tuple[Any, ...], dict[str, Any]] = {}

    def reap_expired(self) -> int:
        now = time.monotonic()
        reaped = 0
        to_close: list[ACPClient] = []
        with self._lock:
            for key, entry in list(self._entries.items()):
                if entry["leased"]:
                    continue
                client: ACPClient = entry["client"]
                if (not client.is_alive()) or (now - entry["last_used"] > self.idle_ttl_sec):
                    to_close.append(client)
                    self._entries.pop(key, None)
                    reaped += 1
        for c in to_close:
            c.close()
        return reaped

    def run_pooled_turn(
        self,
        *,
        harness: str,
        argv: list[str],
        workdir: Path,
        session_id: str,
        prompt_text: str,
        readonly: bool = True,
        readonly_modes: tuple[str, ...] = ("plan", "ask", "architect", "read-only", "readonly"),
        model: str = "",
        reasoning_effort: str = "",
        timeout: float = 300.0,
        allow_cooperative_readonly: bool = False,
        extra_deny_write_paths: list[Path] | None = None,
    ) -> dict[str, Any]:
        if not session_id:
            raise ValueError("ACPPool requires an explicit non-empty `session_id` (never shared for blind calls)")
        # Enforce read-only sandbox authorization BEFORE checking any warm worker!
        if readonly and (not sandbox_exec_available()) and (not allow_cooperative_readonly):
            raise RuntimeError(
                "Pooled read-only ACP turn requires OS sandbox (`/usr/bin/sandbox-exec`) unless "
                "`--allow-cooperative-readonly` is explicitly passed on THIS request."
            )
        self.reap_expired()
        wd_real = os.path.realpath(str(workdir))
        deny_norm = tuple(sorted(os.path.realpath(str(p)) for p in (extra_deny_write_paths or ())))
        key = (
            harness,
            wd_real,
            session_id,
            bool(readonly),
            tuple(argv),
            tuple(readonly_modes),
            str(model or ""),
            str(reasoning_effort or ""),
            deny_norm,
            bool(sandbox_exec_available()),
        )
        client: ACPClient | None = None
        reused = False
        evicted_client: ACPClient | None = None
        with self._lock:
            if self._closed:
                raise RuntimeError("ACPPool is shutting down; refusing new turn")
            existing = self._entries.get(key)
            if existing is not None:
                if existing["leased"]:
                    raise RuntimeError(f"Pooled ACP session {session_id!r} for {harness} is currently leased")
                if existing["client"].is_alive():
                    existing["leased"] = True
                    client = existing["client"]
                    reused = True
                else:
                    evicted_client = existing["client"]
                    self._entries.pop(key, None)
            if client is None:
                if len(self._entries) >= self.max_workers:
                    unleased = [(k, e) for k, e in self._entries.items() if not e["leased"]]
                    if not unleased:
                        raise RuntimeError("ACPPool capacity exhausted by active leases")
                    ev_k, ev_e = min(unleased, key=lambda kv: kv[1]["last_used"])
                    self._entries.pop(ev_k, None)
                    evicted_client = ev_e["client"]
                client = ACPClient(
                    argv,
                    Path(wd_real),
                    readonly=readonly,
                    allow_cooperative_readonly=allow_cooperative_readonly,
                    extra_deny_write_paths=[Path(p) for p in deny_norm],
                )
                self._entries[key] = {"client": client, "leased": True, "last_used": time.monotonic()}

        if evicted_client is not None:
            evicted_client.close()

        deadline = time.monotonic() + max(float(timeout), 1.0)

        def _rem(cap: float | None = None) -> float:
            r = deadline - time.monotonic()
            if r <= 0:
                raise TimeoutError(f"ACP pooled turn exceeded total timeout of {timeout}s")
            return min(r, cap) if cap is not None else r

        try:
            if not reused:
                client.start()
                client.initialize(timeout=_rem(20.0))
                client.open_session(
                    session_id=session_id,
                    readonly_modes=readonly_modes,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    timeout=_rem(30.0),
                    deadline=deadline,
                )
            res = client.prompt(prompt_text, timeout=_rem())
            res["pool_reused"] = reused
            return res
        except Exception as exc:
            # Preserve any newly opened session ID so callers still record consult provenance on timeout/error!
            opened_sid = client.session_id
            with self._lock:
                self._entries.pop(key, None)
            client.close(grace_sec=0.35, total_budget_sec=0.6)
            return {
                "ok": False,
                "session_id": opened_sid or session_id,
                "error": str(exc),
                "pool_reused": reused,
            }
        except BaseException:
            with self._lock:
                self._entries.pop(key, None)
            client.close(grace_sec=0.35, total_budget_sec=0.6)
            raise
        finally:
            should_close = False
            with self._lock:
                ent = self._entries.get(key)
                if ent is not None and ent["client"] is client:
                    if self._closed:
                        self._entries.pop(key, None)
                        should_close = True
                    else:
                        ent["leased"] = False
                        ent["last_used"] = time.monotonic()
            if should_close:
                client.close()

    def status(self) -> dict[str, Any]:
        self.reap_expired()
        with self._lock:
            workers = [
                {
                    "harness": k[0],
                    "workdir": k[1],
                    "session_id": k[2],
                    "readonly": k[3],
                    "leased": e["leased"],
                    "alive": e["client"].is_alive(),
                    "idle_sec": round(time.monotonic() - e["last_used"], 1),
                }
                for k, e in self._entries.items()
            ]
        return {"max_workers": self.max_workers, "idle_ttl_sec": self.idle_ttl_sec, "closed": self._closed, "workers": workers}

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            clients = [e["client"] for e in self._entries.values()]
            self._entries.clear()
        for c in clients:
            c.close()


def run_acp_turn(
    argv: list[str],
    workdir: Path,
    prompt_text: str,
    *,
    readonly: bool = True,
    session_id: str = "",
    readonly_modes: tuple[str, ...] = ("plan", "ask", "architect", "read-only", "readonly"),
    model: str = "",
    reasoning_effort: str = "",
    timeout: float = 300.0,
    allow_cooperative_readonly: bool = False,
    extra_deny_write_paths: list[Path] | None = None,
    extra_deny_read_paths: list[Path] | None = None,
    stream_to_stdout: bool = False,
) -> dict[str, Any]:
    """Run a single ACP v1 turn cleanly with deadlock-free SIGTERM/SIGINT graceful `session/cancel`."""
    def _emit(ev: dict[str, Any]) -> None:
        if stream_to_stdout:
            sys.stdout.write(_dumps_jsonl(ev) + "\n")
            sys.stdout.flush()

    client = ACPClient(
        argv,
        workdir,
        readonly=readonly,
        allow_cooperative_readonly=allow_cooperative_readonly,
        extra_deny_write_paths=extra_deny_write_paths,
        extra_deny_read_paths=extra_deny_read_paths,
        on_update=_emit if stream_to_stdout else None,
    )
    prev_sigterm = None
    prev_sigint = None
    can_sig = threading.current_thread() is threading.main_thread()
    if can_sig:
        # NEVER acquire locks or perform I/O inside signal handler (prevents self-deadlock on `_write_lock`!);
        # raise KeyboardInterrupt so `with _write_lock` unwinds cleanly before `cancel()`/`close()` run!
        def _on_sig(signum: int, _frame: Any) -> None:
            raise KeyboardInterrupt(f"signal {signum}")

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sig)
        prev_sigint = signal.signal(signal.SIGINT, _on_sig)

    interrupted = False
    deadline = time.monotonic() + max(float(timeout), 1.0)

    def _rem_turn(cap: float | None = None) -> float:
        r = deadline - time.monotonic()
        if r <= 0:
            raise TimeoutError(f"ACP turn exceeded total timeout of {timeout}s")
        return min(r, cap) if cap is not None else r

    def _on_sid_opened(opened_sid: str) -> None:
        if stream_to_stdout:
            _emit({"type": "acp_session", "session_id": opened_sid, "agent_info": client.agent_info})

    try:
        client.start()
        client.initialize(timeout=_rem_turn(25.0))
        client.open_session(
            session_id=session_id,
            readonly_modes=readonly_modes,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=_rem_turn(30.0),
            deadline=deadline,
            on_session_opened=_on_sid_opened,
        )
        res = client.prompt(prompt_text, timeout=_rem_turn())
        if stream_to_stdout:
            _emit(
                {
                    "type": "acp_result",
                    "ok": bool(res.get("ok")),
                    "session_id": res["session_id"],
                    "stop_reason": res["stop_reason"],
                    "text": res["reply"],
                    "enforcement_mode": res["enforcement_mode"],
                    "error": res.get("error") or "",
                }
            )
        return res
    except KeyboardInterrupt:
        interrupted = True
        # Mask further SIGTERM/SIGINT during strictly bounded PGID teardown (<0.7s total, well within outer 2s wrapper kill!)
        if can_sig:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            client.cancel(timeout=0.12)
        except Exception:
            pass
        raise
    finally:
        if can_sig:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        client.close(
            grace_sec=0.3 if interrupted else 0.35,
            total_budget_sec=0.55 if interrupted else 0.65,
        )
        if can_sig:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="ACP v1 stdio bridge CLI for harness-loop")
    parser.add_argument("--workdir", default=".")
    parser.add_argument("--deny-write-path", action="append", default=[], help="Extra paths to protect read-only in Seatbelt")
    parser.add_argument("--deny-read-path", action="append", default=[], help="Extra paths to deny reading in Seatbelt & ACP")
    parser.add_argument("--prompt", default="")
    parser.add_argument("--prompt-file", default="")
    parser.add_argument("--session-id", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--reasoning-effort", default="")
    parser.add_argument("--readonly", action="store_true")
    parser.add_argument("--allow-cooperative-readonly", action="store_true")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--probe-only", action="store_true")
    parser.add_argument("--stream-jsonl", action="store_true")
    parser.add_argument("--acpx-agent", default="")
    parser.add_argument("--acpx-bin", default="")
    parser.add_argument("--cmd-json", default="", help="JSON array of ACP server argv")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="ACP server argv after `--`")
    args = parser.parse_args()

    workdir = Path(args.workdir).resolve()
    extra_deny = [Path(p).resolve() for p in (args.deny_write_path or []) if str(p).strip()]
    extra_deny_read = [Path(p).resolve() for p in (args.deny_read_path or []) if str(p).strip()]
    if args.cmd_json:
        argv = json.loads(args.cmd_json)
        if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
            raise ValueError("--cmd-json must be a JSON array of strings")
    else:
        argv = list(args.cmd)
        if argv and argv[0] == "--":
            argv = argv[1:]

    if args.probe_only:
        if not argv:
            raise ValueError("Provide ACP server argv via --cmd-json or after `--`")
        res = probe_acp_handshake(argv, workdir, timeout=min(args.timeout, 15.0))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else args.prompt
    if args.acpx_agent:
        acpx_raw = (args.acpx_bin or "").strip() or (shutil.which("acpx") or "")
        acpx_bin = os.path.abspath(acpx_raw) if acpx_raw else ""
        if acpx_bin and os.path.isfile(acpx_bin) and os.access(acpx_bin, os.X_OK):
            if args.model or args.reasoning_effort:
                raise ValueError("`acpx` transport does not support --model or --reasoning-effort overrides; use `--transport acp` or `--transport native_cli`")
            res = run_acpx_turn(
                acpx_bin,
                args.acpx_agent,
                workdir,
                prompt_text,
                readonly=bool(args.readonly),
                session_id=args.session_id,
                timeout=args.timeout,
                allow_cooperative_readonly=bool(args.allow_cooperative_readonly),
                extra_deny_write_paths=extra_deny,
                extra_deny_read_paths=extra_deny_read,
                stream_to_stdout=bool(args.stream_jsonl),
            )
            if args.stream_jsonl:
                print(
                    _dumps_jsonl(
                        {
                            "type": "acp_result",
                            "ok": bool(res.get("ok")),
                            "session_id": res["session_id"],
                            "stop_reason": res.get("stop_reason", ""),
                            "text": res["reply"],
                            "error": res.get("error", ""),
                        }
                    )
                )
            else:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            if res.get("interrupted_signal"):
                return 128 + int(res["interrupted_signal"])
            return 0 if res.get("ok") else 1
        if not argv:
            print(_dumps_jsonl({"ok": False, "error": "acpx not installed and no ACP server argv provided"}), file=sys.stderr)
            return 1

    if not argv:
        raise ValueError("Provide ACP server argv via --cmd-json or after `--`")
    res = run_acp_turn(
        argv,
        workdir,
        prompt_text,
        readonly=bool(args.readonly),
        session_id=args.session_id,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        timeout=args.timeout,
        allow_cooperative_readonly=bool(args.allow_cooperative_readonly),
        extra_deny_write_paths=extra_deny,
        extra_deny_read_paths=extra_deny_read,
        stream_to_stdout=bool(args.stream_jsonl),
    )
    if not args.stream_jsonl:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    try:
        sys.exit(_cli_main())
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
