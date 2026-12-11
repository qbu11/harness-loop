#!/usr/bin/env python3
"""Host onboarding wizard, read-only setup inspector, and dead-endpoint-safe live hook emitter.

Pure Python 3.9+ standard library (zero external dependencies, zero top-level `import loopctl`,
never invokes raw `rm`).
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import tomllib  # Python 3.11+
except ImportError:  # Python 3.9 / 3.10 fallback handled below
    tomllib = None  # type: ignore[assignment]

import harness_registry as hr


SKILL_NAME = "harness-loop"
BACKUP_TS_FMT = "%Y%m%d%H%M%S"
DEFAULT_SKILL_ROOT = Path(__file__).resolve().parent.parent


def _resolve_skill_root(skill_root: Optional[Path] = None) -> Path:
    return (skill_root or DEFAULT_SKILL_ROOT).resolve()


def _home_paths(skill_root: Path) -> dict[str, Any]:
    home = Path.home()
    return {
        "home": home,
        "cli_bin": home / ".local" / "bin" / SKILL_NAME,
        "skill_symlinks": {
            "claude": home / ".claude" / "skills" / SKILL_NAME,
            "codex": home / ".codex" / "skills" / SKILL_NAME,
            "antigravity": home / ".gemini" / "config" / "skills" / SKILL_NAME,
            "antigravity_cli": home / ".gemini" / "antigravity-cli" / "skills" / SKILL_NAME,
        },
        "claude_json": home / ".claude.json",
        "claude_settings": home / ".claude" / "settings.json",
        "codex_config": home / ".codex" / "config.toml",
        "agy_mcp_config": home / ".gemini" / "config" / "mcp_config.json",
        "bin_source": skill_root / "bin" / SKILL_NAME,
        "mcp_script": skill_root / "scripts" / "mcp_server.py",
        "loopctl_script": skill_root / "scripts" / "loopctl.py",
    }


def _backup_timestamp() -> str:
    return datetime.datetime.now().strftime(BACKUP_TS_FMT)


def _create_backup(path: Path, *, move: bool = False) -> Path:
    """Create `<file>.bak.<YYYYMMDDHHMMSS>` without overwriting existing backups or using `rm`."""
    ts = _backup_timestamp()
    candidate = path.parent / f"{path.name}.bak.{ts}"
    idx = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = path.parent / f"{path.name}.bak.{ts}.{idx}"
        idx += 1
    if move:
        shutil.move(str(path), str(candidate))
    else:
        shutil.copy2(str(path), str(candidate))
    return candidate


def _write_text_atomic(path: Path, text: str, *, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    preserved_mode = mode
    if preserved_mode is None and os.name == "posix" and path.exists() and not path.is_symlink():
        try:
            preserved_mode = os.stat(path).st_mode & 0o777
        except OSError:
            preserved_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=".hl-setup-", suffix=".tmp", dir=str(path.parent))
    try:
        if preserved_mode is not None and os.name == "posix":
            try:
                os.fchmod(fd, preserved_mode)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(path))
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _write_json_atomic(path: Path, data: Any) -> None:
    _write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


# ---------- Stdlib TOML Inspection & Surgical Updater (Python 3.9+) ----------


def _scan_toml_lines(text: str) -> list[dict[str, Any]]:
    """Scan TOML text line-by-line while tracking multi-line strings and bracket depth."""
    lines = text.splitlines(keepends=True)
    scanned: list[dict[str, Any]] = []
    multiline_delim: Optional[str] = None
    bracket_depth = 0

    for idx, raw_line in enumerate(lines):
        line_start_ml = multiline_delim
        line_start_depth = bracket_depth
        i = 0
        n = len(raw_line)
        in_single = False
        in_double = False
        escaped = False

        while i < n:
            ch = raw_line[i]
            if multiline_delim is not None:
                if multiline_delim == '"""':
                    if escaped:
                        escaped = False
                    elif ch == "\\":
                        escaped = True
                    elif raw_line.startswith('"""', i):
                        multiline_delim = None
                        i += 3
                        continue
                else:
                    if raw_line.startswith("'''", i):
                        multiline_delim = None
                        i += 3
                        continue
                i += 1
                continue

            if in_double:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_double = False
                i += 1
                continue

            if in_single:
                if ch == "'":
                    in_single = False
                i += 1
                continue

            if ch == "#":
                break
            if raw_line.startswith('"""', i):
                multiline_delim = '"""'
                i += 3
                continue
            if raw_line.startswith("'''", i):
                multiline_delim = "'''"
                i += 3
                continue
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]" and bracket_depth > 0:
                bracket_depth -= 1
            i += 1

        scanned.append(
            {
                "idx": idx,
                "raw": raw_line,
                "start_ml": line_start_ml,
                "start_depth": line_start_depth,
                "end_ml": multiline_delim,
                "end_depth": bracket_depth,
            }
        )
    return scanned


def _strip_toml_comment(line: str) -> str:
    """Remove trailing `# ...` comment outside string literals."""
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:i]
    return line


def _parse_toml_key_path(expr: str) -> tuple[str, ...]:
    """Parse dotted TOML key path like `mcp_servers."harness-loop"` -> `('mcp_servers', 'harness-loop')`."""
    parts: list[str] = []
    i = 0
    n = len(expr)
    while i < n:
        while i < n and expr[i] in " \t":
            i += 1
        if i >= n:
            break
        if expr[i] == '"':
            i += 1
            buf: list[str] = []
            escaped = False
            while i < n:
                ch = expr[i]
                if escaped:
                    buf.append(ch)
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    i += 1
                    break
                else:
                    buf.append(ch)
                i += 1
            parts.append("".join(buf))
        elif expr[i] == "'":
            i += 1
            start = i
            while i < n and expr[i] != "'":
                i += 1
            parts.append(expr[start:i])
            if i < n:
                i += 1
        else:
            start = i
            while i < n and expr[i] not in ". \t":
                i += 1
            parts.append(expr[start:i])
        while i < n and expr[i] in " \t":
            i += 1
        if i < n and expr[i] == ".":
            i += 1
    return tuple(parts)


def _parse_toml_header(info: dict[str, Any]) -> Optional[tuple[bool, tuple[str, ...]]]:
    if info["start_ml"] is not None or info["start_depth"] != 0:
        return None
    cleaned = _strip_toml_comment(info["raw"]).strip()
    if not cleaned.startswith("["):
        return None
    if cleaned.startswith("[[") and cleaned.endswith("]]"):
        inner = cleaned[2:-2].strip()
        return (True, _parse_toml_key_path(inner)) if inner else None
    if cleaned.endswith("]"):
        inner = cleaned[1:-1].strip()
        return (False, _parse_toml_key_path(inner)) if inner else None
    return None


def _parse_toml_value_literal(raw_expr: str) -> Any:
    """Minimal stdlib TOML value parser for strings and string arrays (Python 3.9/3.10 fallback)."""
    # Strip comments line-by-line safely before parsing tokens
    cleaned_lines = [_strip_toml_comment(ln) for ln in raw_expr.splitlines()]
    text = " ".join(cleaned_lines).strip()
    if not text:
        return None

    def _read_string(pos: int) -> tuple[str, int]:
        quote = text[pos]
        pos += 1
        if quote == '"':
            buf: list[str] = []
            esc = False
            while pos < len(text):
                ch = text[pos]
                if esc:
                    esc_map = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}
                    buf.append(esc_map.get(ch, ch))
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    return "".join(buf), pos + 1
                else:
                    buf.append(ch)
                pos += 1
            return "".join(buf), pos
        start = pos
        while pos < len(text) and text[pos] != "'":
            pos += 1
        return text[start:pos], min(len(text), pos + 1)

    if text[0] in ('"', "'"):
        val, _ = _read_string(0)
        return val
    if text[0] == "[":
        items: list[Any] = []
        pos = 1
        while pos < len(text):
            while pos < len(text) and text[pos] in " \t\r\n,":
                pos += 1
            if pos >= len(text) or text[pos] == "]":
                break
            if text[pos] in ('"', "'"):
                sval, pos = _read_string(pos)
                items.append(sval)
            else:
                start = pos
                while pos < len(text) and text[pos] not in ",]":
                    pos += 1
                tok = text[start:pos].strip()
                if tok:
                    items.append(tok)
        return items
    return text


def _find_statement_end(scanned: list[dict[str, Any]], start_idx: int) -> int:
    idx = start_idx
    while idx < len(scanned):
        info = scanned[idx]
        if info["end_ml"] is None and info["end_depth"] == 0:
            return idx + 1
        idx += 1
    return len(scanned)


def _match_assignment(raw_line: str) -> Optional[tuple[str, str]]:
    cleaned = _strip_toml_comment(raw_line).strip()
    if not cleaned or cleaned.startswith("#") or cleaned.startswith("["):
        return None
    eq_idx = -1
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(cleaned):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "=":
                eq_idx = i
                break
    if eq_idx <= 0:
        return None
    key_raw = cleaned[:eq_idx].strip()
    val_raw = cleaned[eq_idx + 1 :].strip()
    key_parts = _parse_toml_key_path(key_raw)
    if len(key_parts) == 1:
        return key_parts[0], val_raw
    return None


def _parse_codex_toml(text: str) -> dict[str, Any]:
    """Parse relevant Codex `config.toml` keys (`notify`, `mcp_servers.harness-loop`) on Python 3.9+."""
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            mcp = (data.get("mcp_servers") or {}).get(SKILL_NAME)
            return {
                "valid": True,
                "has_notify": "notify" in data,
                "notify": data.get("notify"),
                "mcp_entry": mcp if isinstance(mcp, dict) else None,
            }
        except ValueError as exc:
            return {"valid": False, "error": str(exc), "has_notify": False, "notify": None, "mcp_entry": None}

    scanned = _scan_toml_lines(text)
    has_notify = False
    notify_val: Any = None
    mcp_entry: Optional[dict[str, Any]] = None
    in_preamble = True
    in_hl_mcp = False

    idx = 0
    while idx < len(scanned):
        info = scanned[idx]
        hdr = _parse_toml_header(info)
        if hdr is not None:
            in_preamble = False
            is_arr, keys = hdr
            in_hl_mcp = (not is_arr) and (keys == ("mcp_servers", SKILL_NAME))
            if in_hl_mcp and mcp_entry is None:
                mcp_entry = {}
            idx += 1
            continue
        if info["start_ml"] is None and info["start_depth"] == 0:
            assign = _match_assignment(info["raw"])
            if assign is not None:
                key, _ = assign
                end_idx = _find_statement_end(scanned, idx)
                stmt_raw = "".join(scanned[j]["raw"] for j in range(idx, end_idx))
                _, _, rhs = stmt_raw.partition("=")
                if in_preamble and key == "notify":
                    has_notify = True
                    notify_val = _parse_toml_value_literal(rhs)
                elif in_hl_mcp and mcp_entry is not None:
                    mcp_entry[key] = _parse_toml_value_literal(rhs)
                idx = end_idx
                continue
        idx += 1

    return {
        "valid": True,
        "has_notify": has_notify,
        "notify": notify_val,
        "mcp_entry": mcp_entry,
    }


def _is_hl_owned_notify(value: Any) -> bool:
    if isinstance(value, list):
        joined = " ".join(str(x) for x in value)
    elif isinstance(value, str):
        joined = value
    else:
        return False
    low = joined.lower()
    return ("hooks emit" in low or "hooks/event" in low) and (
        "harness-loop" in low or "loopctl.py" in low
    )


def _format_toml_string_array(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in items) + "]"


def _update_codex_toml_text(
    existing_text: str,
    *,
    mcp_cmd: str,
    mcp_args: list[str],
    notify_argv: list[str],
    update_mcp: bool,
    update_notify: bool,
    force_codex_notify: bool,
) -> dict[str, Any]:
    """Surgically update Codex `config.toml` preserving comments, formatting, and user sections."""
    if existing_text.strip() and tomllib is not None:
        try:
            tomllib.loads(existing_text)
        except ValueError as exc:
            raise ValueError(f"Invalid TOML in Codex config.toml: {exc}") from exc

    lines = existing_text.splitlines(keepends=True) if existing_text else []
    scanned = _scan_toml_lines(existing_text)

    first_section_idx = len(lines)
    notify_span: Optional[tuple[int, int]] = None
    hl_section_header_idx: Optional[int] = None
    hl_section_end_idx: Optional[int] = None

    idx = 0
    while idx < len(scanned):
        info = scanned[idx]
        hdr = _parse_toml_header(info)
        if hdr is not None:
            if first_section_idx == len(lines):
                first_section_idx = idx
            if hl_section_header_idx is not None and hl_section_end_idx is None:
                hl_section_end_idx = idx
            is_arr, keys = hdr
            if not is_arr and keys == ("mcp_servers", SKILL_NAME) and hl_section_header_idx is None:
                hl_section_header_idx = idx
            idx += 1
            continue
        if idx < first_section_idx and info["start_ml"] is None and info["start_depth"] == 0:
            assign = _match_assignment(info["raw"])
            if assign is not None and assign[0] == "notify" and notify_span is None:
                end_idx = _find_statement_end(scanned, idx)
                notify_span = (idx, end_idx)
                idx = end_idx
                continue
        idx += 1

    if hl_section_header_idx is not None and hl_section_end_idx is None:
        hl_section_end_idx = len(lines)

    parsed = _parse_codex_toml(existing_text) if existing_text else {
        "valid": True,
        "has_notify": False,
        "notify": None,
        "mcp_entry": None,
    }

    notify_status = "skipped"
    mcp_status = "skipped"

    # 1. Update MCP section first (indices >= first_section_idx, won't shift preamble indices)
    if update_mcp:
        target_cmd_line = f"command = {json.dumps(mcp_cmd, ensure_ascii=False)}\n"
        target_args_line = f"args = {_format_toml_string_array(mcp_args)}\n"
        existing_mcp = parsed.get("mcp_entry")

        if hl_section_header_idx is not None and hl_section_end_idx is not None:
            if (
                isinstance(existing_mcp, dict)
                and existing_mcp.get("command") == mcp_cmd
                and existing_mcp.get("args") == mcp_args
            ):
                mcp_status = "already_ok"
            else:
                sec_scanned = _scan_toml_lines("".join(lines[hl_section_header_idx + 1 : hl_section_end_idx]))
                cmd_span: Optional[tuple[int, int]] = None
                args_span: Optional[tuple[int, int]] = None
                s_idx = 0
                while s_idx < len(sec_scanned):
                    s_info = sec_scanned[s_idx]
                    if s_info["start_ml"] is None and s_info["start_depth"] == 0:
                        assign = _match_assignment(s_info["raw"])
                        if assign is not None:
                            s_end = _find_statement_end(sec_scanned, s_idx)
                            if assign[0] == "command":
                                cmd_span = (hl_section_header_idx + 1 + s_idx, hl_section_header_idx + 1 + s_end)
                            elif assign[0] == "args":
                                args_span = (hl_section_header_idx + 1 + s_idx, hl_section_header_idx + 1 + s_end)
                            s_idx = s_end
                            continue
                    s_idx += 1

                replacements: list[tuple[int, int, str]] = []
                if cmd_span is not None:
                    replacements.append((cmd_span[0], cmd_span[1], target_cmd_line))
                if args_span is not None:
                    replacements.append((args_span[0], args_span[1], target_args_line))
                for r_start, r_end, r_line in sorted(replacements, key=lambda x: x[0], reverse=True):
                    lines[r_start:r_end] = [r_line]
                    hl_section_end_idx += 1 - (r_end - r_start)

                insert_lines: list[str] = []
                if cmd_span is None:
                    insert_lines.append(target_cmd_line)
                if args_span is None:
                    insert_lines.append(target_args_line)
                if insert_lines:
                    if not lines[hl_section_header_idx].endswith("\n"):
                        lines[hl_section_header_idx] = lines[hl_section_header_idx] + "\n"
                    insert_at = hl_section_header_idx + 1
                    lines[insert_at:insert_at] = insert_lines
                mcp_status = "updated"
        else:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] = lines[-1] + "\n"
            if lines and lines[-1].strip():
                lines.append("\n")
            lines.extend(
                [
                    f"[mcp_servers.{SKILL_NAME}]\n",
                    target_cmd_line,
                    target_args_line,
                ]
            )
            mcp_status = "added"

    # 2. Update top-level `notify` strictly in the preamble (before first `[section]`)
    if update_notify:
        target_notify_line = f"notify = {_format_toml_string_array(notify_argv)}\n"
        existing_notify = parsed.get("notify")
        if notify_span is not None:
            if existing_notify == notify_argv:
                notify_status = "already_ok"
            elif _is_hl_owned_notify(existing_notify) or force_codex_notify:
                n_start, n_end = notify_span
                lines[n_start:n_end] = [target_notify_line]
                notify_status = "updated"
            else:
                notify_status = "preserved_existing"
        else:
            # Insert strictly before first_section_idx
            insert_at = first_section_idx
            while insert_at > 0 and not lines[insert_at - 1].strip():
                insert_at -= 1
            if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
                lines[insert_at - 1] = lines[insert_at - 1] + "\n"
            to_insert = [target_notify_line]
            if first_section_idx < len(lines) and (insert_at == first_section_idx):
                to_insert.append("\n")
            lines[insert_at:insert_at] = to_insert
            notify_status = "added"

    updated_text = "".join(lines)
    if updated_text and not updated_text.endswith("\n"):
        updated_text += "\n"
    if tomllib is not None:
        tomllib.loads(updated_text)

    return {
        "text": updated_text,
        "changed": updated_text != existing_text,
        "mcp_status": mcp_status,
        "notify_status": notify_status,
    }


# ---------- Host Inspection (Strictly Read-Only, Zero Disk Writes) ----------


def _inspect_symlink(path: Path, expected_target: Path) -> dict[str, Any]:
    expected_real = os.path.realpath(str(expected_target))
    try:
        is_sym = path.is_symlink()
        exists = path.exists()
        raw_target = os.readlink(str(path)) if is_sym else ""
        real = os.path.realpath(str(path)) if exists else ""
    except OSError:
        is_sym = False
        exists = False
        raw_target = ""
        real = ""
    return {
        "path": str(path),
        "exists": exists,
        "is_symlink": is_sym,
        "broken_symlink": bool(is_sym and not exists),
        "target": raw_target,
        "realpath": real,
        "matches_expected": bool(exists and real == expected_real),
    }


def _read_json_readonly(path: Path) -> tuple[bool, Optional[dict[str, Any]], str]:
    if not path.exists():
        return False, None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return True, data, "ok"
        return True, None, "not_object"
    except (OSError, ValueError) as exc:
        return True, None, f"invalid_json: {exc}"


def _entry_has_hook_cmd(entry: Any, matcher: Optional[str], predicate: Callable[[str], bool]) -> bool:
    if not isinstance(entry, dict):
        return False
    if matcher is not None and str(entry.get("matcher") or "") != matcher:
        return False
    sub_hooks = entry.get("hooks")
    if not isinstance(sub_hooks, list):
        return False
    return any(isinstance(h, dict) and predicate(str(h.get("command") or "")) for h in sub_hooks)


def inspect_host_setup(skill_root: Optional[Path] = None) -> dict[str, Any]:
    """Read-only inspection of host CLI bin, skill symlinks, MCP configs, hooks, and registry."""
    root = _resolve_skill_root(skill_root)
    paths = _home_paths(root)

    # MUST pass auto_scan=False so zero disk writes occur!
    try:
        reg = hr.load_registry(auto_scan=False)
    except hr.RegistryError:
        reg = {"members": {}, "tested": {}, "scenes": {}}
    members = reg.get("members") or {}

    cli_bin_info = _inspect_symlink(paths["cli_bin"], paths["bin_source"])
    symlinks_info = {
        label: _inspect_symlink(link_path, root)
        for label, link_path in paths["skill_symlinks"].items()
    }

    expected_mcp_script = os.path.realpath(str(paths["mcp_script"]))

    # Claude MCP (~/.claude.json)
    c_exists, c_data, c_status = _read_json_readonly(paths["claude_json"])
    c_mcp_entry = ((c_data or {}).get("mcpServers") or {}).get(SKILL_NAME)
    c_mcp_args = (c_mcp_entry or {}).get("args") if isinstance(c_mcp_entry, dict) else []
    c_mcp_ok = isinstance(c_mcp_entry, dict) and any(
        os.path.realpath(str(a)) == expected_mcp_script
        for a in (c_mcp_args if isinstance(c_mcp_args, list) else [])
        if str(a).endswith("mcp_server.py")
    )

    # AGY MCP (~/.gemini/config/mcp_config.json)
    a_exists, a_data, a_status = _read_json_readonly(paths["agy_mcp_config"])
    a_mcp_entry = ((a_data or {}).get("mcpServers") or {}).get(SKILL_NAME)
    a_mcp_args = (a_mcp_entry or {}).get("args") if isinstance(a_mcp_entry, dict) else []
    a_mcp_ok = isinstance(a_mcp_entry, dict) and any(
        os.path.realpath(str(a)) == expected_mcp_script
        for a in (a_mcp_args if isinstance(a_mcp_args, list) else [])
        if str(a).endswith("mcp_server.py")
    )

    # Claude Hooks (~/.claude/settings.json)
    cs_exists, cs_data, cs_status = _read_json_readonly(paths["claude_settings"])
    hooks_obj = (cs_data or {}).get("hooks") if isinstance(cs_data, dict) else {}
    pre_list = (hooks_obj or {}).get("PreToolUse") if isinstance(hooks_obj, dict) else []
    stop_list = (hooks_obj or {}).get("Stop") if isinstance(hooks_obj, dict) else []
    git_guard_ok = isinstance(pre_list, list) and any(
        _entry_has_hook_cmd(e, "Bash", lambda cmd: "git-guard hook" in cmd) for e in pre_list
    )
    pre_telemetry_ok = isinstance(pre_list, list) and any(
        _entry_has_hook_cmd(
            e,
            "*",
            lambda cmd: "hooks emit" in cmd and "--harness claude" in cmd and "PreToolUse" in cmd,
        )
        for e in pre_list
    )
    stop_telemetry_ok = isinstance(stop_list, list) and any(
        _entry_has_hook_cmd(
            e,
            None,
            lambda cmd: "hooks emit" in cmd and "--harness claude" in cmd and "Stop" in cmd,
        )
        for e in stop_list
    )

    # Codex TOML (~/.codex/config.toml)
    codex_path: Path = paths["codex_config"]
    codex_exists = codex_path.exists()
    codex_parsed: dict[str, Any] = {"valid": True, "has_notify": False, "notify": None, "mcp_entry": None}
    if codex_exists:
        try:
            codex_parsed = _parse_codex_toml(codex_path.read_text(encoding="utf-8"))
        except OSError as exc:
            codex_parsed = {"valid": False, "error": str(exc), "has_notify": False, "notify": None, "mcp_entry": None}

    codex_mcp_entry = codex_parsed.get("mcp_entry")
    codex_mcp_args = (codex_mcp_entry or {}).get("args") if isinstance(codex_mcp_entry, dict) else []
    codex_mcp_ok = isinstance(codex_mcp_entry, dict) and any(
        os.path.realpath(str(a)) == expected_mcp_script
        for a in (codex_mcp_args if isinstance(codex_mcp_args, list) else [])
        if str(a).endswith("mcp_server.py")
    )

    codex_notify_val = codex_parsed.get("notify")
    codex_notify_set = bool(codex_parsed.get("has_notify"))
    codex_notify_hl = _is_hl_owned_notify(codex_notify_val)

    return {
        "ok": True,
        "skill_root": str(root),
        "cli_bin": cli_bin_info,
        "skill_symlinks": symlinks_info,
        "mcp": {
            "claude": {
                "path": str(paths["claude_json"]),
                "exists": c_exists,
                "parse_status": c_status,
                "configured": bool(c_mcp_entry is not None),
                "matches_expected": c_mcp_ok,
            },
            "codex": {
                "path": str(codex_path),
                "exists": codex_exists,
                "valid_toml": bool(codex_parsed.get("valid", True)),
                "configured": bool(codex_mcp_entry is not None),
                "matches_expected": codex_mcp_ok,
            },
            "antigravity": {
                "path": str(paths["agy_mcp_config"]),
                "exists": a_exists,
                "parse_status": a_status,
                "configured": bool(a_mcp_entry is not None),
                "matches_expected": a_mcp_ok,
            },
        },
        "claude_hooks": {
            "path": str(paths["claude_settings"]),
            "exists": cs_exists,
            "parse_status": cs_status,
            "git_guard": git_guard_ok,
            "live_telemetry_pretooluse": pre_telemetry_ok,
            "live_telemetry_stop": stop_telemetry_ok,
            "live_telemetry": bool(pre_telemetry_ok and stop_telemetry_ok),
        },
        "codex_notify": {
            "path": str(codex_path),
            "exists": codex_exists,
            "configured": codex_notify_set,
            "harness_loop_owned": codex_notify_hl,
            "custom_existing": bool(codex_notify_set and not codex_notify_hl),
            "value": codex_notify_val,
        },
        "registered_harnesses_count": len(members),
        "registered_harnesses": sorted(members.keys()),
    }


# ---------- Setup Actions (Idempotent, Timestamp-Backed, Atomic) ----------


def _ensure_symlink(
    link_path: Path,
    target: Path,
    *,
    dry_run: bool,
    parent_canonical_dir: Optional[Path] = None,
) -> dict[str, Any]:
    target_real = os.path.realpath(str(target))
    if parent_canonical_dir is not None and link_path.parent.exists():
        if os.path.realpath(str(link_path.parent)) == os.path.realpath(str(parent_canonical_dir)):
            return {"path": str(link_path), "target": str(target), "status": "already_linked_via_parent"}

    info = _inspect_symlink(link_path, target)
    if info["matches_expected"]:
        return {"path": str(link_path), "target": str(target), "status": "already_ok"}

    has_collision = link_path.exists() or link_path.is_symlink()
    if dry_run:
        return {
            "path": str(link_path),
            "target": str(target),
            "status": "would_backup_and_link" if has_collision else "would_link",
            "expected_realpath": target_real,
        }

    link_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Optional[Path] = None
    if has_collision:
        backup_path = _create_backup(link_path, move=True)
    os.symlink(str(target), str(link_path))
    out: dict[str, Any] = {"path": str(link_path), "target": str(target), "status": "linked"}
    if backup_path is not None:
        out["backup"] = str(backup_path)
    return out


def _merge_json_mcp(path: Path, mcp_entry: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    data: dict[str, Any] = {}
    existed = path.exists()
    if existed:
        raw_text = path.read_text(encoding="utf-8")
        if raw_text.strip():
            loaded = json.loads(raw_text)
            if not isinstance(loaded, dict):
                raise ValueError(f"{path} root must be a JSON object")
            data = loaded

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"{path} mcpServers must be a JSON object")

    if servers.get(SKILL_NAME) == mcp_entry:
        return {"path": str(path), "status": "already_ok"}

    if dry_run:
        return {"path": str(path), "status": "would_update" if existed else "would_create"}

    new_data = dict(data)
    new_servers = dict(servers)
    new_servers[SKILL_NAME] = mcp_entry
    new_data["mcpServers"] = new_servers

    out: dict[str, Any] = {"path": str(path), "status": "updated" if existed else "created"}
    if existed:
        out["backup"] = str(_create_backup(path, move=False))
    _write_json_atomic(path, new_data)
    return out


def _upsert_claude_hook_rule(
    hook_list: list[Any],
    *,
    matcher: Optional[str],
    desired_entry: dict[str, Any],
    owned_predicate: Callable[[str], bool],
) -> tuple[list[Any], bool]:
    updated = list(hook_list)
    for idx, item in enumerate(updated):
        if _entry_has_hook_cmd(item, matcher, owned_predicate):
            if item == desired_entry:
                return updated, False
            updated[idx] = desired_entry
            return updated, True
    updated.append(desired_entry)
    return updated, True


def _configure_claude_hooks(
    settings_path: Path,
    loopctl_path: Path,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    existed = settings_path.exists()
    if existed:
        raw_text = settings_path.read_text(encoding="utf-8")
        if raw_text.strip():
            loaded = json.loads(raw_text)
            if not isinstance(loaded, dict):
                raise ValueError(f"{settings_path} root must be a JSON object")
            data = loaded

    hooks = dict(data.get("hooks") or {}) if isinstance(data.get("hooks"), dict) else {}
    if data.get("hooks") is not None and not isinstance(data.get("hooks"), dict):
        raise ValueError(f"{settings_path} hooks must be a JSON object")

    pre_list = list(hooks.get("PreToolUse") or [])
    stop_list = list(hooks.get("Stop") or [])

    git_guard_entry = {
        "matcher": "Bash",
        "hooks": [
            {
                "type": "command",
                "timeout": 5,
                "command": f'python3 -B "{loopctl_path}" git-guard hook',
            }
        ],
    }
    pre_telemetry_entry = {
        "matcher": "*",
        "hooks": [
            {
                "type": "command",
                "timeout": 5,
                "command": f'python3 -B "{loopctl_path}" hooks emit --harness claude --event PreToolUse',
            }
        ],
    }
    stop_telemetry_entry = {
        "hooks": [
            {
                "type": "command",
                "timeout": 5,
                "command": f'python3 -B "{loopctl_path}" hooks emit --harness claude --event Stop --status idle',
            }
        ],
    }

    pre_list, ch1 = _upsert_claude_hook_rule(
        pre_list,
        matcher="Bash",
        desired_entry=git_guard_entry,
        owned_predicate=lambda c: "git-guard hook" in c,
    )
    pre_list, ch2 = _upsert_claude_hook_rule(
        pre_list,
        matcher="*",
        desired_entry=pre_telemetry_entry,
        owned_predicate=lambda c: "hooks emit" in c and "--harness claude" in c and "PreToolUse" in c,
    )
    stop_list, ch3 = _upsert_claude_hook_rule(
        stop_list,
        matcher=None,
        desired_entry=stop_telemetry_entry,
        owned_predicate=lambda c: "hooks emit" in c and "--harness claude" in c and "Stop" in c,
    )

    changed = ch1 or ch2 or ch3
    if not changed:
        return {"path": str(settings_path), "status": "already_ok"}

    if dry_run:
        return {"path": str(settings_path), "status": "would_update" if existed else "would_create"}

    hooks["PreToolUse"] = pre_list
    hooks["Stop"] = stop_list
    new_data = dict(data)
    new_data["hooks"] = hooks

    out: dict[str, Any] = {"path": str(settings_path), "status": "updated" if existed else "created"}
    if existed:
        out["backup"] = str(_create_backup(settings_path, move=False))
    _write_json_atomic(settings_path, new_data)
    return out


def run_setup(
    *,
    skill_root: Optional[Path] = None,
    dry_run: bool = False,
    yes: bool = False,
    skip_scan: bool = False,
    no_mcp: bool = False,
    no_hooks: bool = False,
    no_symlinks: bool = False,
    no_bin: bool = False,
    force_codex_notify: bool = False,
    init_agents: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Run idempotent host onboarding setup across symlinks, CLI bin, MCP, hooks, and Codex notify."""
    del yes  # Kept in public signature for CLI compatibility; setup is non-destructive and backup-first.
    root = _resolve_skill_root(skill_root)
    paths = _home_paths(root)
    steps: dict[str, Any] = {}

    # 1. Harness Scan (never writes in dry_run mode)
    if skip_scan:
        steps["scan"] = {"status": "skipped"}
    elif dry_run:
        try:
            reg = hr.load_registry(auto_scan=False)
        except hr.RegistryError:
            reg = {"members": {}}
        steps["scan"] = {
            "status": "would_scan",
            "existing_members": sorted((reg.get("members") or {}).keys()),
        }
    else:
        scan_res = hr.scan_local_harnesses()
        steps["scan"] = {
            "status": "scanned",
            "config_path": scan_res["config_path"],
            "me": scan_res.get("me"),
            "discovered": scan_res.get("discovered", []),
            "repaired": scan_res.get("repaired", []),
            "members_count": len(scan_res.get("members") or {}),
        }

    # 2. Skill Symlinks
    if no_symlinks:
        steps["skill_symlinks"] = {"status": "skipped"}
    else:
        sym_results: dict[str, Any] = {}
        agents_skills_dir = paths["home"] / ".agents" / "skills"
        for label, link_path in paths["skill_symlinks"].items():
            sym_results[label] = _ensure_symlink(
                link_path,
                root,
                dry_run=dry_run,
                parent_canonical_dir=agents_skills_dir if agents_skills_dir.exists() else None,
            )
        steps["skill_symlinks"] = sym_results

    # 3. CLI Wrapper (~/.local/bin/harness-loop)
    if no_bin:
        steps["cli_bin"] = {"status": "skipped"}
    else:
        bin_src: Path = paths["bin_source"]
        if not dry_run and bin_src.exists() and os.name == "posix":
            try:
                cur_mode = os.stat(bin_src).st_mode
                if not (cur_mode & 0o111):
                    os.chmod(bin_src, cur_mode | 0o755)
            except OSError:
                pass
        steps["cli_bin"] = _ensure_symlink(paths["cli_bin"], bin_src, dry_run=dry_run)

    # 4. MCP Registrations (Claude & Antigravity JSON)
    mcp_entry = {"command": "python3", "args": ["-B", str(paths["mcp_script"])]}
    if no_mcp:
        steps["mcp_claude"] = {"status": "skipped"}
        steps["mcp_antigravity"] = {"status": "skipped"}
    else:
        steps["mcp_claude"] = _merge_json_mcp(paths["claude_json"], mcp_entry, dry_run=dry_run)
        steps["mcp_antigravity"] = _merge_json_mcp(paths["agy_mcp_config"], mcp_entry, dry_run=dry_run)

    # 5. Claude Hooks (~/.claude/settings.json)
    if no_hooks:
        steps["claude_hooks"] = {"status": "skipped"}
    else:
        steps["claude_hooks"] = _configure_claude_hooks(
            paths["claude_settings"],
            paths["loopctl_script"],
            dry_run=dry_run,
        )

    # 6. Codex TOML (MCP + top-level preamble notify)
    if no_mcp and no_hooks:
        steps["codex_config"] = {"status": "skipped"}
    else:
        codex_path: Path = paths["codex_config"]
        codex_existed = codex_path.exists()
        existing_toml = codex_path.read_text(encoding="utf-8") if codex_existed else ""
        notify_argv = [
            "python3",
            "-B",
            str(paths["loopctl_script"]),
            "hooks",
            "emit",
            "--harness",
            "codex",
            "--event",
            "notify",
            "--status",
            "idle",
        ]
        toml_res = _update_codex_toml_text(
            existing_toml,
            mcp_cmd="python3",
            mcp_args=["-B", str(paths["mcp_script"])],
            notify_argv=notify_argv,
            update_mcp=not no_mcp,
            update_notify=not no_hooks,
            force_codex_notify=force_codex_notify,
        )
        codex_step: dict[str, Any] = {
            "path": str(codex_path),
            "mcp_status": toml_res["mcp_status"],
            "notify_status": toml_res["notify_status"],
        }
        if not toml_res["changed"]:
            codex_step["status"] = "preserved_existing" if toml_res["notify_status"] == "preserved_existing" and toml_res["mcp_status"] in ("already_ok", "skipped") else "already_ok"
        elif dry_run:
            codex_step["status"] = "would_update" if codex_existed else "would_create"
        else:
            if codex_existed:
                codex_step["backup"] = str(_create_backup(codex_path, move=False))
            _write_text_atomic(codex_path, toml_res["text"])
            codex_step["status"] = "updated" if codex_existed else "created"
        steps["codex_config"] = codex_step

    # 7. Optional init_agents (via subprocess -> loopctl.py snippet --append)
    if init_agents:
        target_repo = Path(init_agents).expanduser().resolve()
        if dry_run:
            steps["init_agents"] = {"path": str(target_repo), "status": "would_init"}
        else:
            proc = subprocess.run(
                [sys.executable, "-B", str(paths["loopctl_script"]), "snippet", "--append", str(target_repo), "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                steps["init_agents"] = {
                    "path": str(target_repo),
                    "status": "error",
                    "returncode": proc.returncode,
                    "error": (proc.stderr or proc.stdout).strip(),
                }
            else:
                try:
                    steps["init_agents"] = json.loads(proc.stdout)
                except ValueError:
                    steps["init_agents"] = {"path": str(target_repo), "status": "ok", "output": proc.stdout.strip()}

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "skill_root": str(root),
        "steps": steps,
    }


# ---------- Live Hook Emitter (`loopctl.py hooks emit`) ----------


def _read_non_tty_stdin_fast(timeout_sec: float = 0.03) -> str:
    """Safely read non-TTY stdin without hanging if parent left an open silent pipe."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
    except (OSError, ValueError):
        return ""
    try:
        fd = sys.stdin.fileno()
    except (OSError, ValueError, io.UnsupportedOperation):
        try:
            return sys.stdin.read()
        except OSError:
            return ""
    if os.name == "posix":
        try:
            readable, _, _ = select.select([fd], [], [], timeout_sec)
            if not readable:
                return ""
        except (OSError, ValueError):
            return ""
    try:
        return sys.stdin.read(65536)
    except OSError:
        return ""


def _parse_json_object_safe(raw: str) -> dict[str, Any]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return {}
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _resolve_main_loop_root(start_dir: Path) -> Optional[Path]:
    """Resolve main repo `.agent-loop/` root even when invoked from `.worktrees/<name>`."""
    cur = start_dir.resolve() if start_dir.exists() else start_dir
    for candidate in (cur, *cur.parents):
        if candidate.name == ".worktrees":
            continue
        loop_dir = candidate / ".agent-loop"
        if loop_dir.is_dir():
            return loop_dir

    # External worktree fallback: check `git rev-parse --git-common-dir`
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cur), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common = Path(proc.stdout.strip())
            if not common.is_absolute():
                common = (cur / common).resolve()
            else:
                common = common.resolve()
            repo_root = common.parent if common.name == ".git" else common
            loop_dir = repo_root / ".agent-loop"
            if loop_dir.is_dir():
                return loop_dir
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _find_live_server_meta(loop_dir: Path) -> Optional[dict[str, Any]]:
    candidates: list[Path] = []
    latest_file = loop_dir / "latest_run.txt"
    if latest_file.is_file():
        try:
            rid = latest_file.read_text(encoding="utf-8").strip()
            if rid:
                candidates.append(loop_dir / rid / "live-server.json")
        except OSError:
            pass
    candidates.append(loop_dir / "live" / "live-server.json")

    for meta_path in candidates:
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict) and meta.get("hook_url") and meta.get("token"):
            meta["_meta_path"] = str(meta_path)
            return meta
    return None


def emit_live_hook(
    *,
    repo: str | Path = ".",
    harness: str = "unknown",
    event: str = "",
    status: str = "",
    session_id: str = "",
    job_id: str = "",
    tool_name: str = "",
    payload_args: Optional[list[str]] = None,
    stdin_text: Optional[str] = None,
    timeout_sec: float = 1.0,
) -> dict[str, Any]:
    """Emit a live telemetry hook event to the active LiveServer; degrades fast (<50ms) when absent."""
    raw_stdin = _read_non_tty_stdin_fast() if stdin_text is None else stdin_text
    stdin_obj = _parse_json_object_safe(raw_stdin)

    arg_obj: dict[str, Any] = {}
    for arg in payload_args or []:
        parsed = _parse_json_object_safe(arg)
        if parsed:
            arg_obj = parsed
            break

    merged = {**stdin_obj, **arg_obj}
    eff_cwd = str(merged.get("cwd") or "").strip()
    eff_session_id = (
        (session_id or "").strip()
        or str(merged.get("session_id") or merged.get("thread-id") or merged.get("thread_id") or "").strip()
    )
    eff_job_id = (job_id or "").strip() or str(merged.get("job_id") or "").strip()
    eff_tool_name = (tool_name or "").strip() or str(merged.get("tool_name") or "").strip()
    eff_event = (
        (event or "").strip()
        or str(merged.get("hook_event_name") or merged.get("event_type") or merged.get("type") or "activity").strip()
    )
    eff_status = (status or "").strip() or str(merged.get("status") or "").strip()
    eff_message = str(merged.get("message") or merged.get("last-assistant-message") or "").strip()[:400]

    repo_str = str(repo or ".")
    search_dirs: list[Path] = []
    if repo_str not in ("", "."):
        search_dirs.append(Path(repo_str).expanduser())
    if eff_cwd:
        cwd_path = Path(eff_cwd).expanduser()
        if cwd_path.exists():
            search_dirs.append(cwd_path)
    if repo_str in ("", "."):
        search_dirs.append(Path("."))

    loop_dir: Optional[Path] = None
    for sd in search_dirs:
        loop_dir = _resolve_main_loop_root(sd)
        if loop_dir is not None:
            break

    if loop_dir is None:
        return {"ok": True, "emitted": False, "reason": "no_loop_root"}

    meta = _find_live_server_meta(loop_dir)
    if meta is None:
        return {"ok": True, "emitted": False, "reason": "no_live_server"}

    hook_url = str(meta["hook_url"])
    token = str(meta["token"])
    payload: dict[str, Any] = {
        "harness": (harness or "unknown").strip(),
        "event_type": eff_event,
        "session_id": eff_session_id,
        "job_id": eff_job_id,
        "tool_name": eff_tool_name,
        "message": eff_message,
        "cwd": eff_cwd or str(search_dirs[0].resolve()),
    }
    if eff_status:
        payload["status"] = eff_status

    req = urllib.request.Request(
        hook_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return {
                "ok": True,
                "emitted": True,
                "status_code": resp.status,
                "hook_url": hook_url,
                "payload": payload,
            }
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError) as exc:
        return {
            "ok": True,
            "emitted": False,
            "reason": f"unreachable: {exc}",
            "hook_url": hook_url,
        }


# ---------- Standalone CLI Entrypoint ----------


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="harness-loop host setup wizard")
    sub = parser.add_subparsers(dest="subcmd")

    p_ins = sub.add_parser("inspect", help="Read-only inspection of host setup")
    p_ins.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Run idempotent onboarding setup")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--yes", "--non-interactive", action="store_true")
    p_run.add_argument("--skip-scan", action="store_true")
    p_run.add_argument("--no-mcp", action="store_true")
    p_run.add_argument("--no-hooks", action="store_true")
    p_run.add_argument("--no-symlinks", action="store_true")
    p_run.add_argument("--no-bin", action="store_true")
    p_run.add_argument("--force-codex-notify", action="store_true")
    p_run.add_argument("--init-agents", default="")
    p_run.add_argument("--json", action="store_true")

    p_emit = sub.add_parser("emit", help="Emit live telemetry hook event")
    p_emit.add_argument("--repo", default=".")
    p_emit.add_argument("--harness", default="unknown")
    p_emit.add_argument("--event", default="")
    p_emit.add_argument("--status", default="")
    p_emit.add_argument("--session-id", default="")
    p_emit.add_argument("--job-id", default="")
    p_emit.add_argument("--tool-name", default="")
    p_emit.add_argument("payload_args", nargs="*")
    p_emit.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.subcmd == "inspect":
        res = inspect_host_setup()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.subcmd == "emit":
        res = emit_live_hook(
            repo=args.repo,
            harness=args.harness,
            event=args.event,
            status=args.status,
            session_id=args.session_id,
            job_id=args.job_id,
            tool_name=args.tool_name,
            payload_args=args.payload_args,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    res = run_setup(
        dry_run=bool(getattr(args, "dry_run", False)),
        yes=bool(getattr(args, "yes", False)),
        skip_scan=bool(getattr(args, "skip_scan", False)),
        no_mcp=bool(getattr(args, "no_mcp", False)),
        no_hooks=bool(getattr(args, "no_hooks", False)),
        no_symlinks=bool(getattr(args, "no_symlinks", False)),
        no_bin=bool(getattr(args, "no_bin", False)),
        force_codex_notify=bool(getattr(args, "force_codex_notify", False)),
        init_agents=getattr(args, "init_agents", "") or None,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
