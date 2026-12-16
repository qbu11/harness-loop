#!/usr/bin/env python3
"""Host onboarding wizard, read-only setup inspector, and dead-endpoint-safe live hook emitter.

Pure Python 3.9+ standard library (zero external dependencies, zero top-level `import loopctl`,
never invokes raw `rm`).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import os
import select
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from _common import atomic_write_text, emit_json, read_json_dict

try:
    import tomllib  # Python 3.11+
except ImportError:  # Python 3.9 / 3.10 fallback handled below
    tomllib = None  # type: ignore[assignment]

import harness_registry as hr


SKILL_NAME = "harness-loop"
BACKUP_TS_FMT = "%Y%m%d%H%M%S"
DEFAULT_SKILL_ROOT = Path(__file__).resolve().parent.parent
_TOML_ESC_MAP = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}

_CLAUDE_HOOK_SPECS: tuple[tuple[str, str, Optional[str], Callable[[str], bool], str], ...] = (
    ("git_guard", "PreToolUse", "Bash", lambda c: "git-guard hook" in c, 'python3 -B "{loopctl}" git-guard hook'),
    ("live_telemetry_pretooluse", "PreToolUse", "*", lambda c: "hooks emit" in c and "--harness claude" in c and "PreToolUse" in c, 'python3 -B "{loopctl}" hooks emit --harness claude --event PreToolUse'),
    ("live_telemetry_stop", "Stop", None, lambda c: "hooks emit" in c and "--harness claude" in c and "Stop" in c, 'python3 -B "{loopctl}" hooks emit --harness claude --event Stop --status idle'),
)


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
        "claude_settings": home / ".claude" / "settings.json",
        "codex_config": home / ".codex" / "config.toml",
        "bin_source": skill_root / "bin" / SKILL_NAME,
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
    (shutil.move if move else shutil.copy2)(str(path), str(candidate))
    return candidate


def _write_text_atomic(path: Path, text: str, *, mode: Optional[int] = None) -> None:
    if mode is None and os.name == "posix" and path.exists() and not path.is_symlink():
        with contextlib.suppress(OSError):
            mode = os.stat(path).st_mode & 0o777
    atomic_write_text(path, text, mode=mode, fsync=True)


def _write_json_atomic(path: Path, data: Any) -> None:
    _write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


# ---------- Stdlib TOML Inspection & Surgical Updater (Python 3.9+) ----------


def _scan_toml_line(
    line: str, *, multiline_delim: Optional[str] = None,
    bracket_depth: int = 0, track_brackets: bool = False, stop_chars: str = "",
) -> tuple[int, Optional[str], int]:
    """Scan one TOML line tracking quotes, escapes, multi-line strings, and optional bracket depth."""
    i, n = 0, len(line)
    delim, escaped = multiline_delim, False
    while i < n:
        ch = line[i]
        if delim is not None:
            if delim[0] == '"' and escaped:
                escaped = False
            elif delim[0] == '"' and ch == "\\":
                escaped = True
            elif line.startswith(delim, i):
                i += len(delim)
                delim = None
                continue
            i += 1
            continue
        if ch in stop_chars:
            return i, None, bracket_depth
        if ch == "#":
            return (-1 if stop_chars and "#" not in stop_chars else i), None, bracket_depth
        if line.startswith('"""', i) or line.startswith("'''", i):
            delim = line[i : i + 3]
            i += 3
            continue
        if ch in ('"', "'"):
            delim = ch
        elif track_brackets and ch == "[":
            bracket_depth += 1
        elif track_brackets and ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        i += 1
    return -1, (delim if delim is not None and len(delim) == 3 else None), bracket_depth


def _scan_toml_lines(text: str) -> list[dict[str, Any]]:
    """Scan TOML text line-by-line while tracking multi-line strings and bracket depth."""
    scanned: list[dict[str, Any]] = []
    multiline_delim: Optional[str] = None
    bracket_depth = 0
    for idx, raw_line in enumerate(text.splitlines(keepends=True)):
        start_ml, start_depth = multiline_delim, bracket_depth
        _, multiline_delim, bracket_depth = _scan_toml_line(
            raw_line, multiline_delim=multiline_delim, bracket_depth=bracket_depth, track_brackets=True
        )
        scanned.append({
            "idx": idx, "raw": raw_line, "start_ml": start_ml,
            "start_depth": start_depth, "end_ml": multiline_delim, "end_depth": bracket_depth,
        })
    return scanned


def _strip_toml_comment(line: str) -> str:
    """Remove trailing `# ...` comment outside string literals."""
    idx, _, _ = _scan_toml_line(line, stop_chars="#")
    return line[:idx] if idx >= 0 else line


def _read_toml_quoted(text: str, pos: int) -> tuple[str, int]:
    """Read a TOML single- or double-quoted string starting at `pos`."""
    quote = text[pos]
    pos += 1
    if quote == '"':
        buf: list[str] = []
        esc = False
        while pos < len(text):
            ch = text[pos]
            if esc:
                buf.append(_TOML_ESC_MAP.get(ch, ch))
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


def _parse_toml_key_path(expr: str) -> tuple[str, ...]:
    """Parse dotted TOML key path like `profiles."fast"` -> `('profiles', 'fast')`."""
    parts: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        while i < n and expr[i] in " \t":
            i += 1
        if i >= n:
            break
        if expr[i] in ('"', "'"):
            seg, i = _read_toml_quoted(expr, i)
            parts.append(seg)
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
    if cleaned.startswith("[[") and cleaned.endswith("]]"):
        inner = cleaned[2:-2].strip()
        return (True, _parse_toml_key_path(inner)) if inner else None
    if cleaned.startswith("[") and cleaned.endswith("]"):
        inner = cleaned[1:-1].strip()
        return (False, _parse_toml_key_path(inner)) if inner else None
    return None


def _parse_toml_value_literal(raw_expr: str) -> Any:
    """Minimal stdlib TOML value parser for strings and string arrays (Python 3.9/3.10 fallback)."""
    text = " ".join(_strip_toml_comment(ln) for ln in raw_expr.splitlines()).strip()
    if not text:
        return None
    if text[0] in ('"', "'"):
        return _read_toml_quoted(text, 0)[0]
    if text[0] == "[":
        items: list[Any] = []
        pos = 1
        while pos < len(text):
            while pos < len(text) and text[pos] in " \t\r\n,":
                pos += 1
            if pos >= len(text) or text[pos] == "]":
                break
            if text[pos] in ('"', "'"):
                sval, pos = _read_toml_quoted(text, pos)
                items.append(sval)
            else:
                start = pos
                while pos < len(text) and text[pos] not in ",]":
                    pos += 1
                if tok := text[start:pos].strip():
                    items.append(tok)
        return items
    return text


def _find_statement_end(scanned: list[dict[str, Any]], start_idx: int) -> int:
    for idx in range(start_idx, len(scanned)):
        if scanned[idx]["end_ml"] is None and scanned[idx]["end_depth"] == 0:
            return idx + 1
    return len(scanned)


def _match_assignment(raw_line: str) -> Optional[tuple[str, str]]:
    cleaned = _strip_toml_comment(raw_line).strip()
    if not cleaned or cleaned.startswith(("#", "[")):
        return None
    eq_idx, _, _ = _scan_toml_line(cleaned, stop_chars="=")
    if eq_idx <= 0:
        return None
    key_parts = _parse_toml_key_path(cleaned[:eq_idx].strip())
    return (key_parts[0], cleaned[eq_idx + 1 :].strip()) if len(key_parts) == 1 else None


def _scan_preamble_notify(scanned: list[dict[str, Any]]) -> tuple[int, Optional[tuple[int, int]]]:
    first_section_idx = len(scanned)
    notify_span: Optional[tuple[int, int]] = None
    idx = 0
    while idx < len(scanned):
        info = scanned[idx]
        if _parse_toml_header(info) is not None:
            first_section_idx = idx
            break
        if info["start_ml"] is None and info["start_depth"] == 0:
            assign = _match_assignment(info["raw"])
            if assign is not None:
                end_idx = _find_statement_end(scanned, idx)
                if assign[0] == "notify" and notify_span is None:
                    notify_span = (idx, end_idx)
                idx = end_idx
                continue
        idx += 1
    return first_section_idx, notify_span


def _parse_codex_toml(text: str) -> dict[str, Any]:
    """Parse relevant Codex `config.toml` top-level preamble key (`notify`) on Python 3.9+."""
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            return {"valid": True, "has_notify": "notify" in data, "notify": data.get("notify")}
        except ValueError as exc:
            return {"valid": False, "error": str(exc), "has_notify": False, "notify": None}

    scanned = _scan_toml_lines(text)
    _, notify_span = _scan_preamble_notify(scanned)
    if notify_span is None:
        return {"valid": True, "has_notify": False, "notify": None}
    stmt_raw = "".join(scanned[j]["raw"] for j in range(*notify_span))
    _, _, rhs = stmt_raw.partition("=")
    return {"valid": True, "has_notify": True, "notify": _parse_toml_value_literal(rhs)}


def _is_hl_owned_notify(value: Any) -> bool:
    if isinstance(value, list):
        joined = " ".join(str(x) for x in value)
    elif isinstance(value, str):
        joined = value
    else:
        return False
    low = joined.lower()
    return ("hooks emit" in low or "hooks/event" in low) and ("harness-loop" in low or "loopctl.py" in low)


def _format_toml_string_array(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in items) + "]"


def _update_codex_toml_text(
    existing_text: str,
    *,
    notify_argv: list[str],
    update_notify: bool = True,
    force_codex_notify: bool = False,
) -> dict[str, Any]:
    """Surgically update top-level `notify` in Codex `config.toml`, preserving comments and all user sections."""
    if existing_text.strip() and tomllib is not None:
        try:
            tomllib.loads(existing_text)
        except ValueError as exc:
            raise ValueError(f"Invalid TOML in Codex config.toml: {exc}") from exc

    lines = existing_text.splitlines(keepends=True) if existing_text else []
    first_section_idx, notify_span = _scan_preamble_notify(_scan_toml_lines(existing_text))
    parsed = _parse_codex_toml(existing_text) if existing_text else {"valid": True, "has_notify": False, "notify": None}
    notify_status = "skipped"

    if update_notify:
        target_notify_line = f"notify = {_format_toml_string_array(notify_argv)}\n"
        existing_notify = parsed.get("notify")
        if notify_span is not None:
            if existing_notify == notify_argv:
                notify_status = "already_ok"
            elif _is_hl_owned_notify(existing_notify) or force_codex_notify:
                lines[notify_span[0] : notify_span[1]] = [target_notify_line]
                notify_status = "updated"
            else:
                notify_status = "preserved_existing"
        else:
            insert_at = first_section_idx
            while insert_at > 0 and not lines[insert_at - 1].strip():
                insert_at -= 1
            if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
                lines[insert_at - 1] += "\n"
            to_insert = [target_notify_line] + (["\n"] if first_section_idx < len(lines) and insert_at == first_section_idx else [])
            lines[insert_at:insert_at] = to_insert
            notify_status = "added"

    updated_text = "".join(lines)
    if updated_text and not updated_text.endswith("\n"):
        updated_text += "\n"
    if tomllib is not None:
        tomllib.loads(updated_text)
    return {"text": updated_text, "changed": updated_text != existing_text, "notify_status": notify_status}


# ---------- Host Inspection (Strictly Read-Only, Zero Disk Writes) ----------


def _inspect_symlink(path: Path, expected_target: Path) -> dict[str, Any]:
    expected_real = os.path.realpath(str(expected_target))
    try:
        is_sym, exists = path.is_symlink(), path.exists()
        raw_target = os.readlink(str(path)) if is_sym else ""
        real = os.path.realpath(str(path)) if exists else ""
    except OSError:
        is_sym, exists, raw_target, real = False, False, "", ""
    return {
        "path": str(path), "exists": exists, "is_symlink": is_sym,
        "broken_symlink": bool(is_sym and not exists), "target": raw_target,
        "realpath": real, "matches_expected": bool(exists and real == expected_real),
    }


def _read_json_readonly(path: Path) -> tuple[bool, Optional[dict[str, Any]], str]:
    if not path.exists():
        return False, None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return (True, data, "ok") if isinstance(data, dict) else (True, None, "not_object")
    except (OSError, ValueError) as exc:
        return True, None, f"invalid_json: {exc}"


def _entry_has_hook_cmd(entry: Any, matcher: Optional[str], predicate: Callable[[str], bool]) -> bool:
    if not isinstance(entry, dict):
        return False
    if matcher is not None and str(entry.get("matcher") or "") != matcher:
        return False
    sub_hooks = entry.get("hooks")
    return isinstance(sub_hooks, list) and any(isinstance(h, dict) and predicate(str(h.get("command") or "")) for h in sub_hooks)


def inspect_host_setup(skill_root: Optional[Path] = None) -> dict[str, Any]:
    """Read-only inspection of host CLI bin, skill symlinks, Claude hooks, Codex notify, and registry."""
    root = _resolve_skill_root(skill_root)
    paths = _home_paths(root)

    try:  # MUST pass auto_scan=False so zero disk writes occur!
        reg = hr.load_registry(auto_scan=False)
    except hr.RegistryError:
        reg = {"members": {}, "tested": {}, "scenes": {}}
    members = reg.get("members") or {}

    cs_exists, cs_data, cs_status = _read_json_readonly(paths["claude_settings"])
    hooks_obj = (cs_data or {}).get("hooks") if isinstance(cs_data, dict) else {}
    hook_flags = {
        key: isinstance((lst := (hooks_obj or {}).get(ev) if isinstance(hooks_obj, dict) else []), list)
        and any(_entry_has_hook_cmd(e, matcher, pred) for e in lst)
        for key, ev, matcher, pred, _ in _CLAUDE_HOOK_SPECS
    }

    codex_path: Path = paths["codex_config"]
    codex_exists = codex_path.exists()
    codex_parsed: dict[str, Any] = {"valid": True, "has_notify": False, "notify": None}
    if codex_exists:
        try:
            codex_parsed = _parse_codex_toml(codex_path.read_text(encoding="utf-8"))
        except OSError as exc:
            codex_parsed = {"valid": False, "error": str(exc), "has_notify": False, "notify": None}

    codex_notify_val = codex_parsed.get("notify")
    codex_notify_set = bool(codex_parsed.get("has_notify"))
    codex_notify_hl = _is_hl_owned_notify(codex_notify_val)

    return {
        "ok": True,
        "skill_root": str(root),
        "cli_bin": _inspect_symlink(paths["cli_bin"], paths["bin_source"]),
        "skill_symlinks": {label: _inspect_symlink(lp, root) for label, lp in paths["skill_symlinks"].items()},
        "claude_hooks": {
            "path": str(paths["claude_settings"]), "exists": cs_exists, "parse_status": cs_status,
            **hook_flags, "live_telemetry": bool(hook_flags["live_telemetry_pretooluse"] and hook_flags["live_telemetry_stop"]),
        },
        "codex_notify": {
            "path": str(codex_path), "exists": codex_exists, "valid_toml": bool(codex_parsed.get("valid", True)),
            "configured": codex_notify_set, "harness_loop_owned": codex_notify_hl,
            "custom_existing": bool(codex_notify_set and not codex_notify_hl), "value": codex_notify_val,
        },
        "registered_harnesses_count": len(members),
        "registered_harnesses": sorted(members.keys()),
    }


# ---------- Setup Actions (Idempotent, Timestamp-Backed, Atomic) ----------


def _ensure_symlink(
    link_path: Path, target: Path, *, dry_run: bool, parent_canonical_dir: Optional[Path] = None
) -> dict[str, Any]:
    target_real = os.path.realpath(str(target))
    if parent_canonical_dir is not None and link_path.parent.exists():
        if os.path.realpath(str(link_path.parent)) == os.path.realpath(str(parent_canonical_dir)):
            return {"path": str(link_path), "target": str(target), "status": "already_linked_via_parent"}
    if _inspect_symlink(link_path, target)["matches_expected"]:
        return {"path": str(link_path), "target": str(target), "status": "already_ok"}

    has_collision = link_path.exists() or link_path.is_symlink()
    if dry_run:
        return {
            "path": str(link_path), "target": str(target),
            "status": "would_backup_and_link" if has_collision else "would_link",
            "expected_realpath": target_real,
        }
    link_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path = _create_backup(link_path, move=True) if has_collision else None
    os.symlink(str(target), str(link_path))
    out: dict[str, Any] = {"path": str(link_path), "target": str(target), "status": "linked"}
    if backup_path is not None:
        out["backup"] = str(backup_path)
    return out


def _upsert_claude_hook_rule(
    hook_list: list[Any], *, matcher: Optional[str], desired_entry: dict[str, Any], owned_predicate: Callable[[str], bool]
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


def _configure_claude_hooks(settings_path: Path, loopctl_path: Path, *, dry_run: bool) -> dict[str, Any]:
    data: dict[str, Any] = {}
    existed = settings_path.exists()
    if existed and (raw_text := settings_path.read_text(encoding="utf-8")).strip():
        loaded = json.loads(raw_text)
        if not isinstance(loaded, dict):
            raise ValueError(f"{settings_path} root must be a JSON object")
        data = loaded

    if data.get("hooks") is not None and not isinstance(data.get("hooks"), dict):
        raise ValueError(f"{settings_path} hooks must be a JSON object")
    hooks = dict(data.get("hooks") or {})

    changed = False
    for _, event_name, matcher, pred, cmd_tpl in _CLAUDE_HOOK_SPECS:
        entry: dict[str, Any] = {"hooks": [{"type": "command", "timeout": 5, "command": cmd_tpl.format(loopctl=loopctl_path)}]}
        if matcher is not None:
            entry["matcher"] = matcher
        updated_list, did_change = _upsert_claude_hook_rule(
            list(hooks.get(event_name) or []), matcher=matcher, desired_entry=entry, owned_predicate=pred
        )
        hooks[event_name] = updated_list
        changed = changed or did_change

    if not changed:
        return {"path": str(settings_path), "status": "already_ok"}
    if dry_run:
        return {"path": str(settings_path), "status": "would_update" if existed else "would_create"}

    out: dict[str, Any] = {"path": str(settings_path), "status": "updated" if existed else "created"}
    if existed:
        out["backup"] = str(_create_backup(settings_path, move=False))
    _write_json_atomic(settings_path, {**data, "hooks": hooks})
    return out


def _configure_codex_notify(
    codex_path: Path, loopctl_path: Path, *, dry_run: bool, force_codex_notify: bool
) -> dict[str, Any]:
    existed = codex_path.exists()
    existing_toml = codex_path.read_text(encoding="utf-8") if existed else ""
    notify_argv = [
        "python3", "-B", str(loopctl_path), "hooks", "emit",
        "--harness", "codex", "--event", "notify", "--status", "idle",
    ]
    toml_res = _update_codex_toml_text(
        existing_toml, notify_argv=notify_argv, update_notify=True, force_codex_notify=force_codex_notify
    )
    step: dict[str, Any] = {"path": str(codex_path), "notify_status": toml_res["notify_status"]}
    if not toml_res["changed"]:
        step["status"] = "preserved_existing" if toml_res["notify_status"] == "preserved_existing" else "already_ok"
    elif dry_run:
        step["status"] = "would_update" if existed else "would_create"
    else:
        if existed:
            step["backup"] = str(_create_backup(codex_path, move=False))
        _write_text_atomic(codex_path, toml_res["text"])
        step["status"] = "updated" if existed else "created"
    return step


def run_setup(
    *,
    skill_root: Optional[Path] = None, dry_run: bool = False, yes: bool = False,
    skip_scan: bool = False, no_hooks: bool = False, no_symlinks: bool = False,
    no_bin: bool = False, force_codex_notify: bool = False, init_agents: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Run idempotent host onboarding setup across symlinks, CLI bin, Claude hooks, and Codex notify."""
    del yes  # Kept in public signature for CLI compatibility; setup is non-destructive and backup-first.
    root = _resolve_skill_root(skill_root)
    paths = _home_paths(root)
    steps: dict[str, Any] = {}

    if skip_scan:
        steps["scan"] = {"status": "skipped"}
    elif dry_run:
        try:
            reg = hr.load_registry(auto_scan=False)
        except hr.RegistryError:
            reg = {"members": {}}
        steps["scan"] = {"status": "would_scan", "existing_members": sorted((reg.get("members") or {}).keys())}
    else:
        scan_res = hr.scan_local_harnesses()
        steps["scan"] = {
            "status": "scanned", "config_path": scan_res["config_path"], "me": scan_res.get("me"),
            "discovered": scan_res.get("discovered", []), "repaired": scan_res.get("repaired", []),
            "members_count": len(scan_res.get("members") or {}),
        }

    if no_symlinks:
        steps["skill_symlinks"] = {"status": "skipped"}
    else:
        agents_skills_dir = paths["home"] / ".agents" / "skills"
        parent_canon = agents_skills_dir if agents_skills_dir.exists() else None
        steps["skill_symlinks"] = {
            label: _ensure_symlink(lp, root, dry_run=dry_run, parent_canonical_dir=parent_canon)
            for label, lp in paths["skill_symlinks"].items()
        }

    if no_bin:
        steps["cli_bin"] = {"status": "skipped"}
    else:
        bin_src: Path = paths["bin_source"]
        if not dry_run and bin_src.exists() and os.name == "posix":
            with contextlib.suppress(OSError):
                if not ((cur_mode := os.stat(bin_src).st_mode) & 0o111):
                    os.chmod(bin_src, cur_mode | 0o755)
        steps["cli_bin"] = _ensure_symlink(paths["cli_bin"], bin_src, dry_run=dry_run)

    if no_hooks:
        steps["claude_hooks"] = {"status": "skipped"}
        steps["codex_config"] = {"status": "skipped"}
    else:
        steps["claude_hooks"] = _configure_claude_hooks(paths["claude_settings"], paths["loopctl_script"], dry_run=dry_run)
        steps["codex_config"] = _configure_codex_notify(
            paths["codex_config"], paths["loopctl_script"], dry_run=dry_run, force_codex_notify=force_codex_notify
        )

    if init_agents:
        target_repo = Path(init_agents).expanduser().resolve()
        if dry_run:
            steps["init_agents"] = {"path": str(target_repo), "status": "would_init"}
        else:
            proc = subprocess.run(
                [sys.executable, "-B", str(paths["loopctl_script"]), "snippet", "--append", str(target_repo), "--json"],
                capture_output=True, text=True, check=False,
            )
            if proc.returncode != 0:
                steps["init_agents"] = {
                    "path": str(target_repo), "status": "error",
                    "returncode": proc.returncode, "error": (proc.stderr or proc.stdout).strip(),
                }
            else:
                try:
                    steps["init_agents"] = json.loads(proc.stdout)
                except ValueError:
                    steps["init_agents"] = {"path": str(target_repo), "status": "ok", "output": proc.stdout.strip()}

    return {"ok": True, "dry_run": bool(dry_run), "skill_root": str(root), "steps": steps}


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
        with contextlib.suppress(OSError):
            return sys.stdin.read()
        return ""
    if os.name == "posix":
        try:
            if not select.select([fd], [], [], timeout_sec)[0]:
                return ""
        except (OSError, ValueError):
            return ""
    with contextlib.suppress(OSError):
        return sys.stdin.read(65536)
    return ""


def _parse_json_object_safe(raw: str) -> dict[str, Any]:
    cleaned = (raw or "").strip()
    if cleaned:
        with contextlib.suppress(ValueError):
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                return obj
    return {}


def _resolve_main_loop_root(start_dir: Path) -> Optional[Path]:
    """Resolve main repo `.agent-loop/` root even when invoked from `.worktrees/<name>`."""
    cur = start_dir.resolve() if start_dir.exists() else start_dir
    for candidate in (cur, *cur.parents):
        if candidate.name != ".worktrees" and (loop_dir := candidate / ".agent-loop").is_dir():
            return loop_dir

    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cur), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=0.5, check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common = Path(proc.stdout.strip())
            common = common.resolve() if common.is_absolute() else (cur / common).resolve()
            loop_dir = (common.parent if common.name == ".git" else common) / ".agent-loop"
            if loop_dir.is_dir():
                return loop_dir
    return None


def _find_live_server_meta(loop_dir: Path) -> Optional[dict[str, Any]]:
    candidates: list[Path] = []
    latest_file = loop_dir / "latest_run.txt"
    if latest_file.is_file():
        with contextlib.suppress(OSError):
            if rid := latest_file.read_text(encoding="utf-8").strip():
                candidates.append(loop_dir / rid / "live-server.json")
    candidates.append(loop_dir / "live" / "live-server.json")
    for meta_path in candidates:
        meta = read_json_dict(meta_path)
        if meta.get("hook_url") and meta.get("token"):
            meta["_meta_path"] = str(meta_path)
            return meta
    return None


def _first_str(*values: Any) -> str:
    for v in values:
        if s := str(v or "").strip():
            return s
    return ""


def emit_live_hook(
    *,
    repo: str | Path = ".", harness: str = "unknown", event: str = "", status: str = "",
    session_id: str = "", job_id: str = "", tool_name: str = "",
    payload_args: Optional[list[str]] = None, stdin_text: Optional[str] = None, timeout_sec: float = 1.0,
) -> dict[str, Any]:
    """Emit a live telemetry hook event to the active LiveServer; degrades fast (<50ms) when absent."""
    stdin_obj = _parse_json_object_safe(_read_non_tty_stdin_fast() if stdin_text is None else stdin_text)
    arg_obj = next((p for a in (payload_args or []) if (p := _parse_json_object_safe(a))), {})
    merged = {**stdin_obj, **arg_obj}

    eff_cwd = _first_str(merged.get("cwd"))
    eff_status = _first_str(status, merged.get("status"))
    repo_str = str(repo or ".")
    search_dirs: list[Path] = []
    if repo_str not in ("", "."):
        search_dirs.append(Path(repo_str).expanduser())
    if eff_cwd and (cwd_path := Path(eff_cwd).expanduser()).exists():
        search_dirs.append(cwd_path)
    if repo_str in ("", "."):
        search_dirs.append(Path("."))

    loop_dir = next((ld for sd in search_dirs if (ld := _resolve_main_loop_root(sd)) is not None), None)
    if loop_dir is None:
        return {"ok": True, "emitted": False, "reason": "no_loop_root"}
    meta = _find_live_server_meta(loop_dir)
    if meta is None:
        return {"ok": True, "emitted": False, "reason": "no_live_server"}

    hook_url, token = str(meta["hook_url"]), str(meta["token"])
    payload: dict[str, Any] = {
        "harness": (harness or "unknown").strip(),
        "event_type": _first_str(event, merged.get("hook_event_name"), merged.get("event_type"), merged.get("type"), "activity"),
        "session_id": _first_str(session_id, merged.get("session_id"), merged.get("thread-id"), merged.get("thread_id")),
        "job_id": _first_str(job_id, merged.get("job_id")),
        "tool_name": _first_str(tool_name, merged.get("tool_name")),
        "message": _first_str(merged.get("message"), merged.get("last-assistant-message"))[:400],
        "cwd": eff_cwd or str(search_dirs[0].resolve()),
    }
    if eff_status:
        payload["status"] = eff_status

    req = urllib.request.Request(
        hook_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return {"ok": True, "emitted": True, "status_code": resp.status, "hook_url": hook_url, "payload": payload}
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError) as exc:
        return {"ok": True, "emitted": False, "reason": f"unreachable: {exc}", "hook_url": hook_url}


# ---------- Standalone CLI Entrypoint ----------


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="harness-loop host setup wizard")
    sub = parser.add_subparsers(dest="subcmd")

    sub.add_parser("inspect", help="Read-only inspection of host setup").add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Run idempotent onboarding setup")
    for flag in ("--dry-run", "--skip-scan", "--no-hooks", "--no-symlinks", "--no-bin", "--force-codex-notify", "--json"):
        p_run.add_argument(flag, action="store_true")
    p_run.add_argument("--yes", "--non-interactive", action="store_true")
    p_run.add_argument("--init-agents", default="")

    p_emit = sub.add_parser("emit", help="Emit live telemetry hook event")
    p_emit.add_argument("--repo", default=".")
    p_emit.add_argument("--harness", default="unknown")
    for flag in ("--event", "--status", "--session-id", "--job-id", "--tool-name"):
        p_emit.add_argument(flag, default="")
    p_emit.add_argument("payload_args", nargs="*")
    p_emit.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.subcmd == "inspect":
        emit_json(inspect_host_setup())
        return 0
    if args.subcmd == "emit":
        res = emit_live_hook(
            repo=args.repo, harness=args.harness, event=args.event, status=args.status,
            session_id=args.session_id, job_id=args.job_id, tool_name=args.tool_name,
            payload_args=args.payload_args,
        )
        if args.json:
            emit_json(res)
        return 0
    emit_json(run_setup(
        dry_run=bool(getattr(args, "dry_run", False)),
        yes=bool(getattr(args, "yes", False)),
        skip_scan=bool(getattr(args, "skip_scan", False)),
        no_hooks=bool(getattr(args, "no_hooks", False)),
        no_symlinks=bool(getattr(args, "no_symlinks", False)),
        no_bin=bool(getattr(args, "no_bin", False)),
        force_codex_notify=bool(getattr(args, "force_codex_notify", False)),
        init_agents=getattr(args, "init_agents", "") or None,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
