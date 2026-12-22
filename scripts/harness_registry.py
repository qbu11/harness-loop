#!/usr/bin/env python3
"""Extensible multi-harness registry, built-in zero-dep ACP client, env sanitizer,
capability prober, and failure cooldown manager for harness-loop v2.

Pure Python 3.9+ standard library (zero external dependencies).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import errno
import glob
import json
import math
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn, Optional, TextIO

from _common import atomic_write_text, read_json_dict_checked
from workspace_ops import inline_own_diffs, require_work_branch

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]


SKILL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AGENTS_JSON = SKILL_ROOT / "agents.json"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "harness-loop" / "registry.json"

VALID_KINDS: tuple[str, ...] = ("codex", "claude", "agy", "zcode", "openclaw", "acp")
VALID_EFFORTS: tuple[str, ...] = ("", "none", "low", "medium", "high", "xhigh", "max")
MEMBER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")
AGENT_REQUIRED_KEYS: frozenset[str] = frozenset({"id", "short", "name", "kind", "find"})
AGENT_ALLOWED_KEYS: frozenset[str] = AGENT_REQUIRED_KEYS | frozenset({"paths", "args", "login", "tested"})

HOST_SESSION_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX",
)
AUTH_ERROR_RE = re.compile(
    r"login|sign.?in|登录|authenticat|unauthori[sz]ed|api.?key|not logged in|token expired", re.I
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CMD_SPECIAL_RE = re.compile(r"[\r\n&|<>^%]")

DEFAULT_TIMEOUT_MINUTES = 60.0
DEFAULT_RETRY_COOLDOWN_SEC = 300.0
DEFAULT_HEARTBEAT_SEC = 60.0
MAX_CLI_PROMPT_BYTES = 20000 if os.name == "nt" else 100000
PROBE_PROMPT = (
    "Create a file named probe.txt in the current directory with exact content 'ok', "
    "then reply with only: OK"
)

_MUTATING_TOOL_KINDS = frozenset({"edit", "write", "delete", "remove", "move", "rename", "patch", "apply_patch", "create"})
_EXEC_TOOL_KINDS = frozenset({"execute", "bash", "shell", "command", "terminal", "run"})
_READONLY_BLOCKED_CMD_RE = re.compile(
    r"(?:"
    r"(?:^|[;&|]\s*)(?:/(?:usr/)?bin/)?(?:rm|mv|cp|touch|mkdir|rmdir|chmod|chown|truncate|dd|install|ln)\b"
    r"|\bgit\s+(?:add|commit|push|reset|checkout|switch|clean|apply|am|rebase|merge|cherry-pick|revert|stash|rm|mv|tag|branch\s+-[dDmMf]|config\s+(?!--(?:get|list)))"
    r"|\bsed\s+(?:-[A-Za-z]*i|--in-place)\b"
    r"|\bperl\s+-[A-Za-z]*i\b"
    r"|\btee\b"
    r"|(?:^|[^0-9&])>{1,2}\s*(?!/dev/null\b)"
    r"|(?:^|\s)(?:--update-snapshots|-u|--snapshot-update|--fix|--write)(?=\s|$)"
    r"|\b(?:pip3?|uv|npm|pnpm|yarn|brew)\s+(?:install|uninstall|add|remove|upgrade|update)\b"
    r"|\bcargo\s+fmt\b(?!.*--check)"
    r")",
    re.I,
)
_ACP_OPTION_KEYS = {"mode": ("mode",), "model": ("model",), "effort": ("thought_level", "effort", "reasoning_effort")}


class RegistryError(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code
        self.session = ""  # set when the member's conversation exists although the call failed


# ---------- Paths, Locking & Atomic Persistence ----------


def config_path() -> Path:
    override = (os.environ.get("HARNESS_LOOP_CONFIG") or "").strip()
    return Path(override).expanduser() if override else (Path.home() / ".config" / "harness-loop" / "registry.json")


def state_path() -> Path:
    return config_path().parent / "state.json"


def lock_path() -> Path:
    return config_path().parent / ".registry.lock"


@contextlib.contextmanager
def registry_lock() -> Iterator[None]:
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b" ")
                lock_file.flush()
            lock_file.seek(0)
            deadline = time.time() + 30.0
            while True:
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise
                    time.sleep(0.05)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                with contextlib.suppress(OSError):
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


def write_json_atomic(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", fsync=True)


def _require(cond: bool, message: str, code: int = 1) -> None:
    if not cond:
        raise RegistryError(message, code)


def _check_cancelled(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RegistryError("Cancelled by user", 2)


def _is_nonempty_str_list(val: Any, *, require_items: bool = False) -> bool:
    return isinstance(val, list) and (bool(val) or not require_items) and all(isinstance(x, str) and x for x in val)


def load_agents_catalog(path: Optional[Path] = None) -> list[dict[str, Any]]:
    target = path or DEFAULT_AGENTS_JSON
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegistryError(f"Failed to load agents catalog ({target}): {exc}", 1)
    _require(isinstance(raw, list), "agents.json root must be a JSON array")
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        spec = validate_agent_spec(item, idx)
        _require(spec["id"] not in seen, f"Duplicate agent id in agents.json: {spec['id']}")
        seen.add(spec["id"])
        specs.append(spec)
    return specs


def validate_agent_spec(spec: Any, index: int = 0) -> dict[str, Any]:
    _require(isinstance(spec, dict), f"agents.json item #{index + 1} must be an object")
    missing = AGENT_REQUIRED_KEYS - set(spec)
    _require(not missing, f"agents.json item #{index + 1} missing required keys: {', '.join(sorted(missing))}")
    unknown = set(spec) - AGENT_ALLOWED_KEYS
    _require(not unknown, f"agents.json item {spec.get('id')} has unknown keys: {', '.join(sorted(unknown))}")
    _require(isinstance(spec["id"], str) and bool(AGENT_ID_RE.fullmatch(spec["id"])), f"Invalid agent id: {spec.get('id')!r}")
    _require(spec["kind"] in VALID_KINDS, f"Invalid kind for {spec['id']}: {spec['kind']!r}")
    for key in ("short", "name"):
        _require(isinstance(spec[key], str) and bool(spec[key].strip()), f"Agent {spec['id']} field {key} must be non-empty string")
    _require(_is_nonempty_str_list(spec["find"], require_items=True), f"Agent {spec['id']} field find must be non-empty list[str]")
    for key in ("paths", "args", "login"):
        _require(key not in spec or _is_nonempty_str_list(spec[key]), f"Agent {spec['id']} field {key} must be list[str]")
    return dict(spec)


def validate_registry(raw: Any) -> dict[str, Any]:
    _require(isinstance(raw, dict), "Registry config must be a JSON object")
    members, tested, scenes = raw.get("members"), raw.get("tested"), raw.get("scenes")
    _require(
        isinstance(members, dict) and isinstance(tested, dict) and isinstance(scenes, dict),
        "Registry config missing members / tested / scenes sections",
    )
    for name, m in members.items():
        _require(
            isinstance(m, dict) and m.get("kind") in VALID_KINDS and isinstance(m.get("cmd"), list) and bool(m["cmd"]),
            f"Invalid member entry {name!r} in registry",
        )
    return {"members": members, "tested": tested, "scenes": scenes}


def load_registry(auto_scan: bool = False) -> dict[str, Any]:
    path = config_path()
    if path.exists():
        try:
            return validate_registry(json.loads(path.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise RegistryError(f"Corrupted registry file ({path}): {exc}", 1)
    return scan_local_harnesses()["registry"] if auto_scan else {"members": {}, "tested": {}, "scenes": {}}


def save_registry(reg: dict[str, Any]) -> None:
    write_json_atomic(config_path(), reg)


def load_runtime_state() -> dict[str, Any]:
    path = state_path()
    st, raw = read_json_dict_checked(path, strict_utf8=True)
    if st == "UNREADABLE":
        raise RegistryError(f"Corrupted/unreadable runtime state file: {path} (refusing to overwrite or ignore)", 1)
    rounds = raw.get("rounds")
    failed = raw.get("failed")
    return {
        "rounds": dict(rounds) if isinstance(rounds, dict) else {},
        "failed": dict(failed) if isinstance(failed, dict) else {},
    }


def save_runtime_state(state: dict[str, Any]) -> None:
    write_json_atomic(state_path(), state)


def retry_cooldown_seconds() -> float:
    raw = os.environ.get("HARNESS_LOOP_RETRY_COOLDOWN")
    if raw is not None:
        with contextlib.suppress(ValueError):
            return max(0.0, float(raw))
    return DEFAULT_RETRY_COOLDOWN_SEC


def note_member_failure(name: str, why: str) -> None:
    with registry_lock():
        st = load_runtime_state()
        st["failed"][name] = {"at": time.time(), "why": str(why)[:240]}
        save_runtime_state(st)


def note_member_success(name: str, session_key: str = "", round_no: int = 0) -> None:
    with registry_lock():
        st = load_runtime_state()
        st["failed"].pop(name, None)
        if session_key:
            st["rounds"][session_key] = round_no
        save_runtime_state(st)


def check_member_cooldown(name: str, force: bool = False) -> Optional[dict[str, Any]]:
    cooldown = 0.0 if force else retry_cooldown_seconds()
    if cooldown <= 0:
        return None
    rec = load_runtime_state()["failed"].get(name)
    if not isinstance(rec, dict):
        return None
    elapsed = time.time() - float(rec.get("at", 0.0))
    if 0.0 <= elapsed < cooldown:
        return {
            "member": name, "elapsed_sec": int(elapsed), "cooldown_sec": int(cooldown),
            "remaining_sec": max(1, int(cooldown - elapsed)), "why": str(rec.get("why") or "recent failure"),
        }
    return None


def detect_host_member(reg: dict[str, Any], explicit: Optional[str] = None) -> Optional[str]:
    if explicit is not None:
        cleaned = explicit.strip()
        return None if cleaned in ("", "none") else ("agy" if cleaned == "antigravity" else cleaned)
    rules = (
        (("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID"), ("agy", "antigravity")),
        (("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"), ("claude",)),
        (("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX"), ("codex",)),
    )
    candidates = [n for envs, names in rules if any(os.environ.get(v) for v in envs) for n in names]
    members = reg.get("members", {})
    return next((c for c in candidates if c in members), candidates[0] if candidates else None)


# ---------- Binary Resolution & Scanning ----------


def _version_key(path: str) -> list[tuple[int, Any]]:
    return [(0, int(tok)) if tok.isdigit() else (1, tok) for tok in re.split(r"(\d+)", path)]


def _is_runnable_file(path: str) -> bool:
    return os.path.isfile(path) and (os.name != "posix" or os.access(path, os.X_OK))


def resolve_newest_path(pattern: str) -> Optional[str]:
    expanded = os.path.expanduser(pattern)
    if "*" in expanded:
        matches = [p for p in glob.glob(expanded) if _is_runnable_file(p)]
        return next(iter(sorted(matches, key=_version_key, reverse=True)), None)
    return expanded if _is_runnable_file(expanded) else None


def resolve_member_executable(member: dict[str, Any]) -> str:
    cmd0 = str((member.get("cmd") or [""])[0])
    return resolve_newest_path(cmd0) or shutil.which(cmd0) or cmd0


def _find_agent_command(agent: dict[str, Any]) -> Optional[str]:
    return next((p for p in map(shutil.which, agent["find"]) if p), None) or next(
        (pat for pat in agent.get("paths", []) if resolve_newest_path(pat)), None
    )


def _scan_unregistered_acp_bins(catalog: list[dict[str, Any]]) -> list[str]:
    programs: set[str] = set()
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if folder and os.path.isdir(folder):
            with contextlib.suppress(OSError):
                for item in os.listdir(folder):
                    if os.name == "nt":
                        stem, ext = os.path.splitext(item)
                        if ext.lower() in (".exe", ".cmd", ".bat", ".ps1", ".com"):
                            programs.add(stem.lower())
                    else:
                        programs.add(item)
    known = {n for a in catalog for n in a["find"]} | {a["id"] for a in catalog}
    known_aliases = known | {f"{n}-acp" for n in known} | {f"acp-{n}" for n in known}
    return sorted(n for n in programs - known_aliases if n.endswith("-acp") or n.startswith("acp-"))


def scan_local_harnesses(catalog_path: Optional[Path] = None) -> dict[str, Any]:
    """Scan local PATH and known app locations for all 15+ built-in CLI/ACP agents."""
    catalog = load_agents_catalog(catalog_path)
    discovered: list[str] = []
    repaired: list[str] = []
    with registry_lock():
        reg = load_registry(auto_scan=False)
        for agent in catalog:
            saved_cmd = _find_agent_command(agent)
            if not saved_cmd:
                continue
            aid, full_cmd = agent["id"], [saved_cmd] + list(agent.get("args", []))
            if aid not in reg["members"]:
                entry: dict[str, Any] = {"kind": agent["kind"], "cmd": full_cmd, "label": agent["name"], "short": agent["short"]}
                if agent.get("login"):
                    entry["login"] = list(agent["login"])
                reg["members"][aid] = entry
                discovered.append(aid)
            elif not (shutil.which(reg["members"][aid]["cmd"][0]) or resolve_newest_path(reg["members"][aid]["cmd"][0])):
                reg["members"][aid]["cmd"] = full_cmd
                repaired.append(aid)
        save_registry(reg)
    return {
        "ok": True, "config_path": str(config_path()), "me": detect_host_member(reg),
        "discovered": discovered, "repaired": repaired, "members": reg["members"],
        "unregistered_acp_candidates": _scan_unregistered_acp_bins(catalog), "registry": reg,
    }


def _env_file_perm_warning(ep: Path, msg: str) -> Optional[str]:
    if os.name == "posix":
        with contextlib.suppress(OSError):
            if ep.stat().st_mode & 0o077:
                return msg
    return None


def add_member(
    name: str, kind: str, cmd: list[str], *,
    model: str = "", effort: str = "", env_file: str = "", short: str = "", label: str = "",
) -> dict[str, Any]:
    _require(bool(MEMBER_NAME_RE.fullmatch(name)) and name not in ("default", "none"), f"Invalid member name: {name!r}")
    _require(kind in VALID_KINDS, f"Invalid kind {kind!r}; valid: {', '.join(VALID_KINDS)}")
    _require(bool(cmd and cmd[0].strip()), "Command must not be empty")
    _require(not effort or effort in VALID_EFFORTS, f"Invalid effort {effort!r}; valid: {', '.join(e for e in VALID_EFFORTS if e)}")
    warnings: list[str] = []
    if env_file:
        ep = Path(env_file).expanduser()
        if not ep.is_file():
            warnings.append(f"env_file does not exist yet: {ep}")
        elif warn := _env_file_perm_warning(ep, f"env_file {ep} has broad permissions; run chmod 600"):
            warnings.append(warn)
    entry: dict[str, Any] = {
        "kind": kind, "cmd": [shutil.which(cmd[0]) or os.path.expanduser(cmd[0])] + list(cmd[1:]),
        "short": short or name, "label": label or name,
        **{k: v for k, v in (("model", model), ("effort", effort), ("env_file", env_file)) if v},
    }
    with registry_lock():
        reg = load_registry(auto_scan=False)
        reg["members"][name] = entry
        reg["tested"].pop(name, None)
        save_registry(reg)
    return {"ok": True, "member": name, "entry": entry, "warnings": warnings}


def remove_member(name: str) -> dict[str, Any]:
    with registry_lock():
        reg = load_registry(auto_scan=False)
        existed = name in reg["members"]
        reg["members"].pop(name, None)
        reg["tested"].pop(name, None)
        save_registry(reg)
    return {"ok": True, "member": name, "removed": existed}


def reset_registry() -> dict[str, Any]:
    removed: list[str] = []
    with registry_lock():
        for p in (config_path(), state_path()):
            if p.exists():
                p.unlink()
                removed.append(str(p))
    return {"ok": True, "removed": removed}


# ---------- Environment Sanitization & Subprocess Helpers ----------


def build_member_env(
    member: dict[str, Any], *, base_env: Optional[dict[str, str]] = None, increment_depth: bool = True
) -> tuple[dict[str, str], list[str]]:
    """Strip host session vars, increment loop depth, and load optional --env-file."""
    env = dict(os.environ if base_env is None else base_env)
    warnings: list[str] = []
    for var in HOST_SESSION_VARS:
        env.pop(var, None)
    if increment_depth:
        try:
            next_depth = int(env.get("HARNESS_LOOP_DEPTH") or env.get("AGY_LOOP_DEPTH") or "0") + 1
        except ValueError:
            next_depth = 1
        env["HARNESS_LOOP_DEPTH"] = env["AGY_LOOP_DEPTH"] = str(next_depth)
    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    if env_file := (member.get("env_file") or "").strip():
        ep = Path(env_file).expanduser()
        _require(ep.is_file(), f"env_file not found: {ep}")
        if warn := _env_file_perm_warning(ep, f"env_file {ep} is group/world readable; recommend chmod 600"):
            warnings.append(warn)
        for raw_line in ep.read_text(encoding="utf-8").splitlines():
            s = raw_line.strip()
            if not s or s.startswith("#"):
                continue
            s = s[7:].strip() if s.startswith("export ") else s
            key, eq, val = s.partition("=")
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if eq and key and not key.startswith("#"):
                env[key] = val
    return env, warnings


def _prepare_env_and_log(member: dict[str, Any], log: TextIO) -> tuple[dict[str, str], list[str]]:
    env, warnings = build_member_env(member)
    if warnings:
        for w in warnings:
            log.write(f"[warn] {w}\n")
        log.flush()
    return env, warnings


def _close_quietly(*handles: Any) -> None:
    for h in handles:
        if h is not None:
            with contextlib.suppress(OSError, ValueError):
                h.close()


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def _format_cmd(parts: list[str]) -> str:
    return subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)


def _normalize_launch_cmd(args: list[str]) -> list[str]:
    if os.name != "nt" or not args:
        return args
    prog = args[0]
    target = (prog if os.path.isfile(prog) else shutil.which(prog)) or prog
    low = target.lower()
    if low.endswith((".cjs", ".mjs", ".js")):
        return [shutil.which("node") or "node", target, *args[1:]]
    if low.endswith(".ps1"):
        sibling = target[:-4] + ".cmd"
        return [sibling, *args[1:]] if os.path.isfile(sibling) else [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", target, *args[1:]
        ]
    return [target, *args[1:]]


def _terminate_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except OSError:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(3)
        return
    for sig, fallback, wait_sec in ((signal.SIGTERM, proc.terminate, 3), (signal.SIGKILL, proc.kill, 2)):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            with contextlib.suppress(OSError):
                fallback()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(wait_sec)
            return


def _log_slice(log: TextIO, start: int, max_chars: Optional[int] = None) -> str:
    with contextlib.suppress(OSError):
        log.flush()
    name = getattr(log, "name", None)
    if isinstance(name, str) and os.path.exists(name):
        with open(name, encoding="utf-8", errors="replace") as f:
            f.seek(start)
            return f.read(max_chars) if max_chars is not None else f.read()
    try:
        pos = log.tell()
        log.seek(start)
        data = log.read(max_chars) if max_chars is not None else log.read()
        log.seek(pos)
        return data
    except OSError:
        return ""


def _log_tail(log: TextIO, start: int, limit: int = 400) -> str:
    return _strip_ansi(_log_slice(log, start)).strip()[-limit:]


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if not cleaned:
        return {}
    with contextlib.suppress(ValueError):
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    decoder = json.JSONDecoder()
    pos = len(cleaned)
    while (idx := cleaned.rfind("{", 0, pos)) != -1:
        with contextlib.suppress(ValueError):
            obj, _ = decoder.raw_decode(cleaned, idx)
            if isinstance(obj, dict):
                return obj
        pos = idx
    return {}


def _prepare_cli_prompt(prompt: str, cmd: Optional[list[str]] = None) -> tuple[str, Optional[str]]:
    needs_file = len(prompt.encode("utf-8")) > MAX_CLI_PROMPT_BYTES or (
        os.name == "nt" and bool(cmd)
        and _normalize_launch_cmd(cmd or [])[0].lower().endswith((".cmd", ".bat"))
        and bool(CMD_SPECIAL_RE.search(prompt))
    )
    if not needs_file:
        return prompt, None
    fd, path = tempfile.mkstemp(prefix="hl-prompt-", suffix=".txt")
    os.close(fd)
    Path(path).write_text(prompt, encoding="utf-8")
    return (f"The complete prompt is saved at {path}. Read that file first and follow every instruction exactly.", path)


@contextlib.contextmanager
def _cli_prompt_arg(prompt: Optional[str], cmd: Optional[list[str]] = None) -> Iterator[str]:
    cli_prompt, temp_prompt = _prepare_cli_prompt(prompt or "", cmd)
    try:
        yield cli_prompt
    finally:
        if temp_prompt and os.path.exists(temp_prompt):
            os.unlink(temp_prompt)


def _drain_pipe(stream: TextIO, chunks: list[str]) -> None:
    with contextlib.suppress(OSError, ValueError):
        while chunk := stream.read(4096):
            chunks.append(chunk)


def _feed_stdin(stream: TextIO, data: str) -> None:
    with contextlib.suppress(OSError, ValueError):
        if data:
            stream.write(data)
        stream.flush()
    _close_quietly(stream)


def _spawn_text_proc(
    args: list[str], *, cwd: str, env: dict[str, str], stdin_pipe: bool, stderr: TextIO
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        _normalize_launch_cmd(args), cwd=cwd, env=env,
        stdin=subprocess.PIPE if stdin_pipe else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=stderr,
        text=True, encoding="utf-8", errors="replace", start_new_session=(os.name == "posix"),
    )


def _run_subprocess(
    args: list[str], *, cwd: str, env: dict[str, str], stdin_data: Optional[str], stderr: TextIO,
    timeout: float, on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, str]:
    _check_cancelled(cancel_event)
    try:
        proc = _spawn_text_proc(args, cwd=cwd, env=env, stdin_pipe=(stdin_data is not None), stderr=stderr)
    except OSError as err:
        if err.errno == errno.E2BIG or getattr(err, "winerror", None) == 206:
            raise RegistryError("Prompt exceeds OS command-line length limit", 1)
        raise
    try:
        if on_process is not None:
            on_process(proc)
        if cancel_event is None:
            stdout, _ = proc.communicate(stdin_data, timeout=timeout)
            return proc.returncode, stdout or ""
        assert proc.stdout is not None
        stdout_chunks: list[str] = []
        reader = threading.Thread(target=_drain_pipe, args=(proc.stdout, stdout_chunks), daemon=True)
        reader.start()
        writer = None
        if stdin_data is not None:
            assert proc.stdin is not None
            writer = threading.Thread(target=_feed_stdin, args=(proc.stdin, stdin_data), daemon=True)
            writer.start()
        deadline_at = time.monotonic() + max(0.0, timeout)
        while True:
            _check_cancelled(cancel_event)
            if (remaining := deadline_at - time.monotonic()) <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=min(0.2, remaining))
                break
        if writer is not None:
            writer.join(timeout=1.0)
        reader.join(timeout=2.0)
        return proc.returncode, "".join(stdout_chunks)
    except BaseException:
        _terminate_process(proc)
        raise
    finally:
        _close_quietly(proc.stdin, proc.stdout)


def _extend_flags(args: list[str], *pairs: tuple[str, Any]) -> None:
    for flag, val in pairs:
        if val:
            args.extend((flag, str(val)))


def _invoke_json_cli(
    member: dict[str, Any], args: list[str], *, folder: str, stdin_data: Optional[str], log: TextIO,
    timeout: float, env: Optional[dict[str, str]] = None, warnings: Optional[list[str]] = None,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[dict[str, Any], str, str, list[str]]:
    if env is None or warnings is None:
        env, warnings = _prepare_env_and_log(member, log)
    start = log.tell()
    _, stdout = _run_subprocess(
        args, cwd=folder, env=env, stdin_data=stdin_data, stderr=log, timeout=timeout,
        on_process=on_process, cancel_event=cancel_event,
    )
    log_tail = _log_tail(log, start)
    tail = _strip_ansi(stdout).strip()[-400:] or log_tail
    return _extract_json_object(stdout), tail, log_tail, warnings


def _raise_cli_error(prefix: str, tail: str, *, check_auth: bool = False) -> NoReturn:
    msg_prefix = "Authentication required: " if (check_auth and AUTH_ERROR_RE.search(tail)) else prefix
    raise RegistryError(msg_prefix + (tail or "check log"), 2)


def _result_dict(answer: str, session: str, warnings: list[str], problems: Optional[list[str]] = None, **extra: Any) -> dict[str, Any]:
    return {"answer": answer, "session": session, "problems": [] if problems is None else problems, "warnings": warnings, **extra}


def _format_acp_error(error: Any) -> str:
    if not isinstance(error, dict):
        return str(error)
    msg = str(error.get("message") or "").strip()
    parts = [msg] if msg else []
    data = error.get("data")
    detail = data if isinstance(data, str) else (
        (data.get("details") or data.get("detail") or data.get("reason")) if isinstance(data, dict) else None
    )
    if isinstance(detail, str) and detail.strip() and detail.strip() not in msg:
        parts.append(detail.strip())
    return "; ".join(parts) if parts else json.dumps(error, ensure_ascii=False)


# ---------- Protocol Callers (6 Protocols including Built-in ACP) ----------


def call_codex(
    member: dict[str, Any], model: str, effort: str, folder: str, prompt: Optional[str],
    write: bool, exec_allowed: bool, resume: Optional[str], log: TextIO, deadline: float,
    *, on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    del exec_allowed
    fd, out = tempfile.mkstemp(prefix="hl-codex-answer.", suffix=".md")
    os.close(fd)
    env, env_warnings = _prepare_env_and_log(member, log)
    try:
        args = (
            list(member["cmd"]) + ["exec"] + (["resume"] if resume else [])
            + ["--skip-git-repo-check", "-c", f"sandbox_mode={json.dumps('workspace-write' if write else 'read-only')}"]
        )
        _extend_flags(
            args,
            ("-c", f"model={json.dumps(model)}" if model else ""),
            ("-c", f"model_reasoning_effort={json.dumps(effort)}" if effort else ""),
        )
        args += ["-o", out] + ([resume] if resume else []) + ["-"]
        start = log.tell()
        rc, stdout = _run_subprocess(
            args, cwd=folder, env=env, stdin_data=prompt or "", stderr=log,
            timeout=max(1.0, deadline - time.time()), on_process=on_process, cancel_event=cancel_event,
        )
        header = _strip_ansi(_log_slice(log, start, 65536))
        file_answer = Path(out).read_text(encoding="utf-8", errors="replace") if os.path.exists(out) else ""
        answer = file_answer if file_answer.strip() else stdout
    finally:
        if os.path.exists(out):
            os.unlink(out)
    if (rc != 0 and not file_answer.strip()) or not answer.strip():
        _raise_cli_error(f"Codex failed (exit {rc}): ", _log_tail(log, start) or _strip_ansi(stdout).strip()[-400:], check_auth=True)
    found = re.search(r"^session id: (\S+)", header, re.M)
    return _result_dict(answer.strip(), resume or (found.group(1) if found else ""), env_warnings)


def call_claude(
    member: dict[str, Any], model: str, effort: str, folder: str, prompt: Optional[str],
    write: bool, exec_allowed: bool, resume: Optional[str], log: TextIO, deadline: float,
    *, on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    del exec_allowed
    args = list(member["cmd"]) + ["-p", "--output-format", "json"]
    _extend_flags(args, ("--model", model), ("--effort", effort), ("--resume", resume))
    if not write:
        args += ["--permission-mode", "plan"]
    elif os.name == "nt":
        args += ["--permission-mode", "bypassPermissions"]
    else:
        args += ["--permission-mode", "acceptEdits", "--settings", json.dumps({"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True}})]
    data, tail, _, env_warnings = _invoke_json_cli(
        member, args, folder=folder, stdin_data=prompt or "", log=log,
        timeout=max(1.0, deadline - time.time()), on_process=on_process, cancel_event=cancel_event,
    )
    if not data:
        _raise_cli_error("Claude returned no JSON result: ", tail, check_auth=True)
    if data.get("is_error"):
        _raise_cli_error("Claude error: ", str(data.get("result") or data)[:400], check_auth=True)
    return _result_dict(str(data.get("result") or "").strip(), str(data.get("session_id") or resume or ""), env_warnings)


def call_agy(
    member: dict[str, Any], model: str, effort: str, folder: str, prompt: Optional[str],
    write: bool, exec_allowed: bool, resume: Optional[str], log: TextIO, deadline: float,
    *, on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    del exec_allowed
    bridged = Path(member["cmd"][-1]).name == "agy-bridge"  # gives Gemini no file access, so everything goes inline
    if bridged:
        prompt = inline_own_diffs(prompt or "")
        _require(len(prompt.encode("utf-8")) <= 600_000, "Prompt or diff is over 600 KB; narrow the task or the diff")
    with contextlib.nullcontext(prompt) if bridged else _cli_prompt_arg(prompt, member["cmd"]) as cli_prompt:
        remaining_sec = max(60, int(deadline - time.time()))
        args = list(member["cmd"]) + [
            "--output-format", "json", "--mode", "accept-edits" if write else "plan",
            "--print-timeout", f"{remaining_sec}s", "--dangerously-skip-permissions" if write else "--sandbox",
        ]
        eff_arg = effort if (effort and not re.search(r"-(low|medium|high|xhigh|max)$", model)) else ""
        _extend_flags(args, ("--model", model), ("--effort", eff_arg), ("--conversation", resume))
        args += [f"-p={cli_prompt}"] if cli_prompt.startswith("-") else ["-p", cli_prompt]
        data, tail, log_tail, env_warnings = _invoke_json_cli(
            member, args, folder=folder, stdin_data=None, log=log,
            timeout=remaining_sec + 60.0, on_process=on_process, cancel_event=cancel_event,
        )
    if not data:
        _raise_cli_error("Antigravity returned no JSON result: ", tail)
    err = str(data.get("error") or "")
    if data.get("usage"):  # refused before starting: not a member failure, so no cooldown
        raise RegistryError(err, 1)
    if "violation of Terms" in err or "PERMISSION_DENIED" in err:
        raise RegistryError(f"Antigravity permission denied: {err[:300]}", 2)
    resp = str(data.get("response") or "").strip()
    if not resp:
        failure = RegistryError(f"Antigravity gave no answer: {err[:400] or log_tail}", 2)
        failure.session = str(data.get("conversation_id") or "")
        raise failure
    problems = [str(p) for p in data.get("problems") or []]
    warnings = env_warnings + [str(w) for w in data.get("warnings") or []]
    return _result_dict(resp, str(data.get("conversation_id") or resume or ""), warnings, problems)


def call_zcode(
    member: dict[str, Any], model: str, effort: str, folder: str, prompt: Optional[str],
    write: bool, exec_allowed: bool, resume: Optional[str], log: TextIO, deadline: float,
    *, on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    del effort, write, exec_allowed
    _require(not model, "ZCode selects models in its own settings; --model override is not supported")
    env, env_warnings = _prepare_env_and_log(member, log)
    builtin = os.path.join(os.path.dirname(os.path.realpath(member["cmd"][0])), "..", "config", "provider", "zcode-builtin.json")
    if "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE" not in env and os.path.isfile(builtin):
        env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = os.path.realpath(builtin)
    with _cli_prompt_arg(prompt, member["cmd"]) as cli_prompt:
        args = list(member["cmd"]) + ["-p", cli_prompt, "--cwd", folder, "--json"] + (["--resume", resume] if resume else [])
        data, tail, _, _ = _invoke_json_cli(
            member, args, folder=folder, stdin_data=None, log=log, env=env, warnings=env_warnings,
            timeout=max(1.0, deadline - time.time()), on_process=on_process, cancel_event=cancel_event,
        )
    resp = str(data.get("response") or "").strip()
    if not resp:
        _raise_cli_error("ZCode returned empty response: ", tail)
    return _result_dict(resp, str(data.get("sessionId") or resume or ""), env_warnings)


def call_openclaw(
    member: dict[str, Any], model: str, effort: str, folder: str, prompt: Optional[str],
    write: bool, exec_allowed: bool, resume: Optional[str], log: TextIO, deadline: float,
    *, on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    del write, exec_allowed
    _require(not resume, "OpenClaw headless mode does not support --resume; start a new run with summary")
    args = list(member["cmd"]) + ["agent", "exec", "--message-file", "-", "--cwd", folder, "--json"]
    _extend_flags(args, ("--model", model), ("--thinking", effort if member.get("firm") else ""))
    data, tail, _, env_warnings = _invoke_json_cli(
        member, args, folder=folder, stdin_data=prompt or "", log=log,
        timeout=max(1.0, deadline - time.time()), on_process=on_process, cancel_event=cancel_event,
    )
    final_ans = str(data.get("final") or "").strip()
    if not final_ans:
        why = str((data.get("error") or {}).get("message") or tail or "check log")[:400]
        raise RegistryError("OpenClaw returned empty response: " + why, 2)
    return _result_dict(final_ans, "", env_warnings)


def _extract_tool_call_cmd_text(tool_call: dict[str, Any]) -> str:
    parts = [t] if (t := str(tool_call.get("title") or "").strip()) else []
    raw_in = tool_call.get("rawInput")
    if isinstance(raw_in, str) and raw_in.strip():
        parts.append(raw_in.strip())
    elif isinstance(raw_in, dict):
        for k in ("command", "cmd", "script", "input", "argv", "args"):
            v = raw_in.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
            elif isinstance(v, list):
                parts.append(" ".join(str(x) for x in v))
    return " ".join(parts)


def _acp_permission_is_denied(tool_call: dict[str, Any], *, write: bool, exec_allowed: bool) -> Optional[str]:
    """Protocol-level permission guard for ACP read-only / no-exec modes."""
    if write:
        return None
    kind = str(tool_call.get("kind") or "").strip().lower()
    title = str(tool_call.get("title") or "").strip().lower()
    if kind in _MUTATING_TOOL_KINDS or any(tok in title for tok in ("write_file", "edit_file", "delete", "apply_patch")):
        return f"read-only mode blocked mutating ACP tool: {kind or title}"
    is_exec = kind in _EXEC_TOOL_KINDS or any(tok in title for tok in ("run_command", "bash", "shell"))
    if is_exec and not exec_allowed:
        return f"no-exec read-only mode blocked command ACP tool: {kind or title}"
    if is_exec and (cmd_text := _extract_tool_call_cmd_text(tool_call)) and _READONLY_BLOCKED_CMD_RE.search(cmd_text):
        return f"read-only mode blocked potentially mutating command: {cmd_text[:160]}"
    return None


def _acp_select_outcome(opts: list[dict[str, Any]], preferred_kinds: tuple[str, ...]) -> dict[str, Any]:
    hit = next((o for k in preferred_kinds for o in opts if o.get("kind") == k), None)
    return {"outcome": "selected", "optionId": hit["optionId"]} if hit else {"outcome": "cancelled"}


def _acp_extract_options(opened: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, tuple[Optional[dict[str, Any]], list[dict[str, Any]], str, str]]]:
    opts = opened.get("configOptions") or []
    legacy = {
        "mode": ("session/set_mode", "modeId", [m.get("id") for m in (opened.get("modes") or {}).get("availableModes") or []]),
        "model": ("session/set_model", "modelId", [m.get("modelId") for m in (opened.get("models") or {}).get("availableModels") or []]),
        "effort": ("", "", []),
    }
    offered_map: dict[str, tuple[Optional[dict[str, Any]], list[dict[str, Any]], str, str]] = {}
    info: dict[str, list[str]] = {}
    for what, aliases in _ACP_OPTION_KEYS.items():
        option = next((o for o in opts if o.get("category") in aliases or o.get("id") in aliases), None)
        if option:
            have = [
                sub for item in (option.get("options") or []) if isinstance(item, dict)
                for sub in (item["options"] if item.get("options") else [item])
            ]
        else:
            have = [{"value": v} for v in legacy[what][2] if v]
        offered_map[what] = (option, have, legacy[what][0], legacy[what][1])
        info[what] = [c["value"] for c in have if c.get("value")]
    return info, offered_map


def _acp_match_choice(have: list[dict[str, Any]], value: str, what: str) -> str:
    low = value.lower()
    hit = (
        [c for c in have if value in (c.get("value"), c.get("name"))]
        or [c for c in have if low in (str(c.get("value", "")).lower(), str(c.get("name", "")).lower())]
        or [c for c in have if low in str(c.get("value", "")).lower()]
    )
    if len(hit) != 1:
        choices_str = ", ".join(str(c.get("value")) for c in have) or "(none advertised)"
        raise RegistryError(f"ACP {what} '{value}' did not uniquely match; available: {choices_str}", 1)
    return str(hit[0]["value"])


def call_acp(
    member: dict[str, Any], model: str, effort: str, folder: str, prompt: Optional[str],
    write: bool, exec_allowed: bool, resume: Optional[str], log: TextIO, deadline: float,
    *, on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """Zero-dependency JSON-RPC 2.0 Agent Client Protocol (ACP) client over stdio."""
    _check_cancelled(cancel_event)
    env, env_warnings = _prepare_env_and_log(member, log)
    start = log.tell()
    proc = _spawn_text_proc(list(member["cmd"]), cwd=folder, env=env, stdin_pipe=True, stderr=log)
    assert proc.stdin is not None and proc.stdout is not None
    inbox: queue.Queue[Optional[str]] = queue.Queue()
    state: dict[str, Any] = {"id": 0, "parts": [""], "mute": False, "problems": [], "at_line_start": True}

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            inbox.put(line)
        inbox.put(None)

    def end_log_line() -> None:
        if not state["at_line_start"]:
            log.write("\n")
            log.flush()
            state["at_line_start"] = True

    def write_log_line(line: str) -> None:
        end_log_line()
        log.write(line if line.endswith("\n") else line + "\n")
        log.flush()

    def exited_error() -> RegistryError:
        tail = _log_tail(log, start)
        prefix = "Authentication required: " if (tail and AUTH_ERROR_RE.search(tail)) else "ACP agent exited unexpectedly: "
        return RegistryError(prefix + (tail or "check log"), 2)

    def send(message: dict[str, Any]) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            raise exited_error()

    def handle_incoming(message: dict[str, Any]) -> None:
        method, params = message.get("method"), message.get("params") or {}
        if method == "session/update" and not state["mute"]:
            update = params.get("update") or {}
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk" and (update.get("content") or {}).get("type") == "text":
                if chunk_text := str(update["content"].get("text") or ""):
                    state["parts"][-1] += chunk_text
                    log.write(chunk_text)
                    log.flush()
                    state["at_line_start"] = chunk_text.endswith("\n")
            elif kind == "tool_call":
                write_log_line(f"[acp:tool] {update.get('kind', '')} {update.get('title', '')}")
                state["parts"].append("")
        elif method == "session/request_permission":
            asked, opts = params.get("toolCall") or {}, params.get("options") or []
            if denied := _acp_permission_is_denied(asked, write=write, exec_allowed=exec_allowed):
                write_log_line(f"[acp:deny] {denied}")
                state["problems"].append(denied)
                outcome = _acp_select_outcome(opts, ("reject_once", "reject_always", "deny"))
            else:
                # Never grant blanket `allow_always` during read-only runs!
                write_log_line(f"[acp:allow] {asked.get('kind', '')} {asked.get('title', '')}")
                outcome = _acp_select_outcome(opts, ("allow_once", "allow_always") if write else ("allow_once",))
            send({"id": message["id"], "result": {"outcome": outcome}})
        elif method and "id" in message:
            send({"id": message["id"], "error": {"code": -32601, "message": "method not supported by harness-loop ACP client"}})

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        state["id"] += 1
        req_id = state["id"]
        send({"id": req_id, "method": method, "params": params})
        while True:
            _check_cancelled(cancel_event)
            if time.time() > deadline:
                raise RegistryError("ACP request timed out", 2)
            try:
                line = inbox.get(timeout=0.25)
            except queue.Empty:
                continue
            if line is None:
                raise exited_error()
            msg = None
            with contextlib.suppress(ValueError):
                msg = json.loads(line)
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == req_id and "method" not in msg:
                if "error" in msg:
                    err_obj = msg["error"]
                    err_text = _format_acp_error(err_obj)
                    needs_login = (isinstance(err_obj, dict) and err_obj.get("code") == -32000) or bool(AUTH_ERROR_RE.search(err_text))
                    raise RegistryError(("Authentication required: " if needs_login else f"ACP {method} rejected: ") + err_text[:400], 2)
                return msg.get("result") or {}
            handle_incoming(msg)

    try:
        if on_process is not None:
            on_process(proc)
        threading.Thread(target=pump, daemon=True).start()
        hello = request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "harness-loop", "version": "2.0.0"},
        })
        where = {"cwd": folder, "mcpServers": []}
        if resume:
            caps = hello.get("agentCapabilities") or {}
            if isinstance((caps.get("sessionCapabilities") or {}).get("resume"), dict):
                opened = request("session/resume", {**where, "sessionId": resume})
            elif caps.get("loadSession"):
                state["mute"] = True
                opened = request("session/load", {**where, "sessionId": resume})
                state["mute"], state["parts"] = False, [""]
            else:
                raise RegistryError("This ACP agent does not support session resume", 1)
            session_id = resume
        else:
            opened = request("session/new", where)
            session_id = str(opened.get("sessionId") or "")

        info, offered_map = _acp_extract_options(opened)
        write_log_line(f"[acp:info] {json.dumps(info, ensure_ascii=False)}")
        if prompt is None:
            return _result_dict("", session_id, env_warnings, state["problems"], info=info)

        def pick(what: str, value: str) -> None:
            option, have, leg_method, leg_key = offered_map[what]
            chosen = _acp_match_choice(have, value, what)
            if option:
                request("session/set_config_option", {"sessionId": session_id, "configId": option["id"], "value": chosen})
            elif leg_method:
                request(leg_method, {"sessionId": session_id, leg_key: chosen})

        if model and (not resume or info["model"]):
            pick("model", model)
        if effort and (not resume or info["effort"]):
            pick("effort", effort) if (member.get("firm") or effort in info["effort"]) else write_log_line(
                f"[acp:effort] '{effort}' not advertised; keeping agent default"
            )
        finished = request("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]})
        end_log_line()
        if (stop_reason := finished.get("stopReason")) not in (None, "end_turn"):
            state["problems"].append(f"ACP stopReason={stop_reason}")
        said = [p.strip() for p in state["parts"]]
        return _result_dict(said[-1] or next((p for p in reversed(said) if p), ""), session_id, env_warnings, state["problems"], info=info)
    finally:
        _close_quietly(proc.stdin)
        _terminate_process(proc)
        _close_quietly(proc.stdout)


CALLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "codex": call_codex, "claude": call_claude, "agy": call_agy,
    "zcode": call_zcode, "openclaw": call_openclaw, "acp": call_acp,
}


@contextlib.contextmanager
def _open_member_log(name: str, log: Optional[TextIO], log_path: Optional[Path]) -> Iterator[tuple[TextIO, str]]:
    if log is not None:
        yield log, str(getattr(log, "name", ""))
        return
    if log_path is not None:
        target_log = Path(log_path)
        target_log.parent.mkdir(parents=True, exist_ok=True)
        handle: TextIO = open(target_log, mode="w+", encoding="utf-8", buffering=1)
        path_str = str(target_log)
    else:
        tmp = tempfile.NamedTemporaryFile(mode="w+", prefix=f"hl-member-{name}-", suffix=".log", delete=False, encoding="utf-8", buffering=1)
        handle, path_str = tmp, tmp.name
    try:
        yield handle, path_str
    finally:
        with contextlib.suppress(OSError):
            handle.flush()
        _close_quietly(handle)


def call_registered_member(
    reg: dict[str, Any], name: str, *, folder: str, prompt: Optional[str],
    write: bool = False, exec_allowed: bool = True, model: str = "", effort: str = "",
    firm_effort: bool = False, resume: Optional[str] = None,
    timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES, log: Optional[TextIO] = None,
    log_path: Optional[Path] = None,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    _require(name in reg.get("members", {}), f"Unknown member {name!r}; run `harness scan` or `harness add`")
    _require(math.isfinite(timeout_minutes) and timeout_minutes > 0, f"Invalid timeout_minutes: {timeout_minutes}")
    if write:
        require_work_branch(Path(folder))
    member = dict(reg["members"][name])
    resolved_bin = resolve_member_executable(member)
    member["cmd"] = [resolved_bin] + list(member["cmd"][1:])
    member["firm"] = firm_effort
    deadline = time.time() + timeout_minutes * 60.0

    with _open_member_log(name, log, log_path) as (log_handle, log_path_str):
        try:
            _check_cancelled(cancel_event)
            res = CALLERS[member["kind"]](
                member, model or str(member.get("model") or ""), effort or str(member.get("effort") or ""),
                os.path.realpath(folder), prompt, write, exec_allowed, resume, log_handle, deadline,
                on_process=on_process, cancel_event=cancel_event,
            )
            res.update({"log_path": log_path_str, "member": name, "kind": member["kind"]})
            return res
        except subprocess.TimeoutExpired:
            raise RegistryError(f"Member {name} timed out after {timeout_minutes:g} min", 2)
        except FileNotFoundError:
            raise RegistryError(f"Executable not found for {name}: {resolved_bin}", 1)


def query_member_models(reg: dict[str, Any], name: str) -> dict[str, Any]:
    _require(name in reg.get("members", {}), f"Unknown member: {name}")
    member = reg["members"][name]
    kind = member["kind"]
    if kind == "acp":
        with tempfile.TemporaryFile("w+", encoding="utf-8") as log:
            res = call_registered_member(reg, name, folder=tempfile.gettempdir(), prompt=None, write=False, timeout_minutes=2.0, log=log)
            return {"ok": True, "member": name, "kind": kind, "info": res.get("info") or {}}
    if kind == "agy":
        env, _ = build_member_env(member, increment_depth=False)
        proc = subprocess.run(
            _normalize_launch_cmd([resolve_member_executable(member), "models"]),
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        return {"ok": proc.returncode == 0, "member": name, "kind": kind, "raw_output": proc.stdout.strip(), "stderr": proc.stderr.strip()}
    return {"ok": True, "member": name, "kind": kind, "info": {"note": f"{kind} does not advertise models dynamically; pass provider model slug directly"}}


def probe_members(reg: dict[str, Any], names: Optional[list[str]] = None, *, timeout_minutes: float = 3.0) -> dict[str, Any]:
    """Concurrently probe members in empty temp dirs for answer + file-write capability."""
    targets = list(names) if names else [n for n in reg["members"] if n not in reg.get("tested", {})]
    for n in targets:
        _require(n in reg["members"], f"Unknown member: {n}")
    if not targets:
        return {"ok": True, "probed": {}, "note": "All members already tested; pass explicit names to retest"}

    def _probe_one(name: str) -> tuple[str, dict[str, Any]]:
        folder = os.path.realpath(tempfile.mkdtemp(prefix=f"hl-probe-{name}-"))
        result: dict[str, Any] = {"at": datetime.date.today().isoformat(), "answers": False, "writes": False}
        try:
            # agy-worker only writes in a git worktree on a work branch
            for args in (["init", "-q"], ["symbolic-ref", "HEAD", "refs/heads/probe"],
                         ["-c", "user.name=probe", "-c", "user.email=probe@localhost", "commit", "-q", "--allow-empty", "-m", "probe"]):
                subprocess.run(["git", "-C", folder, *args], check=True, capture_output=True)
            got = call_registered_member(reg, name, folder=folder, prompt=PROBE_PROMPT, write=True, exec_allowed=True, timeout_minutes=timeout_minutes)
            wrote, ans = os.path.exists(os.path.join(folder, "probe.txt")), str(got.get("answer") or "").strip()
            result["answers"], result["writes"] = bool(ans), wrote
            if got.get("problems"):
                result["why"] = "; ".join(str(p) for p in got["problems"])[:300]
            elif ans and not wrote:
                result["why"] = f"replied without creating probe.txt: {ans[:120]}"
        except RegistryError as err:
            result["why"] = str(err)[:300]
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        with registry_lock():
            latest = load_registry(auto_scan=False)
            if name in latest["members"]:
                latest["tested"][name] = result
                save_registry(latest)
        note_member_success(name) if result["answers"] else note_member_failure(name, result.get("why") or "probe failed")
        return name, result

    if len(targets) == 1:
        return {"ok": True, "probed": dict([_probe_one(targets[0])])}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
        return {"ok": True, "probed": dict(pool.map(_probe_one, targets))}


def is_member_usable(reg: dict[str, Any], name: str, *, write: bool) -> bool:
    tested = (reg.get("tested") or {}).get(name)
    return True if not tested else (bool(tested.get("answers")) and (not write or tested.get("writes") is not False))
