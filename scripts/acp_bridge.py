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
import json
import os
import platform
import queue
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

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


def build_readonly_sbpl_profile(
    workdir: Path,
    *,
    extra_deny_write_paths: list[Path] | None = None,
) -> str:
    """Build a macOS Seatbelt (SBPL) profile denying all writes to target repo/workdir & sensitive dirs.

    Allows default reads, process execution, temp dirs, user auth/config caches outside the repo,
    and outbound network access so LLM CLIs can reach their remote API endpoints while being
    kernel-blocked from modifying any file inside the audited repo/workdir.
    """
    deny_paths: list[str] = []
    seen: set[str] = set()

    def _add_path(p: Path) -> None:
        for cand in (str(p), os.path.realpath(str(p))):
            c = cand.rstrip("/") or "/"
            if c not in seen:
                seen.add(c)
                deny_paths.append(c)

    _add_path(workdir)
    # Also locate enclosing git repo root if workdir is a subdirectory
    cur = workdir.resolve()
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            _add_path(parent)
            # If `.git` is a worktree pointer file, also protect git common dir!
            git_entry = parent / ".git"
            if git_entry.is_file():
                try:
                    txt = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                    if txt.startswith("gitdir:"):
                        gd = Path(txt.split(":", 1)[1].strip())
                        if not gd.is_absolute():
                            gd = (parent / gd).resolve()
                        _add_path(gd)
                        cm = gd / "commondir"
                        if cm.exists():
                            cd = Path(cm.read_text(encoding="utf-8").strip())
                            if not cd.is_absolute():
                                cd = (gd / cd).resolve()
                            _add_path(cd)
                except OSError:
                    pass
            break

    home = Path.home()
    for sensitive in (home / ".ssh", home / ".aws", home / ".gnupg"):
        if sensitive.exists():
            _add_path(sensitive)
    for ep in extra_deny_write_paths or ():
        _add_path(ep)

    lines = [
        "(version 1)",
        "(allow default)",
    ]
    for dp in deny_paths:
        esc = _sbpl_escape(dp)
        lines.append(f'(deny file-write* (subpath "{esc}"))')
    return "\n".join(lines) + "\n"


def sandbox_exec_available() -> bool:
    return platform.system() == "Darwin" and Path(SANDBOX_EXEC_BIN).exists()


def wrap_readonly_sandbox_argv(
    argv: list[str],
    workdir: Path,
    *,
    allow_cooperative_readonly: bool = False,
    extra_deny_write_paths: list[Path] | None = None,
) -> tuple[list[str], str]:
    """Wrap `argv` in macOS `/usr/bin/sandbox-exec` SBPL read-only protection.

    Returns `(wrapped_argv, enforcement_mode)`.
    On platforms without `/usr/bin/sandbox-exec`, fails closed unless `allow_cooperative_readonly=True`.
    """
    if sandbox_exec_available():
        profile = build_readonly_sbpl_profile(workdir, extra_deny_write_paths=extra_deny_write_paths)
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


def _terminate_process_group(proc: subprocess.Popen[Any], grace_sec: float = 2.0) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = 0
    try:
        if pgid > 0:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass
    deadline = time.monotonic() + max(grace_sec, 0.1)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        if pgid > 0:
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        pass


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
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.raw_argv = list(argv)
        self.workdir = Path(workdir).resolve()
        self.readonly = bool(readonly)
        self.on_update = on_update
        self.enforcement_mode = "write"

        if self.readonly and use_sandbox:
            self.argv, self.enforcement_mode = wrap_readonly_sandbox_argv(
                self.raw_argv,
                self.workdir,
                allow_cooperative_readonly=allow_cooperative_readonly,
            )
            self.env = sanitize_readonly_env(env)
        else:
            self.argv = list(self.raw_argv)
            self.env = dict(os.environ if env is None else env)
            if self.readonly:
                self.env = sanitize_readonly_env(self.env)
                self.enforcement_mode = "acp_permission_only"

        self.proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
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
        self.proc = subprocess.Popen(
            self.argv,
            cwd=str(self.workdir),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        self._reader_thread = threading.Thread(target=self._read_stdout_loop, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr_loop, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and not self._closed

    def _send_json(self, obj: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("ACP process stdin unavailable")
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def _read_stderr_loop(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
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
            for raw in self.proc.stdout:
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
                # Prevent path traversal outside workdir in read-only mode
                wd_real = self.workdir.resolve()
                if self.readonly and wd_real not in (target, *target.parents):
                    raise PermissionError(f"Read outside workdir denied: {target}")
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
        with self._pending_lock:
            rid = self._next_id
            self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[rid] = q
        self._send_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            resp = q.get(timeout=timeout)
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

    def notify(self, method: str, params: dict[str, Any]) -> None:
        if self.is_alive():
            try:
                self._send_json({"jsonrpc": "2.0", "method": method, "params": params})
            except OSError:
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
    ) -> str:
        res: dict[str, Any]
        if session_id:
            sess_caps = self.agent_capabilities.get("sessionCapabilities") if isinstance(self.agent_capabilities.get("sessionCapabilities"), dict) else {}
            if isinstance(sess_caps.get("resume"), dict) or sess_caps.get("resume") is True:
                res = self.call("session/resume", {"sessionId": session_id, "cwd": str(self.workdir), "mcpServers": []}, timeout=timeout)
                self.session_id = str(res.get("sessionId") or session_id)
            elif self.agent_capabilities.get("loadSession"):
                res = self.call("session/load", {"sessionId": session_id, "cwd": str(self.workdir), "mcpServers": []}, timeout=timeout)
                self.session_id = str(res.get("sessionId") or session_id)
            else:
                raise RuntimeError(f"ACP agent does not advertise session/resume or loadSession for session {session_id!r}")
        else:
            res = self.call("session/new", {"cwd": str(self.workdir), "mcpServers": []}, timeout=timeout)
            self.session_id = str(res.get("sessionId") or "")
            if not self.session_id:
                raise RuntimeError("ACP session/new returned empty sessionId")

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
                            timeout=10.0,
                        )
                    except RuntimeError:
                        pass
                    break

        if model:
            self._apply_config_option("model", model)
        if reasoning_effort:
            self._apply_config_option("thought_level", reasoning_effort)
        return self.session_id

    def _apply_config_option(self, category: str, value: str) -> None:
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
            timeout=10.0,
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
        return {
            "ok": True,
            "session_id": self.session_id,
            "stop_reason": str(res.get("stopReason") or "end_turn"),
            "reply": reply_text,
            "thought": "".join(self._thought_chunks).strip(),
            "denied_permissions": list(self._denied_permissions),
            "enforcement_mode": self.enforcement_mode,
            "agent_info": self.agent_info,
            "stderr_tail": "\n".join(self._stderr_lines[-20:]),
        }

    def cancel(self) -> None:
        if self.session_id and self.is_alive():
            self.notify("session/cancel", {"sessionId": self.session_id})

    def close(self) -> None:
        self._closed = True
        if self.proc is not None:
            proc = self.proc
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            _terminate_process_group(proc, grace_sec=1.5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self.proc = None


def probe_acp_handshake(
    argv: list[str],
    workdir: Path,
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Perform a zero-model-cost ACP v1 `initialize` handshake and close immediately."""
    t0 = time.monotonic()
    client = ACPClient(argv, workdir, readonly=True, use_sandbox=False)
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
) -> dict[str, Any]:
    """Delegate an ACP turn to optional external `acpx` CLI when installed."""
    argv = [acpx_bin, agent_name]
    if session_id:
        argv.extend(["prompt", "-s", session_id, "--format", "json", prompt_text])
    else:
        argv.extend(["exec", "--format", "json", prompt_text])
    enforcement = "write"
    env = dict(os.environ)
    if readonly:
        argv, enforcement = wrap_readonly_sandbox_argv(
            argv, workdir, allow_cooperative_readonly=allow_cooperative_readonly
        )
        env = sanitize_readonly_env(env)
    proc = subprocess.run(
        argv,
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    reply_parts: list[str] = []
    found_sid = session_id
    for line in (proc.stdout or "").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            reply_parts.append(s)
            continue
        if isinstance(obj, dict):
            if obj.get("sessionId") and not found_sid:
                found_sid = str(obj["sessionId"])
            if isinstance(obj.get("text"), str):
                reply_parts.append(obj["text"])
            elif isinstance(obj.get("result"), str):
                reply_parts.append(obj["result"])
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "session_id": found_sid,
        "reply": "\n".join(reply_parts).strip() or (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "enforcement_mode": enforcement,
        "transport": "acpx",
    }


class ACPPool:
    """Opt-in warm ACP worker pool STRICTLY restricted to explicit multi-turn session resume.

    Safety invariants:
    - NEVER shared across blind reviews (requires explicit `session_id` key).
    - NEVER shared across concurrent write jobs (single active lease per `(harness, workdir, session_id)`).
    - Strict idle TTL + process-group PID reclamation on eviction or pool shutdown.
    """

    def __init__(self, *, idle_ttl_sec: float = 180.0, max_workers: int = 4) -> None:
        self.idle_ttl_sec = max(float(idle_ttl_sec), 5.0)
        self.max_workers = max(int(max_workers), 1)
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str, bool], dict[str, Any]] = {}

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
    ) -> dict[str, Any]:
        if not session_id:
            raise ValueError("ACPPool requires an explicit non-empty `session_id` (never shared for blind calls)")
        self.reap_expired()
        wd_real = os.path.realpath(str(workdir))
        key = (harness, wd_real, session_id, bool(readonly))
        client: ACPClient | None = None
        reused = False
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                if existing["leased"]:
                    raise RuntimeError(f"Pooled ACP session {session_id!r} for {harness} is currently leased")
                if existing["client"].is_alive():
                    existing["leased"] = True
                    client = existing["client"]
                    reused = True
                else:
                    old = existing["client"]
                    self._entries.pop(key, None)
                    old.close()
            if client is None:
                if len(self._entries) >= self.max_workers:
                    # Evict oldest unleased entry
                    unleased = [(k, e) for k, e in self._entries.items() if not e["leased"]]
                    if not unleased:
                        raise RuntimeError("ACPPool capacity exhausted by active leases")
                    ev_k, ev_e = min(unleased, key=lambda kv: kv[1]["last_used"])
                    self._entries.pop(ev_k, None)
                    ev_e["client"].close()
                client = ACPClient(
                    argv,
                    Path(wd_real),
                    readonly=readonly,
                    allow_cooperative_readonly=allow_cooperative_readonly,
                )
                self._entries[key] = {"client": client, "leased": True, "last_used": time.monotonic()}

        try:
            if not reused:
                client.start()
                client.initialize(timeout=min(timeout, 20.0))
                client.open_session(
                    session_id=session_id,
                    readonly_modes=readonly_modes,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    timeout=min(timeout, 30.0),
                )
            res = client.prompt(prompt_text, timeout=timeout)
            res["pool_reused"] = reused
            return res
        except BaseException:
            # Never keep a broken/cancelled client in pool
            with self._lock:
                self._entries.pop(key, None)
            client.close()
            raise
        finally:
            with self._lock:
                ent = self._entries.get(key)
                if ent is not None and ent["client"] is client:
                    ent["leased"] = False
                    ent["last_used"] = time.monotonic()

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
        return {"max_workers": self.max_workers, "idle_ttl_sec": self.idle_ttl_sec, "workers": workers}

    def close_all(self) -> None:
        with self._lock:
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
    stream_to_stdout: bool = False,
) -> dict[str, Any]:
    """Run a single ACP v1 turn cleanly with SIGTERM/SIGINT graceful `session/cancel`."""
    def _emit(ev: dict[str, Any]) -> None:
        if stream_to_stdout:
            sys.stdout.write(json.dumps(ev, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    client = ACPClient(
        argv,
        workdir,
        readonly=readonly,
        allow_cooperative_readonly=allow_cooperative_readonly,
        on_update=_emit if stream_to_stdout else None,
    )
    prev_sigterm = None
    prev_sigint = None
    can_sig = threading.current_thread() is threading.main_thread()
    if can_sig:
        def _on_sig(signum: int, _frame: Any) -> None:
            client.cancel()
            client.close()
            raise KeyboardInterrupt(f"signal {signum}")

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sig)
        prev_sigint = signal.signal(signal.SIGINT, _on_sig)

    try:
        client.start()
        client.initialize(timeout=min(timeout, 25.0))
        sid = client.open_session(
            session_id=session_id,
            readonly_modes=readonly_modes,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=min(timeout, 30.0),
        )
        if stream_to_stdout:
            _emit({"type": "acp_session", "session_id": sid, "agent_info": client.agent_info})
        res = client.prompt(prompt_text, timeout=timeout)
        if stream_to_stdout:
            _emit(
                {
                    "type": "acp_result",
                    "session_id": res["session_id"],
                    "stop_reason": res["stop_reason"],
                    "text": res["reply"],
                    "enforcement_mode": res["enforcement_mode"],
                }
            )
        return res
    finally:
        client.close()
        if can_sig:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="ACP v1 stdio bridge CLI for harness-loop")
    parser.add_argument("--workdir", default=".")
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
    parser.add_argument("--cmd-json", default="", help="JSON array of ACP server argv")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="ACP server argv after `--`")
    args = parser.parse_args()

    workdir = Path(args.workdir).resolve()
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
        acpx_bin = shutil.which("acpx")
        if acpx_bin:
            res = run_acpx_turn(
                acpx_bin,
                args.acpx_agent,
                workdir,
                prompt_text,
                readonly=bool(args.readonly),
                session_id=args.session_id,
                timeout=args.timeout,
                allow_cooperative_readonly=bool(args.allow_cooperative_readonly),
            )
            if args.stream_jsonl:
                print(json.dumps({"type": "acp_result", "session_id": res["session_id"], "text": res["reply"]}, ensure_ascii=False))
            else:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        # Transparent fallback to stdlib ACP when `acpx` is not installed
        if not argv:
            print(json.dumps({"ok": False, "error": "acpx not installed and no ACP server argv provided"}, ensure_ascii=False), file=sys.stderr)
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
