#!/usr/bin/env python3
"""Shared stdlib primitives for harness-loop scripts (Python 3.9+, zero deps)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(
    path: Path,
    text: str,
    *,
    mode: Optional[int] = None,
    fsync: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), mode)
            fh.write(text)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        if mode is not None and not hasattr(os, "fchmod"):
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def write_json_atomic(path: Path, data: Any, *, mode: Optional[int] = None, fsync: bool = True) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=mode, fsync=fsync)


def read_json_dict_checked(path: Path, *, strict_utf8: bool = True) -> tuple[str, dict[str, Any]]:
    """Tri-state JSON dict reader: ('ABSENT', {}), ('OK', dict), or ('UNREADABLE', {}).

    Uses strict UTF-8 decoding by default so read-modify-write paths never silently rewrite corrupt files.
    Pass `strict_utf8=False` only for read-only identity probes that tolerate bad bytes in non-identity strings.
    """
    try:
        text = path.read_text(encoding="utf-8") if strict_utf8 else path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return "ABSENT", {}
    except (OSError, UnicodeDecodeError):
        return "UNREADABLE", {}
    try:
        raw = json.loads(text)
    except ValueError:
        return "UNREADABLE", {}
    return ("OK", raw) if isinstance(raw, dict) else ("UNREADABLE", {})


def read_json_dict(path: Path, *, strict_utf8: bool = True) -> dict[str, Any]:
    status, data = read_json_dict_checked(path, strict_utf8=strict_utf8)
    return data if status == "OK" else {}


_MAX_POSIX_PID = 2**31 - 1


def parse_nonneg_pid_field(raw: Any) -> tuple[bool, int]:
    """Strictly parse a non-negative POSIX PID/PGID field (rejects bool/float/list/dict/negative/overflow)."""
    if raw is None or raw == "":
        return True, 0
    if isinstance(raw, bool):
        return False, 0
    if isinstance(raw, int):
        return (True, raw) if 0 <= raw <= _MAX_POSIX_PID else (False, 0)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return True, 0
        try:
            val = int(s)
            return (True, val) if 0 <= val <= _MAX_POSIX_PID else (False, 0)
        except ValueError:
            return False, 0
    return False, 0


def read_pid_file_checked(
    path: Path,
    *,
    expected_spawn_token: str = "",
    expected_job_id: str = "",
    expected_wrapper_pid: int = 0,
    require_identity: bool = False,
) -> tuple[str, dict[str, Any]]:
    """All-or-nothing tri-state validated pid_file reader: ('ABSENT', {}), ('OK', normalized), or ('UNREADABLE', {}).

    Rejects foreign pid_files when expected_spawn_token, expected_job_id, or expected_wrapper_pid conflicts.
    When `require_identity=True` (startup polling), requires expected wrapper_pid and spawn_token to be present and match.
    """
    st, raw = read_json_dict_checked(path, strict_utf8=False)
    if st != "OK":
        return st, {}
    ok_cp, cp = parse_nonneg_pid_field(raw.get("child_pid"))
    ok_cg, cg = parse_nonneg_pid_field(raw.get("child_pgid"))
    ok_wp, wp = parse_nonneg_pid_field(raw.get("wrapper_pid"))
    ok_strs = all(
        raw.get(k) is None or isinstance(raw.get(k), str)
        for k in ("wrapper_lstart", "child_lstart", "spawn_token", "job_id")
    )
    if not (ok_cp and ok_cg and ok_wp and ok_strs):
        return "UNREADABLE", {}
    if expected_wrapper_pid > 0:
        if require_identity and wp != expected_wrapper_pid:
            return "UNREADABLE", {}
        if wp > 0 and wp != expected_wrapper_pid:
            return "UNREADABLE", {}
    exp_tok = expected_spawn_token.strip()
    pf_tok = str(raw.get("spawn_token") or "").strip()
    if exp_tok:
        if require_identity and pf_tok != exp_tok:
            return "UNREADABLE", {}
        if pf_tok and pf_tok != exp_tok:
            return "UNREADABLE", {}
    exp_jid = expected_job_id.strip()
    pf_jid = str(raw.get("job_id") or "").strip()
    if exp_jid and pf_jid and pf_jid != exp_jid:
        return "UNREADABLE", {}
    return "OK", {**raw, "child_pid": cp, "child_pgid": cg, "wrapper_pid": wp}


def parse_str_list(raw: Any, *, sep_re: str = r",") -> list[str]:
    if isinstance(raw, str):
        return [s.strip() for s in re.split(sep_re, raw) if s.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(s).strip() for s in raw if str(s).strip()]
    return []


def emit_json(payload: Any, *, stderr: bool = False, indent: Optional[int] = 2) -> None:
    print(
        json.dumps(payload, ensure_ascii=False, indent=indent),
        file=sys.stderr if stderr else sys.stdout,
    )


def run_git(
    repo: Path,
    args: list[str],
    *,
    timeout: int = 15,
    strip: bool = False,
    quotepath: bool = False,
) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    cmd = ["git"] + (["-c", "core.quotepath=false"] if quotepath else []) + list(args)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        out = proc.stdout.strip() if strip else proc.stdout
        err = proc.stderr.strip() if strip else proc.stderr
        return proc.returncode, out, err
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
