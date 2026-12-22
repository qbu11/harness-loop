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
from typing import Any, Iterator, Optional, TextIO

try:
    import termios
    import tty
except ImportError:  # Windows / minimal builds
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

from _common import emit_json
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


def _read_tty_key(in_stream: TextIO) -> str:
    import select

    fd = in_stream.fileno()

    def _getc(timeout: Optional[float] = None) -> str:
        if timeout is not None and not select.select([fd], [], [], timeout)[0]:
            return ""
        return os.read(fd, 1).decode("utf-8", errors="ignore")

    ch = _getc()
    if ch != "\x1b":
        return ch
    if _getc(0.05) == "[":
        ch3 = _getc(0.05)
        if ch3:
            return f"\x1b[{ch3}"
    return "\x1b"


class _PromptIO:
    def __init__(self, in_stream: TextIO, out_stream: TextIO, plain: bool) -> None:
        self.inp = in_stream
        self.out = out_stream
        self.plain = plain

    def can_use_tty(self) -> bool:
        if self.plain or os.name != "posix" or termios is None or tty is None:
            return False
        try:
            return bool(self.inp.isatty() and self.out.isatty())
        except (OSError, ValueError):
            return False

    def _tty_select_one(self, title: str, options: list[dict[str, str]], default_idx: int = 0) -> Optional[int]:
        fd = self.inp.fileno()
        old_attrs = termios.tcgetattr(fd)
        idx = max(0, min(default_idx, len(options) - 1))

        def _render(first: bool) -> None:
            if not first:
                self.out.write(f"\x1b[{len(options) + 2}A")
            self.out.write(f"\r\x1b[K{title}\n")
            for i, opt in enumerate(options):
                ptr, hi, lo = (">", "\x1b[7m", "\x1b[0m") if i == idx else (" ", "", "")
                self.out.write(f"\r\x1b[K {ptr} {hi}[{i + 1}] {opt['label']}{lo}\n")
            self.out.write("\r\x1b[K  (↑/↓ 选择, Enter 确认, q 取消)\n")
            self.out.flush()

        try:
            tty.setcbreak(fd)
            _render(True)
            while True:
                key = _read_tty_key(self.inp)
                if key in ("\r", "\n"):
                    return idx
                if key in ("q", "Q", "\x03", "\x1b"):
                    return None
                if key in ("\x1b[A", "k", "K"):
                    idx = (idx - 1) % len(options)
                    _render(False)
                elif key in ("\x1b[B", "j", "J"):
                    idx = (idx + 1) % len(options)
                    _render(False)
                elif key.isdigit() and 1 <= int(key) <= len(options):
                    return int(key) - 1
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)

    def _plain_select(
        self, title: str, options: list[dict[str, str]], default_idx: int = 0, multi: bool = False,
    ) -> Optional[list[int]]:
        self.out.write(f"\n{title}\n")
        for i, opt in enumerate(options):
            self.out.write(f" {'*' if i == default_idx else ' '}[{i + 1}] {opt['label']}\n")
        hint = "序号或名称 (逗号分隔可多选, 默认 1, q 取消)" if multi else "序号或名称 (默认 1, q 取消)"
        self.out.write(f"选择 {hint}: ")
        self.out.flush()

        raw_line = self.inp.readline()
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
            idx = int(tok) - 1 if tok.isdigit() and 1 <= int(tok) <= len(options) else id_map.get(tok.lower())
            if idx is None:
                self.out.write(f"无效选择: {tok!r}\n")
                self.out.flush()
                return None
            if idx not in chosen:
                chosen.append(idx)
        return chosen or None

    def select_one(self, title: str, options: list[dict[str, str]], default_idx: int = 0) -> Optional[dict[str, str]]:
        if not options:
            return None
        if self.can_use_tty():
            idx = self._tty_select_one(title, options, default_idx)
            return options[idx] if idx is not None else None
        chosen = self._plain_select(title, options, default_idx, multi=False)
        return options[chosen[0]] if chosen else None

    def select_targets(self, title: str, options: list[dict[str, str]], multi: bool) -> Optional[list[dict[str, str]]]:
        if not options:
            return None
        if not multi or self.can_use_tty():
            one = self.select_one(title, options)
            return [one] if one is not None else None
        chosen = self._plain_select(title, options, 0, multi=True)
        return [options[i] for i in chosen] if chosen else None

    def text(self, label: str, *, allow_empty: bool = False) -> Optional[str]:
        self.out.write(f"{label}: ")
        self.out.flush()
        raw = self.inp.readline()
        if raw == "":
            return "" if allow_empty else None
        val = raw.strip()
        return val if (val or allow_empty) else None

    def yes_no(self, label: str, *, default: bool = False) -> bool:
        self.out.write(f"{label} {'[Y/n]' if default else '[y/N]'}: ")
        self.out.flush()
        ans = self.inp.readline().strip().lower()
        return default if not ans else ans in ("y", "yes", "1", "true")


def _cancelled(action: str, reason: str = "cancelled") -> dict[str, Any]:
    return {"ok": False, "action": action, "cancelled": True, "reason": reason}


def _no_active_run(action: str, repo_path: Path, detail: str, hint: str) -> dict[str, Any]:
    return {
        "ok": False, "action": action, "reason": "no_active_run", "detail": detail,
        "message": f"未找到活跃运行目录 ({repo_path / '.agent-loop'}); {hint}",
    }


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


def _iter_jsonl_dicts(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def _is_consult_job(job: dict[str, Any]) -> bool:
    return (
        str(job.get("mode") or "write").strip().lower() == "consult"
        or str(job.get("sandbox") or "").strip().lower() == "read-only"
        or str(job.get("job_id") or "").startswith("consult-")
    )


def _collect_consult_session_ids(repo: Path, run_dir: Path, manifest: dict[str, Any]) -> set[str]:
    """Collect all read-only consult session IDs across run manifest, events, and provenance logs."""
    consult_sids: set[str] = set()
    loop_root = repo / ".agent-loop"

    def _scan_dir(rd: Path, mf: Optional[dict[str, Any]]) -> None:
        if isinstance(mf, dict):
            for j in mf.get("jobs") or []:
                if isinstance(j, dict) and _is_consult_job(j) and not j.get("reused_write_session"):
                    sid = str(j.get("session_id") or "").strip()
                    if sid:
                        consult_sids.add(sid)
        for ev in _iter_jsonl_dicts(rd / "events.jsonl"):
            if ev.get("event") not in ("cross_consult", "cross_feedback"):
                continue
            extra = ev.get("extra") if isinstance(ev.get("extra"), dict) else {}
            if ev.get("reused_write_session") or extra.get("reused_write_session"):
                continue
            sid = str(ev.get("session_id") or extra.get("session_id") or "").strip()
            if sid:
                consult_sids.add(sid)

    _scan_dir(run_dir, manifest)

    if loop_root.is_dir():
        try:
            for prov in loop_root.rglob(CONSULT_PROVENANCE_FILE):
                for obj in _iter_jsonl_dicts(prov):
                    sid = str(obj.get("session_id") or "").strip()
                    if sid:
                        consult_sids.add(sid)
            cur_res = run_dir.resolve()
            for mf_path in loop_root.rglob("manifest.json"):
                if mf_path.parent.resolve() == cur_res:
                    continue
                try:
                    sib_m = json.loads(mf_path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, ValueError):
                    sib_m = None
                _scan_dir(mf_path.parent, sib_m if isinstance(sib_m, dict) else None)
        except OSError:
            pass

    return consult_sids


def _filter_resumable_write_jobs(
    repo: Path, run_dir: Path, manifest: dict[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    """Return deduplicated resumable write jobs (newest first) and count of excluded consult jobs."""
    consult_sids = _collect_consult_session_ids(repo, run_dir, manifest)
    resumable: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    excluded_consult = 0

    for j in reversed(manifest.get("jobs") or []):
        if not isinstance(j, dict):
            continue
        mode = str(j.get("mode") or "write").strip().lower()
        sid = str(j.get("session_id") or "").strip()
        if _is_consult_job(j) or (sid and sid in consult_sids):
            excluded_consult += 1
            continue
        harness = str(j.get("harness") or "").strip()
        if mode != "write" or not sid or not harness:
            continue
        key = (harness, sid)
        if key not in seen_keys:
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
    members = sorted((reg.get("members") or {}).keys()) or ["codex", "claude", "agy"]
    return reg, members


def _loopctl_cmd(argv: list[str]) -> list[str]:
    return [sys.executable, "-B", str(LOOPCTL_PATH), *argv]


def _run_loopctl(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(_loopctl_cmd(argv), capture_output=True, text=True, check=False)


def _handle_cast(repo_path: Path, io: _PromptIO, *, task: str, dry_run: bool) -> dict[str, Any]:
    scenes = sh.list_scenes()
    scene_opts = [
        {"id": sc["id"], "label": f"{sc['id']:<8} ({'写' if sc['write'] else '只读'}) {sc['name']} - {sc.get('gist') or ''}"}
        for sc in scenes
    ]
    picked_scene = io.select_one("选择场景 (Scene):", scene_opts)
    if picked_scene is None:
        return _cancelled("cast")
    scene = next(sc for sc in scenes if sc["id"] == picked_scene["id"])

    reg, fallback = _load_available_members(dry_run=dry_run)
    ordered = (sh.member_order_for_scene(reg, scene, hr.detect_host_member(reg)) or fallback) if reg.get("members") else fallback
    picked_targets = io.select_targets("选择目标 Harness:", [{"id": m, "label": m} for m in ordered], multi=not scene["write"])
    if not picked_targets:
        return _cancelled("cast")
    targets = [t["id"] for t in picked_targets]

    task_text = task.strip() or io.text("输入任务内容 (task)", allow_empty=False)
    if not task_text:
        return _cancelled("cast", "empty_task")

    cli_preview = _loopctl_cmd(["cast", scene["id"], "--repo", str(repo_path), "--to", ",".join(targets), "--task", task_text, "--json"])
    if dry_run:
        return {
            "ok": True, "dry_run": True, "action": "cast", "scene": scene["id"],
            "to_members": targets, "folder": str(repo_path), "task": task_text, "command": cli_preview,
        }
    res = sh.run_cast(scene["id"], repo_path, task_text, to_members=targets)
    return {"ok": bool(res.get("ok")), "action": "cast", "scene": scene["id"], "to_members": targets, "result": res}


def _handle_resume(
    repo_path: Path, io: _PromptIO, *, run_id: Optional[str], task: str, dry_run: bool,
) -> dict[str, Any]:
    run_dir, manifest, status_reason = _resolve_active_run_ro(repo_path, run_id)
    if run_dir is None or manifest is None:
        return _no_active_run("resume", repo_path, status_reason, "请先运行 `harness-loop init` 或 `cast`。")

    resumable, excluded_consult = _filter_resumable_write_jobs(repo_path, run_dir, manifest)
    if not resumable:
        return {
            "ok": False, "action": "resume", "reason": "no_resumable_sessions",
            "excluded_consult_count": excluded_consult,
            "message": "当前运行中没有可续接的写会话（只读 consult 会话已自动排除）。",
        }

    job_opts = [
        {
            "id": str(j.get("job_id") or j.get("session_id")),
            "label": f"{j.get('job_id', '-')} | harness={j.get('harness')} | sid={str(j.get('session_id') or '')[:16]} | status={j.get('status', '-')}",
        }
        for j in resumable
    ]
    picked_opt = io.select_one("选择要续接的可写会话:", job_opts)
    if picked_opt is None:
        return _cancelled("resume")
    job = next(j for j in resumable if str(j.get("job_id") or j.get("session_id")) == picked_opt["id"])

    reply_prompt = task.strip() or io.text("输入续接回复内容 (prompt)", allow_empty=False)
    if not reply_prompt:
        return _cancelled("resume", "empty_prompt")

    argv = [
        "delegate", "--repo", str(repo_path), "--from", "claude", "--to", str(job["harness"]),
        "--session-id", str(job["session_id"]), "--prompt", reply_prompt, "--json",
    ]
    if run_id:
        argv.extend(["--run-id", run_id])
    j_workdir = str(job.get("workdir") or "").strip()
    if j_workdir and Path(j_workdir).is_dir():
        argv.extend(["--workdir", j_workdir])

    base_info = {
        "action": "resume", "job_id": job.get("job_id", ""), "harness": job["harness"],
        "session_id": job["session_id"], "excluded_consult_count": excluded_consult,
    }
    if dry_run:
        return {
            "ok": True, "dry_run": True, "run_id": manifest.get("run_id", run_dir.name),
            **base_info, "prompt": reply_prompt, "command": _loopctl_cmd(argv),
        }

    proc = _run_loopctl(argv)
    try:
        parsed: Any = json.loads(proc.stdout) if proc.stdout.strip() else None
    except ValueError:
        parsed = None
    return {
        "ok": proc.returncode == 0, "returncode": proc.returncode, **base_info,
        "result": parsed if parsed is not None else proc.stdout.strip(), "stderr": proc.stderr.strip(),
    }


def _handle_handoff(
    repo_path: Path, io: _PromptIO, *, run_id: Optional[str], task: str, dry_run: bool,
) -> dict[str, Any]:
    run_dir, manifest, status_reason = _resolve_active_run_ro(repo_path, run_id)
    if run_dir is None or manifest is None:
        return _no_active_run("handoff", repo_path, status_reason, "请先运行 `harness-loop init`。")

    jobs = manifest.get("jobs") or []
    from_job_id = ""
    if jobs:
        job_opts = [{"id": "__latest__", "label": f"latest ({jobs[-1].get('job_id', '-')})"}] + [
            {"id": str(j["job_id"]), "label": f"{j['job_id']} | harness={j.get('harness', '-')} | status={j.get('status', '-')}"}
            for j in reversed(jobs) if isinstance(j, dict) and j.get("job_id")
        ]
        picked_src = io.select_one("选择交接来源作业:", job_opts)
        if picked_src is None:
            return _cancelled("handoff")
        from_job_id = "" if picked_src["id"] == "__latest__" else picked_src["id"]

    _, members = _load_available_members(dry_run=dry_run)
    picked_target = io.select_one("选择接收交接的 Harness:", [{"id": m, "label": m} for m in members])
    if picked_target is None:
        return _cancelled("handoff")
    to_harness = picked_target["id"]

    instruction = task.strip() or (io.text("输入交接指令 (留空使用默认续接指令)", allow_empty=True) or "")
    should_dispatch = False if dry_run else io.yes_no(f"生成交接包后是否立即派发给 {to_harness}?", default=False)

    if dry_run:
        return {
            "ok": True, "dry_run": True, "action": "handoff", "run_id": manifest.get("run_id", run_dir.name),
            "from_job_id": from_job_id, "to_harness": to_harness, "instruction": instruction, "dispatch": should_dispatch,
        }

    handoff_res = sh.build_portable_handoff(
        repo_path, run_dir, manifest, to_harness=to_harness, from_job_id=from_job_id,
        instruction=instruction, open_findings=wb.list_open_findings(run_dir),
    )
    out: dict[str, Any] = {
        "ok": True, "action": "handoff", "from_job_id": from_job_id,
        "to_harness": to_harness, "handoff": handoff_res, "dispatched": False,
    }
    if should_dispatch:
        argv = [
            "delegate", "--repo", str(repo_path), "--from", "claude", "--to", to_harness,
            "--prompt-file", str(handoff_res["handoff_file"]), "--json",
        ] + (["--run-id", run_id] if run_id else [])
        proc = _run_loopctl(argv)
        out.update(
            dispatched=proc.returncode == 0, dispatch_returncode=proc.returncode,
            dispatch_stdout=proc.stdout.strip(), dispatch_stderr=proc.stderr.strip(),
        )
        if proc.returncode != 0:
            out["ok"] = False
    return out


def _handle_ui(repo_path: Path, *, run_id: Optional[str], dry_run: bool) -> dict[str, Any]:
    full_cmd = _loopctl_cmd(["ui", "--repo", str(repo_path)] + (["--run-id", run_id] if run_id else []))
    if dry_run:
        return {"ok": True, "dry_run": True, "action": "ui", "repo": str(repo_path), "command": full_cmd}
    proc = subprocess.run(full_cmd, check=False)
    return {"ok": proc.returncode == 0, "action": "ui", "returncode": proc.returncode, "command": full_cmd}


def run_picker(
    *, repo: str | Path = ".", run_id: Optional[str] = None, action: str = "", task: str = "",
    plain: bool = False, dry_run: bool = False, as_json: bool = False,
    stdin: Optional[TextIO] = None, stdout: Optional[TextIO] = None,
) -> dict[str, Any]:
    """Interactive terminal picker guiding users through `cast`, `resume`, `handoff`, and `ui`."""
    io = _PromptIO(
        stdin if stdin is not None else sys.stdin,
        stdout if stdout is not None else (sys.stderr if as_json else sys.stdout),
        plain,
    )
    repo_path = Path(repo).expanduser().resolve()

    chosen_action = (action or "").strip().lower()
    if not chosen_action:
        picked = io.select_one("选择 harness-loop 操作:", ACTIONS)
        if picked is None:
            return {"ok": False, "cancelled": True, "reason": "cancelled"}
        chosen_action = picked["id"]

    if chosen_action == "cast":
        return _handle_cast(repo_path, io, task=task, dry_run=dry_run)
    if chosen_action == "resume":
        return _handle_resume(repo_path, io, run_id=run_id, task=task, dry_run=dry_run)
    if chosen_action == "handoff":
        return _handle_handoff(repo_path, io, run_id=run_id, task=task, dry_run=dry_run)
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
        repo=args.repo, run_id=args.run_id, action=args.action, task=args.task,
        plain=bool(args.plain), dry_run=bool(args.dry_run), as_json=bool(args.json),
    )
    if args.json or not res.get("message"):
        emit_json(res)
    else:
        print(res["message"])
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
