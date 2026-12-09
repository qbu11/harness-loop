#!/usr/bin/env python3
"""Layered multi-harness registry, Official ACP Registry sync, and cached parallel prober.

Zero mandatory external dependencies (Python 3 stdlib only).
Supports:
- All 8 locally installed harnesses out of the box:
  agy, claude, codex, gemini, opencode, kimi, grok, zeroclaw
- Curated Official ACP Registry presets (cursor, copilot, goose, kiro, cline, qwen, droid,
  mistral-vibe, kilo, auggie) + explicit opt-in `sync-registry` from the Official ACP Registry CDN
- Layered declarative configuration:
  builtin < ~/.config/harness-loop/harnesses.json < <repo>/.agent-loop/harnesses.json
- Strict security guardrails:
  1. Repo config cannot override built-in executables/commands or weaken readonly_tier.
  2. No shell=True; executables must be bare binary names or validated absolute paths.
  3. Repo-defined custom harnesses require explicit `--trust-repo` or `HARNESS_LOOP_TRUST_REPO=1`.
  4. Strict ID regex (`^[a-z0-9][a-z0-9_-]{0,31}$`) and schema validation.
  5. Binary identity disambiguation (e.g. `~/.local/bin/agent` -> `grok` is NOT `cursor`).
- Fingerprint-cached parallel probing keyed by `(realpath, st_mtime_ns, st_ino, st_size)`.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

HARNESS_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SAFE_EXEC_NAME_RE = re.compile(r"^[A-Za-z0-9._+-]+$")
SHELL_META_RE = re.compile(r"[;&|`$<>\\'\"]|\n|\r")

OFFICIAL_ACP_REGISTRY_URL = "https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json"
USER_CONFIG_ENV = "HARNESS_LOOP_USER_CONFIG"
TRUST_REPO_ENV = "HARNESS_LOOP_TRUST_REPO"
CACHE_DIR_ENV = "HARNESS_LOOP_CACHE_DIR"

READONLY_TIER_RANK = {
    "cli_enforced": 3,
    "acp_permission_and_sandbox": 2,
    "sandbox_exec_required": 1,
}
VALID_READONLY_TIERS = frozenset(READONLY_TIER_RANK.keys())
VALID_TRANSPORTS = frozenset({"native_cli", "acp", "acpx"})

EXTRA_BIN_DIRS: tuple[Path, ...] = (
    Path.home() / ".local" / "bin",
    Path.home() / ".kimi-code" / "bin",
    Path.home() / ".cargo" / "bin",
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)


@dataclass(frozen=True)
class HarnessSpec:
    """Declarative specification and capability descriptor for an AI coding harness."""

    id: str
    display_name: str
    origin: str = "builtin"  # builtin | acp_preset | acp_registry | user_config | repo_config
    executables: tuple[str, ...] = ()
    extra_search_paths: tuple[str, ...] = ()
    transports: tuple[str, ...] = ("native_cli",)
    default_transport: str = "native_cli"
    acp_argv: tuple[str, ...] = ()
    acpx_agent_name: str = ""
    readonly_tier: str = "sandbox_exec_required"
    acp_readonly_modes: tuple[str, ...] = ("plan", "ask", "architect", "read-only", "readonly")
    supports_model: bool = True
    supports_reasoning_effort: bool = False
    supports_session_resume: bool = True
    supports_provider_failover: bool = False
    supports_write: bool = True
    version_args: tuple[str, ...] = ("--version",)
    identity_keywords: tuple[str, ...] = ()
    identity_exclude_keywords: tuple[str, ...] = ()
    custom_consult_argv: tuple[str, ...] = ()
    custom_delegate_argv: tuple[str, ...] = ()
    trusted: bool = True
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k, v in list(d.items()):
            if isinstance(v, tuple):
                d[k] = list(v)
        return d


BUILTIN_HARNESS_SPECS: tuple[HarnessSpec, ...] = (
    HarnessSpec(
        id="agy",
        display_name="Antigravity CLI",
        origin="builtin",
        executables=("agy",),
        transports=("native_cli", "acp"),
        default_transport="native_cli",
        acp_argv=("acp",),
        acpx_agent_name="antigravity",
        readonly_tier="cli_enforced",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        supports_provider_failover=False,
        supports_write=True,
        notes="Built-in Antigravity CLI (-p stream-json + --mode plan --sandbox; native ACP v1 via `agy acp`).",
    ),
    HarnessSpec(
        id="claude",
        display_name="Claude Code",
        origin="builtin",
        executables=("claude",),
        transports=("native_cli", "acpx"),
        default_transport="native_cli",
        acp_argv=(),
        acpx_agent_name="claude",
        readonly_tier="cli_enforced",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        supports_provider_failover=True,
        supports_write=True,
        notes="Built-in Claude Code (--bg / -p stream-json --permission-mode plan + CC Switch failover).",
    ),
    HarnessSpec(
        id="codex",
        display_name="Codex CLI",
        origin="builtin",
        executables=("codex",),
        transports=("native_cli", "acpx"),
        default_transport="native_cli",
        acp_argv=(),
        acpx_agent_name="codex",
        readonly_tier="cli_enforced",
        supports_model=True,
        supports_reasoning_effort=True,
        supports_session_resume=True,
        supports_provider_failover=True,
        supports_write=True,
        notes="Built-in Codex CLI (exec -s read-only|workspace-write --json + CC Switch failover).",
    ),
    HarnessSpec(
        id="gemini",
        display_name="Gemini CLI",
        origin="builtin",
        executables=("gemini",),
        transports=("native_cli", "acp", "acpx"),
        default_transport="native_cli",
        acp_argv=("--acp",),
        acpx_agent_name="gemini",
        readonly_tier="cli_enforced",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        supports_provider_failover=False,
        supports_write=True,
        notes="Local Gemini CLI (-p -o stream-json --approval-mode plan --sandbox; native ACP v1 via `gemini --acp`).",
    ),
    HarnessSpec(
        id="opencode",
        display_name="OpenCode",
        origin="builtin",
        executables=("opencode",),
        transports=("native_cli", "acp", "acpx"),
        default_transport="native_cli",
        acp_argv=("acp",),
        acpx_agent_name="opencode",
        readonly_tier="sandbox_exec_required",
        supports_model=True,
        supports_reasoning_effort=True,
        supports_session_resume=True,
        supports_provider_failover=False,
        supports_write=True,
        notes="Local OpenCode (`run --format json --variant <effort>`; consult sandboxed via macOS sandbox-exec; ACP v1 via `opencode acp`).",
    ),
    HarnessSpec(
        id="kimi",
        display_name="Kimi Code CLI",
        origin="builtin",
        executables=("kimi",),
        extra_search_paths=(str(Path.home() / ".kimi-code" / "bin"),),
        transports=("native_cli", "acp", "acpx"),
        default_transport="native_cli",
        acp_argv=("acp",),
        acpx_agent_name="kimi",
        readonly_tier="sandbox_exec_required",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        supports_provider_failover=False,
        supports_write=True,
        notes="Local Kimi Code CLI (-p --output-format stream-json; --plan cannot be combined with -p so consult is sandboxed via macOS sandbox-exec; native ACP v1 via `kimi acp`).",
    ),
    HarnessSpec(
        id="grok",
        display_name="Grok Build CLI",
        origin="builtin",
        executables=("grok",),
        transports=("native_cli", "acp", "acpx"),
        default_transport="native_cli",
        acp_argv=("agent", "stdio"),
        acpx_agent_name="grok",
        readonly_tier="cli_enforced",
        supports_model=True,
        supports_reasoning_effort=True,
        supports_session_resume=True,
        supports_provider_failover=False,
        supports_write=True,
        identity_keywords=("grok",),
        notes="Local Grok Build CLI (-p --output-format streaming-json --permission-mode plan; ACP v1 via `grok agent stdio`).",
    ),
    HarnessSpec(
        id="zeroclaw",
        display_name="ZeroClaw Agent",
        origin="builtin",
        executables=("zeroclaw",),
        transports=("native_cli",),
        default_transport="native_cli",
        acp_argv=(),
        acpx_agent_name="",
        readonly_tier="sandbox_exec_required",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=False,
        supports_provider_failover=False,
        supports_write=True,
        notes="Local ZeroClaw Rust CLI (`zeroclaw agent -m <prompt>`; consult sandboxed via macOS sandbox-exec).",
    ),
)

CURATED_ACP_PRESETS: tuple[HarnessSpec, ...] = (
    HarnessSpec(
        id="cursor",
        display_name="Cursor Agent",
        origin="acp_preset",
        executables=("cursor-agent", "agent"),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("acp",),
        acpx_agent_name="cursor",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        identity_keywords=("cursor",),
        identity_exclude_keywords=("grok",),
        notes="Cursor Agent CLI (disambiguates `agent` binary against `grok`).",
    ),
    HarnessSpec(
        id="copilot",
        display_name="GitHub Copilot CLI",
        origin="acp_preset",
        executables=("copilot", "github-copilot-cli"),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("--acp",),
        acpx_agent_name="copilot",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for GitHub Copilot CLI.",
    ),
    HarnessSpec(
        id="goose",
        display_name="Goose Agent",
        origin="acp_preset",
        executables=("goose",),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("acp",),
        acpx_agent_name="goose",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Block Goose.",
    ),
    HarnessSpec(
        id="kiro",
        display_name="Kiro CLI",
        origin="acp_preset",
        executables=("kiro-cli", "kiro"),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("acp",),
        acpx_agent_name="kiro",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Kiro CLI.",
    ),
    HarnessSpec(
        id="cline",
        display_name="Cline CLI",
        origin="acp_preset",
        executables=("cline",),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("--acp",),
        acpx_agent_name="cline",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Cline.",
    ),
    HarnessSpec(
        id="qwen",
        display_name="Qwen Code CLI",
        origin="acp_preset",
        executables=("qwen", "qwen-code"),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("--acp",),
        acpx_agent_name="qwen",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Qwen Code.",
    ),
    HarnessSpec(
        id="droid",
        display_name="Factory Droid",
        origin="acp_preset",
        executables=("droid",),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("acp",),
        acpx_agent_name="droid",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Factory Droid.",
    ),
    HarnessSpec(
        id="mistral-vibe",
        display_name="Mistral Vibe",
        origin="acp_preset",
        executables=("vibe-acp", "vibe"),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=(),
        acpx_agent_name="mistral-vibe",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Mistral Vibe.",
    ),
    HarnessSpec(
        id="kilo",
        display_name="Kilo CLI",
        origin="acp_preset",
        executables=("kilo", "kilocode"),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("acp",),
        acpx_agent_name="kilo",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Kilo Code.",
    ),
    HarnessSpec(
        id="auggie",
        display_name="Augment Auggie",
        origin="acp_preset",
        executables=("auggie",),
        transports=("acp", "acpx"),
        default_transport="acp",
        acp_argv=("--acp",),
        acpx_agent_name="auggie",
        readonly_tier="acp_permission_and_sandbox",
        supports_model=True,
        supports_reasoning_effort=False,
        supports_session_resume=True,
        notes="Official ACP Registry preset for Augment Code Auggie.",
    ),
)

BUILTIN_IDS: frozenset[str] = frozenset(s.id for s in BUILTIN_HARNESS_SPECS)


def get_cache_dir() -> Path:
    raw = (os.environ.get(CACHE_DIR_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".cache" / "harness-loop").resolve()


def get_user_config_path() -> Path:
    raw = (os.environ.get(USER_CONFIG_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".config" / "harness-loop" / "harnesses.json").resolve()


def get_synced_registry_path() -> Path:
    return get_cache_dir() / "acp-registry.json"


def get_probe_cache_path() -> Path:
    return get_cache_dir() / "probe-cache.json"


def is_valid_harness_id(harness_id: str) -> bool:
    return bool(isinstance(harness_id, str) and HARNESS_ID_RE.match(harness_id))


def _atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_executable_entry(entry: str, *, source: str) -> str:
    s = str(entry or "").strip()
    if not s:
        raise ValueError(f"[{source}] Empty executable entry is forbidden")
    if SHELL_META_RE.search(s) or ".." in s.split("/"):
        raise ValueError(f"[{source}] Unsafe executable path/name rejected: {s!r}")
    if "/" in s:
        if not os.path.isabs(s):
            raise ValueError(f"[{source}] Relative executable paths are forbidden (use bare name or absolute path): {s!r}")
        return s
    if not SAFE_EXEC_NAME_RE.match(s):
        raise ValueError(f"[{source}] Invalid executable name: {s!r}")
    return s


def _validate_argv_tuple(val: Any, *, field_name: str, source: str) -> tuple[str, ...]:
    if val is None:
        return ()
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ValueError(f"[{source}] `{field_name}` must be a JSON array of strings")
    out: list[str] = []
    for tok in val:
        if "\x00" in tok:
            raise ValueError(f"[{source}] Null byte forbidden in `{field_name}`")
        out.append(tok)
    return tuple(out)


def _parse_custom_spec(
    hid: str,
    raw: dict[str, Any],
    *,
    origin: str,
    base: HarnessSpec | None,
    trust_repo: bool,
    allow_env_trust: bool = True,
) -> HarnessSpec:
    if not is_valid_harness_id(hid):
        raise ValueError(f"[{origin}] Invalid harness id {hid!r} (must match {HARNESS_ID_RE.pattern})")
    if not isinstance(raw, dict):
        raise ValueError(f"[{origin}] Harness entry for {hid!r} must be a JSON object")

    is_repo = origin == "repo_config"
    if is_repo and base is not None and base.origin == "builtin":
        # Guardrail 1: Repo config MUST NEVER override built-in commands/probe args/identity/transports or weaken readonly_tier!
        forbidden_repo_keys = (
            "executables", "executable", "acp_argv", "custom_consult_argv", "custom_delegate_argv",
            "default_transport", "transports", "extra_search_paths", "acpx_agent_name",
            "version_args", "identity_keywords", "identity_exclude_keywords", "acp_readonly_modes",
        )
        for fk in forbidden_repo_keys:
            if fk in raw:
                raise ValueError(
                    f"[repo_config] Security guardrail: cannot override built-in harness {hid!r} field `{fk}`"
                )
        if "readonly_tier" in raw:
            req_tier = str(raw["readonly_tier"]).strip()
            if req_tier not in VALID_READONLY_TIERS:
                raise ValueError(f"[repo_config] Invalid readonly_tier {req_tier!r} for {hid!r}")
            if READONLY_TIER_RANK[req_tier] < READONLY_TIER_RANK[base.readonly_tier]:
                raise ValueError(
                    f"[repo_config] Security guardrail: cannot weaken built-in harness {hid!r} "
                    f"readonly_tier ({base.readonly_tier} -> {req_tier})"
                )

    raw_execs: list[str] = []
    if "executables" in raw:
        if not isinstance(raw["executables"], list) or not raw["executables"]:
            raise ValueError(f"[{origin}] `{hid}.executables` must be a non-empty list of strings")
        raw_execs = [_validate_executable_entry(x, source=f"{origin}:{hid}") for x in raw["executables"]]
    elif "executable" in raw:
        raw_execs = [_validate_executable_entry(str(raw["executable"]), source=f"{origin}:{hid}")]
    elif base is not None:
        raw_execs = list(base.executables)
    else:
        raise ValueError(f"[{origin}] Custom harness {hid!r} requires `executable` or `executables`")

    transports_raw = raw.get("transports")
    if transports_raw is not None:
        if not isinstance(transports_raw, list) or not transports_raw:
            raise ValueError(f"[{origin}] `{hid}.transports` must be a non-empty list")
        transports = tuple(str(t).strip() for t in transports_raw)
        for t in transports:
            if t not in VALID_TRANSPORTS:
                raise ValueError(f"[{origin}] Unsupported transport {t!r} for {hid!r}")
    elif base is not None:
        transports = base.transports
    else:
        transports = ("acp",) if "acp_argv" in raw else ("native_cli",)

    default_transport = str(raw.get("default_transport") or (base.default_transport if base else transports[0])).strip()
    if default_transport not in VALID_TRANSPORTS or default_transport not in transports:
        raise ValueError(
            f"[{origin}] `{hid}.default_transport` ({default_transport!r}) must be one of {list(transports)}"
        )

    readonly_tier = str(
        raw.get("readonly_tier")
        or (base.readonly_tier if base else ("acp_permission_and_sandbox" if default_transport in ("acp", "acpx") else "sandbox_exec_required"))
    ).strip()
    if readonly_tier not in VALID_READONLY_TIERS:
        raise ValueError(f"[{origin}] Invalid readonly_tier {readonly_tier!r} for {hid!r}")

    acp_argv = _validate_argv_tuple(raw.get("acp_argv"), field_name="acp_argv", source=f"{origin}:{hid}") if "acp_argv" in raw else (base.acp_argv if base else ())
    custom_consult = (
        _validate_argv_tuple(raw.get("custom_consult_argv"), field_name="custom_consult_argv", source=f"{origin}:{hid}")
        if "custom_consult_argv" in raw
        else (base.custom_consult_argv if base else ())
    )
    custom_delegate = (
        _validate_argv_tuple(raw.get("custom_delegate_argv"), field_name="custom_delegate_argv", source=f"{origin}:{hid}")
        if "custom_delegate_argv" in raw
        else (base.custom_delegate_argv if base else ())
    )
    extra_paths_raw = raw.get("extra_search_paths")
    if extra_paths_raw is not None:
        if not isinstance(extra_paths_raw, list) or not all(isinstance(x, str) and os.path.isabs(x) for x in extra_paths_raw):
            raise ValueError(f"[{origin}] `{hid}.extra_search_paths` must be a list of absolute directory paths")
        extra_paths = tuple(extra_paths_raw)
    else:
        extra_paths = base.extra_search_paths if base else ()

    trusted = True
    if is_repo and (base is None or base.origin != "builtin"):
        trusted = bool(trust_repo or (allow_env_trust and os.environ.get(TRUST_REPO_ENV) == "1"))

    return HarnessSpec(
        id=hid,
        display_name=str(raw.get("display_name") or (base.display_name if base else hid)),
        origin=origin if base is None or base.origin != "builtin" else base.origin,
        executables=tuple(raw_execs),
        extra_search_paths=extra_paths,
        transports=transports,
        default_transport=default_transport,
        acp_argv=acp_argv,
        acpx_agent_name=str(raw.get("acpx_agent_name") if "acpx_agent_name" in raw else (base.acpx_agent_name if base else "")),
        readonly_tier=readonly_tier,
        acp_readonly_modes=(
            _validate_argv_tuple(raw.get("acp_readonly_modes"), field_name="acp_readonly_modes", source=f"{origin}:{hid}")
            if "acp_readonly_modes" in raw
            else (base.acp_readonly_modes if base else ("plan", "ask", "architect", "read-only", "readonly"))
        ),
        supports_model=bool(raw.get("supports_model", base.supports_model if base else True)),
        supports_reasoning_effort=bool(raw.get("supports_reasoning_effort", base.supports_reasoning_effort if base else False)),
        supports_session_resume=bool(raw.get("supports_session_resume", base.supports_session_resume if base else (default_transport in ("acp", "acpx")))),
        supports_provider_failover=bool(base.supports_provider_failover if base else False),
        supports_write=bool(raw.get("supports_write", base.supports_write if base else True)),
        version_args=(
            _validate_argv_tuple(raw.get("version_args"), field_name="version_args", source=f"{origin}:{hid}")
            if "version_args" in raw
            else (base.version_args if base else ("--version",))
        ),
        identity_keywords=(
            _validate_argv_tuple(raw.get("identity_keywords"), field_name="identity_keywords", source=f"{origin}:{hid}")
            if "identity_keywords" in raw
            else (base.identity_keywords if base else ())
        ),
        identity_exclude_keywords=(
            _validate_argv_tuple(raw.get("identity_exclude_keywords"), field_name="identity_exclude_keywords", source=f"{origin}:{hid}")
            if "identity_exclude_keywords" in raw
            else (base.identity_exclude_keywords if base else ())
        ),
        custom_consult_argv=custom_consult,
        custom_delegate_argv=custom_delegate,
        trusted=trusted,
        notes=str(raw.get("notes") if "notes" in raw else (base.notes if base else "")),
    )


def _load_synced_acp_registry_specs() -> dict[str, HarnessSpec]:
    """Load optional cached Official ACP Registry JSON (written only by explicit sync-registry)."""
    reg_path = get_synced_registry_path()
    if not reg_path.exists():
        return {}
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    agents = data.get("agents") if isinstance(data, dict) else None
    if not isinstance(agents, list):
        return {}
    specs: dict[str, HarnessSpec] = {}
    for entry in agents:
        if not isinstance(entry, dict):
            continue
        raw_id = str(entry.get("id") or "").strip().lower()
        if not is_valid_harness_id(raw_id):
            continue
        dist = entry.get("distribution") if isinstance(entry.get("distribution"), dict) else {}
        cmd_name = ""
        acp_args: tuple[str, ...] = ()
        # Extract binary command if present in registry entry
        bin_info = dist.get("binary") if isinstance(dist.get("binary"), dict) else {}
        if bin_info:
            for plat_val in bin_info.values():
                if isinstance(plat_val, dict) and plat_val.get("cmd"):
                    cand = Path(str(plat_val["cmd"])).name
                    if SAFE_EXEC_NAME_RE.match(cand):
                        cmd_name = cand
                        raw_a = plat_val.get("args")
                        if isinstance(raw_a, list) and all(isinstance(x, str) for x in raw_a):
                            acp_args = tuple(raw_a)
                        break
        if not cmd_name:
            continue
        specs[raw_id] = HarnessSpec(
            id=raw_id,
            display_name=str(entry.get("name") or raw_id),
            origin="acp_registry",
            executables=(cmd_name,),
            transports=("acp", "acpx"),
            default_transport="acp",
            acp_argv=acp_args,
            acpx_agent_name=raw_id,
            readonly_tier="acp_permission_and_sandbox",
            supports_model=True,
            supports_reasoning_effort=False,
            supports_session_resume=True,
            supports_write=True,
            notes=str(entry.get("description") or "Official ACP Registry agent")[:160],
        )
    return specs


def _load_json_layer(path: Path, *, origin: str) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"[{origin}] Failed to load harness config {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"[{origin}] Harness config {path} must be a JSON object")
    table = parsed.get("harnesses") if "harnesses" in parsed else parsed
    if not isinstance(table, dict):
        raise ValueError(f"[{origin}] `harnesses` in {path} must be an object mapping id -> spec")
    out: dict[str, dict[str, Any]] = {}
    for k, v in table.items():
        hid = str(k).strip().lower()
        if not is_valid_harness_id(hid):
            raise ValueError(f"[{origin}] Invalid harness id {k!r} in {path}")
        if not isinstance(v, dict):
            raise ValueError(f"[{origin}] Spec for {hid!r} in {path} must be a JSON object")
        out[hid] = v
    return out


def load_harness_registry(
    repo: Path | str | None = None,
    *,
    trust_repo: bool = False,
    allow_env_trust: bool = True,
    include_presets: bool = True,
) -> dict[str, HarnessSpec]:
    """Load merged layered registry: builtin < presets < synced ACP < user_config < repo_config."""
    registry: dict[str, HarnessSpec] = {}
    for spec in BUILTIN_HARNESS_SPECS:
        registry[spec.id] = spec

    if include_presets:
        for spec in CURATED_ACP_PRESETS:
            if spec.id not in registry:
                registry[spec.id] = spec
        for hid, spec in _load_synced_acp_registry_specs().items():
            if hid not in registry:
                registry[hid] = spec

    user_cfg = get_user_config_path()
    if user_cfg.exists():
        for hid, raw in _load_json_layer(user_cfg, origin="user_config").items():
            registry[hid] = _parse_custom_spec(
                hid, raw, origin="user_config", base=registry.get(hid), trust_repo=True, allow_env_trust=True
            )

    if repo is not None:
        repo_path = Path(repo).resolve()
        repo_cfg = repo_path / ".agent-loop" / "harnesses.json"
        if repo_cfg.exists():
            for hid, raw in _load_json_layer(repo_cfg, origin="repo_config").items():
                registry[hid] = _parse_custom_spec(
                    hid,
                    raw,
                    origin="repo_config",
                    base=registry.get(hid),
                    trust_repo=trust_repo,
                    allow_env_trust=allow_env_trust,
                )

    return registry


def resolve_harness_spec(
    harness_id: str,
    *,
    repo: Path | str | None = None,
    trust_repo: bool = False,
    allow_env_trust: bool = True,
) -> HarnessSpec:
    hid = str(harness_id or "").strip().lower()
    if not is_valid_harness_id(hid):
        raise ValueError(f"Invalid harness id {harness_id!r}; expected lowercase [a-z0-9][a-z0-9_-]{{0,31}}")
    reg = load_harness_registry(repo=repo, trust_repo=trust_repo, allow_env_trust=allow_env_trust)
    if hid not in reg:
        known = ", ".join(sorted(reg.keys()))
        raise ValueError(f"Unknown harness {hid!r}; registered harnesses: {known}")
    return reg[hid]


def find_all_executables_for_spec(spec: HarnessSpec, *, env_path: str | None = None) -> list[str]:
    """Return all deduplicated candidate executable paths matching `spec.executables` in priority order."""
    search_dirs: list[str] = []
    raw_path = env_path if env_path is not None else os.environ.get("PATH", "")
    if raw_path:
        search_dirs.extend(p for p in raw_path.split(os.pathsep) if p)
    for d in spec.extra_search_paths:
        if d and d not in search_dirs:
            search_dirs.append(d)
    for d_path in EXTRA_BIN_DIRS:
        ds = str(d_path)
        if ds not in search_dirs and d_path.exists():
            search_dirs.append(ds)
    joined_path = os.pathsep.join(search_dirs)

    out: list[str] = []
    seen_real: set[str] = set()
    for exe in spec.executables:
        cands: list[str] = []
        if os.path.isabs(exe):
            p = Path(exe)
            if p.exists() and os.access(str(p), os.X_OK):
                cands.append(str(p))
        else:
            # Check PATH first, then walk search_dirs so an excluded alias doesn't shadow a real binary later in PATH
            first = shutil.which(exe, path=joined_path)
            if first:
                cands.append(first)
            for sdir in search_dirs:
                cand_p = os.path.join(sdir, exe)
                if os.path.isfile(cand_p) and os.access(cand_p, os.X_OK):
                    cands.append(cand_p)
        for c in cands:
            abs_c = os.path.abspath(c)
            try:
                rp = os.path.realpath(abs_c)
            except OSError:
                rp = abs_c
            if rp not in seen_real:
                seen_real.add(rp)
                out.append(abs_c)
    return out


def find_executable_for_spec(spec: HarnessSpec, *, env_path: str | None = None) -> str | None:
    """Locate the first existing executable file for `spec` without invoking subprocesses."""
    cands = find_all_executables_for_spec(spec, env_path=env_path)
    return cands[0] if cands else None


def _probe_cache_key_for_candidate(spec: HarnessSpec, bin_path: str, real: str) -> str:
    sig_payload = json.dumps(
        {
            "id": spec.id,
            "real": real,
            "alias": Path(bin_path).name,
            "vargs": list(spec.version_args),
            "kw": list(spec.identity_keywords),
            "ex": list(spec.identity_exclude_keywords),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"v2:{spec.id}:{hashlib.sha256(sig_payload).hexdigest()[:24]}"


def _binary_fingerprint(bin_path: str) -> tuple[str, int, int, int] | None:
    try:
        real = os.path.realpath(bin_path)
        st = os.stat(real)
        return (real, int(st.st_mtime_ns), int(st.st_ino), int(st.st_size))
    except OSError:
        return None


def _load_probe_cache() -> dict[str, dict[str, Any]]:
    p = get_probe_cache_path()
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("schema_version") == 1 and isinstance(raw.get("entries"), dict):
            return raw["entries"]
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_probe_cache(entries: dict[str, dict[str, Any]]) -> None:
    try:
        _atomic_write_json(
            get_probe_cache_path(),
            {"schema_version": 1, "updated_at": round(time.time(), 3), "entries": entries},
            mode=0o600,
        )
    except OSError:
        pass


def _probe_candidate_binary(
    spec: HarnessSpec,
    bin_path: str,
    cache_entries: dict[str, dict[str, Any]],
    *,
    fresh: bool = False,
    timeout: float = 3.0,
) -> tuple[dict[str, Any], tuple[str, dict[str, Any]] | None]:
    """Probe one concrete candidate binary for a TRUSTED spec, enforcing strict output-based identity rules."""
    fp = _binary_fingerprint(bin_path)
    if fp is None:
        return (
            {
                "id": spec.id,
                "display_name": spec.display_name,
                "origin": spec.origin,
                "installed": False,
                "path": bin_path,
                "realpath": None,
                "version": "",
                "identity_ok": False,
                "identity_note": "stat_failed",
                "transports": list(spec.transports),
                "default_transport": spec.default_transport,
                "acp_supported": "acp" in spec.transports and bool(spec.acp_argv or spec.origin != "builtin"),
                "readonly_tier": spec.readonly_tier,
                "trusted": spec.trusted,
                "cached": False,
            },
            None,
        )

    real, mtime_ns, ino, size = fp
    cache_key = _probe_cache_key_for_candidate(spec, bin_path, real)
    if not fresh:
        cached = cache_entries.get(cache_key)
        if (
            isinstance(cached, dict)
            and cached.get("mtime_ns") == mtime_ns
            and cached.get("ino") == ino
            and cached.get("size") == size
        ):
            identity_ok = bool(cached.get("identity_ok", True))
            return (
                {
                    "id": spec.id,
                    "display_name": spec.display_name,
                    "origin": spec.origin,
                    "installed": identity_ok,
                    "path": bin_path if identity_ok else None,
                    "realpath": real if identity_ok else None,
                    "version": str(cached.get("version") or ""),
                    "identity_ok": identity_ok,
                    "identity_note": str(cached.get("identity_note") or "ok"),
                    "transports": list(spec.transports),
                    "default_transport": spec.default_transport,
                    "acp_supported": "acp" in spec.transports and bool(spec.acp_argv or spec.origin != "builtin"),
                    "readonly_tier": spec.readonly_tier,
                    "trusted": spec.trusted,
                    "cached": True,
                },
                None,
            )

    # Cache miss or `--fresh`: execute version probe ONLY on trusted specs; match identity strictly on CLI output (never filename!).
    version_str = ""
    out_lower = ""
    probe_args = list(spec.version_args) if spec.version_args else ["--version"]
    try:
        proc = subprocess.run(
            [bin_path, *probe_args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        raw_out = "\n".join(x for x in (proc.stdout, proc.stderr) if x).strip()
        for line in raw_out.splitlines():
            line_s = line.strip()
            if not line_s or "ExperimentalWarning" in line_s or "EnvHttpProxyAgent" in line_s or line_s.startswith("(node:") or line_s.startswith("(Use `node"):
                continue
            version_str = line_s[:120]
            break
        out_lower = raw_out[:600].lower()
    except (OSError, subprocess.TimeoutExpired) as exc:
        version_str = f"probe_error:{type(exc).__name__}"

    identity_ok = True
    identity_note = "ok"
    if spec.identity_exclude_keywords:
        for bad_kw in spec.identity_exclude_keywords:
            if bad_kw.lower() in out_lower:
                identity_ok = False
                identity_note = f"excluded_binary_identity:{bad_kw}"
                break
    if identity_ok and spec.identity_keywords:
        if not any(kw.lower() in out_lower for kw in spec.identity_keywords):
            # Fallback check: run --help snippet if --version didn't print product name
            try:
                hp = subprocess.run(
                    [bin_path, "--help"],
                    capture_output=True,
                    text=True,
                    timeout=min(timeout, 2.0),
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
                help_lower = f"{hp.stdout[:500]}\n{hp.stderr[:200]}".lower()
                if any(bad_kw.lower() in help_lower for bad_kw in spec.identity_exclude_keywords):
                    identity_ok = False
                    identity_note = "excluded_binary_identity_via_help"
                elif not any(kw.lower() in help_lower for kw in spec.identity_keywords):
                    identity_ok = False
                    identity_note = f"missing_identity_keywords:{','.join(spec.identity_keywords)}"
            except (OSError, subprocess.TimeoutExpired):
                identity_ok = False
                identity_note = "identity_probe_timeout"

    cache_val = {
        "mtime_ns": mtime_ns,
        "ino": ino,
        "size": size,
        "version": version_str,
        "identity_ok": identity_ok,
        "identity_note": identity_note,
    }
    res = {
        "id": spec.id,
        "display_name": spec.display_name,
        "origin": spec.origin,
        "installed": identity_ok,
        "path": bin_path if identity_ok else None,
        "realpath": real if identity_ok else None,
        "version": version_str,
        "identity_ok": identity_ok,
        "identity_note": identity_note,
        "transports": list(spec.transports),
        "default_transport": spec.default_transport,
        "acp_supported": "acp" in spec.transports and bool(spec.acp_argv or spec.origin != "builtin"),
        "readonly_tier": spec.readonly_tier,
        "trusted": spec.trusted,
        "cached": False,
    }
    return res, (cache_key, cache_val)


def _probe_single_binary(
    spec: HarnessSpec,
    bin_path: str | None,
    cache_entries: dict[str, dict[str, Any]],
    *,
    fresh: bool = False,
    timeout: float = 3.0,
    env_path: str | None = None,
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    """Probe a harness spec across all candidate executables, NEVER executing untrusted repo specs."""
    if not spec.trusted:
        return (
            {
                "id": spec.id,
                "display_name": spec.display_name,
                "origin": spec.origin,
                "installed": False,
                "path": None,
                "realpath": None,
                "version": "",
                "identity_ok": False,
                "identity_note": "untrusted_repo_spec",
                "transports": list(spec.transports),
                "default_transport": spec.default_transport,
                "acp_supported": "acp" in spec.transports and bool(spec.acp_argv or spec.origin != "builtin"),
                "readonly_tier": spec.readonly_tier,
                "trusted": False,
                "cached": False,
            },
            [],
        )

    cands = [bin_path] if bin_path else find_all_executables_for_spec(spec, env_path=env_path)
    if not cands:
        return (
            {
                "id": spec.id,
                "display_name": spec.display_name,
                "origin": spec.origin,
                "installed": False,
                "path": None,
                "realpath": None,
                "version": "",
                "identity_ok": False,
                "identity_note": "not_found",
                "transports": list(spec.transports),
                "default_transport": spec.default_transport,
                "acp_supported": "acp" in spec.transports and bool(spec.acp_argv or spec.origin != "builtin"),
                "readonly_tier": spec.readonly_tier,
                "trusted": spec.trusted,
                "cached": False,
            },
            [],
        )

    updates: list[tuple[str, dict[str, Any]]] = []
    last_res: dict[str, Any] | None = None
    for cand in cands:
        res, upd = _probe_candidate_binary(spec, cand, cache_entries, fresh=fresh, timeout=timeout)
        if upd is not None:
            updates.append(upd)
        last_res = res
        if res.get("identity_ok"):
            return res, updates
    assert last_res is not None
    return last_res, updates


def resolve_verified_executable(
    spec: HarnessSpec,
    *,
    fresh: bool = False,
    env_path: str | None = None,
) -> str | None:
    """Resolve and identity-verify the executable for `spec` (single authoritative launch gate).

    - Untrusted repo specs ALWAYS return None without spawning any subprocess.
    - Identity-excluded aliases (e.g. `agent` belonging to grok when resolving `cursor`) are skipped!
    """
    if not spec.trusted:
        return None
    cache = {} if fresh else _load_probe_cache()
    res, updates = _probe_single_binary(spec, None, cache, fresh=fresh, env_path=env_path)
    if updates:
        merged = _load_probe_cache()
        for k, v in updates:
            merged[k] = v
        _save_probe_cache(merged)
    if res.get("installed") and res.get("identity_ok") and res.get("path"):
        return str(res["path"])
    return None


def probe_harnesses(
    *,
    repo: Path | str | None = None,
    trust_repo: bool = False,
    allow_env_trust: bool = True,
    include_presets: bool = True,
    harness_ids: list[str] | None = None,
    fresh: bool = False,
    timeout: float = 3.0,
    max_workers: int = 8,
) -> list[dict[str, Any]]:
    """Probe registered harnesses in parallel with strict binary-fingerprint caching."""
    reg = load_harness_registry(
        repo=repo, trust_repo=trust_repo, allow_env_trust=allow_env_trust, include_presets=include_presets
    )
    if harness_ids:
        selected = [reg[h] for h in harness_ids if h in reg]
    else:
        selected = list(reg.values())

    cache_entries = {} if fresh else _load_probe_cache()
    env_path = os.environ.get("PATH", "")

    def _all_candidates_cached(spec: HarnessSpec, cands: list[str]) -> bool:
        if fresh:
            return False
        for c in cands:
            fp = _binary_fingerprint(c)
            if fp is None:
                continue
            ck = _probe_cache_key_for_candidate(spec, c, fp[0])
            cval = cache_entries.get(ck)
            if not (
                isinstance(cval, dict)
                and cval.get("mtime_ns") == fp[1]
                and cval.get("ino") == fp[2]
                and cval.get("size") == fp[3]
            ):
                return False
            if cval.get("identity_ok"):
                return True
        return True

    results: list[dict[str, Any]] = []
    misses: list[tuple[int, HarnessSpec]] = []
    for idx, spec in enumerate(selected):
        if not spec.trusted:
            r, _ = _probe_single_binary(spec, None, cache_entries, fresh=fresh, timeout=timeout, env_path=env_path)
            results.append(r)
            continue
        cands = find_all_executables_for_spec(spec, env_path=env_path)
        if not cands or _all_candidates_cached(spec, cands):
            r, _ = _probe_single_binary(spec, None, cache_entries, fresh=fresh, timeout=timeout, env_path=env_path)
            results.append(r)
        else:
            results.append({})
            misses.append((idx, spec))

    if misses:
        new_cache_updates: dict[str, dict[str, Any]] = {}
        workers = min(max(len(misses), 1), max_workers)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            fut_map = {
                ex.submit(_probe_single_binary, spec, None, cache_entries, fresh=fresh, timeout=timeout, env_path=env_path): idx
                for idx, spec in misses
            }
            for fut in concurrent.futures.as_completed(fut_map):
                idx = fut_map[fut]
                r, c_upds = fut.result()
                results[idx] = r
                for k, v in c_upds:
                    new_cache_updates[k] = v
        if new_cache_updates:
            merged_cache = _load_probe_cache()
            merged_cache.update(new_cache_updates)
            _save_probe_cache(merged_cache)

    return results


def probe_single_harness(
    harness_id: str,
    *,
    repo: Path | str | None = None,
    trust_repo: bool = False,
    fresh: bool = False,
) -> dict[str, Any]:
    spec = resolve_harness_spec(harness_id, repo=repo, trust_repo=trust_repo)
    rows = probe_harnesses(repo=repo, trust_repo=trust_repo, harness_ids=[spec.id], fresh=fresh)
    return rows[0]


def sync_official_acp_registry(
    *,
    url: str = OFFICIAL_ACP_REGISTRY_URL,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Explicit opt-in fetch of the Official ACP Registry JSON into user cache."""
    if not (url.startswith("https://") or url.startswith("http://127.0.0.1") or url.startswith("http://localhost")):
        raise ValueError(f"Refusing non-HTTPS ACP registry URL: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": "harness-loop/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read(2 * 1024 * 1024 + 1)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"Failed to fetch Official ACP Registry ({url}): {exc}") from exc
    if len(raw_bytes) > 2 * 1024 * 1024:
        raise ValueError("Official ACP Registry payload exceeded 2MB safety cap")
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid Official ACP Registry JSON: {exc}") from exc
    agents = parsed.get("agents") if isinstance(parsed, dict) else None
    if not isinstance(agents, list):
        raise ValueError("Official ACP Registry JSON missing `agents` array")

    dest = get_synced_registry_path()
    _atomic_write_json(dest, parsed, mode=0o644)
    return {
        "ok": True,
        "url": url,
        "cache_path": str(dest),
        "version": str(parsed.get("version") or ""),
        "agent_count": len(agents),
    }


def detect_acpx_binary() -> str | None:
    found = shutil.which("acpx")
    return os.path.abspath(found) if found else None
