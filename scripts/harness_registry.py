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
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TextIO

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
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
)

AUTH_ERROR_RE = re.compile(
    r"login|sign.?in|登录|authenticat|unauthori[sz]ed|api.?key|not logged in|token expired",
    re.I,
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

# ACP tool kinds that mutate workspace or execute arbitrary commands.
_MUTATING_TOOL_KINDS = frozenset(
    {"edit", "write", "delete", "remove", "move", "rename", "patch", "apply_patch", "create"}
)
_EXEC_TOOL_KINDS = frozenset({"execute", "bash", "shell", "command", "terminal", "run"})


class RegistryError(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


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
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".hl-reg-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(path))
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def load_agents_catalog(path: Optional[Path] = None) -> list[dict[str, Any]]:
    target = path or DEFAULT_AGENTS_JSON
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegistryError(f"Failed to load agents catalog ({target}): {exc}", 1)
    if not isinstance(raw, list):
        raise RegistryError("agents.json root must be a JSON array", 1)
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        spec = validate_agent_spec(item, idx)
        if spec["id"] in seen:
            raise RegistryError(f"Duplicate agent id in agents.json: {spec['id']}", 1)
        seen.add(spec["id"])
        specs.append(spec)
    return specs


def validate_agent_spec(spec: Any, index: int = 0) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise RegistryError(f"agents.json item #{index + 1} must be an object", 1)
    missing = AGENT_REQUIRED_KEYS - set(spec)
    if missing:
        raise RegistryError(f"agents.json item #{index + 1} missing required keys: {', '.join(sorted(missing))}", 1)
    unknown = set(spec) - AGENT_ALLOWED_KEYS
    if unknown:
        raise RegistryError(f"agents.json item {spec.get('id')} has unknown keys: {', '.join(sorted(unknown))}", 1)
    if not isinstance(spec["id"], str) or not AGENT_ID_RE.fullmatch(spec["id"]):
        raise RegistryError(f"Invalid agent id: {spec.get('id')!r}", 1)
    if spec["kind"] not in VALID_KINDS:
        raise RegistryError(f"Invalid kind for {spec['id']}: {spec['kind']!r}", 1)
    for key in ("short", "name"):
        if not isinstance(spec[key], str) or not spec[key].strip():
            raise RegistryError(f"Agent {spec['id']} field {key} must be non-empty string", 1)
    if not isinstance(spec["find"], list) or not spec["find"] or not all(isinstance(x, str) and x for x in spec["find"]):
        raise RegistryError(f"Agent {spec['id']} field find must be non-empty list[str]", 1)
    for key in ("paths", "args", "login"):
        if key in spec and (not isinstance(spec[key], list) or not all(isinstance(x, str) and x for x in spec[key])):
            raise RegistryError(f"Agent {spec['id']} field {key} must be list[str]", 1)
    return dict(spec)


def validate_registry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise RegistryError("Registry config must be a JSON object", 1)
    members = raw.get("members")
    tested = raw.get("tested")
    scenes = raw.get("scenes")
    if not isinstance(members, dict) or not isinstance(tested, dict) or not isinstance(scenes, dict):
        raise RegistryError("Registry config missing members / tested / scenes sections", 1)
    for name, m in members.items():
        if not isinstance(m, dict) or m.get("kind") not in VALID_KINDS or not isinstance(m.get("cmd"), list) or not m["cmd"]:
            raise RegistryError(f"Invalid member entry {name!r} in registry", 1)
    return {"members": members, "tested": tested, "scenes": scenes}


def load_registry(auto_scan: bool = False) -> dict[str, Any]:
    path = config_path()
    if path.exists():
        try:
            return validate_registry(json.loads(path.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise RegistryError(f"Corrupted registry file ({path}): {exc}", 1)
    if auto_scan:
        return scan_local_harnesses()["registry"]
    return {"members": {}, "tested": {}, "scenes": {}}


def save_registry(reg: dict[str, Any]) -> None:
    write_json_atomic(config_path(), reg)


def load_runtime_state() -> dict[str, Any]:
    path = state_path()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    "rounds": dict(raw.get("rounds") or {}),
                    "failed": dict(raw.get("failed") or {}),
                }
        except (OSError, ValueError):
            pass
    return {"rounds": {}, "failed": {}}


def save_runtime_state(state: dict[str, Any]) -> None:
    write_json_atomic(state_path(), state)


def retry_cooldown_seconds() -> float:
    raw = os.environ.get("HARNESS_LOOP_RETRY_COOLDOWN")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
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
    if force:
        return None
    cooldown = retry_cooldown_seconds()
    if cooldown <= 0:
        return None
    st = load_runtime_state()
    rec = st["failed"].get(name)
    if not isinstance(rec, dict):
        return None
    elapsed = time.time() - float(rec.get("at", 0.0))
    if 0.0 <= elapsed < cooldown:
        return {
            "member": name,
            "elapsed_sec": int(elapsed),
            "cooldown_sec": int(cooldown),
            "remaining_sec": max(1, int(cooldown - elapsed)),
            "why": str(rec.get("why") or "recent failure"),
        }
    return None


def detect_host_member(reg: dict[str, Any], explicit: Optional[str] = None) -> Optional[str]:
    if explicit is not None:
        cleaned = explicit.strip()
        if cleaned in ("", "none"):
            return None
        return "agy" if cleaned == "antigravity" else cleaned
    candidates: list[str] = []
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        candidates.extend(["agy", "antigravity"])
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        candidates.append("claude")
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_CI") or os.environ.get("CODEX_SANDBOX"):
        candidates.append("codex")
    for cand in candidates:
        if cand in reg.get("members", {}):
            return cand
    return candidates[0] if candidates else None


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


def scan_local_harnesses(catalog_path: Optional[Path] = None) -> dict[str, Any]:
    """Scan local PATH and known app locations for all 15+ built-in CLI/ACP agents."""
    catalog = load_agents_catalog(catalog_path)
    discovered: list[str] = []
    repaired: list[str] = []
    with registry_lock():
        reg = load_registry(auto_scan=False)
        for agent in catalog:
            found_bin = next((p for p in map(shutil.which, agent["find"]) if p), None)
            saved_cmd = found_bin
            for pattern in agent.get("paths", []):
                if not found_bin:
                    matched = resolve_newest_path(pattern)
                    if matched:
                        found_bin = matched
                        saved_cmd = pattern
            if not (found_bin and saved_cmd):
                continue
            aid = agent["id"]
            if aid not in reg["members"]:
                entry: dict[str, Any] = {
                    "kind": agent["kind"],
                    "cmd": [saved_cmd] + list(agent.get("args", [])),
                    "label": agent["name"],
                    "short": agent["short"],
                }
                if agent.get("login"):
                    entry["login"] = list(agent["login"])
                reg["members"][aid] = entry
                discovered.append(aid)
            else:
                existing = reg["members"][aid]
                old_bin = existing["cmd"][0]
                if not (shutil.which(old_bin) or resolve_newest_path(old_bin)):
                    existing["cmd"] = [saved_cmd] + list(agent.get("args", []))
                    repaired.append(aid)
        save_registry(reg)

    # Also detect unregistered *-acp / acp-* executables on PATH
    programs: set[str] = set()
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not folder or not os.path.isdir(folder):
            continue
        try:
            for item in os.listdir(folder):
                if os.name == "nt":
                    stem, ext = os.path.splitext(item)
                    if ext.lower() in (".exe", ".cmd", ".bat", ".ps1", ".com"):
                        programs.add(stem.lower())
                else:
                    programs.add(item)
        except OSError:
            continue
    known_names = {n for a in catalog for n in a["find"]} | {a["id"] for a in catalog}
    known_aliases = known_names | {f"{n}-acp" for n in known_names} | {f"acp-{n}" for n in known_names}
    unregistered_acp = sorted(
        n for n in programs - known_aliases if n.endswith("-acp") or n.startswith("acp-")
    )

    me = detect_host_member(reg)
    return {
        "ok": True,
        "config_path": str(config_path()),
        "me": me,
        "discovered": discovered,
        "repaired": repaired,
        "members": reg["members"],
        "unregistered_acp_candidates": unregistered_acp,
        "registry": reg,
    }


def add_member(
    name: str,
    kind: str,
    cmd: list[str],
    *,
    model: str = "",
    effort: str = "",
    env_file: str = "",
    short: str = "",
    label: str = "",
) -> dict[str, Any]:
    if not MEMBER_NAME_RE.fullmatch(name) or name in ("default", "none"):
        raise RegistryError(f"Invalid member name: {name!r}", 1)
    if kind not in VALID_KINDS:
        raise RegistryError(f"Invalid kind {kind!r}; valid: {', '.join(VALID_KINDS)}", 1)
    if not cmd or not cmd[0].strip():
        raise RegistryError("Command must not be empty", 1)
    if effort and effort not in VALID_EFFORTS:
        raise RegistryError(f"Invalid effort {effort!r}; valid: {', '.join(e for e in VALID_EFFORTS if e)}", 1)
    warnings: list[str] = []
    if env_file:
        ep = Path(env_file).expanduser()
        if not ep.is_file():
            warnings.append(f"env_file does not exist yet: {ep}")
        elif os.name == "posix" and (ep.stat().st_mode & 0o077):
            warnings.append(f"env_file {ep} has broad permissions; run chmod 600")
    resolved0 = shutil.which(cmd[0]) or os.path.expanduser(cmd[0])
    entry: dict[str, Any] = {
        "kind": kind,
        "cmd": [resolved0] + list(cmd[1:]),
        "short": short or name,
        "label": label or name,
    }
    if model:
        entry["model"] = model
    if effort:
        entry["effort"] = effort
    if env_file:
        entry["env_file"] = env_file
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
    member: dict[str, Any],
    *,
    base_env: Optional[dict[str, str]] = None,
    increment_depth: bool = True,
) -> tuple[dict[str, str], list[str]]:
    """Strip host session vars, increment loop depth, and load optional --env-file."""
    env = dict(os.environ if base_env is None else base_env)
    warnings: list[str] = []
    for var in HOST_SESSION_VARS:
        env.pop(var, None)

    if increment_depth:
        raw_depth = env.get("HARNESS_LOOP_DEPTH") or env.get("AGY_LOOP_DEPTH") or "0"
        try:
            next_depth = int(raw_depth) + 1
        except ValueError:
            next_depth = 1
        env["HARNESS_LOOP_DEPTH"] = str(next_depth)
        env["AGY_LOOP_DEPTH"] = str(next_depth)

    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

    env_file = (member.get("env_file") or "").strip()
    if env_file:
        ep = Path(env_file).expanduser()
        if not ep.is_file():
            raise RegistryError(f"env_file not found: {ep}", 1)
        if os.name == "posix":
            try:
                if ep.stat().st_mode & 0o077:
                    warnings.append(f"env_file {ep} is group/world readable; recommend chmod 600")
            except OSError:
                pass
        for raw_line in ep.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export "):].strip()
            key, eq, val = stripped.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if eq and key and not key.startswith("#"):
                env[key] = val
    return env, warnings


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def _format_cmd(parts: list[str]) -> str:
    return subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)


def _normalize_launch_cmd(args: list[str]) -> list[str]:
    if os.name != "nt" or not args:
        return args
    prog = args[0]
    resolved = shutil.which(prog) if not os.path.isfile(prog) else prog
    target = resolved or prog
    low = target.lower()
    if low.endswith((".cjs", ".mjs", ".js")):
        return [shutil.which("node") or "node", target, *args[1:]]
    if low.endswith(".ps1"):
        sibling = target[:-4] + ".cmd"
        if os.path.isfile(sibling):
            return [sibling, *args[1:]]
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", target, *args[1:]]
    return [target, *args[1:]]


def _terminate_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(3)
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(3)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        pass


def _log_slice(log: TextIO, start: int, max_chars: Optional[int] = None) -> str:
    try:
        log.flush()
    except OSError:
        pass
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
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    pos = len(cleaned)
    while True:
        idx = cleaned.rfind("{", 0, pos)
        if idx == -1:
            return {}
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        pos = idx


def _prepare_cli_prompt(prompt: str, cmd: Optional[list[str]] = None) -> tuple[str, Optional[str]]:
    needs_file = len(prompt.encode("utf-8")) > MAX_CLI_PROMPT_BYTES
    if not needs_file and os.name == "nt" and cmd:
        target = _normalize_launch_cmd(cmd)[0].lower()
        if target.endswith((".cmd", ".bat")) and CMD_SPECIAL_RE.search(prompt):
            needs_file = True
    if not needs_file:
        return prompt, None
    fd, path = tempfile.mkstemp(prefix="hl-prompt-", suffix=".txt")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        f.write(prompt)
    return (
        f"The complete prompt is saved at {path}. Read that file first and follow every instruction exactly.",
        path,
    )


def _run_subprocess(
    args: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin_data: Optional[str],
    stderr: TextIO,
    timeout: float,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise RegistryError("Cancelled by user", 2)
    launch = _normalize_launch_cmd(args)
    try:
        proc = subprocess.Popen(
            launch,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=(os.name == "posix"),
        )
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

        stdout_chunks: list[str] = []

        def _read_stdout() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    stdout_chunks.append(chunk)
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=_read_stdout, daemon=True)
        reader.start()

        writer: Optional[threading.Thread] = None
        if stdin_data is not None:
            def _write_stdin() -> None:
                assert proc.stdin is not None
                try:
                    if stdin_data:
                        proc.stdin.write(stdin_data)
                    proc.stdin.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except (OSError, ValueError):
                        pass

            writer = threading.Thread(target=_write_stdin, daemon=True)
            writer.start()

        deadline_at = time.monotonic() + max(0.0, timeout)
        while True:
            if cancel_event.is_set():
                _terminate_process(proc)
                raise RegistryError("Cancelled by user", 2)
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(launch, timeout)
            try:
                proc.wait(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue

        if writer is not None:
            writer.join(timeout=1.0)
        reader.join(timeout=2.0)
        return proc.returncode, "".join(stdout_chunks)
    except BaseException:
        _terminate_process(proc)
        raise
    finally:
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass


def _format_acp_error(error: Any) -> str:
    if not isinstance(error, dict):
        return str(error)
    parts: list[str] = []
    msg = str(error.get("message") or "").strip()
    if msg:
        parts.append(msg)
    data = error.get("data")
    if isinstance(data, str) and data.strip() and data.strip() not in msg:
        parts.append(data.strip())
    elif isinstance(data, dict):
        details = data.get("details") or data.get("detail") or data.get("reason")
        if isinstance(details, str) and details.strip() and details.strip() not in msg:
            parts.append(details.strip())
    return "; ".join(parts) if parts else json.dumps(error, ensure_ascii=False)


# ---------- Protocol Callers (6 Protocols including Built-in ACP) ----------


def call_codex(
    member: dict[str, Any],
    model: str,
    effort: str,
    folder: str,
    prompt: Optional[str],
    write: bool,
    exec_allowed: bool,
    resume: Optional[str],
    log: TextIO,
    deadline: float,
    *,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    sandbox = "workspace-write" if write else "read-only"
    fd, out = tempfile.mkstemp(prefix="hl-codex-answer.", suffix=".md")
    os.close(fd)
    env, env_warnings = build_member_env(member)
    for w in env_warnings:
        log.write(f"[warn] {w}\n")
    if env_warnings:
        log.flush()
    try:
        args = (
            list(member["cmd"])
            + ["exec"]
            + (["resume"] if resume else [])
            + ["--skip-git-repo-check", "-c", f"sandbox_mode={json.dumps(sandbox)}"]
        )
        if model:
            args += ["-c", f"model={json.dumps(model)}"]
        if effort:
            args += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        args += ["-o", out] + ([resume] if resume else []) + ["-"]
        start = log.tell()
        rc, stdout = _run_subprocess(
            args,
            cwd=folder,
            env=env,
            stdin_data=prompt or "",
            stderr=log,
            timeout=max(1.0, deadline - time.time()),
            on_process=on_process,
            cancel_event=cancel_event,
        )
        header = _strip_ansi(_log_slice(log, start, 65536))
        file_answer = Path(out).read_text(encoding="utf-8", errors="replace") if os.path.exists(out) else ""
        answer = file_answer if file_answer.strip() else stdout
    finally:
        if os.path.exists(out):
            os.unlink(out)
    if (rc != 0 and not file_answer.strip()) or not answer.strip():
        tail = _log_tail(log, start) or _strip_ansi(stdout).strip()[-400:]
        needs_login = bool(AUTH_ERROR_RE.search(tail))
        prefix = "Authentication required: " if needs_login else f"Codex failed (exit {rc}): "
        raise RegistryError(prefix + (tail or "check log"), 2)
    found = re.search(r"^session id: (\S+)", header, re.M)
    return {
        "answer": answer.strip(),
        "session": resume or (found.group(1) if found else ""),
        "problems": [],
        "warnings": env_warnings,
    }


def call_claude(
    member: dict[str, Any],
    model: str,
    effort: str,
    folder: str,
    prompt: Optional[str],
    write: bool,
    exec_allowed: bool,
    resume: Optional[str],
    log: TextIO,
    deadline: float,
    *,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    env, env_warnings = build_member_env(member)
    for w in env_warnings:
        log.write(f"[warn] {w}\n")
    if env_warnings:
        log.flush()
    args = list(member["cmd"]) + ["-p", "--output-format", "json"]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    if resume:
        args += ["--resume", resume]
    if not write:
        args += ["--permission-mode", "plan"]
    elif os.name == "nt":
        args += ["--permission-mode", "bypassPermissions"]
    else:
        box = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True}}
        args += ["--permission-mode", "acceptEdits", "--settings", json.dumps(box)]
    start = log.tell()
    _, stdout = _run_subprocess(
        args,
        cwd=folder,
        env=env,
        stdin_data=prompt or "",
        stderr=log,
        timeout=max(1.0, deadline - time.time()),
        on_process=on_process,
        cancel_event=cancel_event,
    )
    data = _extract_json_object(stdout)
    if not data:
        tail = _strip_ansi(stdout).strip()[-400:] or _log_tail(log, start)
        needs_login = bool(AUTH_ERROR_RE.search(tail))
        prefix = "Authentication required: " if needs_login else "Claude returned no JSON result: "
        raise RegistryError(prefix + (tail or "check log"), 2)
    if data.get("is_error"):
        text = str(data.get("result") or data)[:400]
        prefix = "Authentication required: " if AUTH_ERROR_RE.search(text) else "Claude error: "
        raise RegistryError(prefix + text, 2)
    return {
        "answer": str(data.get("result") or "").strip(),
        "session": str(data.get("session_id") or resume or ""),
        "problems": [],
        "warnings": env_warnings,
    }


def call_agy(
    member: dict[str, Any],
    model: str,
    effort: str,
    folder: str,
    prompt: Optional[str],
    write: bool,
    exec_allowed: bool,
    resume: Optional[str],
    log: TextIO,
    deadline: float,
    *,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    env, env_warnings = build_member_env(member)
    for w in env_warnings:
        log.write(f"[warn] {w}\n")
    if env_warnings:
        log.flush()
    cli_prompt, temp_prompt = _prepare_cli_prompt(prompt or "", member["cmd"])
    try:
        remaining_sec = max(60, int(deadline - time.time()))
        args = list(member["cmd"]) + [
            "--output-format",
            "json",
            "--mode",
            "accept-edits" if write else "plan",
            "--print-timeout",
            f"{remaining_sec}s",
        ]
        if write:
            args.append("--dangerously-skip-permissions")
        else:
            args.append("--sandbox")
        if model:
            args += ["--model", model]
        if effort and not re.search(r"-(low|medium|high|xhigh|max)$", model):
            args += ["--effort", effort]
        if resume:
            args += ["--conversation", resume]
        if cli_prompt.startswith("-"):
            args.append(f"-p={cli_prompt}")
        else:
            args += ["-p", cli_prompt]
        start = log.tell()
        _, stdout = _run_subprocess(
            args,
            cwd=folder,
            env=env,
            stdin_data=None,
            stderr=log,
            timeout=remaining_sec + 60.0,
            on_process=on_process,
            cancel_event=cancel_event,
        )
    finally:
        if temp_prompt and os.path.exists(temp_prompt):
            os.unlink(temp_prompt)
    data = _extract_json_object(stdout)
    if not data:
        tail = _strip_ansi(stdout).strip()[-400:] or _log_tail(log, start)
        raise RegistryError("Antigravity returned no JSON result: " + (tail or "check log"), 2)
    err = str(data.get("error") or "")
    if "violation of Terms" in err or "PERMISSION_DENIED" in err:
        raise RegistryError(f"Antigravity permission denied: {err[:300]}", 2)
    resp = str(data.get("response") or "").strip()
    if not resp:
        raise RegistryError(f"Antigravity empty response ({data.get('status')}): {err[:400] or _log_tail(log, start)}", 2)
    return {
        "answer": resp,
        "session": str(data.get("conversation_id") or resume or ""),
        "problems": [],
        "warnings": env_warnings,
    }


def call_zcode(
    member: dict[str, Any],
    model: str,
    effort: str,
    folder: str,
    prompt: Optional[str],
    write: bool,
    exec_allowed: bool,
    resume: Optional[str],
    log: TextIO,
    deadline: float,
    *,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    if model:
        raise RegistryError("ZCode selects models in its own settings; --model override is not supported", 1)
    env, env_warnings = build_member_env(member)
    for w in env_warnings:
        log.write(f"[warn] {w}\n")
    if env_warnings:
        log.flush()
    builtin = os.path.join(
        os.path.dirname(os.path.realpath(member["cmd"][0])),
        "..",
        "config",
        "provider",
        "zcode-builtin.json",
    )
    if "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE" not in env and os.path.isfile(builtin):
        env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = os.path.realpath(builtin)
    cli_prompt, temp_prompt = _prepare_cli_prompt(prompt or "", member["cmd"])
    try:
        args = list(member["cmd"]) + ["-p", cli_prompt, "--cwd", folder, "--json"] + (["--resume", resume] if resume else [])
        start = log.tell()
        _, stdout = _run_subprocess(
            args,
            cwd=folder,
            env=env,
            stdin_data=None,
            stderr=log,
            timeout=max(1.0, deadline - time.time()),
            on_process=on_process,
            cancel_event=cancel_event,
        )
    finally:
        if temp_prompt and os.path.exists(temp_prompt):
            os.unlink(temp_prompt)
    data = _extract_json_object(stdout)
    resp = str(data.get("response") or "").strip()
    if not resp:
        tail = _strip_ansi(stdout).strip()[-400:] or _log_tail(log, start)
        raise RegistryError("ZCode returned empty response: " + (tail or "check log"), 2)
    return {
        "answer": resp,
        "session": str(data.get("sessionId") or resume or ""),
        "problems": [],
        "warnings": env_warnings,
    }


def call_openclaw(
    member: dict[str, Any],
    model: str,
    effort: str,
    folder: str,
    prompt: Optional[str],
    write: bool,
    exec_allowed: bool,
    resume: Optional[str],
    log: TextIO,
    deadline: float,
    *,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    if resume:
        raise RegistryError("OpenClaw headless mode does not support --resume; start a new run with summary", 1)
    env, env_warnings = build_member_env(member)
    for w in env_warnings:
        log.write(f"[warn] {w}\n")
    if env_warnings:
        log.flush()
    args = list(member["cmd"]) + ["agent", "exec", "--message-file", "-", "--cwd", folder, "--json"]
    if model:
        args += ["--model", model]
    if effort and member.get("firm"):
        args += ["--thinking", effort]
    start = log.tell()
    _, stdout = _run_subprocess(
        args,
        cwd=folder,
        env=env,
        stdin_data=prompt or "",
        stderr=log,
        timeout=max(1.0, deadline - time.time()),
        on_process=on_process,
        cancel_event=cancel_event,
    )
    data = _extract_json_object(stdout)
    final_ans = str(data.get("final") or "").strip()
    if not final_ans:
        why = str((data.get("error") or {}).get("message") or _strip_ansi(stdout) or _log_tail(log, start) or "check log")[:400]
        raise RegistryError("OpenClaw returned empty response: " + why, 2)
    return {"answer": final_ans, "session": "", "problems": [], "warnings": env_warnings}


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


def _extract_tool_call_cmd_text(tool_call: dict[str, Any]) -> str:
    parts: list[str] = []
    title = str(tool_call.get("title") or "").strip()
    if title:
        parts.append(title)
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
    if is_exec:
        cmd_text = _extract_tool_call_cmd_text(tool_call)
        if cmd_text and _READONLY_BLOCKED_CMD_RE.search(cmd_text):
            return f"read-only mode blocked potentially mutating command: {cmd_text[:160]}"
    return None


def call_acp(
    member: dict[str, Any],
    model: str,
    effort: str,
    folder: str,
    prompt: Optional[str],
    write: bool,
    exec_allowed: bool,
    resume: Optional[str],
    log: TextIO,
    deadline: float,
    *,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """Zero-dependency JSON-RPC 2.0 Agent Client Protocol (ACP) client over stdio."""
    if cancel_event is not None and cancel_event.is_set():
        raise RegistryError("Cancelled by user", 2)
    env, env_warnings = build_member_env(member)
    for w in env_warnings:
        log.write(f"[warn] {w}\n")
    if env_warnings:
        log.flush()
    start = log.tell()
    proc = subprocess.Popen(
        _normalize_launch_cmd(list(member["cmd"])),
        cwd=folder,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=log,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=(os.name == "posix"),
    )
    assert proc.stdin is not None and proc.stdout is not None
    inbox: queue.Queue[Optional[str]] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            inbox.put(line)
        inbox.put(None)

    state: dict[str, Any] = {"id": 0, "parts": [""], "mute": False, "problems": [], "at_line_start": True}

    def write_log_line(line: str) -> None:
        if not state["at_line_start"]:
            log.write("\n")
        log.write(line if line.endswith("\n") else line + "\n")
        log.flush()
        state["at_line_start"] = True

    def exited_error() -> RegistryError:
        tail = _log_tail(log, start)
        if tail and AUTH_ERROR_RE.search(tail):
            return RegistryError("Authentication required: " + tail, 2)
        return RegistryError("ACP agent exited unexpectedly: " + (tail or "check log"), 2)

    def send(message: dict[str, Any]) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            raise exited_error()

    def handle_incoming(message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "session/update" and not state["mute"]:
            update = params.get("update") or {}
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk" and (update.get("content") or {}).get("type") == "text":
                chunk_text = str(update["content"].get("text") or "")
                state["parts"][-1] += chunk_text
                if chunk_text:
                    log.write(chunk_text)
                    log.flush()
                    state["at_line_start"] = chunk_text.endswith("\n")
            elif kind == "tool_call":
                write_log_line(f"[acp:tool] {update.get('kind', '')} {update.get('title', '')}")
                state["parts"].append("")
        elif method == "session/request_permission":
            asked = params.get("toolCall") or {}
            opts = params.get("options") or []
            denied_reason = _acp_permission_is_denied(asked, write=write, exec_allowed=exec_allowed)
            if denied_reason:
                write_log_line(f"[acp:deny] {denied_reason}")
                state["problems"].append(denied_reason)
                reject_opt = next(
                    (o for k in ("reject_once", "reject_always", "deny") for o in opts if o.get("kind") == k),
                    None,
                )
                outcome = (
                    {"outcome": "selected", "optionId": reject_opt["optionId"]}
                    if reject_opt
                    else {"outcome": "cancelled"}
                )
                send({"id": message["id"], "result": {"outcome": outcome}})
            else:
                # Never grant blanket `allow_always` during read-only runs!
                allow_kinds = ("allow_once", "allow_always") if write else ("allow_once",)
                allow_opt = next(
                    (o for k in allow_kinds for o in opts if o.get("kind") == k),
                    None,
                )
                write_log_line(f"[acp:allow] {asked.get('kind', '')} {asked.get('title', '')}")
                outcome = (
                    {"outcome": "selected", "optionId": allow_opt["optionId"]}
                    if allow_opt
                    else {"outcome": "cancelled"}
                )
                send({"id": message["id"], "result": {"outcome": outcome}})
        elif method and "id" in message:
            send({"id": message["id"], "error": {"code": -32601, "message": "method not supported by harness-loop ACP client"}})

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        state["id"] += 1
        req_id = state["id"]
        send({"id": req_id, "method": method, "params": params})
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise RegistryError("Cancelled by user", 2)
            if time.time() > deadline:
                raise RegistryError("ACP request timed out", 2)
            try:
                line = inbox.get(timeout=0.25)
            except queue.Empty:
                continue
            if line is None:
                raise exited_error()
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == req_id and "method" not in msg:
                if "error" in msg:
                    err_obj = msg["error"]
                    err_text = _format_acp_error(err_obj)
                    needs_login = (isinstance(err_obj, dict) and err_obj.get("code") == -32000) or bool(
                        AUTH_ERROR_RE.search(err_text)
                    )
                    prefix = "Authentication required: " if needs_login else f"ACP {method} rejected: "
                    raise RegistryError(prefix + err_text[:400], 2)
                return msg.get("result") or {}
            handle_incoming(msg)

    def flatten_choices(option: dict[str, Any]) -> list[dict[str, Any]]:
        flat: list[dict[str, Any]] = []
        for item in option.get("options") or []:
            if isinstance(item, dict) and item.get("options"):
                flat.extend(item["options"])
            elif isinstance(item, dict):
                flat.append(item)
        return flat

    try:
        if on_process is not None:
            on_process(proc)
        threading.Thread(target=pump, daemon=True).start()
        hello = request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "harness-loop", "version": "2.0.0"},
            },
        )
        where = {"cwd": folder, "mcpServers": []}
        if resume:
            caps = hello.get("agentCapabilities") or {}
            if isinstance((caps.get("sessionCapabilities") or {}).get("resume"), dict):
                opened = request("session/resume", {**where, "sessionId": resume})
            elif caps.get("loadSession"):
                state["mute"] = True
                opened = request("session/load", {**where, "sessionId": resume})
                state["mute"] = False
                state["parts"] = [""]
            else:
                raise RegistryError("This ACP agent does not support session resume", 1)
            session_id = resume
        else:
            opened = request("session/new", where)
            session_id = str(opened.get("sessionId") or "")

        opts = opened.get("configOptions") or []
        keys = {"mode": ("mode",), "model": ("model",), "effort": ("thought_level", "effort", "reasoning_effort")}
        legacy = {
            "mode": ("session/set_mode", "modeId", [m.get("id") for m in (opened.get("modes") or {}).get("availableModes") or []]),
            "model": ("session/set_model", "modelId", [m.get("modelId") for m in (opened.get("models") or {}).get("availableModels") or []]),
            "effort": ("", "", []),
        }

        def offered(what: str) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
            option = next((o for o in opts if o.get("category") in keys[what] or o.get("id") in keys[what]), None)
            if option:
                return option, flatten_choices(option)
            return None, [{"value": v} for v in legacy[what][2] if v]

        info = {what: [c.get("value") for c in offered(what)[1] if c.get("value")] for what in keys}
        write_log_line(f"[acp:info] {json.dumps(info, ensure_ascii=False)}")

        def pick(what: str, value: str) -> None:
            option, have = offered(what)
            low = value.lower()
            hit = (
                [c for c in have if value in (c.get("value"), c.get("name"))]
                or [c for c in have if low in (str(c.get("value", "")).lower(), str(c.get("name", "")).lower())]
                or [c for c in have if low in str(c.get("value", "")).lower()]
            )
            if len(hit) != 1:
                choices_str = ", ".join(str(c.get("value")) for c in have) or "(none advertised)"
                raise RegistryError(f"ACP {what} '{value}' did not uniquely match; available: {choices_str}", 1)
            if option:
                request("session/set_config_option", {"sessionId": session_id, "configId": option["id"], "value": hit[0]["value"]})
            elif legacy[what][0]:
                request(legacy[what][0], {"sessionId": session_id, legacy[what][1]: hit[0]["value"]})

        if prompt is None:
            return {"answer": "", "session": session_id, "problems": state["problems"], "info": info, "warnings": env_warnings}

        if model and (not resume or info["model"]):
            pick("model", model)
        if effort and (not resume or info["effort"]):
            if member.get("firm") or effort in info["effort"]:
                pick("effort", effort)
            else:
                write_log_line(f"[acp:effort] '{effort}' not advertised; keeping agent default")

        finished = request("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]})
        if not state["at_line_start"]:
            log.write("\n")
            log.flush()
            state["at_line_start"] = True
        stop_reason = finished.get("stopReason")
        if stop_reason not in (None, "end_turn"):
            state["problems"].append(f"ACP stopReason={stop_reason}")
        said = [p.strip() for p in state["parts"]]
        answer = said[-1] or next((p for p in reversed(said) if p), "")
        return {
            "answer": answer,
            "session": session_id,
            "problems": state["problems"],
            "info": info,
            "warnings": env_warnings,
        }
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        _terminate_process(proc)
        try:
            proc.stdout.close()
        except OSError:
            pass


CALLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "codex": call_codex,
    "claude": call_claude,
    "agy": call_agy,
    "zcode": call_zcode,
    "openclaw": call_openclaw,
    "acp": call_acp,
}


def call_registered_member(
    reg: dict[str, Any],
    name: str,
    *,
    folder: str,
    prompt: Optional[str],
    write: bool = False,
    exec_allowed: bool = True,
    model: str = "",
    effort: str = "",
    firm_effort: bool = False,
    resume: Optional[str] = None,
    timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES,
    log: Optional[TextIO] = None,
    log_path: Optional[Path] = None,
    on_process: Optional[Callable[[subprocess.Popen[Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    if name not in reg.get("members", {}):
        raise RegistryError(f"Unknown member {name!r}; run `harness scan` or `harness add`", 1)
    if not math.isfinite(timeout_minutes) or timeout_minutes <= 0:
        raise RegistryError(f"Invalid timeout_minutes: {timeout_minutes}", 1)
    member = dict(reg["members"][name])
    resolved_bin = resolve_member_executable(member)
    member["cmd"] = [resolved_bin] + list(member["cmd"][1:])
    member["firm"] = firm_effort
    eff_model = model or str(member.get("model") or "")
    eff_effort = effort or str(member.get("effort") or "")
    deadline = time.time() + timeout_minutes * 60.0

    own_log = log is None
    log_handle: TextIO
    log_path_str = ""
    if own_log:
        if log_path is not None:
            target_log = Path(log_path)
            target_log.parent.mkdir(parents=True, exist_ok=True)
            log_handle = open(target_log, mode="w+", encoding="utf-8", buffering=1)
            log_path_str = str(target_log)
        else:
            tmp = tempfile.NamedTemporaryFile(
                mode="w+", prefix=f"hl-member-{name}-", suffix=".log", delete=False, encoding="utf-8", buffering=1
            )
            log_handle = tmp
            log_path_str = tmp.name
    else:
        assert log is not None
        log_handle = log
        log_path_str = str(getattr(log, "name", ""))

    try:
        if cancel_event is not None and cancel_event.is_set():
            raise RegistryError("Cancelled by user", 2)
        caller = CALLERS[member["kind"]]
        res = caller(
            member,
            eff_model,
            eff_effort,
            os.path.realpath(folder),
            prompt,
            write,
            exec_allowed,
            resume,
            log_handle,
            deadline,
            on_process=on_process,
            cancel_event=cancel_event,
        )
        res["log_path"] = log_path_str
        res["member"] = name
        res["kind"] = member["kind"]
        return res
    except subprocess.TimeoutExpired:
        raise RegistryError(f"Member {name} timed out after {timeout_minutes:g} min", 2)
    except FileNotFoundError:
        raise RegistryError(f"Executable not found for {name}: {resolved_bin}", 1)
    finally:
        if own_log:
            try:
                log_handle.flush()
            except OSError:
                pass
            try:
                log_handle.close()
            except OSError:
                pass


def query_member_models(reg: dict[str, Any], name: str) -> dict[str, Any]:
    if name not in reg.get("members", {}):
        raise RegistryError(f"Unknown member: {name}", 1)
    member = reg["members"][name]
    kind = member["kind"]
    prog = resolve_member_executable(member)
    if kind == "acp":
        with tempfile.TemporaryFile("w+", encoding="utf-8") as log:
            res = call_registered_member(
                reg, name, folder=tempfile.gettempdir(), prompt=None, write=False, timeout_minutes=2.0, log=log
            )
            return {"ok": True, "member": name, "kind": kind, "info": res.get("info") or {}}
    if kind == "agy":
        env, _ = build_member_env(member, increment_depth=False)
        proc = subprocess.run(
            _normalize_launch_cmd([prog, "models"]),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        return {"ok": proc.returncode == 0, "member": name, "kind": kind, "raw_output": proc.stdout.strip(), "stderr": proc.stderr.strip()}
    return {
        "ok": True,
        "member": name,
        "kind": kind,
        "info": {"note": f"{kind} does not advertise models dynamically; pass provider model slug directly"},
    }


def probe_members(
    reg: dict[str, Any],
    names: Optional[list[str]] = None,
    *,
    timeout_minutes: float = 3.0,
) -> dict[str, Any]:
    """Concurrently probe members in empty temp dirs for answer + file-write capability."""
    targets = list(names) if names else [n for n in reg["members"] if n not in reg.get("tested", {})]
    for n in targets:
        if n not in reg["members"]:
            raise RegistryError(f"Unknown member: {n}", 1)
    if not targets:
        return {"ok": True, "probed": {}, "note": "All members already tested; pass explicit names to retest"}

    def _probe_one(name: str) -> tuple[str, dict[str, Any]]:
        folder = os.path.realpath(tempfile.mkdtemp(prefix=f"hl-probe-{name}-"))
        result: dict[str, Any] = {"at": datetime.date.today().isoformat(), "answers": False, "writes": False}
        try:
            got = call_registered_member(
                reg,
                name,
                folder=folder,
                prompt=PROBE_PROMPT,
                write=True,
                exec_allowed=True,
                timeout_minutes=timeout_minutes,
            )
            wrote = os.path.exists(os.path.join(folder, "probe.txt"))
            ans = str(got.get("answer") or "").strip()
            result["answers"] = bool(ans)
            result["writes"] = wrote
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
        if result["answers"]:
            note_member_success(name)
        else:
            note_member_failure(name, result.get("why") or "probe failed")
        return name, result

    probed: dict[str, Any] = {}
    if len(targets) == 1:
        k, v = _probe_one(targets[0])
        probed[k] = v
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
            for k, v in pool.map(_probe_one, targets):
                probed[k] = v
    return {"ok": True, "probed": probed}


def is_member_usable(reg: dict[str, Any], name: str, *, write: bool) -> bool:
    tested = (reg.get("tested") or {}).get(name)
    if not tested:
        return True
    if not tested.get("answers"):
        return False
    if write and tested.get("writes") is False:
        return False
    return True
