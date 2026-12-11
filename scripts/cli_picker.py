#!/usr/bin/env python3
"""Pure-stdlib interactive terminal picker for harness-loop (`cast`, `resume`, `handoff`, `ui`).

Supports TTY arrow-key navigation (`termios`/`tty`) plus `--plain` / piped stdin numeric
fallback. Never performs top-level `import loopctl` (dispatches via `subprocess.run`).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, TextIO

try:
    import termios
    import tty
except ImportError:  # Windows / minimal builds
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

import harness_registry as hr
import scenes_handoff as sh
import workflow_board as wb


LOOPCTL_PATH = Path(__file__).resolve().parent / "loopctl.py"
CONSULT_PROVENANCE_FILE = ".consult-sessions.jsonl"
ACTIONS: list[dict[str, str]] = [
    {"id": "cast", "label": "cast    - 场景派单 (plan / check / work / review / ask)"},
    {"id": "resume", "label": "resume  - 续接已有可写会话 (自动排除只读 consult)"},
    {"id": "handoff", "label": "handoff - 跨 Harness 便携交接"},
    {"id": "ui", "label": "ui      - 启动实时控制台 (Web Workbench)"},
]


def _can_use_tty(in_stream: TextIO, out_stream: TextIO, plain: bool) -> bool:
    if plain or os.name != "posix" or termios is None or tty is None:
        return False
    try:
        return bool(in_stream.isatty() and out_stream.isatty())
    except (OSError, ValueError):
        return False


def _read_tty_key(in_stream: TextIO) -> str:
    fd = in_stream.fileno()
    ch = os.read(fd, 1).decode("utf-8", errors="ignore")
    if ch == "\x1b":
        # Read potential CSI escape sequence without blocking indefinitely
        import select

        readable, _, _ = select.select([fd], [], [], 0.05)
        if readable:
            ch2 = os.read(fd, 1).decode("utf-8", errors="ignore")
            if ch2 == "[":
                readable2, _, _ = select.select([fd], [], [], 0.05)
                if readable2:
                    ch3 = os.read(fd, 1).decode("utf-8", errors="ignore")
                    return f"\x1b[{ch3}"
        return "\x1b"
    return ch


def _tty_select_one(
    title: str,
    options: list[dict[str, str]],
    *,
    in_stream: TextIO,
    out_stream: TextIO,
    default_idx: int = 0,
) -> Optional[int]:
    fd = in_stream.fileno()
    old_attrs = termios.tcgetattr(fd)
    idx = max(0, min(default_idx, len(options) - 1))

    def _render(first: bool) -> None:
        if not first:
            out_stream.write(f"\x1b[{len(options) + 2}A")
        out_stream.write(f"\r\x1b[K{title}\n")
        for i, opt in enumerate(options):
            pointer = ">" if i == idx else " "
            hl_start = "\x1b[7m" if i == idx else ""
            hl_end = "\x1b[0m" if i == idx else ""
            out_stream.write(f"\r\x1b[K {pointer} {hl_start}[{i + 1}] {opt['label']}{hl_end}\n")
        out_stream.write("\r\x1b[K  (↑/↓ 选择, Enter 确认, q 取消)\n")
        out_stream.flush()

    try:
        tty.setcbreak(fd)
        _render(first=True)
        while True:
            key = _read_tty_key(in_stream)
            if key in ("\r", "\n"):
                return idx
            if key in ("q", "Q", "\x03", "\x1b"):
                return None
            if key in ("\x1b[A", "k", "K"):
                idx = (idx - 1) % len(options)
                _render(first=False)
            elif key in ("\x1b[B", "j", "J"):
                idx = (idx + 1) % len(options)
                _render(first=False)
            elif key.isdigit():
                num = int(key)
                if 1 <= num <= len(options):
                    return num - 1
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


def _plain_select(
    title: str,
    options: list[dict[str, str]],
    *,
    in_stream: TextIO,
    out_stream: TextIO,
    default_idx: int = 0,
    multi: bool = False,
) -> Optional[list[int]]:
    out_stream.write(f"\n{title}\n")
    for i, opt in enumerate(options):
        marker = "*" if i == default_idx else " "
        out_stream.write(f" {marker}[{i + 1}] {opt['label']}\n")
    hint = "序号或名称 (逗号分隔可多选, 默认 1, q 取消)" if multi else "序号或名称 (默认 1, q 取消)"
    out_stream.write(f"选择 {hint}: ")
    out_stream.flush()

    raw_line = in_stream.readline()
    if raw_line == "":
        return None
    cleaned = raw_line.strip()
    if not cleaned:
        return [default_idx]
    if cleaned.lower() in ("q", "quit", "cancel", "exit"):
        return None

    id_map = {opt["id"].lower(): i for i, opt in enumerate(options)}
    tokens = [t.strip() for t in cleaned.split(",") if t.strip()] if multi else [cleaned]
    chosen: list[int] = []
    for tok in tokens:
        if tok.isdigit():
            num = int(tok)
            if 1 <= num <= len(options):
                idx = num - 1
                if idx not in chosen:
                    chosen.append(idx)
                continue
        if tok.lower() in id_map:
            idx = id_map[tok.lower()]
            if idx not in chosen:
                chosen.append(idx)
            continue
        out_stream.write(f"无效选择: {tok!r}\n")
        out_stream.flush()
        return None
    return chosen or None


def _prompt_select_one(
    title: str,
    options: list[dict[str, str]],
    *,
    in_stream: TextIO,
    out_stream: TextIO,
    plain: bool,
    default_idx: int = 0,
) -> Optional[dict[str, str]]:
    if not options:
        return None
    if _can_use_tty(in_stream, out_stream, plain):
        chosen_idx = _tty_select_one(
            title, options, in_stream=in_stream, out_stream=out_stream, default_idx=default_idx
        )
        return options[chosen_idx] if chosen_idx is not None else None
    chosen = _plain_select(
        title, options, in_stream=in_stream, out_stream=out_stream, default_idx=default_idx, multi=False
    )
    if not chosen:
        return None
    return options[chosen[0]]


def _prompt_select_targets(
    title: str,
    options: list[dict[str, str]],
    *,
    in_stream: TextIO,
    out_stream: TextIO,
    plain: bool,
    multi: bool,
) -> Optional[list[dict[str, str]]]:
    if not options:
        return None
    if not multi or _can_use_tty(in_stream, out_stream, plain):
        one = _prompt_select_one(title, options, in_stream=in_stream, out_stream=out_stream, plain=plain)
        return [one] if one is not None else None
    chosen = _plain_select(
        title, options, in_stream=in_stream, out_stream=out_stream, default_idx=0, multi=True
    )
    if not chosen:
        return None
    return [options[i] for i in chosen]


def _prompt_text(
    prompt_label: str,
    *,
    in_stream: TextIO,
    out_stream: TextIO,
    allow_empty: bool = False,
) -> Optional[str]:
    out_stream.write(f"{prompt_label}: ")
    out_stream.flush()
    raw = in_stream.readline()
    if raw == "":
        return "" if allow_empty else None
    val = raw.strip()
    if not val and not allow_empty:
        return None
    return val


def _prompt_yes_no(
    prompt_label: str,
    *,
    in_stream: TextIO,
    out_stream: TextIO,
    default: bool = False,
) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    out_stream.write(f"{prompt_label} {suffix}: ")
    out_stream.flush()
    raw = in_stream.readline()
    if raw == "":
        return default
    ans = raw.strip().lower()
    if not ans:
        return default
    return ans in ("y", "yes", "1", "true")


def _resolve_active_run_ro(repo: Path, run_id: Optional[str]) -> tuple[Optional[Path], Optional[dict[str, Any]], str]:
    """Read-only active run lookup that degrades gracefully when latest_run.txt is absent."""
    loop_root = repo / ".agent-loop"
    if not loop_root.is_dir():
        return None, None, "no_loop_root"
    rid = (run_id or "").strip()
    if not rid:
        latest = loop_root / "latest_run.txt"
        if not latest.is_file():
            return None, None, "missing_latest_run"
        try:
            rid = latest.read_text(encoding="utf-8").strip()
        except OSError:
            return None, None, "unreadable_latest_run"
        if not rid:
            return None, None, "empty_latest_run"

    run_dir = loop_root / rid
    manifest_file = run_dir / "manifest.json"
    if not manifest_file.is_file():
        return None, None, f"missing_manifest:{rid}"
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None, f"invalid_manifest:{rid}"
    if not isinstance(manifest, dict):
        return None, None, f"invalid_manifest:{rid}"
    return run_dir, manifest, "ok"


def _collect_consult_session_ids(repo: Path, run_dir: Path, manifest: dict[str, Any]) -> set[str]:
    """Collect all read-only consult session IDs across run manifest, events, and provenance logs."""
    consult_sids: set[str] = set()
    loop_root = repo / ".agent-loop"

    def _scan_manifest_and_events(rd: Path, mf: Optional[dict[str, Any]]) -> None:
        if isinstance(mf, dict):
            for j in mf.get("jobs") or []:
                if not isinstance(j, dict):
                    continue
                is_consult = (
                    str(j.get("mode") or "write").strip().lower() == "consult"
                    or str(j.get("sandbox") or "").strip().lower() == "read-only"
                    or str(j.get("job_id") or "").startswith("consult-")
                )
                if is_consult and not j.get("reused_write_session"):
                    sid = str(j.get("session_id") or "").strip()
                    if sid:
                        consult_sids.add(sid)
        ev_file = rd / "events.jsonl"
        if ev_file.is_file():
            try:
                for line in ev_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict) or ev.get("event") not in ("cross_consult", "cross_feedback"):
                        continue
                    if ev.get("reused_write_session") or (ev.get("extra") or {}).get("reused_write_session"):
                        continue
                    sid = str(ev.get("session_id") or (ev.get("extra") or {}).get("session_id") or "").strip()
                    if sid:
                        consult_sids.add(sid)
            except OSError:
                pass

    _scan_manifest_and_events(run_dir, manifest)

    if loop_root.is_dir():
        try:
            for prov in loop_root.rglob(CONSULT_PROVENANCE_FILE):
                try:
                    for line in prov.read_text(encoding="utf-8", errors="replace").splitlines():
                        s = line.strip()
                        if not s:
                            continue
                        try:
                            obj = json.loads(s)
                            if isinstance(obj, dict) and str(obj.get("session_id") or "").strip():
                                consult_sids.add(str(obj["session_id"]).strip())
                        except ValueError:
                            continue
                except OSError:
                    continue
            cur_res = run_dir.resolve()
            for mf_path in loop_root.rglob("manifest.json"):
                if mf_path.parent.resolve() == cur_res:
                    continue
                try:
                    sib_m = json.loads(mf_path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, ValueError):
                    sib_m = None
                _scan_manifest_and_events(mf_path.parent, sib_m if isinstance(sib_m, dict) else None)
        except OSError:
            pass

    return consult_sids


def _filter_resumable_write_jobs(
    repo: Path,
    run_dir: Path,
    manifest: dict[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    """Return deduplicated resumable write jobs (newest first) and count of excluded consult jobs."""
    consult_sids = _collect_consult_session_ids(repo, run_dir, manifest)
    jobs = manifest.get("jobs") or []
    resumable: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    excluded_consult = 0

    for j in reversed(jobs):
        if not isinstance(j, dict):
            continue
        jid = str(j.get("job_id") or "").strip()
        mode = str(j.get("mode") or "write").strip().lower()
        sandbox = str(j.get("sandbox") or "").strip().lower()
        sid = str(j.get("session_id") or "").strip()

        if mode == "consult" or sandbox == "read-only" or jid.startswith("consult-") or (sid and sid in consult_sids):
            excluded_consult += 1
            continue
        if mode != "write":
            continue
        if not sid:
            continue
        harness = str(j.get("harness") or "").strip()
        if not harness:
            continue
        key = (harness, sid)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        resumable.append(j)

    return resumable, excluded_consult


def _load_available_members(*, dry_run: bool) -> tuple[dict[str, Any], list[str]]:
    try:
        reg = hr.load_registry(auto_scan=False)
    except hr.RegistryError:
        reg = {"members": {}, "tested": {}, "scenes": {}}
    if not reg.get("members") and not dry_run:
        try:
            reg = hr.scan_local_harnesses()["registry"]
        except hr.RegistryError:
            pass
    members = sorted((reg.get("members") or {}).keys())
    if not members:
        members = ["codex", "claude", "agy"]
    return reg, members


def _run_loopctl(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(LOOPCTL_PATH), *argv],
        capture_output=True,
        text=True,
        check=False,
    )


def _handle_cast(
    repo_path: Path,
    *,
    task: str,
    plain: bool,
    dry_run: bool,
    in_stream: TextIO,
    out_stream: TextIO,
) -> dict[str, Any]:
    scenes = sh.list_scenes()
    scene_opts = [
        {
            "id": sc["id"],
            "label": f"{sc['id']:<8} ({'写' if sc['write'] else '只读'}) {sc['name']} - {sc.get('gist') or ''}",
        }
        for sc in scenes
    ]
    picked_scene_opt = _prompt_select_one(
        "选择场景 (Scene):", scene_opts, in_stream=in_stream, out_stream=out_stream, plain=plain
    )
    if picked_scene_opt is None:
        return {"ok": False, "action": "cast", "cancelled": True, "reason": "cancelled"}
    scene = next(sc for sc in scenes if sc["id"] == picked_scene_opt["id"])

    reg, fallback_members = _load_available_members(dry_run=dry_run)
    me = hr.detect_host_member(reg)
    if reg.get("members"):
        ordered = sh.member_order_for_scene(reg, scene, me) or fallback_members
    else:
        ordered = fallback_members

    member_opts = [{"id": m, "label": m} for m in ordered]
    picked_targets = _prompt_select_targets(
        "选择目标 Harness:",
        member_opts,
        in_stream=in_stream,
        out_stream=out_stream,
        plain=plain,
        multi=not scene["write"],
    )
    if not picked_targets:
        return {"ok": False, "action": "cast", "cancelled": True, "reason": "cancelled"}
    targets = [t["id"] for t in picked_targets]

    task_text = task.strip()
    if not task_text:
        entered = _prompt_text("输入任务内容 (task)", in_stream=in_stream, out_stream=out_stream, allow_empty=False)
        if entered is None:
            return {"ok": False, "action": "cast", "cancelled": True, "reason": "empty_task"}
        task_text = entered

    cli_preview = [
        sys.executable,
        "-B",
        str(LOOPCTL_PATH),
        "cast",
        scene["id"],
        "--repo",
        str(repo_path),
        "--to",
        ",".join(targets),
        "--task",
        task_text,
        "--json",
    ]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "cast",
            "scene": scene["id"],
            "to_members": targets,
            "folder": str(repo_path),
            "task": task_text,
            "command": cli_preview,
        }

    res = sh.run_cast(scene["id"], repo_path, task_text, to_members=targets)
    return {
        "ok": bool(res.get("ok")),
        "action": "cast",
        "scene": scene["id"],
        "to_members": targets,
        "result": res,
    }


def _handle_resume(
    repo_path: Path,
    *,
    run_id: Optional[str],
    task: str,
    plain: bool,
    dry_run: bool,
    in_stream: TextIO,
    out_stream: TextIO,
) -> dict[str, Any]:
    run_dir, manifest, status_reason = _resolve_active_run_ro(repo_path, run_id)
    if run_dir is None or manifest is None:
        return {
            "ok": False,
            "action": "resume",
            "reason": "no_active_run",
            "detail": status_reason,
            "message": f"未找到活跃运行目录 ({repo_path / '.agent-loop'}); 请先运行 `harness-loop init` 或 `cast`。",
        }

    resumable, excluded_consult = _filter_resumable_write_jobs(repo_path, run_dir, manifest)
    if not resumable:
        return {
            "ok": False,
            "action": "resume",
            "reason": "no_resumable_sessions",
            "excluded_consult_count": excluded_consult,
            "message": "当前运行中没有可续接的写会话（只读 consult 会话已自动排除）。",
        }

    job_opts = [
        {
            "id": str(j.get("job_id") or j.get("session_id")),
            "label": (
                f"{j.get('job_id', '-')} | harness={j.get('harness')} | "
                f"sid={str(j.get('session_id') or '')[:16]} | status={j.get('status', '-')}"
            ),
        }
        for j in resumable
    ]
    picked_opt = _prompt_select_one(
        "选择要续接的可写会话:", job_opts, in_stream=in_stream, out_stream=out_stream, plain=plain
    )
    if picked_opt is None:
        return {"ok": False, "action": "resume", "cancelled": True, "reason": "cancelled"}
    job = next(j for j in resumable if str(j.get("job_id") or j.get("session_id")) == picked_opt["id"])

    reply_prompt = task.strip()
    if not reply_prompt:
        entered = _prompt_text("输入续接回复内容 (prompt)", in_stream=in_stream, out_stream=out_stream, allow_empty=False)
        if entered is None:
            return {"ok": False, "action": "resume", "cancelled": True, "reason": "empty_prompt"}
        reply_prompt = entered

    argv = [
        "delegate",
        "--repo",
        str(repo_path),
        "--from",
        "agy",
        "--to",
        str(job["harness"]),
        "--session-id",
        str(job["session_id"]),
        "--prompt",
        reply_prompt,
        "--json",
    ]
    if run_id:
        argv.extend(["--run-id", run_id])
    j_workdir = str(job.get("workdir") or "").strip()
    if j_workdir and Path(j_workdir).is_dir():
        argv.extend(["--workdir", j_workdir])

    full_cmd = [sys.executable, "-B", str(LOOPCTL_PATH), *argv]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "resume",
            "run_id": manifest.get("run_id", run_dir.name),
            "job_id": job.get("job_id", ""),
            "harness": job["harness"],
            "session_id": job["session_id"],
            "excluded_consult_count": excluded_consult,
            "prompt": reply_prompt,
            "command": full_cmd,
        }

    proc = _run_loopctl(argv)
    parsed: Any = None
    try:
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else None
    except ValueError:
        parsed = None
    return {
        "ok": proc.returncode == 0,
        "action": "resume",
        "returncode": proc.returncode,
        "job_id": job.get("job_id", ""),
        "harness": job["harness"],
        "session_id": job["session_id"],
        "excluded_consult_count": excluded_consult,
        "result": parsed if parsed is not None else proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _handle_handoff(
    repo_path: Path,
    *,
    run_id: Optional[str],
    task: str,
    plain: bool,
    dry_run: bool,
    in_stream: TextIO,
    out_stream: TextIO,
) -> dict[str, Any]:
    run_dir, manifest, status_reason = _resolve_active_run_ro(repo_path, run_id)
    if run_dir is None or manifest is None:
        return {
            "ok": False,
            "action": "handoff",
            "reason": "no_active_run",
            "detail": status_reason,
            "message": f"未找到活跃运行目录 ({repo_path / '.agent-loop'}); 请先运行 `harness-loop init`。",
        }

    jobs = manifest.get("jobs") or []
    from_job_id = ""
    if jobs:
        job_opts = [{"id": "__latest__", "label": f"latest ({jobs[-1].get('job_id', '-')})"}]
        for j in reversed(jobs):
            if isinstance(j, dict) and j.get("job_id"):
                job_opts.append(
                    {
                        "id": str(j["job_id"]),
                        "label": f"{j['job_id']} | harness={j.get('harness', '-')} | status={j.get('status', '-')}",
                    }
                )
        picked_src = _prompt_select_one(
            "选择交接来源作业:", job_opts, in_stream=in_stream, out_stream=out_stream, plain=plain
        )
        if picked_src is None:
            return {"ok": False, "action": "handoff", "cancelled": True, "reason": "cancelled"}
        from_job_id = "" if picked_src["id"] == "__latest__" else picked_src["id"]

    _, members = _load_available_members(dry_run=dry_run)
    target_opts = [{"id": m, "label": m} for m in members]
    picked_target = _prompt_select_one(
        "选择接收交接的 Harness:", target_opts, in_stream=in_stream, out_stream=out_stream, plain=plain
    )
    if picked_target is None:
        return {"ok": False, "action": "handoff", "cancelled": True, "reason": "cancelled"}
    to_harness = picked_target["id"]

    instruction = task.strip()
    if not instruction:
        entered = _prompt_text(
            "输入交接指令 (留空使用默认续接指令)", in_stream=in_stream, out_stream=out_stream, allow_empty=True
        )
        instruction = entered or ""

    should_dispatch = False
    if not dry_run:
        should_dispatch = _prompt_yes_no(
            f"生成交接包后是否立即派发给 {to_harness}?",
            in_stream=in_stream,
            out_stream=out_stream,
            default=False,
        )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "handoff",
            "run_id": manifest.get("run_id", run_dir.name),
            "from_job_id": from_job_id,
            "to_harness": to_harness,
            "instruction": instruction,
            "dispatch": should_dispatch,
        }

    open_findings = wb.list_open_findings(run_dir)
    handoff_res = sh.build_portable_handoff(
        repo_path,
        run_dir,
        manifest,
        to_harness=to_harness,
        from_job_id=from_job_id,
        instruction=instruction,
        open_findings=open_findings,
    )
    out: dict[str, Any] = {
        "ok": True,
        "action": "handoff",
        "from_job_id": from_job_id,
        "to_harness": to_harness,
        "handoff": handoff_res,
        "dispatched": False,
    }
    if should_dispatch:
        argv = [
            "delegate",
            "--repo",
            str(repo_path),
            "--from",
            "agy",
            "--to",
            to_harness,
            "--prompt-file",
            str(handoff_res["handoff_file"]),
            "--json",
        ]
        if run_id:
            argv.extend(["--run-id", run_id])
        proc = _run_loopctl(argv)
        out["dispatched"] = proc.returncode == 0
        out["dispatch_returncode"] = proc.returncode
        out["dispatch_stdout"] = proc.stdout.strip()
        out["dispatch_stderr"] = proc.stderr.strip()
        if proc.returncode != 0:
            out["ok"] = False
    return out


def _handle_ui(
    repo_path: Path,
    *,
    run_id: Optional[str],
    dry_run: bool,
) -> dict[str, Any]:
    argv = ["ui", "--repo", str(repo_path)]
    if run_id:
        argv.extend(["--run-id", run_id])
    full_cmd = [sys.executable, "-B", str(LOOPCTL_PATH), *argv]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "ui",
            "repo": str(repo_path),
            "command": full_cmd,
        }
    proc = subprocess.run(full_cmd, check=False)
    return {
        "ok": proc.returncode == 0,
        "action": "ui",
        "returncode": proc.returncode,
        "command": full_cmd,
    }


def run_picker(
    *,
    repo: str | Path = ".",
    run_id: Optional[str] = None,
    action: str = "",
    task: str = "",
    plain: bool = False,
    dry_run: bool = False,
    as_json: bool = False,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
) -> dict[str, Any]:
    """Interactive terminal picker guiding users through `cast`, `resume`, `handoff`, and `ui`."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else (sys.stderr if as_json else sys.stdout)
    repo_path = Path(repo).expanduser().resolve()

    chosen_action = (action or "").strip().lower()
    if not chosen_action:
        picked = _prompt_select_one(
            "选择 harness-loop 操作:",
            ACTIONS,
            in_stream=in_stream,
            out_stream=out_stream,
            plain=plain,
        )
        if picked is None:
            return {"ok": False, "cancelled": True, "reason": "cancelled"}
        chosen_action = picked["id"]

    if chosen_action == "cast":
        return _handle_cast(
            repo_path, task=task, plain=plain, dry_run=dry_run, in_stream=in_stream, out_stream=out_stream
        )
    if chosen_action == "resume":
        return _handle_resume(
            repo_path,
            run_id=run_id,
            task=task,
            plain=plain,
            dry_run=dry_run,
            in_stream=in_stream,
            out_stream=out_stream,
        )
    if chosen_action == "handoff":
        return _handle_handoff(
            repo_path,
            run_id=run_id,
            task=task,
            plain=plain,
            dry_run=dry_run,
            in_stream=in_stream,
            out_stream=out_stream,
        )
    if chosen_action == "ui":
        return _handle_ui(repo_path, run_id=run_id, dry_run=dry_run)

    return {"ok": False, "error": f"Unknown picker action: {chosen_action!r}"}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="harness-loop interactive terminal picker")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--action", choices=("cast", "resume", "handoff", "ui"), default="")
    parser.add_argument("--task", default="")
    parser.add_argument("--plain", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    res = run_picker(
        repo=args.repo,
        run_id=args.run_id,
        action=args.action,
        task=args.task,
        plain=bool(args.plain),
        dry_run=bool(args.dry_run),
        as_json=bool(args.json),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res.get("message") or json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
