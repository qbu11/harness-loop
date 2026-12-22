#!/usr/bin/env python3
"""Thin CLI routing & integration glue connecting harness-loop v2 modules
(harness_registry, workspace_ops, scenes_handoff, workflow_board, live_server, setup_wizard, cli_picker)
into loopctl.py without bloating loopctl.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from _common import emit_json, parse_str_list, read_json_dict
import cli_picker as picker_mod
import coordinator_ops as cop_mod
import exit_policy as ep_mod
import harness_registry as hr_mod
import live_server as live_mod
import quick_job as qj_mod
import scenes_handoff as sh_mod
import setup_wizard as setup_mod
import workflow_board as wb_mod
import workspace_ops as wops_mod

LOOPCTL_PATH = Path(__file__).resolve().parent / "loopctl.py"
_REQ = object()

_FAILURE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"not logged in|unauthorized|authentication|401|403|api.?key|login", re.I), "missing_credentials"),
    (re.compile(r"\b429\b|rate.?limit|quota|too many requests|overloaded", re.I), "rate_limit_429"),
    (re.compile(r"econn|etimedout|connection reset|network|dns|502|503|504|socket", re.I), "network_error"),
    (re.compile(r"capability_boundary|permission denied|sandbox|cannot access external|manual approval required", re.I), "capability_boundary"),
)


def _print_out(data: Any, as_json: bool, text_fallback: str = "") -> None:
    emit_json(data) if (as_json or not text_fallback) else print(text_fallback)


def _classify_watch_failure(reason: str, diagnostic: Any, last_msg: Any) -> tuple[str, str]:
    blob = " ".join(
        json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v or "")
        for v in (reason, diagnostic, last_msg)
    )[:400]
    if reason in ("STALLED", "TIMEOUT"):
        return ("worker_stalled" if reason == "STALLED" else "worker_timeout"), blob
    for pattern, category in _FAILURE_RULES:
        if pattern.search(blob):
            return category, blob
    return "ci_failed", blob


def sync_watch_exit_policy(
    repo: Path, run_dir: Optional[Path], *, reason: str, harness: str, job_id: str,
    diagnostic: Any, last_msg: Any, auto_escalate: bool, notify: bool,
    helpers: dict[str, Callable[..., Any]],
) -> Optional[dict[str, Any]]:
    """Close the watch <-> exit_policy loop: record reactions on failure/stall/timeout,
    supersede on recovery, evaluate circuit breaker, and optionally notify or escalate."""
    if run_dir is None or not (run_dir / "manifest.json").exists():
        return None
    decision: Optional[dict[str, Any]] = None
    reaction_res: Optional[dict[str, Any]] = None
    superseded_res: Optional[dict[str, Any]] = None
    try:
        with helpers["manifest_lock"](run_dir):
            manifest = helpers["load_manifest"](run_dir)
            ep_state = ep_mod.ensure_exit_policy(manifest)
            head_full = helpers["git_head_full"](repo) or ""
            if reason in ("COMPLETED", "WAVE_COMPLETED"):
                superseded_res = ep_mod.apply_superseding_event(manifest, "worker_recovered")
            elif reason in ("STALLED", "TIMEOUT", "BLOCKED_OR_FAILED", "PROCESS_EXITED_FAILED", "WAVE_PARTIAL_FAILED"):
                cat, err_txt = _classify_watch_failure(reason, diagnostic, last_msg)
                reaction_res = ep_mod.record_reaction(
                    manifest, category=cat, summary=f"watch observed {reason} on {harness} ({job_id or '-'})",
                    error_text=err_txt, scope=f"{harness}:{job_id or 'watch'}",
                )
            decision = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=head_full)
            if (
                auto_escalate and decision and decision.get("action") == "ESCALATE"
                and str(manifest.get("phase") or "") not in ("DONE", "ESCALATED", "ABORTED")
            ):
                ep_code = str(decision.get("exit_reason_code") or "REACTION_ESCALATED")
                esc_ctx = decision.get("escalation_context") or {}
                blockers = decision.get("blockers") or [ep_code]
                ep_state["exit_reason_code"], ep_state["escalation_context"] = ep_code, esc_ctx
                helpers["save_manifest"](run_dir, manifest)
                helpers["append_event"](
                    repo, run_dir, role="agy", event="escalate",
                    summary=f"watch auto-escalated ({ep_code}): {reason} on {harness}",
                    body=json.dumps(esc_ctx or decision, ensure_ascii=False, indent=2),
                    phase="ESCALATED", terminal_reason=f"{ep_code}: {blockers[0]}",
                    extra={"exit_reason_code": ep_code, "escalation_context": esc_ctx, "job_id": job_id, "watch_reason": reason},
                )
            else:
                helpers["save_manifest"](run_dir, manifest)
    except (OSError, PermissionError, ValueError):
        return None  # Never break watch on read-only archived run directories

    if (notify or bool((os.environ.get("HARNESS_LOOP_NOTIFY_WEBHOOK") or "").strip())) and decision is not None:
        lvl = "error" if decision.get("action") == "ESCALATE" else ("info" if reason in ("COMPLETED", "WAVE_COMPLETED") else "warning")
        live_mod.dispatch_notification(
            title=f"harness-loop: {reason}",
            message=f"harness={harness} job={job_id or '-'} action={decision.get('action')} circuit={decision.get('circuit_state')} code={decision.get('exit_reason_code') or '-'}",
            level=lvl, event=f"watch_{reason.lower()}", enable_macos=bool(notify),
            meta={"repo": str(repo), "job_id": job_id, "reason": reason, "exit_decision": decision},
        )
    out: dict[str, Any] = {"exit_decision": decision}
    if reaction_res:
        out["reaction"] = reaction_res
    if superseded_res:
        out["superseded"] = superseded_res
    return out


def _run_registered_member(
    mode: str, args: argparse.Namespace, repo: Path, run_dir: Path, workdir: Path, target: str,
    prompt_text: str, helpers: dict[str, Callable[..., Any]], *,
    resolved_model: str = "", resolved_effort: str = "", task_preview: str = "",
) -> int:
    is_write = mode == "delegate"
    reg = hr_mod.load_registry(auto_scan=True)
    members = reg.get("members", {})
    if target not in members:
        msg = f"Unknown harness {target!r}; run `loopctl.py harness scan` or `harness add`"
        if is_write:
            raise ValueError(msg)
        emit_json({"ok": False, "error": msg, "available": sorted(members.keys())}, stderr=True)
        return 1

    # Pre-dispatch runtime state readability check (covers --force and cooldown=0)
    try:
        hr_mod.load_runtime_state()
    except hr_mod.RegistryError as err:
        emit_json({"ok": False, "to": target, "error": str(err)}, stderr=True)
        return err.code

    cool = hr_mod.check_member_cooldown(target, force=bool(getattr(args, "force", False)))
    if cool is not None:
        emit_json({"ok": False, "reason": "member_cooldown", **cool}, stderr=True)
        return 2

    mcfg = members[target]
    eff_model = resolved_model or str(args.model or "").strip() or str(mcfg.get("model") or "")
    eff_effort = resolved_effort or str(getattr(args, "reasoning_effort", "") or "").strip().lower() or str(mcfg.get("effort") or "")
    job_id = f"{'job' if is_write else 'consult'}-{target}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    if args.dry_run:
        protocol = "raw" if getattr(args, "raw_prompt", False) else ("delegate_anti_bandaid" if is_write else "consult_full_sweep")
        emit_json({
            "ok": True, "dry_run": True, "job_id": job_id, "from": args.from_role, "to": target,
            "kind": mcfg["kind"], "model": eff_model, "reasoning_effort": eff_effort, "workdir": str(workdir),
            **({"wave": getattr(args, "wave", "") or ""} if is_write else {"cmd": mcfg["cmd"]}),
            "prompt_protocol": protocol,
            "task_preview": task_preview or sh_mod.strip_dispatch_discipline(prompt_text)[:300],
            "prompt_preview": prompt_text[:500],
        })
        return 0

    diff_info: dict[str, Any] = {"has_diff": False, "block": "", "temp_file": None}
    full_prompt = prompt_text
    before_snap: Optional[dict[str, Any]] = None
    if not is_write:
        if getattr(args, "attach_diff", False):
            diff_info = wops_mod.collect_complete_diff(workdir, diff_base=None)
            if diff_info["has_diff"]:
                full_prompt = prompt_text + "\n\n" + diff_info["block"]
        before_snap = wops_mod.snapshot_workspace(workdir)

    helpers["append_event"](
        repo, run_dir, role=args.from_role, event="delegate_task" if is_write else "cross_consult",
        summary=args.summary or (
            f"{args.from_role} 派发写任务给扩展成员 {target}" if is_write
            else f"{args.from_role} 向扩展成员 {target} 发起只读评审/咨询"
        ),
        body=full_prompt,
        extra={"target": target, "workdir": str(workdir), "job_id": job_id, **({"wave": getattr(args, "wave", "") or ""} if is_write else {"kind": mcfg["kind"]})},
    )
    try:
        got = hr_mod.call_registered_member(
            reg, target, folder=str(workdir), prompt=full_prompt, write=is_write, exec_allowed=True,
            model=eff_model, effort=eff_effort, firm_effort=bool(getattr(args, "reasoning_effort", "")),
            resume=(args.session_id or "").strip() or None,
            timeout_minutes=max(1.0 if is_write else 0.5, float(args.timeout) / 60.0),
        )
    except hr_mod.RegistryError as err:
        state_warning = ""
        if err.code == 2:
            try:
                hr_mod.note_member_failure(target, str(err))
            except hr_mod.RegistryError as st_err:
                state_warning = str(st_err)
        err_out: dict[str, Any] = {"ok": False, "job_id": job_id, "to": target, "error": str(err)}
        if state_warning:
            err_out["state_warning"] = state_warning
        emit_json(err_out, stderr=True)
        return err.code
    finally:
        tmp_diff = diff_info.get("temp_file")
        if tmp_diff and os.path.exists(tmp_diff):
            try:
                os.unlink(tmp_diff)
            except OSError:
                pass

    reply_text = str(got.get("answer") or "")
    problems = list(got.get("problems") or [])
    base_out: dict[str, Any] = {
        "job_id": job_id, "to": target, "kind": got.get("kind", ""), "workdir": str(workdir),
        "session_id": got.get("session", ""), "reply": reply_text, "problems": problems,
    }
    if not is_write:
        tamper = wops_mod.detect_workspace_tampering(before_snap or {}, wops_mod.snapshot_workspace(workdir))
        state_warning = ""
        try:
            hr_mod.note_member_success(target)
        except hr_mod.RegistryError as st_err:
            state_warning = str(st_err)
        helpers["append_event"](
            repo, run_dir, role=target if target in ("agy", "claude", "codex") else "user",
            event="cross_feedback", summary=f"扩展成员 {target} 返回只读评审意见（回复给 {args.from_role}）", body=reply_text,
            extra={"target": args.from_role, "member": target, "kind": got.get("kind", ""), "session_id": got.get("session", ""), "job_id": job_id, "tampered": tamper["tampered"]},
        )
        guard = (not getattr(args, "skip_tamper_check", False) and tamper["tampered"]) or bool(problems)
        out = {"ok": not guard, "from": args.from_role, **base_out, "tamper_check": tamper, "guard_triggered": guard, "dialogue_md": str(run_dir / "DIALOGUE.md")}
        if state_warning:
            out["state_warning"] = state_warning
        emit_json(out) if args.json else print(reply_text)
        return 3 if guard else 0

    final_status = "BLOCKED_OR_FAILED" if problems else "COMPLETED"
    jobs_dir = run_dir / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    reply_file = jobs_dir / f"{job_id}-reply.md"
    reply_file.write_text(reply_text, encoding="utf-8")
    with helpers["manifest_lock"](run_dir):
        manifest = helpers["load_manifest"](run_dir)
        manifest.setdefault("jobs", []).append({
            "job_id": job_id, "wave": getattr(args, "wave", "") or "", "label": getattr(args, "label", "") or target,
            "harness": target, "kind": got.get("kind", ""), "mode": "write", "workdir": str(workdir),
            "session_id": got.get("session", ""), "reply_file": str(reply_file), "log_path": got.get("log_path", ""),
            "status": final_status, "problems": problems, "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        })
        helpers["save_manifest"](run_dir, manifest)
    state_warning = ""
    if not problems:
        try:
            hr_mod.note_member_success(target)
        except hr_mod.RegistryError as st_err:
            state_warning = str(st_err)
    out = {"ok": not problems, **base_out, "status": final_status, "reply_file": str(reply_file)}
    if state_warning:
        out["state_warning"] = state_warning
    emit_json(out) if args.json else print(reply_text)
    return 2 if problems else 0


def consult_registered_member(
    args: argparse.Namespace, repo: Path, run_dir: Path, workdir: Path, prompt_text: str,
    helpers: dict[str, Callable[..., Any]], *, resolved_model: str = "", resolved_effort: str = "", task_preview: str = "",
) -> int:
    """Run read-only consultation against any extended harness in harness_registry (ACP/ZCode/OpenClaw/custom)."""
    return _run_registered_member("consult", args, repo, run_dir, workdir, args.to, prompt_text, helpers, resolved_model=resolved_model, resolved_effort=resolved_effort, task_preview=task_preview)


def delegate_registered_member(
    args: argparse.Namespace, repo: Path, run_dir: Path, workdir: Path, to_harness: str, prompt_text: str,
    helpers: dict[str, Callable[..., Any]], *, resolved_model: str = "", resolved_effort: str = "", task_preview: str = "",
) -> int:
    """Delegate write task to an extended member in harness_registry (ACP/ZCode/OpenClaw/custom)."""
    return _run_registered_member("delegate", args, repo, run_dir, workdir, to_harness, prompt_text, helpers, resolved_model=resolved_model, resolved_effort=resolved_effort, task_preview=task_preview)


# ---------- Declarative CLI Registration Helpers ----------


def _add_cmd(
    parent: argparse._SubParsersAction[Any], name: str, help_text: str, specs: Sequence[Any],
    func: Callable[[argparse.Namespace], Any], *, repo: bool = False, run_id: bool = False,
    json_flag: bool = True, aliases: Sequence[str] = (), fmt: Optional[Callable[[Any], str]] = None,
) -> argparse.ArgumentParser:
    p = parent.add_parser(name, help=help_text, **({"aliases": list(aliases)} if aliases else {}))
    if repo:
        p.add_argument("--repo", default=".")
    if run_id:
        p.add_argument("--run-id", default=None)
    for spec in specs:
        if isinstance(spec, str):
            p.add_argument(spec, action="store_true") if spec.startswith("-") else p.add_argument(spec)
            continue
        flags, opt = spec
        flag_args = (flags,) if isinstance(flags, str) else tuple(flags)
        if isinstance(opt, dict):
            p.add_argument(*flag_args, **opt)
        elif opt is _REQ:
            p.add_argument(*flag_args, required=True)
        elif isinstance(opt, (int, float)) and not isinstance(opt, bool):
            p.add_argument(*flag_args, type=type(opt), default=opt)
        else:
            p.add_argument(*flag_args, default=opt)
    if json_flag:
        p.add_argument("--json", action="store_true")

    def _dispatch(a: argparse.Namespace) -> int:
        res = func(a)
        if isinstance(res, int) and not isinstance(res, bool):
            return res
        as_json = bool(getattr(a, "json", False))
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], str):
            _print_out(res[0], as_json, res[1])
        else:
            _print_out(res, as_json, fmt(res) if fmt else "")
        return 0

    p.set_defaults(func=_dispatch)
    return p


def _add_group(
    sub: argparse._SubParsersAction[Any], name: str, dest: str, help_text: str,
    cmds: Sequence[tuple[Any, ...]], *, repo: bool = False, run_id: bool = False,
) -> None:
    grp = sub.add_parser(name, help=help_text).add_subparsers(dest=dest, required=True)
    for entry in cmds:
        cname, chelp, specs, func = entry[:4]
        opts = entry[4] if len(entry) > 4 else {}
        _add_cmd(
            grp, cname, chelp, specs, func,
            repo=opts.get("repo", repo), run_id=opts.get("run_id", run_id),
            json_flag=opts.get("json_flag", True), aliases=opts.get("aliases", ()), fmt=opts.get("fmt"),
        )


# ---------- Subcommand Registration ----------


def register_v2_subcommands(sub: argparse._SubParsersAction[Any], helpers: dict[str, Callable[..., Any]]) -> None:
    resolve_run_dir = helpers["resolve_run_dir"]
    load_manifest = helpers["load_manifest"]
    read_prompt_or_body = helpers["read_prompt_or_body"]

    def _rd(a: argparse.Namespace) -> Path:
        return resolve_run_dir(Path(a.repo).resolve(), a.run_id)

    def _try_rd(repo: Path, run_id: Optional[str]) -> Optional[Path]:
        try:
            return resolve_run_dir(repo, run_id)
        except Exception:
            return None

    # 1. `harness`
    def _cmd_harness_scan(_a: argparse.Namespace) -> tuple[dict[str, Any], str]:
        res_out = {k: v for k, v in hr_mod.scan_local_harnesses().items() if k != "registry"}
        lines = [f"Registry: {res_out['config_path']} (host={res_out['me'] or 'unknown'})"]
        lines.extend(
            f"  - {mid}{' (self)' if mid == res_out['me'] else ''} [{m['kind']}]: {m.get('label', mid)} -> {m['cmd'][0]}"
            for mid, m in res_out["members"].items()
        )
        if res_out["unregistered_acp_candidates"]:
            lines.append("Unregistered ACP candidates on PATH: " + ", ".join(res_out["unregistered_acp_candidates"]))
        return res_out, "\n".join(lines)

    def _cmd_harness_show(a: argparse.Namespace) -> dict[str, Any]:
        reg = hr_mod.load_registry(auto_scan=True)
        me = hr_mod.detect_host_member(reg, a.me)
        return {
            "ok": True, "config_path": str(hr_mod.config_path()), "me": me, "members": reg["members"], "tested": reg["tested"],
            "scenes": [
                {"id": s["id"], "name": s["name"], "access": "write" if s["write"] else "read", "order": sh_mod.member_order_for_scene(reg, s, me), "is_user_override": s.get("is_user_override", False)}
                for s in sh_mod.list_scenes()
            ],
        }

    _add_group(sub, "harness", "harness_cmd", "Manage extensible CLI/ACP harness registry (scan/show/add/remove/models/test/reset)", [
        ("scan", "Scan local machine for 15+ CLI/ACP coding agents", (), _cmd_harness_scan),
        ("show", "Show registered members, probe status, and built-in/user scenes", [("--me", None)], _cmd_harness_show),
        ("add", "Register a custom CLI/ACP member (supports --env-file)", [
            "name", ("kind", {"choices": hr_mod.VALID_KINDS}), ("--model", ""), ("--effort", ""),
            ("--env-file", ""), ("--short", ""), ("--label", ""),
            ("cmd", {"nargs": argparse.REMAINDER, "help": "Launch command (prefix with -- if args collide)"}),
        ], lambda a: hr_mod.add_member(a.name, a.kind, a.cmd[1:] if a.cmd and a.cmd[0] == "--" else list(a.cmd), model=a.model, effort=a.effort, env_file=a.env_file, short=a.short, label=a.label)),
        ("remove", "Remove a member from registry", ["name"], lambda a: hr_mod.remove_member(a.name)),
        ("models", "List available models/efforts for a registered member (live ACP probe)", ["name"],
         lambda a: hr_mod.query_member_models(hr_mod.load_registry(auto_scan=True), a.name)),
        ("test", "Probe answer and write capabilities in isolated temp directories", [("members", {"nargs": "*"}), ("--timeout-min", 3.0)],
         lambda a: hr_mod.probe_members(hr_mod.load_registry(auto_scan=True), a.members or None, timeout_minutes=a.timeout_min)),
        ("reset", "Clear registry and runtime cooldown state (preserves user scenes)", (), lambda _a: hr_mod.reset_registry()),
    ])

    # 2. `worktree`
    _add_group(sub, "worktree", "worktree_cmd", "Managed Git worktrees and multi-solution Arena compare/merge", [
        ("create", "Create an isolated git worktree with auto-exclude",
         [("--name", _REQ), ("--base", "HEAD"), ("--dir", {"dest": "target_dir", "default": ""}), ("--branch", ""), ("--slug", "loop")],
         lambda a: wops_mod.create_worktree(Path(a.repo), a.name, base_ref=a.base, target_dir=Path(a.target_dir) if a.target_dir else None, branch=a.branch or None, slug=a.slug)),
        ("list", "List managed worktrees and dirty status", (), lambda a: wops_mod.list_worktrees(Path(a.repo))),
        ("diff", "Show diff summary for a worktree vs base", [("--name", _REQ), ("--base", None)],
         lambda a: wops_mod.diff_worktree(Path(a.repo), a.name, base_ref=a.base)),
        ("compare", "Side-by-side Arena comparison across multiple candidate worktrees", [
            ("--names", {"required": True, "help": "Comma-separated worktree names"}), ("--base", None),
            ("--check-cmd", {"default": "", "help": "Optional command executed inside each candidate worktree"}), ("--timeout", 120),
        ], lambda a: wops_mod.compare_worktrees(Path(a.repo), parse_str_list(a.names), base_ref=a.base, check_cmd=a.check_cmd, check_timeout=a.timeout),
         {"fmt": lambda r: r["markdown_table"]}),
        ("merge", "Safely merge winning worktree branch into main repo",
         [("--name", _REQ), ("--strategy", {"choices": ("merge", "ff-only", "no-ff"), "default": "merge"}), ("--message", "")],
         lambda a: wops_mod.merge_worktree(Path(a.repo), a.name, strategy=a.strategy, commit_message=a.message)),
        ("cleanup", "Safely remove a worktree via git worktree remove (never rm)", [("--name", _REQ), "--delete-branch", "--force"],
         lambda a: wops_mod.cleanup_worktree(Path(a.repo), a.name, force=bool(a.force), delete_branch=bool(a.delete_branch))),
    ], repo=True)

    # 3. `checkpoint`
    _add_group(sub, "checkpoint", "checkpoint_cmd", "Non-polluting hidden Git Ref checkpoints (save/list/diff/restore)", [
        ("save", "Snapshot working tree into hidden ref without polluting git log",
         [("--workdir", ""), ("--run-id", "manual"), ("--label", "turn")],
         lambda a: wops_mod.save_checkpoint(Path(a.repo), a.run_id, a.label, workdir=Path(a.workdir) if a.workdir else None)),
        ("list", "List hidden Git Ref checkpoints", (), lambda a: wops_mod.list_checkpoints(Path(a.repo), run_id=a.run_id), {"run_id": True}),
        ("diff", "Show exact diff between two checkpoints", [("--from-ref", _REQ), ("--to-ref", _REQ)],
         lambda a: wops_mod.diff_checkpoints(Path(a.repo), a.from_ref, a.to_ref), {"fmt": lambda r: r["diff_stat"] + "\n\n" + r["diff"]}),
        ("restore", "Restore working tree to checkpoint (quarantines extra files safely)",
         [("--workdir", ""), ("--ref", _REQ), ("--run-id", "restore"), "--no-backup"],
         lambda a: wops_mod.restore_checkpoint(Path(a.repo), a.ref, run_id=a.run_id, workdir=Path(a.workdir) if a.workdir else None, safety_backup=not bool(a.no_backup))),
    ], repo=True)

    # 4. `cast`
    def _cmd_cast(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        target_dir = Path(a.workdir).resolve() if a.workdir else repo
        task_text = read_prompt_or_body(a.task, a.task_file)
        learnings_block = wb_mod.format_learnings_injection(wb_mod.search_learnings(repo, task_text)) if a.with_learnings else ""
        res = sh_mod.run_cast(
            a.scene, target_dir, task_text, to_members=parse_str_list(a.to) or None, me=a.me,
            resume_ref=a.resume, diff_base=a.diff_base, model=a.model, effort=a.effort,
            allow_dirty=bool(a.allow_dirty), force=bool(a.force), timeout_minutes=a.timeout_min, learnings_block=learnings_block,
        )
        if a.json:
            emit_json(res)
        else:
            for item in res["results"]:
                print(f"=== {item['member']} ({'OK' if item['ok'] else 'FAIL'}, {item['duration_sec']}s) ===")
                print(item.get("answer") or item.get("error") or "")
                for w in item.get("warnings") or []:
                    print(f"[提醒] {w}", file=sys.stderr)
            if res["guard_triggered"]:
                print("\n[GUARD TRIGGERED] " + " | ".join(res["guard_reasons"]), file=sys.stderr)
        return int(res["exit_code"])

    _add_cmd(sub, "cast", "Invoke another harness with declarative scenes (plan/check/work/review/ask)", [
        ("scene", {"help": "Scene name (plan, check, work, review, ask, or custom in ~/.config/harness-loop/scenes)"}),
        ("--workdir", ""), ("--task", ""), ("--task-file", ""),
        ("--to", {"default": "", "help": "Target member(s), comma-separated for parallel read-only casting"}),
        ("--me", {"default": None, "help": "Current host member to skip"}),
        ("--resume", {"default": "", "help": "Session ref (<member>:<sid>)"}),
        ("--diff", {"dest": "diff_base", "default": None, "help": "Explicit git base ref or HEAD"}),
        ("--model", ""), ("--effort", ""), "--allow-dirty",
        ("--with-learnings", {"action": "store_true", "help": "Auto-inject relevant lessons from .agent-loop/learnings.md"}),
        ("--timeout-min", {"type": float, "default": None, "help": "Per-invocation time budget in minutes (defaults to scene timeout_minutes, e.g. 20 min for review/check)"}), "--force",
    ], _cmd_cast, repo=True)

    # 4b. `do` / `ship`: one short command per step
    def _cmd_do(a: argparse.Namespace) -> int:
        res = qj_mod.do_job(
            Path(a.repo), a.name, read_prompt_or_body(a.task, a.task_file), to=a.to, base=a.base, branch=a.branch,
            check=a.check, check_timeout=a.check_timeout, again=bool(a.again), timeout_minutes=a.timeout_min,
        )
        _print_out(res, bool(a.json), qj_mod.format_job(res))
        return int(res["exit_code"])

    _add_cmd(sub, "do", "New branch + worktree, one member writes, run the check, print a short summary", [
        ("--name", _REQ), ("--task", ""), ("--task-file", ""),
        ("--to", {"default": "", "help": "codex (default), agy, helium or carbon"}),
        ("--base", "HEAD"), ("--branch", {"default": "", "help": "Default feat/<name>"}),
        ("--check", {"default": "", "help": "Acceptance command run in the worktree afterwards"}), ("--check-timeout", 600),
        ("--again", {"action": "store_true", "help": "Send a follow-up to the same member, session and worktree"}),
        ("--timeout-min", {"type": float, "default": None}),
    ], _cmd_do, repo=True)
    _add_cmd(sub, "ship", "Commit one job's changes and push its branch (never main)", [
        ("--name", _REQ), (("-m", "--message"), _REQ), "--no-push",
    ], lambda a: qj_mod.ship_job(Path(a.repo), a.name, a.message, push=not a.no_push), repo=True,
        fmt=lambda r: f"{r['branch']} @ {r['commit']} · {r['files']} 个文件 · {'已推送' if r['pushed'] else '未推送'}")

    # 5. `handoff`
    def _cmd_handoff(a: argparse.Namespace) -> tuple[dict[str, Any], str]:
        repo = Path(a.repo).resolve()
        run_dir = resolve_run_dir(repo, a.run_id)
        manifest = load_manifest(run_dir)
        if a.coordinator:
            res = cop_mod.build_coordinator_handover(repo, run_dir, manifest, doing_now=a.doing_now, from_window=a.from_window)
            return res, f"Coordinator handover written to: {res['latest_handover_file']}\nNext prompt: {res['first_message']}"
        if not a.to_harness:
            raise ValueError("Specify --to <target_harness> (or pass --coordinator for coordinator self-handover)")
        inst = read_prompt_or_body(a.instruction, a.instruction_file) if (a.instruction or a.instruction_file) else ""
        learnings = wb_mod.search_learnings(repo, inst or str(manifest.get("slug") or "")) if a.with_learnings else []
        res = sh_mod.build_portable_handoff(
            repo, run_dir, manifest, to_harness=a.to_harness, from_job_id=a.from_job, instruction=inst,
            workdir=Path(a.workdir) if a.workdir else None, token_budget=a.token_budget,
            open_findings=wb_mod.list_open_findings(run_dir), learnings=learnings,
        )
        return res, f"Handoff written to: {res['handoff_file']} (~{res['estimated_tokens']} tokens)"

    _add_cmd(sub, "handoff", "Build budgeted cross-harness Portable Handoff OR Coordinator self-handover packet", [
        ("--coordinator", {"action": "store_true", "help": "Generate Coordinator self-handover page before rotating coordinator context"}),
        ("--doing-now", {"default": "", "help": "One-line coordinator current status (with --coordinator)"}),
        ("--from-window", "coordinator"), ("--from-job", ""), ("--to", {"dest": "to_harness", "default": ""}),
        ("--workdir", ""), ("--instruction", ""), ("--instruction-file", ""),
        ("--token-budget", {"type": int, "default": sh_mod.DEFAULT_HANDOFF_TOKEN_BUDGET}), "--with-learnings",
    ], _cmd_handoff, repo=True, run_id=True)

    # 6. `task`
    def _cmd_retro(a: argparse.Namespace) -> dict[str, Any]:
        repo = Path(a.repo).resolve()
        rd = resolve_run_dir(repo, a.run_id)
        return wb_mod.run_retro(repo, rd, load_manifest(rd), manual_lessons=a.lesson, tags=a.tag)

    def _cmd_learnings(a: argparse.Namespace) -> tuple[dict[str, Any], str]:
        hits = wb_mod.search_learnings(Path(a.repo).resolve(), a.query, limit=a.limit)
        return {"ok": True, "count": len(hits), "learnings": hits}, wb_mod.format_learnings_injection(hits)

    _add_group(sub, "task", "task_cmd", "Structured Task DAG board, line-level review findings, and compound learnings", [
        ("add", "Add a task node to the run DAG board", [
            ("--id", {"dest": "task_id", "default": ""}), ("--title", _REQ), ("--desc", ""),
            ("--depends-on", {"default": "", "help": "Comma-separated upstream task IDs"}),
            ("--assignee", ""), ("--track", ""), ("--wave", ""),
            ("--column", {"choices": wb_mod.COLUMN_ORDER, "default": "todo"}), ("--worktree", ""),
        ], lambda a: wb_mod.add_task(_rd(a), a.title, task_id=a.task_id, description=a.desc, depends_on=parse_str_list(a.depends_on), assignee=a.assignee, track=a.track, wave=a.wave, column=a.column, worktree=a.worktree)),
        ("list", "Show Task DAG board and finding summary", (), lambda a: wb_mod.list_board(_rd(a))),
        ("ready", "List tasks whose DAG dependencies are satisfied", (), lambda a: wb_mod.get_ready_tasks(_rd(a))),
        ("move", "Move a task across workflow columns with DAG & finding gates", [
            ("--id", {"dest": "task_id", "required": True}),
            ("--to", {"dest": "to_column", "choices": wb_mod.COLUMN_ORDER, "required": True}),
            ("--assignee", None), ("--job-id", ""), ("--note", ""), ("--blocked-reason", ""), "--force",
        ], lambda a: wb_mod.move_task(_rd(a), a.task_id, a.to_column, note=a.note, assignee=a.assignee, job_id=a.job_id, blocked_reason=a.blocked_reason, force=bool(a.force))),
        ("finding-add", "Record a line-level review finding (file:line + severity + root_cause)", [
            ("--task-id", ""), ("--file", {"dest": "file_path", "required": True}), ("--line", 0),
            ("--severity", {"choices": wb_mod.VALID_SEVERITIES, "default": "BLOCKING"}),
            ("--root-cause", ""), ("--summary", _REQ), ("--reviewer", ""),
        ], lambda a: wb_mod.add_finding(_rd(a), file_path=a.file_path, line=a.line, severity=a.severity, summary=a.summary, root_cause=a.root_cause, task_id=a.task_id, reviewer=a.reviewer)),
        ("finding-resolve", "Resolve a review finding (fixed/wontfix/deferred)", [
            ("--id", {"dest": "finding_id", "required": True}),
            ("--status", {"choices": ("fixed", "wontfix", "deferred"), "default": "fixed"}), ("--resolution", ""),
        ], lambda a: wb_mod.resolve_finding(_rd(a), a.finding_id, status=a.status, resolution=a.resolution)),
        ("rework-brief", "Generate root-cause grouped rework brief from open findings", [("--task-id", "")],
         lambda a: wb_mod.build_rework_brief(_rd(a), task_id=a.task_id), {"fmt": lambda r: r["brief"]}),
        ("retro", "Extract durable cross-run learnings into .agent-loop/learnings.md",
         [("--lesson", {"action": "append", "default": [], "help": "Optional manual lesson (repeatable)"}), ("--tag", {"action": "append", "default": []})], _cmd_retro),
        ("learnings", "Search compound repo learnings by keyword", [("--query", ""), ("--limit", 5)], _cmd_learnings, {"run_id": False}),
        ("decision-add", "Queue a pending human decision (batched, never interrupts mid-wave)", [
            ("--question", _REQ), ("--option", {"action": "append", "required": True, "help": "Option text (repeatable)"}),
            ("--recommended", ""), ("--raised-by", ""), ("--task-id", ""),
        ], lambda a: wb_mod.add_decision(_rd(a), a.question, options=a.option, recommended=a.recommended, raised_by=a.raised_by, task_id=a.task_id)),
        ("decision-list", "List pending/decided human decision items", ["--pending-only"],
         lambda a: wb_mod.list_decisions(_rd(a), pending_only=bool(a.pending_only))),
        ("decision-resolve", "Record human choice for a pending decision", [("--id", {"dest": "decision_id", "required": True}), ("--choice", _REQ)],
         lambda a: wb_mod.resolve_decision(_rd(a), a.decision_id, choice=a.choice)),
    ], repo=True, run_id=True)

    # 7. `serve`
    def _cmd_serve(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        rd = resolve_run_dir(repo, a.run_id)
        srv = live_mod.LiveServer(repo, rd, port=a.port, token=a.token)
        print(json.dumps({"ok": True, "dashboard_url": srv.base_url, "hook_url": srv.hook_url, "metadata_file": str(rd / live_mod.LIVE_SERVER_FILE)}, ensure_ascii=False, indent=2), flush=True)
        srv.serve_forever()
        return 0

    _add_cmd(sub, "serve", "Start loopback Hook HTTP receiver + lightweight live Web Dashboard (127.0.0.1)",
             [("--port", 8765), ("--token", "")], _cmd_serve, repo=True, run_id=True, json_flag=False)

    # 9. `hooks`
    def _cmd_hooks_snippet(a: argparse.Namespace) -> dict[str, Any]:
        url, tok = a.url, a.token
        repo = Path(a.repo).expanduser().resolve()
        if not (url and tok):
            rd = _try_rd(repo, a.run_id)
            candidates = ([rd / live_mod.LIVE_SERVER_FILE] if rd else []) + ([] if a.run_id else [repo / ".agent-loop" / "live" / live_mod.LIVE_SERVER_FILE])
            for meta_file in candidates:
                meta = read_json_dict(meta_file)
                if meta:
                    url = url or str(meta.get("hook_url") or "")
                    tok = tok or str(meta.get("token") or "")
                    if url and tok:
                        break
        return live_mod.generate_hook_snippets(url or "http://127.0.0.1:8765/api/hooks/event", tok or "<LIVE_SERVER_TOKEN>")

    def _cmd_hooks_emit(a: argparse.Namespace) -> int:
        res = setup_mod.emit_live_hook(
            repo=a.repo, harness=a.harness, event=a.event, status=a.status,
            session_id=a.session_id, job_id=a.job_id, tool_name=a.tool_name, payload_args=a.payload_args,
        )
        if a.json:
            emit_json(res)
        return 0

    _add_group(sub, "hooks", "hooks_cmd", "Generate Claude/Codex/shell hook snippets or emit live hook events", [
        ("snippet", "Print curl --max-time 1.5 hook snippets", [("--url", ""), ("--token", "")], _cmd_hooks_snippet, {"run_id": True}),
        ("emit", "Emit live telemetry hook event to active LiveServer (degrades fast when absent)", [
            ("--harness", "unknown"), ("--event", ""), ("--status", ""), ("--session-id", ""),
            ("--job-id", ""), ("--tool-name", ""), ("payload_args", {"nargs": "*", "help": "Optional trailing JSON payload (e.g. Codex notify)"}),
        ], _cmd_hooks_emit),
    ], repo=True)

    # 10. `notify`
    _add_cmd(sub, "notify", "Send macOS or Webhook/Lark notification (bounded timeout, non-fatal)", [
        ("--title", _REQ), ("--message", _REQ), ("--level", {"choices": ("info", "warning", "error"), "default": "info"}),
        ("--event", "manual"), ("--webhook", ""), "--macos",
    ], lambda a: live_mod.dispatch_notification(a.title, a.message, level=a.level, event=a.event, webhook_url=a.webhook, enable_macos=bool(a.macos)))

    # 11. `context`
    def _cmd_context(a: argparse.Namespace) -> tuple[dict[str, Any], str]:
        res = cop_mod.scan_context_sizes(Path(a.repo), hours=a.hours, over=a.over, stage_threshold=a.stage_threshold, hard_threshold=a.hard_threshold)
        if not res["sessions"]:
            return res, f"No active Claude/Codex sessions matched in the last {a.hours:g}h."
        lines = [f"{'harness':<7} {'session':<8} {'dir':<24} {'context':>8}  {'advice':<16} last"] + [
            f"{s['harness']:<7} {s['session_short']:<8} {s['where'][:24]:<24} {s['context_k']:>7.0f}k  {s['advice']:<16} {s['last_change']}"
            for s in res["sessions"]
        ]
        return res, "\n".join(lines)

    _add_cmd(sub, "context", "Measure live Claude/Codex session context tokens and flag rotation thresholds", [
        ("--hours", 3.0), ("--over", {"type": int, "default": None, "help": "Only show sessions >= N tokens"}),
        ("--stage-threshold", {"type": int, "default": cop_mod.DEFAULT_STAGE_ROTATE_TOKENS}),
        ("--hard-threshold", {"type": int, "default": cop_mod.DEFAULT_HARD_ROTATE_TOKENS}),
    ], _cmd_context, repo=True)

    # 12. `slot`
    _add_group(sub, "slot", "slot_cmd", "Manage heavy-work mutual-exclusion slot queue (cargo test / full build / e2e)", [
        ("request", "Request heavy-work slot (grants immediately or queues FIFO)",
         [("--owner", _REQ), ("--command", ""), ("--pid", 0), ("--ttl-sec", 1800), ("--capacity", {"type": int, "default": None})],
         lambda a: cop_mod.slot_request(Path(a.repo), a.owner, command=a.command, pid=a.pid, ttl_sec=a.ttl_sec, capacity=a.capacity)),
        ("release", "Release held heavy-work slot and promote next queued worker", [("--owner", _REQ), ("--result", "")],
         lambda a: cop_mod.slot_release(Path(a.repo), a.owner, result=a.result)),
        ("status", "Show active slot holders and waiting queue (auto-reclaims dead PIDs)", (), lambda a: cop_mod.slot_status(Path(a.repo))),
    ], repo=True)

    # 13. `git-guard`
    def _cmd_gg_check(a: argparse.Namespace) -> int:
        res = cop_mod.check_git_policy(a.cmd, worker_branch=a.branch, base_branch=a.base, allow_push_own_branch=bool(a.allow_push_own), current_checked_out_branch=a.current_branch)
        _print_out(res, bool(a.json), "ALLOW" if res["allowed"] else f"BLOCK: {res['reason']}")
        return 0 if res["allowed"] else 2

    def _cmd_gg_hook(_a: argparse.Namespace) -> int:
        code, msg = cop_mod.run_claude_pretooluse_hook(sys.stdin.read())
        if msg:
            sys.stderr.write(msg)
        return code

    _add_group(sub, "git-guard", "git_guard_cmd", "Hard worker Git policy guard (check / Claude PreToolUse hook / snippet)", [
        ("check", "Check whether a shell/git command obeys worker branch guardrails",
         [("--cmd", _REQ), ("--branch", ""), ("--base", ""), ("--current-branch", ""), "--allow-push-own"], _cmd_gg_check),
        ("hook", "Claude Code PreToolUse Bash hook entrypoint (reads JSON from stdin; exit 2 blocks)", (), _cmd_gg_hook, {"json_flag": False}),
        ("snippet", "Print Claude Code --settings PreToolUse hook JSON", (), lambda _a: cop_mod.generate_git_guard_settings(LOOPCTL_PATH)),
    ])

    # 14. `batch`
    def _cmd_batch_init(a: argparse.Namespace) -> dict[str, Any]:
        repo = Path(a.repo).resolve()
        rd = _try_rd(repo, a.run_id) or (repo / ".agent-loop" / "default")
        bdir = Path(a.batch_dir).resolve() if a.batch_dir else (rd / "batch")
        return cop_mod.scaffold_batch(bdir, boss=a.boss, workers=parse_str_list(a.workers), handoff_dir=rd / "handoff", intent=a.intent, dry_run=bool(a.dry_run))

    _add_group(sub, "batch", "batch_cmd", "Generate idempotent wave briefs, first messages, and worker black-box handoff pages", [
        ("init", "Create common.md, <worker>.md, msg-<worker>.txt, and handoff/<worker>.md (never overwrites)", [
            ("--batch-dir", ""), ("--boss", "coordinator"),
            ("--workers", {"required": True, "help": "Comma-separated worker names"}),
            ("--intent", {"default": "", "help": "Verbatim user intent"}), "--dry-run",
        ], _cmd_batch_init),
    ], repo=True, run_id=True)

    # 15. `wrapup`
    def _cmd_wrapup(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        res = cop_mod.run_wrapup_check(
            repo, _try_rd(repo, a.run_id), workdir=Path(a.workdir) if a.workdir else None, base_ref=a.base,
            allowlist=a.allow or None, handoff_file=Path(a.handoff_file) if a.handoff_file else None,
        )
        _print_out(res, bool(a.json))
        return 0 if res["ok"] else 2

    _add_cmd(sub, "wrapup", "Run structured worker wrap-up gate (allowlist, secret scan, slots, base drift, findings)", [
        ("--workdir", ""), ("--base", ""),
        ("--allow", {"action": "append", "default": [], "help": "Allowed file glob/dir prefix (repeatable)"}), ("--handoff-file", ""),
    ], _cmd_wrapup, repo=True, run_id=True)

    # 16. `scene`
    _add_group(sub, "scene", "scene_cmd", "Inspect, customize, or create declarative Markdown scenes (scenes/*.md)", [
        ("show", "Show spoken triggers, routing order, and effective model/effort per scene", [("--me", None)],
         lambda a: sh_mod.render_spoken_guide(hr_mod.load_registry(auto_scan=True), me=a.me), {"fmt": lambda r: r["guide_text"]}),
        ("set", "Persist per-scene preferred member order or per-member model/effort (use 'default' to reset)", [
            "scene_id",
            ("--first", {"default": None, "help": "Put this member first for this scene (or 'default')"}),
            ("--order", {"default": None, "help": "Explicit comma-separated member order (or 'default')"}),
            ("--for", {"dest": "for_member", "default": None, "help": "Target member for --model / --effort"}),
            ("--model", {"default": None, "help": "Model slug for --for member in this scene (or 'default')"}),
            ("--effort", {"default": None, "help": "Reasoning effort for --for member in this scene (or 'default')"}),
        ], lambda a: sh_mod.set_scene_config(a.scene_id, first=a.first, order=a.order, for_member=a.for_member, model=a.model, effort=a.effort),
         {"fmt": lambda r: f"Updated scene `{r['scene']}` ({r['scene_name']}): {r['summary_line']}"}),
        ("new", "Create a custom user scene under ~/.config/harness-loop/scenes/ (survives upgrades)", [
            "scene_id", ("--name", _REQ), ("--access", {"choices": ("read", "write"), "default": "read"}), ("--when", _REQ),
            ("--say", ""), ("--gist", ""), ("--body", ""), ("--body-file", ""), ("--again-body", ""), "--no-exec", "--diff",
            ("--effort", "high"), ("--max-rounds", {"type": int, "default": None}),
            ("--timeout-min", {"type": float, "default": None, "help": "Per-invocation time budget in minutes for this scene"}),
            ("--prefer", {"default": "", "help": "Space or comma separated member names"}), ("--after", ""), "--overwrite",
        ], lambda a: sh_mod.create_user_scene(
            a.scene_id, name=a.name, access=a.access, when=a.when, body=read_prompt_or_body(a.body, a.body_file),
            say=a.say, gist=a.gist, exec_allowed=not bool(a.no_exec), diff_auto=bool(a.diff), effort=a.effort,
            max_rounds=a.max_rounds, timeout_minutes=a.timeout_min, prefer=parse_str_list(a.prefer, sep_re=r"[\s,]+") or None,
            after=a.after, again_body=a.again_body, overwrite=bool(a.overwrite),
        ), {"fmt": lambda r: f"Created user scene: {r['path']}"}),
        ("match", "Match a spoken natural-language request to a scene id", [("--text", _REQ)], lambda a: sh_mod.match_spoken_scene(a.text)),
    ])

    # 17. `ui` / `workbench`
    def _cmd_ui(a: argparse.Namespace) -> int:
        repo = Path(a.repo).expanduser().resolve()
        rd = resolve_run_dir(repo, a.run_id) if a.run_id else _try_rd(repo, None)
        if rd is None and not a.run_id and a.auto_init:
            slug = re.sub(r"[^A-Za-z0-9._-]+", "-", repo.name or "loop").strip(".-") or "loop"
            proc = subprocess.run([sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", slug, "--json"], capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"Auto-init failed: {(proc.stderr or proc.stdout).strip()}")
            rd = resolve_run_dir(repo, None)
        try:
            srv = live_mod.LiveServer(repo, rd, port=a.port, token=a.token)
        except OSError:
            if a.strict_port or a.port == 0:
                raise
            srv = live_mod.LiveServer(repo, rd, port=0, token=a.token)
        should_open = a.open_browser if a.open_browser is not None else (sys.stdout.isatty() and not os.environ.get("HARNESS_LOOP_NO_OPEN"))
        stop_event = threading.Event()
        prev_sigterm = None
        if threading.current_thread() is threading.main_thread():
            def _handle_sigterm(_signum: int, _frame: Any) -> None:
                stop_event.set()
                raise KeyboardInterrupt()

            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        try:
            bg_info = srv.start_background()
            meta_file = str(bg_info.get("metadata_file") or getattr(srv, "metadata_file", None) or (srv.run_dir / live_mod.LIVE_SERVER_FILE))
            info = {"ok": True, "dashboard_url": srv.base_url, "hook_url": srv.hook_url, "metadata_file": meta_file, "has_active_run": bool(getattr(srv, "has_active_run", rd is not None)), "port": srv.port}
            print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
            if should_open:
                try:
                    webbrowser.open(srv.base_url)
                except Exception:
                    pass
            while not stop_event.wait(0.25):
                pass
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            srv.stop()
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
        return 0

    p_ui = _add_cmd(sub, "ui", "Start interactive Live Web Workbench (127.0.0.1 with ephemeral port fallback)", [
        ("--port", 8765), "--strict-port", ("--token", ""),
        ("--auto-init", {"action": "store_true", "help": "Initialize a new run if repo has no active run"}),
    ], _cmd_ui, repo=True, run_id=True, aliases=("workbench",))
    ui_open_grp = p_ui.add_mutually_exclusive_group()
    ui_open_grp.add_argument("--open", dest="open_browser", action="store_true", default=None)
    ui_open_grp.add_argument("--no-open", dest="open_browser", action="store_false")

    # 18. `setup`
    def _cmd_setup(a: argparse.Namespace) -> int:
        res = setup_mod.run_setup(
            dry_run=bool(a.dry_run), yes=bool(a.yes), skip_scan=bool(a.skip_scan), no_hooks=bool(a.no_hooks),
            no_symlinks=bool(a.no_symlinks), no_bin=bool(a.no_bin), force_codex_notify=bool(a.force_codex_notify), init_agents=a.init_agents or None,
        )
        lines = [f"=== harness-loop setup{' (dry-run)' if res.get('dry_run') else ''} ===", f"Skill Root: {res.get('skill_root', '')}"]
        for key, val in (res.get("steps") or {}).items():
            if key == "skill_symlinks" and isinstance(val, dict) and "status" not in val:
                lines.append("  skill_symlinks:")
                lines.extend(f"    - {lbl}: {info.get('status')} ({info.get('path', '')})" for lbl, info in val.items())
            elif isinstance(val, dict):
                extra = f" [notify={val.get('notify_status')}]" if "notify_status" in val else (f" [members={val.get('members_count')}]" if "members_count" in val else "")
                lines.append(f"  {key}: {val.get('status')}{extra} ({val.get('path', val.get('config_path', ''))})")
        _print_out(res, bool(a.json), "\n".join(lines))
        return 0 if res.get("ok") else 1

    _add_cmd(sub, "setup", "Run idempotent host onboarding wizard (symlinks, CLI bin, Claude hooks, Codex notify)", [
        "--dry-run", (("--yes", "--non-interactive"), {"dest": "yes", "action": "store_true"}),
        "--skip-scan", "--no-hooks", "--no-symlinks", "--no-bin", "--force-codex-notify", ("--init-agents", ""),
    ], _cmd_setup)

    # 19. `pick`
    def _cmd_pick(a: argparse.Namespace) -> int:
        res = picker_mod.run_picker(repo=a.repo, run_id=a.run_id, action=a.action, task=a.task, plain=bool(a.plain), dry_run=bool(a.dry_run), as_json=bool(a.json))
        _print_out(res, bool(a.json), str(res.get("message") or ""))
        return 0 if res.get("ok") else 1

    _add_cmd(sub, "pick", "Interactive terminal picker (cast / resume / handoff / ui)", [
        ("--action", {"choices": ("", "cast", "resume", "handoff", "ui"), "default": ""}), ("--task", ""), "--plain", "--dry-run",
    ], _cmd_pick, repo=True, run_id=True)
