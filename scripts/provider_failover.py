#!/usr/bin/env python3
"""Read-only CC Switch provider reader, isolated runtime materializer, and session checkpoint builder.

Supports manual and automatic failover across CC Switch providers without mutating
global user configs (`~/.claude/settings.json`, `~/.codex/config.toml`, `~/.cc-switch/cc-switch.db`)
and without leaking credentials into repositories, manifests, logs, or CLI output.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ImportError:
        tomllib = None  # type: ignore[assignment]


CC_SWITCH_DB_ENV = "HARNESS_LOOP_CC_SWITCH_DB"
RUNTIME_DIR_ENV = "HARNESS_LOOP_RUNTIME_DIR"
RUNTIME_LEASE_FILE = ".runtime-owner.json"
RUNTIME_CLEANUP_LOCK_FILE = ".cleanup.lock"
RUNTIME_STAGING_PREFIX = ".staging-"

SUPPORTED_PROVIDER_HARNESSES = ("claude", "codex")

CLAUDE_PROVIDER_ENV_PREFIXES = ("ANTHROPIC_",)
CLAUDE_PROVIDER_ENV_KEYS = frozenset(
    {
        "CLAUDE_CODE_SUBAGENT_MODEL",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
        "CLAUDE_CODE_EFFORT_LEVEL",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
        "CLAUDE_CODE_AUTO_MODE_SERVER",
        "CLAUDE_CODE_DISABLE_ARTIFACT",
    }
)
CLAUDE_SHELL_ENV_UNSET = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
    "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME",
    "ANTHROPIC_DISABLE_THINKING",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
    "CLAUDE_CODE_AUTO_MODE_SERVER",
    "CLAUDE_CODE_DISABLE_ARTIFACT",
)
CLAUDE_SAFE_TOP_LEVEL_DEFAULTS = (
    "permissions",
    "hooks",
    "enabledPlugins",
    "language",
    "skipDangerousModePermissionPrompt",
    "teammateMode",
    "terminalProgressBarEnabled",
    "verbose",
    "statusLine",
    "alwaysThinkingEnabled",
)

CODEX_ENV_UNSET = ("OPENAI_API_KEY", "OPENAI_BASE_URL")
CODEX_SYMLINK_ITEMS = (
    "sessions",
    "session_index.jsonl",
    "AGENTS.md",
    "skills",
    "rules",
    "models_cache.json",
)

RESUME_INCOMPATIBLE_PATTERNS = tuple(
    re.compile(pat, re.IGNORECASE)
    for pat in (
        r"invalid.?signature",
        r"(thinking|redacted_thinking).*?(signature|block|invalid)",
        r"invalid_request_error",
        r"tool_use.*without.*tool_result",
        r"session.*not.?found|no conversation found",
        r"(model_provider|provider).*mismatch",
        r"previous_response_id",
        r"corrupt(?:ed)?.*session",
        r"\bhttp\s*400\b|status[:= ]+400\b",
    )
)

_SECRET_KEY_NAME_RE = re.compile(
    r"(?:^|_|-)(?:api_?key|auth_?token|access_?token|refresh_?token|secret(?:_?key)?|password|passwd|private_?key|authorization|x[-_]api[-_]key|session[-_]?token|bearer)$",
    re.IGNORECASE,
)

_SECRET_TEXT_PATTERNS = (
    # Quoted JSON key-value pairs (handles escaped characters inside quoted value)
    re.compile(
        r'("(?i:[A-Z0-9_.-]*(?:API_?KEY|AUTH_?TOKEN|ACCESS_?TOKEN|REFRESH_?TOKEN|SECRET(?:_?KEY)?|PASSWORD|AUTHORIZATION|X-API-KEY|TOKEN))"\s*:\s*")((?:\\.|[^"\\])*)(")'
    ),
    # Backslash-escaped nested JSON key-value pairs (e.g. inside serialized JSON string values)
    re.compile(
        r'(\\"(?i:[A-Z0-9_.-]*(?:API_?KEY|AUTH_?TOKEN|ACCESS_?TOKEN|REFRESH_?TOKEN|SECRET(?:_?KEY)?|PASSWORD|AUTHORIZATION|X-API-KEY|TOKEN))\\"\s*:\s*\\")((?:\\\\.|[^"\\])*)(\\")'
    ),
    # Known vendor token formats
    re.compile(r"\bsk-[A-Za-z0-9._-]{8,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    # Authorization header tokens
    re.compile(r"\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    # Quoted or unquoted env / TOML / header key-value assignments
    re.compile(
        r'((?:ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|ANTHROPIC_CUSTOM_HEADERS|OPENAI_API_KEY|GEMINI_API_KEY|KIMI_API_KEY|XAI_API_KEY|CURSOR_API_KEY|GITHUB_TOKEN|API_KEY|AUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|SECRET_KEY|PASSWORD|X-API-KEY|AUTHORIZATION)\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s"\',;{}\[\]]+)',
        re.IGNORECASE,
    ),
)


def now_iso() -> str:
    """Return local ISO-8601 timestamp rounded to seconds."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def get_cc_switch_db_path(db_path: Path | str | None = None) -> Path:
    """Resolve CC Switch SQLite database path dynamically without freezing HOME."""
    if db_path:
        return Path(db_path).expanduser().resolve()
    env_override = (os.environ.get(CC_SWITCH_DB_ENV) or "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    return (Path.home() / ".cc-switch" / "cc-switch.db").resolve()


def get_runtime_root(runtime_root: Path | str | None = None) -> Path:
    """Resolve isolated runtime directory root outside target repositories."""
    if runtime_root:
        return Path(runtime_root).expanduser().resolve()
    env_override = (os.environ.get(RUNTIME_DIR_ENV) or "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    return (Path.home() / ".cache" / "harness-loop" / "runtime").resolve()


def get_writers_root(runtime_root: Path | str | None = None) -> Path:
    """Resolve cross-repo non-git writer lock root STRICTLY OUTSIDE runtime cleanup tree.

    Invariant: the same physical non-git workdir MUST map to the exact same writer lock/claim
    across all processes regardless of per-run `HARNESS_LOOP_RUNTIME_DIR` overrides!
    """
    env_writers = (os.environ.get("HARNESS_LOOP_WRITERS_DIR") or "").strip()
    if env_writers:
        return Path(env_writers).expanduser().resolve()
    return (Path.home() / ".cache" / "harness-loop" / "writers").resolve()


def _get_private_reply_raw_root() -> Path:
    """Return un-resolved private reply root path so symlinked roots can be rejected before `.resolve()`."""
    env_priv = (os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR") or "").strip()
    return Path(env_priv).expanduser() if env_priv else (Path.home() / ".cache" / "harness-loop" / "reply-tmp")


def _get_private_reply_root() -> Path:
    """Resolve root directory for private unredacted CLI `-o` output files."""
    return _get_private_reply_raw_root().resolve()


def get_private_reply_path(run_slug: str, job_id: str, filename: str = "raw-reply.tmp") -> Path:
    """Allocate a 0700-protected private temp file OUTSIDE repo for raw unredacted CLI `-o` output.

    Invariant (#6): refuses a symlinked root OR any symlink component within the private root (never follows
    symlinks on mkdir, chmod, or file creation, and opens with O_NOFOLLOW) and rolls back any newly created
    empty parent dirs on error.
    """
    raw_base = _get_private_reply_raw_root()
    if raw_base.is_symlink():
        raise RuntimeError(f"Refusing to allocate private reply under symlinked root: {raw_base}")
    base = raw_base.resolve()
    scope_dir = base / sanitize_slug(run_slug or "run", max_len=64)
    job_dir = scope_dir / sanitize_slug(job_id or "job", max_len=64)
    target = job_dir / sanitize_slug(filename, max_len=80)
    if (
        scope_dir.is_symlink()
        or job_dir.is_symlink()
        or target.is_symlink()
        or _has_symlink_component_within_root(target, base)
    ):
        raise RuntimeError(f"Refusing to allocate private reply through symlink outside {base}: {target}")
    base_existed = base.exists()
    scope_existed = scope_dir.exists()
    job_existed = job_dir.exists()
    try:
        base.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
        if scope_dir.is_symlink() or _has_symlink_component_within_root(scope_dir, base):
            raise RuntimeError(f"Refusing to allocate private reply through symlink scope: {scope_dir}")
        scope_dir.mkdir(exist_ok=True)
        if not scope_dir.resolve().is_relative_to(base):
            raise RuntimeError(f"Private reply scope escapes root {base}: {scope_dir}")
        try:
            os.chmod(scope_dir, 0o700)
        except OSError:
            pass
        if job_dir.is_symlink() or _has_symlink_component_within_root(job_dir, base):
            raise RuntimeError(f"Refusing to allocate private reply through symlink job dir: {job_dir}")
        job_dir.mkdir(exist_ok=True)
        if not job_dir.resolve().is_relative_to(base):
            raise RuntimeError(f"Private reply job dir escapes root {base}: {job_dir}")
        try:
            os.chmod(job_dir, 0o700)
        except OSError:
            pass
        if target.is_symlink():
            raise RuntimeError(f"Refusing to open symlinked private reply file: {target}")
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        if not target.exists():
            fd = os.open(str(target), flags | os.O_TRUNC, 0o600)
            os.close(fd)
        else:
            fd = os.open(str(target), flags, 0o600)
            os.close(fd)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        return target
    except BaseException:
        if not job_existed and not job_dir.is_symlink():
            try:
                job_dir.rmdir()
            except OSError:
                pass
        if not scope_existed and not scope_dir.is_symlink():
            try:
                scope_dir.rmdir()
            except OSError:
                pass
        if not base_existed and not base.is_symlink():
            try:
                base.rmdir()
            except OSError:
                pass
        raise


def _parent_has_non_os_symlink(parent: Path) -> bool:
    """Return True if `parent` traverses any symlink other than macOS root `/var` or `/tmp` -> `/private/...`."""
    try:
        if parent.is_symlink():
            return True
        abs_p = os.path.abspath(str(parent.expanduser()))
        real_p = os.path.realpath(abs_p)
        if abs_p == real_p:
            return False
        if sys.platform == "darwin" and (abs_p.startswith("/var/") or abs_p.startswith("/tmp/")):
            return ("/private" + abs_p) != real_p
        return True
    except OSError:
        return True


def validate_private_reply_path(raw_path: Path | str | None) -> tuple[bool, bool, str]:
    """Validate a raw private reply path BEFORE any open/read/write/cleanup operation.

    Returns `(ok, in_private_root, reason)`:
    - Rejects empty paths and symlinked private roots.
    - Inside private root: rejects symlink leaf OR any symlink ancestor within root, and requires resolved
      parent to remain strictly within the private root.
    - Outside private root (legacy/custom `.raw.tmp`): requires `.raw.tmp` suffix, non-symlink leaf, and
      zero non-OS symlink ancestors.
    """
    if not raw_path:
        return False, False, "empty_path"
    raw_base = _get_private_reply_raw_root()
    if raw_base.is_symlink():
        return False, False, "symlinked_private_root"
    base = raw_base.resolve()
    p = Path(str(raw_path))
    p_abs = Path(os.path.abspath(str(p.expanduser())))
    raw_base_abs = Path(os.path.abspath(str(raw_base)))
    lexically_in_base = p_abs.is_relative_to(base) or p_abs.is_relative_to(raw_base_abs)

    if lexically_in_base:
        if p.is_symlink():
            return False, True, "symlink_leaf"
        if _has_symlink_component_within_root(p.parent, base):
            return False, True, "symlink_ancestor_in_private_root"
        try:
            resolved_parent = p.parent.resolve()
            if not resolved_parent.is_relative_to(base):
                return False, True, "escaped_private_root"
        except OSError as exc:
            return False, True, f"resolve_failed:{exc}"
        return True, True, ""

    if not p.name.endswith(".raw.tmp"):
        return False, False, "outside_private_root_non_raw_tmp"
    if p.is_symlink():
        return False, False, "symlink_leaf"
    if _parent_has_non_os_symlink(p.parent):
        return False, False, "symlink_ancestor_outside_private_root"
    return True, False, ""


def read_private_reply_text(raw_path: Path | str) -> str:
    """Safely read a validated private raw reply file using `O_NOFOLLOW`."""
    ok, _, reason = validate_private_reply_path(raw_path)
    if not ok:
        raise RuntimeError(f"Refusing to read untrusted/symlinked private reply path ({reason}): {raw_path}")
    p = Path(str(raw_path))
    fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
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


def write_private_reply_text(raw_path: Path | str, text: str) -> None:
    """Atomically overwrite a validated private raw reply file without truncating the existing file on I/O failure.

    Invariant (#3): writes replacement bytes to a unique `0600` sibling temp file (via `O_CREAT|O_EXCL|O_NOFOLLOW`),
    fsyncs, re-validates the destination path against symlink swaps, and swaps atomically via `os.replace`.
    Any write error (`EIO`, `ENOSPC`) removes ONLY the temp file and leaves the original raw reply 100% intact!
    """
    ok, _, reason = validate_private_reply_path(raw_path)
    if not ok:
        raise RuntimeError(f"Refusing to write untrusted/symlinked private reply path ({reason}): {raw_path}")
    p = Path(str(raw_path))
    data = (text or "").encode("utf-8")
    tmp_path = p.parent / f".{p.name}.redact.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(
        str(tmp_path),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        try:
            view = memoryview(data)
            total = 0
            while total < len(view):
                written = os.write(fd, view[total:])
                if written <= 0:
                    raise OSError("short write while redacting private reply file")
                total += written
            try:
                os.fsync(fd)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)):
                    raise
        finally:
            os.close(fd)
        ok_after, _, reason_after = validate_private_reply_path(p)
        if not ok_after or p.is_symlink():
            raise RuntimeError(
                f"Refusing to replace untrusted/symlinked private reply path ({reason_after or 'symlink_leaf'}): {p}"
            )
        os.replace(str(tmp_path), str(p))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def cleanup_private_reply_path(raw_path: Path | str | None) -> None:
    """Wipe and remove a private raw reply temp file (and its empty private job dir strictly within private root)."""
    if not raw_path:
        return
    raw_base = _get_private_reply_raw_root()
    if raw_base.is_symlink():
        return
    base = raw_base.resolve()
    p = Path(str(raw_path))
    ok, in_private_root, reason = validate_private_reply_path(p)
    if not ok:
        # Allow unlinking a bare symlink LEAF directly inside an uncompromised private root dir
        # (never following the symlink target!), while refusing ALL symlinked ancestors or external targets.
        if reason == "symlink_leaf" and in_private_root and not _has_symlink_component_within_root(p.parent, base):
            try:
                if p.parent.resolve().is_relative_to(base):
                    p.unlink(missing_ok=True)
            except OSError:
                pass
        return

    try:
        if p.exists():
            try:
                fd = os.open(str(p), os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
                os.close(fd)
            except OSError:
                pass
            p.unlink(missing_ok=True)
    except OSError:
        pass
    if in_private_root:
        try:
            parent = p.parent
            if (
                parent != base
                and not parent.is_symlink()
                and parent.exists()
                and parent.is_dir()
                and not any(parent.iterdir())
            ):
                parent.rmdir()
        except OSError:
            pass


def sanitize_slug(raw: str, max_len: int = 32) -> str:
    """Sanitize path segments to safe ASCII slug characters."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip("-._")
    return (cleaned or "item")[:max_len]


def sanitize_base_url(url: str | None) -> str:
    """Strip userinfo, query string, and fragment from a provider URL."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return raw.split("?", 1)[0].split("#", 1)[0]
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        path = parsed.path.rstrip("/")
        return f"{parsed.scheme}://{host}{port}{path}"
    except ValueError:
        return ""


def redact_secret_like_strings(text: str) -> str:
    """Redact API keys, quoted/escaped JSON secrets, env assignments, and bearer tokens from text."""
    out = text or ""
    out = _SECRET_TEXT_PATTERNS[0].sub(r"\1<REDACTED>\3", out)
    out = _SECRET_TEXT_PATTERNS[1].sub(r"\1<REDACTED>\3", out)
    out = _SECRET_TEXT_PATTERNS[2].sub("sk-<REDACTED>", out)
    out = _SECRET_TEXT_PATTERNS[3].sub("gh_<REDACTED>", out)
    out = _SECRET_TEXT_PATTERNS[4].sub("xox-<REDACTED>", out)
    out = _SECRET_TEXT_PATTERNS[5].sub("AIza<REDACTED>", out)
    out = _SECRET_TEXT_PATTERNS[6].sub(r"\1 <REDACTED>", out)
    out = _SECRET_TEXT_PATTERNS[7].sub(r"\1<REDACTED>", out)
    return out


def redact_secrets_in_obj(val: Any) -> Any:
    """Recursively redact secret-named dict fields and decoded/nested JSON strings."""
    if isinstance(val, str):
        s_strip = val.strip()
        if len(s_strip) >= 2 and s_strip[0] in ("{", "[") and s_strip[-1] in ("}", "]"):
            try:
                nested = json.loads(s_strip)
                if isinstance(nested, (dict, list)):
                    return json.dumps(redact_secrets_in_obj(nested), ensure_ascii=False)
            except json.JSONDecodeError:
                pass
        return redact_secret_like_strings(val)
    if isinstance(val, dict):
        out: dict[Any, Any] = {}
        for k, v in val.items():
            ks = str(k)
            if _SECRET_KEY_NAME_RE.search(ks) and isinstance(v, str) and v.strip():
                out[k] = "<REDACTED>"
            else:
                out[k] = redact_secrets_in_obj(v)
        return out
    if isinstance(val, list):
        return [redact_secrets_in_obj(item) for item in val]
    return val


def redact_json_or_text_line(line: str) -> str:
    """Redact structured JSONL event lines at decoded field level, falling back to text redaction."""
    raw = line or ""
    has_nl = raw.endswith("\n")
    body = raw[:-1] if has_nl else raw
    stripped = body.strip()
    if len(stripped) >= 2 and stripped[0] in ("{", "[") and stripped[-1] in ("}", "]"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, (dict, list)):
                out = json.dumps(redact_secrets_in_obj(parsed), ensure_ascii=False)
                return out + ("\n" if has_nl else "")
        except json.JSONDecodeError:
            pass
    out = redact_secret_like_strings(body)
    return out + ("\n" if has_nl else "")


def toml_basic_string(raw: str) -> str:
    """Serialize a Python string into a valid TOML 1.0 basic string (UTF-8 safe, no UTF-16 surrogates)."""
    parts: list[str] = ['"']
    for ch in raw:
        code = ord(ch)
        if ch == "\\":
            parts.append("\\\\")
        elif ch == '"':
            parts.append('\\"')
        elif ch == "\b":
            parts.append("\\b")
        elif ch == "\t":
            parts.append("\\t")
        elif ch == "\n":
            parts.append("\\n")
        elif ch == "\f":
            parts.append("\\f")
        elif ch == "\r":
            parts.append("\\r")
        elif code < 0x20 or code == 0x7F:
            parts.append(f"\\u{code:04x}")
        else:
            parts.append(ch)
    parts.append('"')
    return "".join(parts)


def validate_codex_toml(toml_text: str, *, context: str = "config.toml") -> dict[str, Any]:
    """Strictly parse generated Codex TOML via full TOML 1.0 parser (stdlib tomllib 3.11+ or tomli).
    Fail-closed if no full TOML parser is installed: never guess with regex/line checks."""
    if tomllib is None:
        raise ValueError(
            f"Cannot safely validate Codex TOML ({context}): Python 3.11+ (stdlib tomllib) or `tomli` "
            "package is required; refusing to proceed without a full TOML 1.0 parser."
        )
    try:
        parsed = tomllib.loads(toml_text)
    except Exception as exc:
        raise ValueError(f"Generated Codex TOML failed validation ({context}): {exc}") from exc
    return parsed if isinstance(parsed, dict) else {}


def is_resume_incompatible_error(text: str) -> bool:
    """Detect whether an error or stdout tail indicates cross-provider --resume incompatibility."""
    sample = (text or "").strip()
    if not sample:
        return False
    return any(pat.search(sample) for pat in RESUME_INCOMPATIBLE_PATTERNS)


def _open_ro_sqlite(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"CC Switch database not found: {db_path}")
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def _parse_codex_toml_summary(config_text: str) -> tuple[str, str]:
    """Extract (model, base_url) from Codex TOML settings without printing secrets."""
    model = ""
    base_url = ""
    m_mod = re.search(r'(?m)^\s*model\s*=\s*["\']([^"\']+)["\']', config_text or "")
    if m_mod:
        model = m_mod.group(1).strip()
    m_url = re.search(r'(?m)^\s*base_url\s*=\s*["\']([^"\']+)["\']', config_text or "")
    if m_url:
        base_url = sanitize_base_url(m_url.group(1).strip())
    return model, base_url


def _summarize_provider_row(row: dict[str, Any]) -> dict[str, Any]:
    """Convert raw CC Switch row into a credential-free public summary dict."""
    app_type = str(row.get("app_type") or "")
    raw_cfg_str = str(row.get("settings_config") or "{}")
    base_url = sanitize_base_url(row.get("website_url"))
    model = ""
    auth_kind = "none"

    try:
        parsed_cfg = json.loads(raw_cfg_str) if raw_cfg_str.strip() else {}
    except json.JSONDecodeError:
        parsed_cfg = {}

    if isinstance(parsed_cfg, dict):
        if app_type == "codex":
            toml_text = str(parsed_cfg.get("config") or "")
            c_model, c_url = _parse_codex_toml_summary(toml_text)
            model = c_model or model
            base_url = c_url or base_url
            auth_obj = parsed_cfg.get("auth")
            if isinstance(auth_obj, dict) and auth_obj:
                if auth_obj.get("OPENAI_API_KEY"):
                    auth_kind = "api_key"
                elif auth_obj.get("tokens") or auth_obj.get("auth_mode"):
                    auth_kind = "oauth"
                else:
                    auth_kind = "configured"
            elif re.search(r"requires_openai_auth\s*=\s*true", toml_text, re.IGNORECASE):
                auth_kind = "oauth"
        else:
            env_obj = parsed_cfg.get("env") if isinstance(parsed_cfg.get("env"), dict) else {}
            if isinstance(parsed_cfg.get("model"), str) and parsed_cfg.get("model"):
                model = parsed_cfg["model"].strip()
            elif isinstance(env_obj.get("ANTHROPIC_MODEL"), str) and env_obj.get("ANTHROPIC_MODEL"):
                model = env_obj["ANTHROPIC_MODEL"].strip()
            if isinstance(env_obj.get("ANTHROPIC_BASE_URL"), str) and env_obj.get("ANTHROPIC_BASE_URL"):
                base_url = sanitize_base_url(env_obj["ANTHROPIC_BASE_URL"])
            if env_obj.get("ANTHROPIC_AUTH_TOKEN"):
                auth_kind = "auth_token"
            elif env_obj.get("ANTHROPIC_API_KEY") or parsed_cfg.get("apiKeyHelper"):
                auth_kind = "api_key"

    return {
        "id": str(row.get("id") or ""),
        "app_type": app_type,
        "name": str(row.get("name") or ""),
        "is_current": bool(row.get("is_current")),
        "in_failover_queue": bool(row.get("in_failover_queue")),
        "sort_index": row.get("sort_index"),
        "category": str(row.get("category") or ""),
        "notes": redact_secret_like_strings(str(row.get("notes") or "")),
        "base_url": base_url,
        "model": model,
        "auth_kind": auth_kind,
    }


def _fetch_provider_rows(
    harness: str | None = None,
    *,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    resolved_db = get_cc_switch_db_path(db_path)
    conn = _open_ro_sqlite(resolved_db)
    try:
        cur = conn.cursor()
        cols_info = cur.execute("PRAGMA table_info(providers)").fetchall()
        existing_cols = {str(r[1]) for r in cols_info}
        wanted = [
            "id",
            "app_type",
            "name",
            "settings_config",
            "website_url",
            "category",
            "sort_index",
            "notes",
            "is_current",
            "in_failover_queue",
        ]
        select_exprs = [col if col in existing_cols else f"NULL AS {col}" for col in wanted]
        sql = f"SELECT {', '.join(select_exprs)} FROM providers"
        params: list[Any] = []
        if harness:
            app_type = harness.strip().lower()
            sql += " WHERE LOWER(app_type) = ?"
            params.append(app_type)
        cur.execute(sql, params)
        rows: list[dict[str, Any]] = []
        for raw_row in cur.fetchall():
            rows.append(dict(zip(wanted, raw_row)))
        return rows
    finally:
        conn.close()


def list_cc_switch_providers(
    harness: str | None = None,
    *,
    queue_only: bool = False,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """List sanitized CC Switch providers ordered by current -> sort_index -> name."""
    rows = _fetch_provider_rows(harness, db_path=db_path)
    items = [_summarize_provider_row(r) for r in rows]
    if queue_only:
        items = [it for it in items if it.get("in_failover_queue")]
    items.sort(
        key=lambda it: (
            0 if it.get("is_current") else 1,
            it["sort_index"] if isinstance(it.get("sort_index"), int) else 999999,
            it["name"].lower(),
            it["id"],
        )
    )
    return items


def resolve_provider(
    harness: str,
    selector: str,
    *,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Resolve a provider selector (id, exact name, id prefix, or unique substring)."""
    query = (selector or "").strip()
    if not query:
        raise ValueError(f"Empty provider selector for harness {harness!r}")
    items = list_cc_switch_providers(harness, db_path=db_path)
    if not items:
        raise ValueError(f"No CC Switch providers found for harness {harness!r}")

    # 1. Exact ID match
    for it in items:
        if it["id"] == query:
            return it

    # 2. Exact name match (case-insensitive)
    q_low = query.lower()
    exact_names = [it for it in items if (it["name"] or "").strip().lower() == q_low]
    if len(exact_names) == 1:
        return exact_names[0]
    if len(exact_names) > 1:
        opts = ", ".join(f"{it['name']}({it['id'][:8]})" for it in exact_names)
        raise ValueError(f"Ambiguous provider name {selector!r} for {harness}: {opts}")

    # 3. ID prefix match (>= 6 chars)
    if len(query) >= 6:
        pref = [it for it in items if it["id"].lower().startswith(q_low)]
        if len(pref) == 1:
            return pref[0]
        if len(pref) > 1:
            opts = ", ".join(f"{it['name']}({it['id'][:8]})" for it in pref)
            raise ValueError(f"Ambiguous provider ID prefix {selector!r}: {opts}")

    # 4. Unique substring match on name or notes
    subs = [it for it in items if q_low in (it["name"] or "").lower()]
    if len(subs) == 1:
        return subs[0]
    if len(subs) > 1:
        opts = ", ".join(f"{it['name']}({it['id'][:8]})" for it in subs)
        raise ValueError(f"Ambiguous provider selector {selector!r} for {harness}; matches: {opts}")

    avail = ", ".join(f"{it['name']}({it['id'][:8]})" for it in items if it.get("name"))
    raise ValueError(f"Provider {selector!r} not found for {harness}. Available: {avail}")


def expand_fallback_specs(
    harness: str,
    raw_specs: str | list[str] | tuple[str, ...],
    *,
    exclude_ids: tuple[str, ...] | list[str] = (),
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Expand user-ordered fallback selectors and `@queue` into deduplicated provider summaries."""
    if isinstance(raw_specs, str):
        tokens = [tok.strip() for tok in raw_specs.split(",") if tok.strip()]
    else:
        tokens = [str(tok).strip() for tok in raw_specs if str(tok).strip()]

    excluded = {str(x).strip() for x in exclude_ids if str(x).strip()}
    seen_ids: set[str] = set()
    resolved: list[dict[str, Any]] = []

    for tok in tokens:
        if tok.lower() == "@queue":
            queued = list_cc_switch_providers(harness, queue_only=True, db_path=db_path)
            queued.sort(
                key=lambda it: (
                    it["sort_index"] if isinstance(it.get("sort_index"), int) else 999999,
                    it["name"].lower(),
                    it["id"],
                )
            )
            candidates = queued
        else:
            candidates = [resolve_provider(harness, tok, db_path=db_path)]
        for item in candidates:
            pid = item["id"]
            if pid in excluded or pid in seen_ids:
                continue
            seen_ids.add(pid)
            resolved.append(item)
    return resolved


def _load_provider_raw_config(
    harness: str,
    provider_id: str,
    *,
    db_path: Path | str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Internal helper returning (sanitized_summary, parsed_settings_config). Never log raw config."""
    rows = _fetch_provider_rows(harness, db_path=db_path)
    for row in rows:
        if str(row.get("id") or "") == provider_id:
            summary = _summarize_provider_row(row)
            raw_str = str(row.get("settings_config") or "{}")
            cfg = json.loads(raw_str) if raw_str.strip() else {}
            if not isinstance(cfg, dict):
                raise ValueError(f"Invalid settings_config structure for provider {provider_id!r}")
            return summary, cfg
    raise ValueError(f"Provider ID {provider_id!r} not found for {harness}")


def _write_secret_file_0600(path: Path, content: str) -> None:
    """Atomically write sensitive runtime config with strict 0600 permissions inside 0700 dirs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def is_claude_provider_env_key(key: str) -> bool:
    up = (key or "").strip().upper()
    return any(up.startswith(pref) for pref in CLAUDE_PROVIDER_ENV_PREFIXES) or up in CLAUDE_PROVIDER_ENV_KEYS


_is_claude_provider_env_key = is_claude_provider_env_key


def collect_claude_env_unset(base_env: dict[str, str] | None = None) -> list[str]:
    """Return static + dynamically discovered ANTHROPIC_*/Claude provider env keys to unset."""
    keys: list[str] = list(CLAUDE_SHELL_ENV_UNSET)
    seen = set(keys)
    src = base_env if base_env is not None else dict(os.environ)
    for k in sorted(src.keys()):
        if is_claude_provider_env_key(str(k)) and k not in seen:
            keys.append(str(k))
            seen.add(str(k))
    return keys


@contextmanager
def _runtime_cleanup_lock(root: Path) -> Iterator[None]:
    """Short file lock coordinating runtime directory publication, lease mutation, and cleanup."""
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    lock_file = root / RUNTIME_CLEANUP_LOCK_FILE
    with lock_file.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def write_runtime_lease(
    runtime_dir: Path | str,
    *,
    repo: str = "",
    workdir: str = "",
    run_id: str = "",
    job_id: str = "",
    harness: str = "",
    owner_pid: int | None = None,
    worker_pid: int = 0,
    worker_pgid: int = 0,
    bg_id: str = "",
    session_id: str = "",
    session_name: str = "",
    pid_file: str = "",
    backend: str = "",
    state: str = "STARTING",
    lease_token: str = "",
    lease_version: int = 1,
) -> Path:
    """Atomically write/update the global ownership lease file inside a runtime directory."""
    rt_path = Path(runtime_dir).expanduser().resolve()
    lease_path = rt_path / RUNTIME_LEASE_FILE
    payload = {
        "repo": str(repo or ""),
        "workdir": str(workdir or repo or ""),
        "run_id": str(run_id or ""),
        "job_id": str(job_id or ""),
        "harness": str(harness or ""),
        "owner_pid": int(os.getpid() if owner_pid is None else owner_pid),
        "worker_pid": int(worker_pid or 0),
        "worker_pgid": int(worker_pgid or 0),
        "bg_id": str(bg_id or ""),
        "session_id": str(session_id or ""),
        "session_name": str(session_name or ""),
        "pid_file": str(pid_file or ""),
        "backend": str(backend or ""),
        "state": str(state or "STARTING"),
        "lease_token": str(lease_token or secrets.token_hex(6)),
        "lease_version": int(lease_version or 1),
        "updated_at": now_iso(),
    }
    _write_secret_file_0600(lease_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return lease_path


def read_runtime_lease(runtime_dir: Path | str) -> dict[str, Any] | None:
    """Read and validate ownership lease metadata from a runtime directory, if present.

    Suggestion 2: require valid non-empty string `job_id` and `state` fields (rejecting `{}` or malformed
    dicts so cleanup never proceeds without valid ownership/liveness metadata!).
    """
    lease_path = Path(runtime_dir).expanduser() / RUNTIME_LEASE_FILE
    if not lease_path.exists():
        return None
    try:
        data = json.loads(lease_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(data, dict):
            return None
        jid = data.get("job_id")
        st = data.get("state")
        if not isinstance(jid, str) or not jid.strip() or not isinstance(st, str) or not st.strip():
            return None
        return data
    except (OSError, json.JSONDecodeError):
        return None


def update_runtime_lease(runtime_dir: Path | str, *, expected_job_id: str = "", require_unreleased: bool = False, **updates: Any) -> bool:
    """Atomically update fields and increment lease_version under the runtime root lock."""
    rt_path = Path(runtime_dir).expanduser().resolve()
    if not rt_path.exists():
        return False
    root = rt_path.parent.parent if rt_path.parent != rt_path else rt_path.parent
    with _runtime_cleanup_lock(root):
        if not rt_path.exists():
            return False
        cur = read_runtime_lease(rt_path)
        if cur is None:
            return False
        if expected_job_id and cur.get("job_id") and cur.get("job_id") != expected_job_id:
            return False
        if require_unreleased and str(cur.get("state") or "").upper() == "RELEASED":
            return False
        for k, v in updates.items():
            if v is not None:
                cur[k] = v
        cur["lease_version"] = int(cur.get("lease_version") or 0) + 1
        cur["updated_at"] = now_iso()
        try:
            _write_secret_file_0600(rt_path / RUNTIME_LEASE_FILE, json.dumps(cur, ensure_ascii=False, indent=2) + "\n")
            return True
        except OSError:
            return False


def release_runtime_lease(runtime_dir: Path | str, *, job_id: str = "") -> bool:
    """Mark a runtime directory lease as RELEASED (incrementing lease_version) under lock."""
    rt_path = Path(runtime_dir).expanduser().resolve()
    if not rt_path.exists():
        return False
    root = rt_path.parent.parent if rt_path.parent != rt_path else rt_path.parent
    with _runtime_cleanup_lock(root):
        if not rt_path.exists():
            return False
        cur = read_runtime_lease(rt_path)
        if cur is None:
            return False
        if job_id and cur.get("job_id") and cur.get("job_id") != job_id:
            return False
        cur["state"] = "RELEASED"
        cur["lease_version"] = int(cur.get("lease_version") or 0) + 1
        cur["updated_at"] = now_iso()
        try:
            _write_secret_file_0600(rt_path / RUNTIME_LEASE_FILE, json.dumps(cur, ensure_ascii=False, indent=2) + "\n")
            return True
        except OSError:
            return False


def _pid_exists_fast(pid: int) -> bool:
    """Fast O(1) POSIX existence check used as built-in lease safety net."""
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


def _pgid_exists_fast(pgid: int) -> bool:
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


def materialize_claude_runtime(
    provider_id: str,
    run_slug: str,
    job_id: str,
    *,
    db_path: Path | str | None = None,
    user_settings_path: Path | str | None = None,
    runtime_root: Path | str | None = None,
    dry_run: bool = False,
    lease_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize an isolated 0600 Claude Code settings JSON for a CC Switch provider."""
    summary, target_cfg = _load_provider_raw_config("claude", provider_id, db_path=db_path)

    base_path = Path(user_settings_path).expanduser() if user_settings_path else (Path.home() / ".claude" / "settings.json")
    base_cfg: dict[str, Any] = {}
    if base_path.exists():
        try:
            loaded = json.loads(base_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base_cfg = loaded
        except (OSError, json.JSONDecodeError):
            base_cfg = {}

    merged: dict[str, Any] = {}
    for key in CLAUDE_SAFE_TOP_LEVEL_DEFAULTS:
        if key in base_cfg:
            merged[key] = base_cfg[key]

    for key, val in target_cfg.items():
        if key in ("env", "model"):
            continue
        merged[key] = val

    clean_env: dict[str, str] = {}
    base_env = base_cfg.get("env") if isinstance(base_cfg.get("env"), dict) else {}
    for k, v in base_env.items():
        if _is_claude_provider_env_key(str(k)):
            continue
        if v is not None:
            clean_env[str(k)] = str(v)

    target_env = target_cfg.get("env") if isinstance(target_cfg.get("env"), dict) else {}
    for k, v in target_env.items():
        if v is not None:
            clean_env[str(k)] = str(v)
    merged["env"] = clean_env

    # Never inherit old model when target provider specifies its own model or ANTHROPIC_MODEL
    if isinstance(target_cfg.get("model"), str) and target_cfg["model"].strip():
        merged["model"] = target_cfg["model"].strip()
    elif clean_env.get("ANTHROPIC_MODEL"):
        merged["model"] = clean_env["ANTHROPIC_MODEL"].strip()

    root = get_runtime_root(runtime_root)
    scope_slug = sanitize_slug(run_slug, max_len=64)
    job_slug = sanitize_slug(job_id, max_len=64)
    scope_dir = root / scope_slug
    job_runtime_dir = scope_dir / job_slug
    settings_file = job_runtime_dir / "claude-settings.json"
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        staging_dir = scope_dir / f"{RUNTIME_STAGING_PREFIX}{job_slug}-{os.getpid()}-{secrets.token_hex(3)}"
        # Serialize scope_dir + staging_dir creation under `_runtime_cleanup_lock` so concurrent empty-scope
        # `rmdir()` in cleanup can NEVER race with `scope_dir.mkdir()` / `chmod()`!
        with _runtime_cleanup_lock(root):
            if scope_dir.is_symlink() or _has_symlink_component_within_root(scope_dir, root):
                raise RuntimeError(f"Refusing to materialize runtime through symlink scope: {scope_dir}")
            scope_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(scope_dir, 0o700)
            staging_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(staging_dir, 0o700)
        try:
            lm = dict(lease_meta or {})
            write_runtime_lease(
                staging_dir,
                repo=str(lm.get("repo") or ""),
                workdir=str(lm.get("workdir") or lm.get("repo") or ""),
                run_id=str(lm.get("run_id") or run_slug),
                job_id=job_id,
                harness="claude",
                owner_pid=int(lm.get("owner_pid") or os.getpid()),
                session_name=str(lm.get("session_name") or ""),
                pid_file=str(lm.get("pid_file") or ""),
                backend=str(lm.get("backend") or "claude_bg"),
                state="STARTING",
                lease_token=str(lm.get("lease_token") or ""),
            )
            _write_secret_file_0600(staging_dir / "claude-settings.json", json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
            with _runtime_cleanup_lock(root):
                if scope_dir.is_symlink() or _has_symlink_component_within_root(scope_dir, root):
                    raise RuntimeError(f"Refusing to publish runtime through symlink scope: {scope_dir}")
                if job_runtime_dir.exists() or job_runtime_dir.is_symlink():
                    occ_reason = _subtree_protection_reason(job_runtime_dir, require_owned_leaf=True)
                    occ_lease = (
                        read_runtime_lease(job_runtime_dir)
                        if (job_runtime_dir.is_dir() and not job_runtime_dir.is_symlink())
                        else None
                    )
                    if occ_reason or (occ_lease is not None and _is_lease_protected_default(job_runtime_dir, occ_lease)):
                        raise RuntimeError(
                            f"Refusing to overwrite occupied/protected runtime directory ({occ_reason or 'active_lease'}): {job_runtime_dir}"
                        )
                    _wipe_and_unlink_tree(job_runtime_dir)
                os.rename(str(staging_dir), str(job_runtime_dir))
        except Exception:
            if staging_dir.exists():
                _wipe_and_unlink_tree(staging_dir)
            raise

    return {
        "harness": "claude",
        "settings_file": str(settings_file),
        "runtime_dir": str(job_runtime_dir),
        "env_overrides": {},
        "env_unset": collect_claude_env_unset(),
        "env_unset_prefixes": list(CLAUDE_PROVIDER_ENV_PREFIXES),
        "provider": summary,
    }


def materialize_codex_runtime(
    provider_id: str,
    run_slug: str,
    job_id: str,
    workdir: Path | str,
    *,
    db_path: Path | str | None = None,
    base_codex_home: Path | str | None = None,
    runtime_root: Path | str | None = None,
    dry_run: bool = False,
    lease_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize an isolated 0700/0600 CODEX_HOME for a CC Switch Codex provider."""
    summary, target_cfg = _load_provider_raw_config("codex", provider_id, db_path=db_path)

    base_home = Path(base_codex_home).expanduser() if base_codex_home else (Path.home() / ".codex")
    root = get_runtime_root(runtime_root)
    scope_slug = sanitize_slug(run_slug, max_len=64)
    job_runtime_dir = root / scope_slug / sanitize_slug(job_id, max_len=64)
    codex_home = job_runtime_dir / "codex_home"

    workdir_str = str(Path(workdir).resolve())
    toml_text = str(target_cfg.get("config") or "").rstrip()
    parsed_pre = validate_codex_toml(toml_text, context=f"provider={provider_id} workdir={workdir_str}") if toml_text else {}
    existing_projects = parsed_pre.get("projects") if isinstance(parsed_pre, dict) else None
    has_project_entry = isinstance(existing_projects, dict) and workdir_str in existing_projects
    trust_header = f"[projects.{toml_basic_string(workdir_str)}]"
    if not has_project_entry:
        addition = f'\n\n{trust_header}\ntrust_level = "trusted"\n'
        toml_text = (toml_text + addition).lstrip("\n")
    else:
        toml_text = toml_text + "\n"

    # Pre-parse TOML before touching disk or switching providers (catches malformed config/path escaping)
    validate_codex_toml(toml_text, context=f"provider={provider_id} workdir={workdir_str}")

    auth_obj = target_cfg.get("auth")

    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        scope_dir = root / scope_slug
        job_slug = sanitize_slug(job_id, max_len=64)
        staging_dir = scope_dir / f"{RUNTIME_STAGING_PREFIX}{job_slug}-{os.getpid()}-{secrets.token_hex(3)}"
        with _runtime_cleanup_lock(root):
            if scope_dir.is_symlink() or _has_symlink_component_within_root(scope_dir, root):
                raise RuntimeError(f"Refusing to materialize runtime through symlink scope: {scope_dir}")
            scope_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(scope_dir, 0o700)
            staging_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(staging_dir, 0o700)
        try:
            lm = dict(lease_meta or {})
            write_runtime_lease(
                staging_dir,
                repo=str(lm.get("repo") or workdir_str),
                workdir=str(lm.get("workdir") or workdir_str),
                run_id=str(lm.get("run_id") or run_slug),
                job_id=job_id,
                harness="codex",
                owner_pid=int(lm.get("owner_pid") or os.getpid()),
                session_name=str(lm.get("session_name") or ""),
                pid_file=str(lm.get("pid_file") or ""),
                backend=str(lm.get("backend") or "wrapper"),
                state="STARTING",
                lease_token=str(lm.get("lease_token") or ""),
            )
            staging_codex_home = staging_dir / "codex_home"
            staging_codex_home.mkdir(parents=True, exist_ok=True)
            os.chmod(staging_codex_home, 0o700)

            _write_secret_file_0600(staging_codex_home / "config.toml", toml_text)

            auth_dst = staging_codex_home / "auth.json"
            if isinstance(auth_obj, dict) and len(auth_obj) > 0:
                _write_secret_file_0600(auth_dst, json.dumps(auth_obj, ensure_ascii=False, indent=2) + "\n")
            elif (base_home / "auth.json").exists():
                os.symlink(str((base_home / "auth.json").resolve()), str(auth_dst))

            if base_home.exists():
                try:
                    (base_home / "sessions").mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            for item_name in CODEX_SYMLINK_ITEMS:
                src = base_home / item_name
                dst = staging_codex_home / item_name
                try:
                    if not src.exists():
                        continue
                    os.symlink(str(src.resolve()), str(dst))
                except OSError:
                    continue

            with _runtime_cleanup_lock(root):
                if scope_dir.is_symlink() or _has_symlink_component_within_root(scope_dir, root):
                    raise RuntimeError(f"Refusing to publish runtime through symlink scope: {scope_dir}")
                if job_runtime_dir.exists() or job_runtime_dir.is_symlink():
                    occ_reason = _subtree_protection_reason(job_runtime_dir, require_owned_leaf=True)
                    occ_lease = (
                        read_runtime_lease(job_runtime_dir)
                        if (job_runtime_dir.is_dir() and not job_runtime_dir.is_symlink())
                        else None
                    )
                    if occ_reason or (occ_lease is not None and _is_lease_protected_default(job_runtime_dir, occ_lease)):
                        raise RuntimeError(
                            f"Refusing to overwrite occupied/protected runtime directory ({occ_reason or 'active_lease'}): {job_runtime_dir}"
                        )
                    _wipe_and_unlink_tree(job_runtime_dir)
                os.rename(str(staging_dir), str(job_runtime_dir))
        except Exception:
            if staging_dir.exists():
                _wipe_and_unlink_tree(staging_dir)
            raise

    return {
        "harness": "codex",
        "codex_home": str(codex_home),
        "runtime_dir": str(job_runtime_dir),
        "env_overrides": {"CODEX_HOME": str(codex_home)},
        "env_unset": list(CODEX_ENV_UNSET),
        "env_unset_prefixes": [],
        "provider": summary,
    }


def materialize_provider_runtime(
    harness: str,
    provider_id: str,
    run_slug: str,
    job_id: str,
    workdir: Path | str,
    *,
    db_path: Path | str | None = None,
    runtime_root: Path | str | None = None,
    dry_run: bool = False,
    lease_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Materialize isolated runtime config for `claude` or `codex`; raise if unsupported."""
    h = (harness or "").strip().lower()
    if h == "claude":
        return materialize_claude_runtime(
            provider_id,
            run_slug,
            job_id,
            db_path=db_path,
            runtime_root=runtime_root,
            dry_run=dry_run,
            lease_meta=lease_meta,
        )
    if h == "codex":
        return materialize_codex_runtime(
            provider_id,
            run_slug,
            job_id,
            workdir,
            db_path=db_path,
            runtime_root=runtime_root,
            dry_run=dry_run,
            lease_meta=lease_meta,
        )
    raise ValueError(f"Runtime provider isolation is supported for claude/codex, not {harness!r}")


def _wipe_and_unlink_tree(path: Path) -> None:
    """Overwrite secret files before unlinking files/symlinks and empty dirs without shell rm."""
    if path.is_symlink() or path.is_file():
        if path.is_file() and not path.is_symlink() and path.name in ("claude-settings.json", "auth.json", "config.toml"):
            try:
                path.write_text("", encoding="utf-8")
            except OSError:
                pass
        path.unlink(missing_ok=True)
        return
    if path.is_dir():
        for child in list(path.iterdir()):
            _wipe_and_unlink_tree(child)
        path.rmdir()


def _overlaps_writers_root(path: Path) -> bool:
    """Return True if `path` equals, is inside, or is an ancestor of the global writers lock root."""
    try:
        rp = path.expanduser().resolve()
        wr = get_writers_root().resolve()
    except OSError:
        return True
    return rp == wr or wr.is_relative_to(rp) or rp.is_relative_to(wr)


_STAGING_DIR_NAME_RE = re.compile(r"^\.staging-[A-Za-z0-9._-]+-(\d+)-[0-9a-f]{6}$")


def _is_valid_runtime_staging_name(name: str) -> int | None:
    """Return creator PID iff `name` strictly matches our generated `.staging-<slug>-<pid>-<6hex>` format."""
    m = _STAGING_DIR_NAME_RE.match(name or "")
    if not m:
        return None
    try:
        pid = int(m.group(1))
        return pid if pid > 0 else None
    except ValueError:
        return None


def _is_in_authorized_paths(target: Path, authorized_paths: set[Path] | frozenset[Path]) -> bool:
    """Return True iff `target` physically matches an explicitly authorized manifest-recorded legacy dir."""
    if not authorized_paths:
        return False
    try:
        target_res = target.resolve()
    except OSError:
        return False
    for ap in authorized_paths:
        try:
            if target_res == ap or (target_res.exists() and ap.exists() and os.path.samefile(target_res, ap)):
                return True
        except OSError:
            continue
    return False


def _has_symlink_component_within_root(raw_path: Path, root: Path) -> bool:
    """Return True if `raw_path` itself or any path component strictly beneath `root` is a symlink.

    Stops walking upward once a component physically equals `root` (so OS symlinks above `root` like
    macOS `/var -> /private/var` are never falsely flagged, while any symlink inside `root` is rejected
    BEFORE `.resolve()` can redirect ownership/authorization to an ordinary sibling folder).
    """
    raw_abs = Path(os.path.abspath(str(raw_path.expanduser())))
    if raw_abs.is_symlink():
        return True
    try:
        root_res = root.resolve()
    except OSError:
        return True
    cur = raw_abs
    while True:
        try:
            if cur != raw_abs and cur.exists() and root_res.exists() and os.path.samefile(cur, root_res):
                return False
            if cur.is_symlink():
                return True
        except OSError:
            return True
        if cur == root_res:
            return False
        parent = cur.parent
        if parent == cur:
            # Never encountered `root` while walking up without resolving symlinks -> escaped via symlink or outside root
            return True
        cur = parent


def _subtree_protection_reason(
    target: Path,
    *,
    require_owned_leaf: bool = True,
    authorized_legacy_dirs: set[Path] | frozenset[Path] = frozenset(),
) -> str:
    """Inspect entire target subtree before recursive deletion.

    Invariant (#2/#7): NEVER guess ownership from file contents or layout! Recursive deletion requires
    explicit, layout-independent ownership proof:
      1. Top-level `RUNTIME_LEASE_FILE` (`.runtime-owner.json`), OR
      2. Exact runtime staging directory format `.staging-<slug>-<pid>-<6hex>` whose creator PID is dead, OR
      3. Explicit presence in `authorized_legacy_dirs` (manifest-recorded historical `job.runtime_dir` paths
         for pre-lease baseline 92f44f0 upgrades).
    AND the entire target subtree must contain zero `.writers.lock`, zero writers_root overlap, zero active
    staging dirs, and zero nested child-level `RUNTIME_LEASE_FILE`.
    """
    if _overlaps_writers_root(target):
        return "overlaps_writers_root"
    if target.is_symlink():
        return "unowned_symlink" if require_owned_leaf else ""
    if target.is_file():
        return "unowned_file" if require_owned_leaf else ""
    if not target.is_dir():
        return ""

    staging_creator_pid = _is_valid_runtime_staging_name(target.name)
    is_staging_leaf = staging_creator_pid is not None
    if is_staging_leaf and _pid_exists_fast(staging_creator_pid):
        return "active_staging_dir"
    has_root_lease = (target / RUNTIME_LEASE_FILE).is_file() and not (target / RUNTIME_LEASE_FILE).is_symlink()
    if has_root_lease and read_runtime_lease(target) is None:
        return "malformed_runtime_lease"

    try:
        target_res = target.resolve()
        for dirpath, dirnames, filenames in os.walk(str(target_res), followlinks=False):
            cur = Path(dirpath)
            if ".writers.lock" in filenames or ".writers.lock" in dirnames:
                return "contains_writers_lock"
            if cur != target_res:
                if _overlaps_writers_root(cur):
                    return "contains_writers_root"
                if _is_active_staging_dir(cur):
                    return "contains_active_staging_dir"
                if RUNTIME_LEASE_FILE in filenames:
                    return "contains_nested_runtime_lease"
            for dname in dirnames:
                dpath = cur / dname
                if dpath.is_symlink() and _overlaps_writers_root(dpath):
                    return "contains_writers_root_symlink"
                if _is_active_staging_dir(dpath):
                    return "contains_active_staging_dir"
    except OSError:
        return "subtree_scan_error"

    if require_owned_leaf and not has_root_lease and not is_staging_leaf:
        if _is_in_authorized_paths(target, authorized_legacy_dirs):
            return ""
        return "missing_runtime_lease_ownership"
    return ""


def cleanup_runtime_dir(
    runtime_dir: Path | str,
    *,
    runtime_root: Path | str | None = None,
    force: bool = False,
    authorized_legacy: bool = False,
    is_dir_active_fn: Callable[[Path, dict[str, Any] | None], bool] | None = None,
) -> bool:
    """Securely remove a single owned job runtime directory strictly inside runtime_root under cleanup lock.
    Requires top-level `RUNTIME_LEASE_FILE`, expired `.staging-...`, or explicit `authorized_legacy=True`
    (for manifest-recorded pre-lease baseline dirs). Never guesses ownership from file layout."""
    root = get_runtime_root(runtime_root).resolve()
    raw_target = Path(runtime_dir).expanduser()
    if raw_target.is_symlink() or _has_symlink_component_within_root(raw_target, root):
        raise ValueError(f"Refusing to cleanup symlink runtime directory or symlink ancestor: {raw_target}")
    target = raw_target.resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError(f"Refusing to cleanup runtime directory outside {root}: {target}")
    auth_set: frozenset[Path] = frozenset({target}) if authorized_legacy else frozenset()
    prot_reason = _subtree_protection_reason(target, require_owned_leaf=True, authorized_legacy_dirs=auth_set)
    if prot_reason:
        if prot_reason in ("overlaps_writers_root", "contains_writers_lock", "contains_writers_root", "contains_writers_root_symlink"):
            raise ValueError(f"Refusing to cleanup writer lock directory or its ancestor ({prot_reason}): {target}")
        if not force or prot_reason in ("contains_nested_runtime_lease", "contains_active_staging_dir", "missing_runtime_lease_ownership", "unowned_symlink", "unowned_file"):
            raise ValueError(f"Refusing to cleanup protected/unowned directory ({prot_reason}): {target}")
    if not force:
        lease = read_runtime_lease(target) if (target.exists() and target.is_dir() and not target.is_symlink()) else None
        if lease is not None:
            active_cb = is_dir_active_fn if is_dir_active_fn is not None else _is_lease_protected_default
            if active_cb(target, lease):
                return False
        elif authorized_legacy:
            if is_dir_active_fn is None:
                return False
            if is_dir_active_fn(target, {"harness": "", "state": "LEGACY", "legacy": True}):
                return False
        snap_key = _lease_version_key(lease)
    else:
        snap_key = None
    with _runtime_cleanup_lock(root):
        if not target.exists():
            return False
        lock_prot = _subtree_protection_reason(target, require_owned_leaf=True, authorized_legacy_dirs=auth_set)
        if lock_prot:
            return False
        if not force:
            cur_lease = read_runtime_lease(target) if (target.is_dir() and not target.is_symlink()) else None
            if _lease_version_key(cur_lease) != snap_key:
                return False
            if cur_lease is not None and _is_lease_protected_default(target, cur_lease):
                if is_dir_active_fn is None or not (
                    cur_lease.get("harness") == "claude" and str(cur_lease.get("backend") or "").lower() != "wrapper"
                ):
                    return False
        _wipe_and_unlink_tree(target)
        return True


def _is_lease_protected_default(job_dir: Path, lease: dict[str, Any] | None) -> bool:
    """Built-in conservative check: protect runtime dir while worker/owner/pgid or unverified Claude is alive."""
    if not lease:
        return False
    owner_pid = int(lease.get("owner_pid") or 0)
    worker_pid = int(lease.get("worker_pid") or 0)
    worker_pgid = int(lease.get("worker_pgid") or 0)
    wrapper_pid = int(lease.get("wrapper_pid") or 0)
    pf_str = str(lease.get("pid_file") or "").strip()
    if pf_str:
        pf_p = Path(pf_str)
        if pf_p.exists():
            try:
                pdata = json.loads(pf_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pdata, dict):
                    worker_pid = int(pdata.get("child_pid") or worker_pid)
                    worker_pgid = int(pdata.get("child_pgid") or worker_pgid)
                    wp = int(pdata.get("wrapper_pid") or 0)
                    if wp > 0:
                        wrapper_pid = wp
            except (OSError, json.JSONDecodeError, ValueError):
                return True
    # Even if state == RELEASED, never delete while recorded wrapper or worker process group is still alive!
    if wrapper_pid > 0 and _pid_exists_fast(wrapper_pid):
        return True
    if worker_pgid > 1 and _pgid_exists_fast(worker_pgid):
        return True
    if worker_pid > 0 and _pid_exists_fast(worker_pid):
        return True
    state = str(lease.get("state") or "").upper()
    if state == "RELEASED":
        return False
    if state == "STARTING" and owner_pid > 0 and _pid_exists_fast(owner_pid):
        return True
    if owner_pid > 0 and _pid_exists_fast(owner_pid):
        return True
    # Non-wrapper Claude lease in ANY non-RELEASED state (STARTING or RUNNING, with or without bg_id) is protected
    # unless an explicit Claude agent liveness callback proves it stopped!
    if lease.get("harness") == "claude" and str(lease.get("backend") or "").lower() != "wrapper":
        return True
    return False


def _is_active_staging_dir(path: Path) -> bool:
    """Return True if path is an in-progress atomic runtime staging dir with a live creator PID."""
    creator_pid = _is_valid_runtime_staging_name(path.name)
    if creator_pid is None:
        return False
    return _pid_exists_fast(creator_pid)


def _lease_version_key(lease: dict[str, Any] | None) -> tuple[str, int, str] | None:
    if lease is None:
        return None
    return (
        str(lease.get("lease_token") or ""),
        int(lease.get("lease_version") or 0),
        str(lease.get("state") or ""),
    )


def cleanup_run_runtimes_detailed(
    *,
    run_slug: str = "",
    clean_all: bool = False,
    runtime_root: Path | str | None = None,
    skip_dirs: set[str] | list[str] | tuple[str, ...] = (),
    authorized_legacy_dirs: set[str] | list[str] | tuple[str, ...] = (),
    is_dir_active_fn: Callable[[Path, dict[str, Any] | None], bool] | None = None,
) -> dict[str, list[str]]:
    """Clean up runtime directories with atomic staging protection, manifest-authorized legacy support, and lease CAS."""
    root = get_runtime_root(runtime_root).resolve()
    if not root.exists():
        return {"removed": [], "skipped": []}
    protected: set[Path] = set()
    for raw in skip_dirs:
        if not raw:
            continue
        try:
            protected.add(Path(str(raw)).expanduser().resolve())
        except OSError:
            continue

    auth_legacy: set[Path] = set()
    for raw in authorized_legacy_dirs:
        if not raw:
            continue
        try:
            raw_p = Path(str(raw)).expanduser()
            if raw_p.is_symlink() or _has_symlink_component_within_root(raw_p, root):
                continue
            ap = raw_p.resolve()
            if ap != root and ap.is_relative_to(root):
                auth_legacy.add(ap)
        except OSError:
            continue

    skipped: list[str] = []

    def _is_explicitly_protected(rp: Path) -> bool:
        return any(rp == p or p.is_relative_to(rp) or rp.is_relative_to(p) for p in protected)

    def _check_job_dir_outside_lock(job_child: Path) -> tuple[bool, tuple[str, int, str] | None]:
        """Return (is_protected, snap_lease_key) probing outside the cleanup lock."""
        try:
            rp = job_child.resolve()
        except OSError:
            return True, None
        if _is_explicitly_protected(rp) or _is_active_staging_dir(job_child):
            return True, None
        if _subtree_protection_reason(job_child, require_owned_leaf=True, authorized_legacy_dirs=auth_legacy):
            return True, None
        lease = read_runtime_lease(rp) if (rp.is_dir() and not rp.is_symlink()) else None
        if lease is not None:
            if is_dir_active_fn is not None:
                if is_dir_active_fn(rp, lease):
                    return True, _lease_version_key(lease)
            elif _is_lease_protected_default(rp, lease):
                return True, _lease_version_key(lease)
        elif _is_in_authorized_paths(rp, auth_legacy):
            if is_dir_active_fn is None:
                return True, None
            if is_dir_active_fn(rp, {"harness": "", "state": "LEGACY", "legacy": True}):
                return True, None
        return False, _lease_version_key(lease)

    def _clean_scope_dir(scope_dir: Path) -> list[str]:
        cleaned: list[str] = []
        if not (scope_dir.exists() or scope_dir.is_symlink()):
            return cleaned
        if scope_dir.is_symlink() or _has_symlink_component_within_root(scope_dir, root):
            skipped.append(str(scope_dir))
            return cleaned
        scope_res = scope_dir.resolve()
        if scope_res == root or not scope_res.is_relative_to(root):
            return cleaned
        if scope_dir.name == RUNTIME_CLEANUP_LOCK_FILE:
            return cleaned
        # Defense in depth (#2/#7): NEVER touch writers_root, reply-tmp, symlinks/files without ownership,
        # or any scope containing `.writers.lock` at any depth!
        if _overlaps_writers_root(scope_dir) or scope_dir.is_file():
            skipped.append(str(scope_dir))
            return cleaned
        if scope_dir.is_dir() and (scope_dir / ".writers.lock").exists():
            skipped.append(str(scope_dir))
            return cleaned

        kept_any = False
        cleaned_any_owned = False
        for job_child in list(scope_dir.iterdir()):
            if _subtree_protection_reason(job_child, require_owned_leaf=True, authorized_legacy_dirs=auth_legacy):
                kept_any = True
                skipped.append(str(job_child))
                continue
            is_prot, snap_key = _check_job_dir_outside_lock(job_child)
            if is_prot:
                kept_any = True
                try:
                    skipped.append(str(job_child.resolve()))
                except OSError:
                    skipped.append(str(job_child))
                continue
            # Re-verify subtree ownership, lease version AND fast PID/pid_file protection under lock before unlinking!
            with _runtime_cleanup_lock(root):
                if not (job_child.exists() or job_child.is_symlink()):
                    continue
                if _subtree_protection_reason(job_child, require_owned_leaf=True, authorized_legacy_dirs=auth_legacy):
                    kept_any = True
                    skipped.append(str(job_child))
                    continue
                cur_lease = read_runtime_lease(job_child) if (job_child.is_dir() and not job_child.is_symlink()) else None
                if _lease_version_key(cur_lease) != snap_key:
                    kept_any = True
                    skipped.append(str(job_child.resolve()))
                    continue
                if cur_lease is not None and _is_lease_protected_default(job_child, cur_lease):
                    # Allow custom callback to clear non-wrapper Claude leases (already checked fresh above),
                    # while STILL protecting any newly published live wrapper_pid / worker_pid / worker_pgid!
                    is_nonwrapper_claude = (
                        cur_lease.get("harness") == "claude"
                        and str(cur_lease.get("backend") or "").lower() != "wrapper"
                    )
                    if is_dir_active_fn is None or not is_nonwrapper_claude:
                        kept_any = True
                        skipped.append(str(job_child.resolve()))
                        continue
                _wipe_and_unlink_tree(job_child)
                cleaned.append(str(job_child))
                cleaned_any_owned = True

        # Only remove an empty scope dir if it is NOT protected, NOT a symlink, and we ACTUALLY cleaned
        # owned runtime leases inside it — never deleting arbitrary unrelated empty directories!
        if not kept_any and cleaned_any_owned:
            with _runtime_cleanup_lock(root):
                try:
                    if (
                        scope_dir.exists()
                        and not scope_dir.is_symlink()
                        and not _overlaps_writers_root(scope_dir)
                        and not any(scope_dir.iterdir())
                    ):
                        scope_dir.rmdir()
                        if not cleaned:
                            cleaned.append(str(scope_dir))
                except OSError:
                    pass
        return cleaned

    removed: list[str] = []
    if clean_all:
        for child in list(root.iterdir()):
            if child.name == RUNTIME_CLEANUP_LOCK_FILE:
                continue
            if child.is_dir() or child.is_symlink():
                removed.extend(_clean_scope_dir(child))
        return {"removed": removed, "skipped": sorted(set(skipped))}
    if not run_slug:
        return {"removed": [], "skipped": []}
    # Invariant (#2) & Suggestion 1: sanitize each raw scope ONCE (64-char current & 32-char baseline 92f44f0)
    # without double-sanitizing, and NEVER `.resolve()` before `_clean_scope_dir` verifies it is not a symlink!
    scope_names: list[str] = []
    for cand_slug in (sanitize_slug(run_slug, max_len=64), sanitize_slug(run_slug, max_len=32)):
        if cand_slug and cand_slug not in scope_names:
            scope_names.append(cand_slug)
    for sc_name in scope_names:
        target = root / sc_name
        removed.extend(_clean_scope_dir(target))
    return {"removed": removed, "skipped": sorted(set(skipped))}


def cleanup_run_runtimes(
    *,
    run_slug: str = "",
    clean_all: bool = False,
    runtime_root: Path | str | None = None,
    skip_dirs: set[str] | list[str] | tuple[str, ...] = (),
    is_dir_active_fn: Callable[[Path, dict[str, Any] | None], bool] | None = None,
) -> list[str]:
    """Clean up runtime directories for one run scope or the whole runtime root, skipping active dirs."""
    return cleanup_run_runtimes_detailed(
        run_slug=run_slug,
        clean_all=clean_all,
        runtime_root=runtime_root,
        skip_dirs=skip_dirs,
        is_dir_active_fn=is_dir_active_fn,
    )["removed"]


def _run_git_ro(workdir: Path, args: list[str]) -> tuple[bool, str, str]:
    try:
        git_env = dict(os.environ)
        git_env["GIT_OPTIONAL_LOCKS"] = "0"
        proc = subprocess.run(
            ["git", *args],
            cwd=str(workdir),
            env=git_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            return True, proc.stdout.strip(), ""
        return False, "", (proc.stderr or proc.stdout or f"git exit {proc.returncode}").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", str(exc)


def build_session_checkpoint(
    *,
    job_id: str,
    harness: str,
    workdir: Path,
    branch: str,
    base_commit: str,
    session_id: str,
    from_provider: dict[str, Any] | str,
    to_provider: dict[str, Any] | str,
    reason: str,
    original_prompt_file: str = "",
    original_prompt_text: str = "",
    recent_turns: list[dict[str, Any]] | None = None,
    last_stop_reason: str = "",
    stdout_tail: str = "",
) -> dict[str, Any]:
    """Build a zero-token deterministic checkpoint payload from local git and JSONL state."""
    from_label = (
        from_provider.get("name") or from_provider.get("id")
        if isinstance(from_provider, dict)
        else str(from_provider or "默认配置")
    )
    to_label = (
        to_provider.get("name") or to_provider.get("id")
        if isinstance(to_provider, dict)
        else str(to_provider or "")
    )
    git_errors: list[str] = []
    ok_head, head_out, err_head = _run_git_ro(workdir, ["rev-parse", "--short", "HEAD"])
    head_short = head_out if (ok_head and head_out) else "GIT_ERROR"
    if not ok_head:
        git_errors.append(f"rev-parse HEAD: {err_head}")

    commits: list[str] = []
    if base_commit and base_commit != "NO_GIT":
        ok_log, commits_raw, err_log = _run_git_ro(workdir, ["log", f"{base_commit}..HEAD", "--oneline"])
        if ok_log:
            commits = [line.strip() for line in commits_raw.splitlines() if line.strip()][:20]
        else:
            git_errors.append(f"git log {base_commit}..HEAD: {err_log}")

    ok_st, status_raw, err_st = _run_git_ro(workdir, ["status", "--short"])
    if ok_st:
        status_lines = [line.rstrip() for line in status_raw.splitlines() if line.strip()][:60]
    else:
        status_lines = []
        git_errors.append(f"git status --short: {err_st}")

    ok_diff, diff_stat, err_diff = _run_git_ro(workdir, ["diff", "--stat"])
    if not ok_diff:
        git_errors.append(f"git diff --stat: {err_diff}")
    ok_cached, cached_stat, err_cached = _run_git_ro(workdir, ["diff", "--cached", "--stat"])
    if not ok_cached:
        git_errors.append(f"git diff --cached --stat: {err_cached}")

    prompt_text = original_prompt_text
    if not prompt_text and original_prompt_file:
        p = Path(original_prompt_file)
        if p.exists():
            try:
                prompt_text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                prompt_text = ""
    # ALWAYS redact full text BEFORE truncation so a secret straddling the slice boundary never leaks
    prompt_excerpt = redact_secret_like_strings(prompt_text)[:1500].strip()

    clean_turns: list[dict[str, Any]] = []
    for turn in (recent_turns or [])[-6:]:
        if not isinstance(turn, dict):
            continue
        txt = redact_secret_like_strings(str(turn.get("text") or turn.get("text_preview") or "").strip())[:500]
        clean_turns.append(
            {
                "role": str(turn.get("role") or ""),
                "timestamp": str(turn.get("timestamp") or ""),
                "tools": [str(t) for t in (turn.get("tools") or [])[:8]],
                "summary": txt,
            }
        )

    safe_reason = redact_secret_like_strings(str(reason or ""))
    safe_commits = [redact_secret_like_strings(c) for c in commits]
    safe_git_errors = [redact_secret_like_strings(e) for e in git_errors]
    safe_stdout_tail = redact_secret_like_strings(stdout_tail or "")[-1200:].strip()

    return {
        "captured_at": now_iso(),
        "job_id": job_id,
        "harness": harness,
        "workdir": str(workdir),
        "branch": branch,
        "base_commit": base_commit,
        "head_commit": head_short,
        "session_id": session_id,
        "from_provider": from_label,
        "to_provider": to_label,
        "reason": safe_reason,
        "original_prompt_file": original_prompt_file,
        "original_prompt_excerpt": prompt_excerpt,
        "commits_since_base": safe_commits,
        "git_status_short": status_lines,
        "git_status_ok": ok_st,
        "git_errors": safe_git_errors,
        "git_diff_stat": diff_stat,
        "git_cached_diff_stat": cached_stat,
        "last_stop_reason": last_stop_reason,
        "recent_turns": clean_turns,
        "stdout_tail": safe_stdout_tail,
    }


def render_checkpoint_markdown(cp: dict[str, Any]) -> str:
    """Render deterministic checkpoint Markdown (used both as artifact and Tier-2 handoff prompt)."""
    lines: list[str] = [
        f"# 会话断点恢复交接单（{cp.get('job_id', '-')}）",
        "",
        "你正在接手一个因上游故障或手动切换而中断的会话，请**先核对工作区现状，不要重复已完成改动**，从断点继续推进并完成验证。",
        "",
        "## 1. 切换与工作区现场",
        f"- **Harness**：`{cp.get('harness', '-')}`",
        f"- **上游切换**：`{cp.get('from_provider', '-')}` → `{cp.get('to_provider', '-')}`",
        f"- **切换原因**：{redact_secret_like_strings(str(cp.get('reason') or '未说明'))}",
        f"- **原会话 ID**：`{cp.get('session_id') or '无'}`",
        f"- **工作目录 / 分支**：`{cp.get('workdir', '-')}` (`{cp.get('branch') or '-'}`)",
        f"- **Git 基线 → 当前**：`{cp.get('base_commit') or '-'}` → `{cp.get('head_commit') or '-'}`",
    ]
    if cp.get("original_prompt_file"):
        lines.append(f"- **原始任务文件**：`{cp['original_prompt_file']}`（完整需求以该文件为准）")

    git_errors = cp.get("git_errors") or []
    if git_errors:
        lines.extend(["", "> ⚠️ **Git 状态读取失败（请勿误判为干净现场）**："])
        lines.extend(f"> - `{redact_secret_like_strings(str(err))}`" for err in git_errors)

    commits = cp.get("commits_since_base") or []
    lines.extend(["", "## 2. 已落地提交（勿重复提交）"])
    if commits:
        lines.extend(f"- `{redact_secret_like_strings(str(c))}`" for c in commits)
    elif git_errors:
        lines.append("- _Git 提交历史读取失败，请先手动执行 `git log` 核实_")
    else:
        lines.append("- _尚无相对基线的新提交_")

    status_lines = cp.get("git_status_short") or []
    lines.extend(["", "## 3. 工作区未提交改动（`git status --short`）"])
    if status_lines:
        lines.extend(["```text", *status_lines, "```"])
    elif cp.get("git_status_ok") is False or git_errors:
        lines.append("- _⚠️ `git status` 读取失败，无法确认工作区是否干净，请先手动检查_")
    else:
        lines.append("- _工作区干净_")

    diff_stat = (cp.get("git_diff_stat") or "").strip()
    cached_stat = (cp.get("git_cached_diff_stat") or "").strip()
    if diff_stat or cached_stat:
        lines.extend(["", "## 4. 改动范围摘要（`git diff --stat`）", "```text"])
        if cached_stat:
            lines.append("[staged]\n" + cached_stat)
        if diff_stat:
            lines.append("[unstaged]\n" + diff_stat)
        lines.append("```")

    turns = cp.get("recent_turns") or []
    if turns:
        lines.extend(["", "## 5. 切换前最后进展（JSONL 摘要）"])
        for t in turns:
            role = t.get("role") or "?"
            ts = t.get("timestamp") or ""
            tools = f" [tools: {', '.join(t['tools'])}]" if t.get("tools") else ""
            lines.append(f"- **{role}** ({ts}){tools}: {t.get('summary') or ''}")

    tail = (cp.get("stdout_tail") or "").strip()
    if tail:
        lines.extend(["", "## 6. 中断前最后输出/报错", "```text", tail, "```"])

    if cp.get("original_prompt_excerpt"):
        lines.extend(["", "## 7. 原任务摘要（完整要求请读取原任务文件）", "```text", cp["original_prompt_excerpt"], "```"])

    lines.extend(
        [
            "",
            "## 8. 续作指令",
            "1. 运行 `git status` 与 `git diff` 确认现场（若任务文件存在请先对照验收标准）；",
            "2. 从中断位置继续完成剩余修改、测试与本地提交；",
            "3. 禁止重做已通过验证的步骤。",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def render_native_resume_prompt(cp: dict[str, Any], checkpoint_md_path: Path | str) -> str:
    """Build concise Tier-1 native `--resume` continuation instruction."""
    from_p = cp.get("from_provider") or "原上游"
    to_p = cp.get("to_provider") or "当前上游"
    reason = redact_secret_like_strings(str(cp.get("reason") or "上游切换"))
    return (
        f"已将当前会话从 `{from_p}` 切换至 `{to_p}`（原因：{reason}），"
        f"工作区与会话断点快照已保存至 `{checkpoint_md_path}`。\n"
        "请先用 `git status` / `git diff` 核对当前工作区改动，不要重复已完成步骤，从断点继续完成剩余任务与验证。"
    )
