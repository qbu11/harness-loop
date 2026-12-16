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
from typing import Any, Callable, Optional

import cli_picker as picker_mod
import exit_policy as ep_mod
import coordinator_ops as cop_mod
import harness_registry as hr_mod
import live_server as live_mod
import scenes_handoff as sh_mod
import setup_wizard as setup_mod
import workflow_board as wb_mod
import workspace_ops as wops_mod

LOOPCTL_PATH = Path(__file__).resolve().parent / "loopctl.py"


_RATE_LIMIT_RE = re.compile(r"\b429\b|rate.?limit|quota|too many requests|overloaded", re.I)
_NETWORK_RE = re.compile(r"econn|etimedout|connection reset|network|dns|502|503|504|socket", re.I)
_AUTH_RE = re.compile(r"not logged in|unauthorized|authentication|401|403|api.?key|login", re.I)
_CAPABILITY_RE = re.compile(r"capability_boundary|permission denied|sandbox|cannot access external|manual approval required", re.I)


def _print_out(data: Any, as_json: bool, text_fallback: str = "") -> None:
    if as_json or not text_fallback:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(text_fallback)


def _classify_watch_failure(reason: str, diagnostic: Any, last_msg: Any) -> tuple[str, str]:
    blob = " ".join(
        [
            str(reason or ""),
            json.dumps(diagnostic, ensure_ascii=False) if isinstance(diagnostic, (dict, list)) else str(diagnostic or ""),
            json.dumps(last_msg, ensure_ascii=False) if isinstance(last_msg, (dict, list)) else str(last_msg or ""),
        ]
    )
    if reason == "STALLED":
        return "worker_stalled", blob[:400]
    if reason == "TIMEOUT":
        return "worker_timeout", blob[:400]
    if _AUTH_RE.search(blob):
        return "missing_credentials", blob[:400]
    if _RATE_LIMIT_RE.search(blob):
        return "rate_limit_429", blob[:400]
    if _NETWORK_RE.search(blob):
        return "network_error", blob[:400]
    if _CAPABILITY_RE.search(blob):
        return "capability_boundary", blob[:400]
    return "ci_failed", blob[:400]


def sync_watch_exit_policy(
    repo: Path,
    run_dir: Optional[Path],
    *,
    reason: str,
    harness: str,
    job_id: str,
    diagnostic: Any,
    last_msg: Any,
    auto_escalate: bool,
    notify: bool,
    helpers: dict[str, Callable[..., Any]],
) -> Optional[dict[str, Any]]:
    """Close the watch <-> exit_policy loop: record reactions on failure/stall/timeout,
    supersede on recovery, evaluate circuit breaker, and optionally notify or escalate."""
    if run_dir is None or not (run_dir / "manifest.json").exists():
        return None

    manifest_lock = helpers["manifest_lock"]
    load_manifest = helpers["load_manifest"]
    save_manifest = helpers["save_manifest"]
    append_event = helpers["append_event"]
    git_head_full = helpers["git_head_full"]

    decision: Optional[dict[str, Any]] = None
    reaction_res: Optional[dict[str, Any]] = None
    superseded_res: Optional[dict[str, Any]] = None

    try:
        with manifest_lock(run_dir):
            manifest = load_manifest(run_dir)
            ep_mod.ensure_exit_policy(manifest)
            head_full = git_head_full(repo) or ""
            if reason in ("COMPLETED", "WAVE_COMPLETED"):
                superseded_res = ep_mod.apply_superseding_event(manifest, "worker_recovered")
            elif reason in ("STALLED", "TIMEOUT", "BLOCKED_OR_FAILED", "PROCESS_EXITED_FAILED", "WAVE_PARTIAL_FAILED"):
                cat, err_txt = _classify_watch_failure(reason, diagnostic, last_msg)
                reaction_res = ep_mod.record_reaction(
                    manifest,
                    category=cat,
                    summary=f"watch observed {reason} on {harness} ({job_id or '-'})",
                    error_text=err_txt,
                    scope=f"{harness}:{job_id or 'watch'}",
                )
            decision = ep_mod.evaluate_exit_policy(run_dir, manifest, cur_head_full=head_full)
            if auto_escalate and decision and decision.get("action") == "ESCALATE" and str(manifest.get("phase") or "") not in ("DONE", "ESCALATED", "ABORTED"):
                ep_code = str(decision.get("exit_reason_code") or "REACTION_ESCALATED")
                esc_ctx = decision.get("escalation_context") or {}
                blockers_list = decision.get("blockers") or [ep_code]
                ep_mod.ensure_exit_policy(manifest)["exit_reason_code"] = ep_code
                ep_mod.ensure_exit_policy(manifest)["escalation_context"] = esc_ctx
                save_manifest(run_dir, manifest)
                append_event(
                    repo,
                    run_dir,
                    role="agy",
                    event="escalate",
                    summary=f"watch auto-escalated ({ep_code}): {reason} on {harness}",
                    body=json.dumps(esc_ctx or decision, ensure_ascii=False, indent=2),
                    phase="ESCALATED",
                    terminal_reason=f"{ep_code}: {blockers_list[0]}",
                    extra={"exit_reason_code": ep_code, "escalation_context": esc_ctx, "job_id": job_id, "watch_reason": reason},
                )
            else:
                save_manifest(run_dir, manifest)
    except (OSError, PermissionError, ValueError):
        # Never break watch on read-only archived run directories
        return None

    should_notify = notify or bool((os.environ.get("HARNESS_LOOP_NOTIFY_WEBHOOK") or "").strip())
    if should_notify and decision is not None:
        lvl = "info" if reason in ("COMPLETED", "WAVE_COMPLETED") else "warning"
        if decision.get("action") == "ESCALATE":
            lvl = "error"
        live_mod.dispatch_notification(
            title=f"harness-loop: {reason}",
            message=(
                f"harness={harness} job={job_id or '-'} action={decision.get('action')} "
                f"circuit={decision.get('circuit_state')} code={decision.get('exit_reason_code') or '-'}"
            ),
            level=lvl,
            event=f"watch_{reason.lower()}",
            enable_macos=bool(notify),
            meta={"repo": str(repo), "job_id": job_id, "reason": reason, "exit_decision": decision},
        )

    out: dict[str, Any] = {"exit_decision": decision}
    if reaction_res:
        out["reaction"] = reaction_res
    if superseded_res:
        out["superseded"] = superseded_res
    return out


def consult_registered_member(
    args: argparse.Namespace,
    repo: Path,
    run_dir: Path,
    workdir: Path,
    prompt_text: str,
    helpers: dict[str, Callable[..., Any]],
    *,
    resolved_model: str = "",
    resolved_effort: str = "",
    task_preview: str = "",
) -> int:
    """Run read-only consultation against any extended harness in harness_registry (ACP/ZCode/OpenClaw/custom)."""
    reg = hr_mod.load_registry(auto_scan=True)
    target = args.to
    if target not in reg.get("members", {}):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Unknown harness {target!r}; run `loopctl.py harness scan` or `harness add`",
                    "available": sorted(reg.get("members", {}).keys()),
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    cool = hr_mod.check_member_cooldown(target, force=bool(getattr(args, "force", False)))
    if cool is not None:
        print(json.dumps({"ok": False, "reason": "member_cooldown", **cool}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    member_cfg = reg["members"][target]
    eff_model = resolved_model or str(args.model or "").strip() or str(member_cfg.get("model") or "")
    eff_effort = resolved_effort or str(getattr(args, "reasoning_effort", "") or "").strip().lower() or str(member_cfg.get("effort") or "")

    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    job_id = f"consult-{target}-{ts_tag}-{secrets.token_hex(2)}"
    if args.dry_run:
        out = {
            "ok": True,
            "dry_run": True,
            "job_id": job_id,
            "from": args.from_role,
            "to": target,
            "kind": member_cfg["kind"],
            "model": eff_model,
            "reasoning_effort": eff_effort,
            "workdir": str(workdir),
            "cmd": member_cfg["cmd"],
            "prompt_protocol": "raw" if getattr(args, "raw_prompt", False) else "consult_full_sweep",
            "task_preview": task_preview or sh_mod.strip_dispatch_discipline(prompt_text)[:300],
            "prompt_preview": prompt_text[:500],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    diff_info: dict[str, Any] = {"has_diff": False, "block": "", "temp_file": None}
    full_prompt = prompt_text
    if getattr(args, "attach_diff", False):
        diff_info = wops_mod.collect_complete_diff(workdir, diff_base=None)
        if diff_info["has_diff"]:
            full_prompt = prompt_text + "\n\n" + diff_info["block"]

    before_snap = wops_mod.snapshot_workspace(workdir)
    helpers["append_event"](
        repo,
        run_dir,
        role=args.from_role,
        event="cross_consult",
        summary=args.summary or f"{args.from_role} 向扩展成员 {target} 发起只读评审/咨询",
        body=full_prompt,
        extra={"target": target, "workdir": str(workdir), "job_id": job_id, "kind": reg["members"][target]["kind"]},
    )
    try:
        got = hr_mod.call_registered_member(
            reg,
            target,
            folder=str(workdir),
            prompt=full_prompt,
            write=False,
            exec_allowed=True,
            model=eff_model,
            effort=eff_effort,
            firm_effort=bool(getattr(args, "reasoning_effort", "")),
            resume=(args.session_id or "").strip() or None,
            timeout_minutes=max(0.5, float(args.timeout) / 60.0),
        )
    except hr_mod.RegistryError as err:
        if err.code == 2:
            hr_mod.note_member_failure(target, str(err))
        print(json.dumps({"ok": False, "job_id": job_id, "to": target, "error": str(err)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return err.code
    finally:
        tmp_diff = diff_info.get("temp_file")
        if tmp_diff and os.path.exists(tmp_diff):
            try:
                os.unlink(tmp_diff)
            except OSError:
                pass

    after_snap = wops_mod.snapshot_workspace(workdir)
    tamper = wops_mod.detect_workspace_tampering(before_snap, after_snap)
    hr_mod.note_member_success(target)

    reply_text = str(got.get("answer") or "")
    helpers["append_event"](
        repo,
        run_dir,
        role=target if target in ("agy", "claude", "codex") else "user",
        event="cross_feedback",
        summary=f"扩展成员 {target} 返回只读评审意见（回复给 {args.from_role}）",
        body=reply_text,
        extra={
            "target": args.from_role,
            "member": target,
            "kind": got.get("kind", ""),
            "session_id": got.get("session", ""),
            "job_id": job_id,
            "tampered": tamper["tampered"],
        },
    )

    guard_triggered = (not getattr(args, "skip_tamper_check", False) and tamper["tampered"]) or bool(got.get("problems"))
    out = {
        "ok": not guard_triggered,
        "job_id": job_id,
        "from": args.from_role,
        "to": target,
        "kind": got.get("kind", ""),
        "workdir": str(workdir),
        "session_id": got.get("session", ""),
        "reply": reply_text,
        "problems": list(got.get("problems") or []),
        "tamper_check": tamper,
        "guard_triggered": guard_triggered,
        "dialogue_md": str(run_dir / "DIALOGUE.md"),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else reply_text)
    return 3 if guard_triggered else 0


def delegate_registered_member(
    args: argparse.Namespace,
    repo: Path,
    run_dir: Path,
    workdir: Path,
    to_harness: str,
    prompt_text: str,
    helpers: dict[str, Callable[..., Any]],
    *,
    resolved_model: str = "",
    resolved_effort: str = "",
    task_preview: str = "",
) -> int:
    """Delegate write task to an extended member in harness_registry (ACP/ZCode/OpenClaw/custom)."""
    reg = hr_mod.load_registry(auto_scan=True)
    if to_harness not in reg.get("members", {}):
        raise ValueError(f"Unknown harness {to_harness!r}; run `loopctl.py harness scan` or `harness add`")

    cool = hr_mod.check_member_cooldown(to_harness, force=bool(args.force))
    if cool is not None:
        print(json.dumps({"ok": False, "reason": "member_cooldown", **cool}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    member_cfg = reg["members"][to_harness]
    eff_model = resolved_model or str(args.model or "").strip() or str(member_cfg.get("model") or "")
    eff_effort = resolved_effort or str(getattr(args, "reasoning_effort", "") or "").strip().lower() or str(member_cfg.get("effort") or "")

    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    job_id = f"job-{to_harness}-{ts_tag}-{secrets.token_hex(2)}"
    if args.dry_run:
        out = {
            "ok": True,
            "dry_run": True,
            "job_id": job_id,
            "from": args.from_role,
            "to": to_harness,
            "kind": member_cfg["kind"],
            "model": eff_model,
            "reasoning_effort": eff_effort,
            "workdir": str(workdir),
            "wave": getattr(args, "wave", "") or "",
            "prompt_protocol": "raw" if getattr(args, "raw_prompt", False) else "delegate_anti_bandaid",
            "task_preview": task_preview or sh_mod.strip_dispatch_discipline(prompt_text)[:300],
            "prompt_preview": prompt_text[:500],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    helpers["append_event"](
        repo,
        run_dir,
        role=args.from_role,
        event="delegate_task",
        summary=args.summary or f"{args.from_role} 派发写任务给扩展成员 {to_harness}",
        body=prompt_text,
        extra={"target": to_harness, "workdir": str(workdir), "job_id": job_id, "wave": getattr(args, "wave", "") or ""},
    )
    try:
        got = hr_mod.call_registered_member(
            reg,
            to_harness,
            folder=str(workdir),
            prompt=prompt_text,
            write=True,
            exec_allowed=True,
            model=eff_model,
            effort=eff_effort,
            firm_effort=bool(getattr(args, "reasoning_effort", "")),
            resume=(args.session_id or "").strip() or None,
            timeout_minutes=max(1.0, float(args.timeout) / 60.0),
        )
    except hr_mod.RegistryError as err:
        if err.code == 2:
            hr_mod.note_member_failure(to_harness, str(err))
        print(json.dumps({"ok": False, "job_id": job_id, "to": to_harness, "error": str(err)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return err.code

    problems = list(got.get("problems") or [])
    final_status = "BLOCKED_OR_FAILED" if problems else "COMPLETED"
    if not problems:
        hr_mod.note_member_success(to_harness)
    jobs_dir = run_dir / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    reply_file = jobs_dir / f"{job_id}-reply.md"
    reply_file.write_text(str(got.get("answer") or ""), encoding="utf-8")

    with helpers["manifest_lock"](run_dir):
        manifest = helpers["load_manifest"](run_dir)
        manifest.setdefault("jobs", []).append(
            {
                "job_id": job_id,
                "wave": getattr(args, "wave", "") or "",
                "label": getattr(args, "label", "") or to_harness,
                "harness": to_harness,
                "kind": got.get("kind", ""),
                "mode": "write",
                "workdir": str(workdir),
                "session_id": got.get("session", ""),
                "reply_file": str(reply_file),
                "log_path": got.get("log_path", ""),
                "status": final_status,
                "problems": problems,
                "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        )
        helpers["save_manifest"](run_dir, manifest)

    out = {
        "ok": not problems,
        "job_id": job_id,
        "to": to_harness,
        "kind": got.get("kind", ""),
        "workdir": str(workdir),
        "session_id": got.get("session", ""),
        "status": final_status,
        "problems": problems,
        "reply_file": str(reply_file),
        "reply": got.get("answer", ""),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else out["reply"])
    return 2 if problems else 0


# ---------- Subcommand Handlers ----------


def register_v2_subcommands(
    sub: argparse._SubParsersAction[Any],
    helpers: dict[str, Callable[..., Any]],
) -> None:
    resolve_run_dir = helpers["resolve_run_dir"]
    load_manifest = helpers["load_manifest"]
    read_prompt_or_body = helpers["read_prompt_or_body"]

    # 1. `harness` subcommand group
    p_hr = sub.add_parser("harness", help="Manage extensible CLI/ACP harness registry (scan/show/add/remove/models/test/reset)")
    hr_sub = p_hr.add_subparsers(dest="harness_cmd", required=True)

    p_hscan = hr_sub.add_parser("scan", help="Scan local machine for 15+ CLI/ACP coding agents")
    p_hscan.add_argument("--json", action="store_true")

    def _cmd_harness_scan(args: argparse.Namespace) -> int:
        res = hr_mod.scan_local_harnesses()
        res_out = {k: v for k, v in res.items() if k != "registry"}
        lines = [f"Registry: {res_out['config_path']} (host={res_out['me'] or 'unknown'})"]
        for mid, m in res_out["members"].items():
            tag = " (self)" if mid == res_out["me"] else ""
            lines.append(f"  - {mid}{tag} [{m['kind']}]: {m.get('label', mid)} -> {m['cmd'][0]}")
        if res_out["unregistered_acp_candidates"]:
            lines.append("Unregistered ACP candidates on PATH: " + ", ".join(res_out["unregistered_acp_candidates"]))
        _print_out(res_out, bool(args.json), "\n".join(lines))
        return 0

    p_hscan.set_defaults(func=_cmd_harness_scan)

    p_hshow = hr_sub.add_parser("show", help="Show registered members, probe status, and built-in/user scenes")
    p_hshow.add_argument("--me", default=None)
    p_hshow.add_argument("--json", action="store_true")

    def _cmd_harness_show(args: argparse.Namespace) -> int:
        reg = hr_mod.load_registry(auto_scan=True)
        me = hr_mod.detect_host_member(reg, args.me)
        scenes = sh_mod.list_scenes()
        out = {
            "ok": True,
            "config_path": str(hr_mod.config_path()),
            "me": me,
            "members": reg["members"],
            "tested": reg["tested"],
            "scenes": [
                {
                    "id": s["id"],
                    "name": s["name"],
                    "access": "write" if s["write"] else "read",
                    "order": sh_mod.member_order_for_scene(reg, s, me),
                    "is_user_override": s.get("is_user_override", False),
                }
                for s in scenes
            ],
        }
        _print_out(out, bool(args.json))
        return 0

    p_hshow.set_defaults(func=_cmd_harness_show)

    p_hadd = hr_sub.add_parser("add", help="Register a custom CLI/ACP member (supports --env-file)")
    p_hadd.add_argument("name")
    p_hadd.add_argument("kind", choices=hr_mod.VALID_KINDS)
    p_hadd.add_argument("--model", default="")
    p_hadd.add_argument("--effort", default="")
    p_hadd.add_argument("--env-file", default="")
    p_hadd.add_argument("--short", default="")
    p_hadd.add_argument("--label", default="")
    p_hadd.add_argument("cmd", nargs=argparse.REMAINDER, help="Launch command (prefix with -- if args collide)")
    p_hadd.add_argument("--json", action="store_true")

    def _cmd_harness_add(args: argparse.Namespace) -> int:
        cmd_list = list(args.cmd)
        if cmd_list and cmd_list[0] == "--":
            cmd_list = cmd_list[1:]
        res = hr_mod.add_member(
            args.name,
            args.kind,
            cmd_list,
            model=args.model,
            effort=args.effort,
            env_file=args.env_file,
            short=args.short,
            label=args.label,
        )
        _print_out(res, bool(args.json))
        return 0

    p_hadd.set_defaults(func=_cmd_harness_add)

    p_hrm = hr_sub.add_parser("remove", help="Remove a member from registry")
    p_hrm.add_argument("name")
    p_hrm.add_argument("--json", action="store_true")
    p_hrm.set_defaults(func=lambda a: (_print_out(hr_mod.remove_member(a.name), bool(a.json)) or 0))

    p_hmod = hr_sub.add_parser("models", help="List available models/efforts for a registered member (live ACP probe)")
    p_hmod.add_argument("name")
    p_hmod.add_argument("--json", action="store_true")
    p_hmod.set_defaults(
        func=lambda a: (_print_out(hr_mod.query_member_models(hr_mod.load_registry(auto_scan=True), a.name), bool(a.json)) or 0)
    )

    p_htest = hr_sub.add_parser("test", help="Probe answer and write capabilities in isolated temp directories")
    p_htest.add_argument("members", nargs="*")
    p_htest.add_argument("--timeout-min", type=float, default=3.0)
    p_htest.add_argument("--json", action="store_true")
    p_htest.set_defaults(
        func=lambda a: (
            _print_out(
                hr_mod.probe_members(hr_mod.load_registry(auto_scan=True), a.members or None, timeout_minutes=a.timeout_min),
                bool(a.json),
            )
            or 0
        )
    )

    p_hrst = hr_sub.add_parser("reset", help="Clear registry and runtime cooldown state (preserves user scenes)")
    p_hrst.add_argument("--json", action="store_true")
    p_hrst.set_defaults(func=lambda a: (_print_out(hr_mod.reset_registry(), bool(a.json)) or 0))

    # 2. `worktree` subcommand group
    p_wt = sub.add_parser("worktree", help="Managed Git worktrees and multi-solution Arena compare/merge")
    wt_sub = p_wt.add_subparsers(dest="worktree_cmd", required=True)

    p_wtc = wt_sub.add_parser("create", help="Create an isolated git worktree with auto-exclude")
    p_wtc.add_argument("--repo", default=".")
    p_wtc.add_argument("--name", required=True)
    p_wtc.add_argument("--base", default="HEAD")
    p_wtc.add_argument("--dir", dest="target_dir", default="")
    p_wtc.add_argument("--branch", default="")
    p_wtc.add_argument("--slug", default="loop")
    p_wtc.add_argument("--json", action="store_true")
    p_wtc.set_defaults(
        func=lambda a: (
            _print_out(
                wops_mod.create_worktree(
                    Path(a.repo),
                    a.name,
                    base_ref=a.base,
                    target_dir=Path(a.target_dir) if a.target_dir else None,
                    branch=a.branch or None,
                    slug=a.slug,
                ),
                bool(a.json),
            )
            or 0
        )
    )

    p_wtl = wt_sub.add_parser("list", help="List managed worktrees and dirty status")
    p_wtl.add_argument("--repo", default=".")
    p_wtl.add_argument("--json", action="store_true")
    p_wtl.set_defaults(func=lambda a: (_print_out(wops_mod.list_worktrees(Path(a.repo)), bool(a.json)) or 0))

    p_wtd = wt_sub.add_parser("diff", help="Show diff summary for a worktree vs base")
    p_wtd.add_argument("--repo", default=".")
    p_wtd.add_argument("--name", required=True)
    p_wtd.add_argument("--base", default=None)
    p_wtd.add_argument("--json", action="store_true")
    p_wtd.set_defaults(
        func=lambda a: (_print_out(wops_mod.diff_worktree(Path(a.repo), a.name, base_ref=a.base), bool(a.json)) or 0)
    )

    p_wtcmp = wt_sub.add_parser("compare", help="Side-by-side Arena comparison across multiple candidate worktrees")
    p_wtcmp.add_argument("--repo", default=".")
    p_wtcmp.add_argument("--names", required=True, help="Comma-separated worktree names")
    p_wtcmp.add_argument("--base", default=None)
    p_wtcmp.add_argument("--check-cmd", default="", help="Optional command executed inside each candidate worktree")
    p_wtcmp.add_argument("--timeout", type=int, default=120)
    p_wtcmp.add_argument("--json", action="store_true")

    def _cmd_wt_compare(a: argparse.Namespace) -> int:
        names = [x.strip() for x in a.names.split(",") if x.strip()]
        res = wops_mod.compare_worktrees(
            Path(a.repo), names, base_ref=a.base, check_cmd=a.check_cmd, check_timeout=a.timeout
        )
        _print_out(res, bool(a.json), res["markdown_table"])
        return 0

    p_wtcmp.set_defaults(func=_cmd_wt_compare)

    p_wtm = wt_sub.add_parser("merge", help="Safely merge winning worktree branch into main repo")
    p_wtm.add_argument("--repo", default=".")
    p_wtm.add_argument("--name", required=True)
    p_wtm.add_argument("--strategy", choices=("merge", "ff-only", "no-ff"), default="merge")
    p_wtm.add_argument("--message", default="")
    p_wtm.add_argument("--json", action="store_true")
    p_wtm.set_defaults(
        func=lambda a: (
            _print_out(
                wops_mod.merge_worktree(Path(a.repo), a.name, strategy=a.strategy, commit_message=a.message),
                bool(a.json),
            )
            or 0
        )
    )

    p_wtcl = wt_sub.add_parser("cleanup", help="Safely remove a worktree via git worktree remove (never rm)")
    p_wtcl.add_argument("--repo", default=".")
    p_wtcl.add_argument("--name", required=True)
    p_wtcl.add_argument("--delete-branch", action="store_true")
    p_wtcl.add_argument("--force", action="store_true")
    p_wtcl.add_argument("--json", action="store_true")
    p_wtcl.set_defaults(
        func=lambda a: (
            _print_out(
                wops_mod.cleanup_worktree(Path(a.repo), a.name, force=bool(a.force), delete_branch=bool(a.delete_branch)),
                bool(a.json),
            )
            or 0
        )
    )

    # 3. `checkpoint` subcommand group (Hidden Git Refs)
    p_chk = sub.add_parser("checkpoint", help="Non-polluting hidden Git Ref checkpoints (save/list/diff/restore)")
    chk_sub = p_chk.add_subparsers(dest="checkpoint_cmd", required=True)

    p_chks = chk_sub.add_parser("save", help="Snapshot working tree into hidden ref without polluting git log")
    p_chks.add_argument("--repo", default=".")
    p_chks.add_argument("--workdir", default="")
    p_chks.add_argument("--run-id", default="manual")
    p_chks.add_argument("--label", default="turn")
    p_chks.add_argument("--json", action="store_true")
    p_chks.set_defaults(
        func=lambda a: (
            _print_out(
                wops_mod.save_checkpoint(
                    Path(a.repo), a.run_id, a.label, workdir=Path(a.workdir) if a.workdir else None
                ),
                bool(a.json),
            )
            or 0
        )
    )

    p_chkl = chk_sub.add_parser("list", help="List hidden Git Ref checkpoints")
    p_chkl.add_argument("--repo", default=".")
    p_chkl.add_argument("--run-id", default=None)
    p_chkl.add_argument("--json", action="store_true")
    p_chkl.set_defaults(
        func=lambda a: (_print_out(wops_mod.list_checkpoints(Path(a.repo), run_id=a.run_id), bool(a.json)) or 0)
    )

    p_chkd = chk_sub.add_parser("diff", help="Show exact diff between two checkpoints")
    p_chkd.add_argument("--repo", default=".")
    p_chkd.add_argument("--from-ref", required=True)
    p_chkd.add_argument("--to-ref", required=True)
    p_chkd.add_argument("--json", action="store_true")

    def _cmd_chk_diff(a: argparse.Namespace) -> int:
        res = wops_mod.diff_checkpoints(Path(a.repo), a.from_ref, a.to_ref)
        _print_out(res, bool(a.json), res["diff_stat"] + "\n\n" + res["diff"])
        return 0

    p_chkd.set_defaults(func=_cmd_chk_diff)

    p_chkr = chk_sub.add_parser("restore", help="Restore working tree to checkpoint (quarantines extra files safely)")
    p_chkr.add_argument("--repo", default=".")
    p_chkr.add_argument("--workdir", default="")
    p_chkr.add_argument("--ref", required=True)
    p_chkr.add_argument("--run-id", default="restore")
    p_chkr.add_argument("--no-backup", action="store_true")
    p_chkr.add_argument("--json", action="store_true")
    p_chkr.set_defaults(
        func=lambda a: (
            _print_out(
                wops_mod.restore_checkpoint(
                    Path(a.repo),
                    a.ref,
                    run_id=a.run_id,
                    workdir=Path(a.workdir) if a.workdir else None,
                    safety_backup=not bool(a.no_backup),
                ),
                bool(a.json),
            )
            or 0
        )
    )

    # 4. `cast` subcommand (Declarative scenes)
    p_cast = sub.add_parser("cast", help="Invoke another harness with declarative scenes (plan/check/work/review/ask)")
    p_cast.add_argument("scene", help="Scene name (plan, check, work, review, ask, or custom in ~/.config/harness-loop/scenes)")
    p_cast.add_argument("--repo", default=".")
    p_cast.add_argument("--workdir", default="")
    p_cast.add_argument("--task", default="")
    p_cast.add_argument("--task-file", default="")
    p_cast.add_argument("--to", default="", help="Target member(s), comma-separated for parallel read-only casting")
    p_cast.add_argument("--me", default=None, help="Current host member to skip")
    p_cast.add_argument("--resume", default="", help="Session ref (<member>:<sid>)")
    p_cast.add_argument("--diff", dest="diff_base", default=None, help="Explicit git base ref or HEAD")
    p_cast.add_argument("--model", default="")
    p_cast.add_argument("--effort", default="")
    p_cast.add_argument("--allow-dirty", action="store_true")
    p_cast.add_argument("--with-learnings", action="store_true", help="Auto-inject relevant lessons from .agent-loop/learnings.md")
    p_cast.add_argument("--timeout-min", type=float, default=hr_mod.DEFAULT_TIMEOUT_MINUTES)
    p_cast.add_argument("--force", action="store_true")
    p_cast.add_argument("--json", action="store_true")

    def _cmd_cast(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        target_dir = Path(a.workdir).resolve() if a.workdir else repo
        task_text = read_prompt_or_body(a.task, a.task_file)
        to_list = [x.strip() for x in a.to.split(",") if x.strip()] if a.to else None
        learnings_block = ""
        if a.with_learnings:
            hits = wb_mod.search_learnings(repo, task_text)
            learnings_block = wb_mod.format_learnings_injection(hits)
        res = sh_mod.run_cast(
            a.scene,
            target_dir,
            task_text,
            to_members=to_list,
            me=a.me,
            resume_ref=a.resume,
            diff_base=a.diff_base,
            model=a.model,
            effort=a.effort,
            allow_dirty=bool(a.allow_dirty),
            force=bool(a.force),
            timeout_minutes=a.timeout_min,
            learnings_block=learnings_block,
        )
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for item in res["results"]:
                print(f"=== {item['member']} ({'OK' if item['ok'] else 'FAIL'}, {item['duration_sec']}s) ===")
                print(item.get("answer") or item.get("error") or "")
            if res["guard_triggered"]:
                print("\n[GUARD TRIGGERED] " + " | ".join(res["guard_reasons"]), file=sys.stderr)
        return int(res["exit_code"])

    p_cast.set_defaults(func=_cmd_cast)

    # 5. `handoff` subcommand (Cross-harness Portable Handoff OR Coordinator self-handover)
    p_ho = sub.add_parser("handoff", help="Build budgeted cross-harness Portable Handoff OR Coordinator self-handover packet")
    p_ho.add_argument("--repo", default=".")
    p_ho.add_argument("--run-id", default=None)
    p_ho.add_argument("--coordinator", action="store_true", help="Generate Coordinator self-handover page before rotating coordinator context")
    p_ho.add_argument("--doing-now", default="", help="One-line coordinator current status (with --coordinator)")
    p_ho.add_argument("--from-window", default="coordinator")
    p_ho.add_argument("--from-job", default="")
    p_ho.add_argument("--to", dest="to_harness", default="")
    p_ho.add_argument("--workdir", default="")
    p_ho.add_argument("--instruction", default="")
    p_ho.add_argument("--instruction-file", default="")
    p_ho.add_argument("--token-budget", type=int, default=sh_mod.DEFAULT_HANDOFF_TOKEN_BUDGET)
    p_ho.add_argument("--with-learnings", action="store_true")
    p_ho.add_argument("--json", action="store_true")

    def _cmd_handoff(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        run_dir = resolve_run_dir(repo, a.run_id)
        manifest = load_manifest(run_dir)
        if a.coordinator:
            res = cop_mod.build_coordinator_handover(
                repo,
                run_dir,
                manifest,
                doing_now=a.doing_now,
                from_window=a.from_window,
            )
            _print_out(res, bool(a.json), f"Coordinator handover written to: {res['latest_handover_file']}\nNext prompt: {res['first_message']}")
            return 0
        if not a.to_harness:
            raise ValueError("Specify --to <target_harness> (or pass --coordinator for coordinator self-handover)")
        inst = read_prompt_or_body(a.instruction, a.instruction_file) if (a.instruction or a.instruction_file) else ""
        open_findings = wb_mod.list_open_findings(run_dir)
        learnings = wb_mod.search_learnings(repo, inst or str(manifest.get("slug") or "")) if a.with_learnings else []
        res = sh_mod.build_portable_handoff(
            repo,
            run_dir,
            manifest,
            to_harness=a.to_harness,
            from_job_id=a.from_job,
            instruction=inst,
            workdir=Path(a.workdir) if a.workdir else None,
            token_budget=a.token_budget,
            open_findings=open_findings,
            learnings=learnings,
        )
        _print_out(res, bool(a.json), f"Handoff written to: {res['handoff_file']} (~{res['estimated_tokens']} tokens)")
        return 0

    p_ho.set_defaults(func=_cmd_handoff)

    # 6. `task` subcommand group (DAG board + Findings + Learnings)
    p_tk = sub.add_parser("task", help="Structured Task DAG board, line-level review findings, and compound learnings")
    tk_sub = p_tk.add_subparsers(dest="task_cmd", required=True)

    p_tadd = tk_sub.add_parser("add", help="Add a task node to the run DAG board")
    p_tadd.add_argument("--repo", default=".")
    p_tadd.add_argument("--run-id", default=None)
    p_tadd.add_argument("--id", dest="task_id", default="")
    p_tadd.add_argument("--title", required=True)
    p_tadd.add_argument("--desc", default="")
    p_tadd.add_argument("--depends-on", default="", help="Comma-separated upstream task IDs")
    p_tadd.add_argument("--assignee", default="")
    p_tadd.add_argument("--track", default="")
    p_tadd.add_argument("--wave", default="")
    p_tadd.add_argument("--column", choices=wb_mod.COLUMN_ORDER, default="todo")
    p_tadd.add_argument("--worktree", default="")
    p_tadd.add_argument("--json", action="store_true")

    def _cmd_task_add(a: argparse.Namespace) -> int:
        rd = resolve_run_dir(Path(a.repo).resolve(), a.run_id)
        deps = [d.strip() for d in a.depends_on.split(",") if d.strip()]
        res = wb_mod.add_task(
            rd,
            a.title,
            task_id=a.task_id,
            description=a.desc,
            depends_on=deps,
            assignee=a.assignee,
            track=a.track,
            wave=a.wave,
            column=a.column,
            worktree=a.worktree,
        )
        _print_out(res, bool(a.json))
        return 0

    p_tadd.set_defaults(func=_cmd_task_add)

    p_tlst = tk_sub.add_parser("list", help="Show Task DAG board and finding summary")
    p_tlst.add_argument("--repo", default=".")
    p_tlst.add_argument("--run-id", default=None)
    p_tlst.add_argument("--json", action="store_true")
    p_tlst.set_defaults(
        func=lambda a: (_print_out(wb_mod.list_board(resolve_run_dir(Path(a.repo).resolve(), a.run_id)), bool(a.json)) or 0)
    )

    p_trdy = tk_sub.add_parser("ready", help="List tasks whose DAG dependencies are satisfied")
    p_trdy.add_argument("--repo", default=".")
    p_trdy.add_argument("--run-id", default=None)
    p_trdy.add_argument("--json", action="store_true")
    p_trdy.set_defaults(
        func=lambda a: (_print_out(wb_mod.get_ready_tasks(resolve_run_dir(Path(a.repo).resolve(), a.run_id)), bool(a.json)) or 0)
    )

    p_tmv = tk_sub.add_parser("move", help="Move a task across workflow columns with DAG & finding gates")
    p_tmv.add_argument("--repo", default=".")
    p_tmv.add_argument("--run-id", default=None)
    p_tmv.add_argument("--id", dest="task_id", required=True)
    p_tmv.add_argument("--to", dest="to_column", choices=wb_mod.COLUMN_ORDER, required=True)
    p_tmv.add_argument("--assignee", default=None)
    p_tmv.add_argument("--job-id", default="")
    p_tmv.add_argument("--note", default="")
    p_tmv.add_argument("--blocked-reason", default="")
    p_tmv.add_argument("--force", action="store_true")
    p_tmv.add_argument("--json", action="store_true")
    p_tmv.set_defaults(
        func=lambda a: (
            _print_out(
                wb_mod.move_task(
                    resolve_run_dir(Path(a.repo).resolve(), a.run_id),
                    a.task_id,
                    a.to_column,
                    note=a.note,
                    assignee=a.assignee,
                    job_id=a.job_id,
                    blocked_reason=a.blocked_reason,
                    force=bool(a.force),
                ),
                bool(a.json),
            )
            or 0
        )
    )

    p_tfa = tk_sub.add_parser("finding-add", help="Record a line-level review finding (file:line + severity + root_cause)")
    p_tfa.add_argument("--repo", default=".")
    p_tfa.add_argument("--run-id", default=None)
    p_tfa.add_argument("--task-id", default="")
    p_tfa.add_argument("--file", dest="file_path", required=True)
    p_tfa.add_argument("--line", type=int, default=0)
    p_tfa.add_argument("--severity", choices=wb_mod.VALID_SEVERITIES, default="BLOCKING")
    p_tfa.add_argument("--root-cause", default="")
    p_tfa.add_argument("--summary", required=True)
    p_tfa.add_argument("--reviewer", default="")
    p_tfa.add_argument("--json", action="store_true")
    p_tfa.set_defaults(
        func=lambda a: (
            _print_out(
                wb_mod.add_finding(
                    resolve_run_dir(Path(a.repo).resolve(), a.run_id),
                    file_path=a.file_path,
                    line=a.line,
                    severity=a.severity,
                    summary=a.summary,
                    root_cause=a.root_cause,
                    task_id=a.task_id,
                    reviewer=a.reviewer,
                ),
                bool(a.json),
            )
            or 0
        )
    )

    p_tfr = tk_sub.add_parser("finding-resolve", help="Resolve a review finding (fixed/wontfix/deferred)")
    p_tfr.add_argument("--repo", default=".")
    p_tfr.add_argument("--run-id", default=None)
    p_tfr.add_argument("--id", dest="finding_id", required=True)
    p_tfr.add_argument("--status", choices=("fixed", "wontfix", "deferred"), default="fixed")
    p_tfr.add_argument("--resolution", default="")
    p_tfr.add_argument("--json", action="store_true")
    p_tfr.set_defaults(
        func=lambda a: (
            _print_out(
                wb_mod.resolve_finding(
                    resolve_run_dir(Path(a.repo).resolve(), a.run_id),
                    a.finding_id,
                    status=a.status,
                    resolution=a.resolution,
                ),
                bool(a.json),
            )
            or 0
        )
    )

    p_trb = tk_sub.add_parser("rework-brief", help="Generate root-cause grouped rework brief from open findings")
    p_trb.add_argument("--repo", default=".")
    p_trb.add_argument("--run-id", default=None)
    p_trb.add_argument("--task-id", default="")
    p_trb.add_argument("--json", action="store_true")

    def _cmd_rework_brief(a: argparse.Namespace) -> int:
        res = wb_mod.build_rework_brief(resolve_run_dir(Path(a.repo).resolve(), a.run_id), task_id=a.task_id)
        _print_out(res, bool(a.json), res["brief"])
        return 0

    p_trb.set_defaults(func=_cmd_rework_brief)

    p_tret = tk_sub.add_parser("retro", help="Extract durable cross-run learnings into .agent-loop/learnings.md")
    p_tret.add_argument("--repo", default=".")
    p_tret.add_argument("--run-id", default=None)
    p_tret.add_argument("--lesson", action="append", default=[], help="Optional manual lesson (repeatable)")
    p_tret.add_argument("--tag", action="append", default=[])
    p_tret.add_argument("--json", action="store_true")

    def _cmd_retro(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        rd = resolve_run_dir(repo, a.run_id)
        manifest = load_manifest(rd)
        res = wb_mod.run_retro(repo, rd, manifest, manual_lessons=a.lesson, tags=a.tag)
        _print_out(res, bool(a.json))
        return 0

    p_tret.set_defaults(func=_cmd_retro)

    p_tlrn = tk_sub.add_parser("learnings", help="Search compound repo learnings by keyword")
    p_tlrn.add_argument("--repo", default=".")
    p_tlrn.add_argument("--query", default="")
    p_tlrn.add_argument("--limit", type=int, default=5)
    p_tlrn.add_argument("--json", action="store_true")

    def _cmd_learnings(a: argparse.Namespace) -> int:
        hits = wb_mod.search_learnings(Path(a.repo).resolve(), a.query, limit=a.limit)
        _print_out({"ok": True, "count": len(hits), "learnings": hits}, bool(a.json), wb_mod.format_learnings_injection(hits))
        return 0

    p_tlrn.set_defaults(func=_cmd_learnings)

    p_tda = tk_sub.add_parser("decision-add", help="Queue a pending human decision (batched, never interrupts mid-wave)")
    p_tda.add_argument("--repo", default=".")
    p_tda.add_argument("--run-id", default=None)
    p_tda.add_argument("--question", required=True)
    p_tda.add_argument("--option", action="append", required=True, help="Option text (repeatable)")
    p_tda.add_argument("--recommended", default="")
    p_tda.add_argument("--raised-by", default="")
    p_tda.add_argument("--task-id", default="")
    p_tda.add_argument("--json", action="store_true")
    p_tda.set_defaults(
        func=lambda a: (
            _print_out(
                wb_mod.add_decision(
                    resolve_run_dir(Path(a.repo).resolve(), a.run_id),
                    a.question,
                    options=a.option,
                    recommended=a.recommended,
                    raised_by=a.raised_by,
                    task_id=a.task_id,
                ),
                bool(a.json),
            )
            or 0
        )
    )

    p_tdl = tk_sub.add_parser("decision-list", help="List pending/decided human decision items")
    p_tdl.add_argument("--repo", default=".")
    p_tdl.add_argument("--run-id", default=None)
    p_tdl.add_argument("--pending-only", action="store_true")
    p_tdl.add_argument("--json", action="store_true")
    p_tdl.set_defaults(
        func=lambda a: (
            _print_out(
                wb_mod.list_decisions(resolve_run_dir(Path(a.repo).resolve(), a.run_id), pending_only=bool(a.pending_only)),
                bool(a.json),
            )
            or 0
        )
    )

    p_tdr = tk_sub.add_parser("decision-resolve", help="Record human choice for a pending decision")
    p_tdr.add_argument("--repo", default=".")
    p_tdr.add_argument("--run-id", default=None)
    p_tdr.add_argument("--id", dest="decision_id", required=True)
    p_tdr.add_argument("--choice", required=True)
    p_tdr.add_argument("--json", action="store_true")
    p_tdr.set_defaults(
        func=lambda a: (
            _print_out(
                wb_mod.resolve_decision(resolve_run_dir(Path(a.repo).resolve(), a.run_id), a.decision_id, choice=a.choice),
                bool(a.json),
            )
            or 0
        )
    )

    # 7. `serve` subcommand (Loopback Hook Receiver + Live Web Dashboard)
    p_srv = sub.add_parser("serve", help="Start loopback Hook HTTP receiver + lightweight live Web Dashboard (127.0.0.1)")
    p_srv.add_argument("--repo", default=".")
    p_srv.add_argument("--run-id", default=None)
    p_srv.add_argument("--port", type=int, default=8765)
    p_srv.add_argument("--token", default="")

    def _cmd_serve(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        rd = resolve_run_dir(repo, a.run_id)
        srv = live_mod.LiveServer(repo, rd, port=a.port, token=a.token)
        info = {
            "ok": True,
            "dashboard_url": srv.base_url,
            "hook_url": srv.hook_url,
            "metadata_file": str(rd / live_mod.LIVE_SERVER_FILE),
        }
        print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
        srv.serve_forever()
        return 0

    p_srv.set_defaults(func=_cmd_serve)

    # 9. `hooks` subcommand (Generate dead-endpoint-safe hook snippets & emit live hook events)
    p_hk = sub.add_parser("hooks", help="Generate Claude/Codex/shell hook snippets or emit live hook events")
    hk_sub = p_hk.add_subparsers(dest="hooks_cmd", required=True)
    p_hks = hk_sub.add_parser("snippet", help="Print curl --max-time 1.5 hook snippets")
    p_hks.add_argument("--repo", default=".")
    p_hks.add_argument("--run-id", default=None)
    p_hks.add_argument("--url", default="")
    p_hks.add_argument("--token", default="")
    p_hks.add_argument("--json", action="store_true")

    def _cmd_hooks_snippet(a: argparse.Namespace) -> int:
        url = a.url
        tok = a.token
        repo = Path(a.repo).expanduser().resolve()
        if not (url and tok):
            candidates: list[Path] = []
            try:
                rd = resolve_run_dir(repo, a.run_id)
                candidates.append(rd / live_mod.LIVE_SERVER_FILE)
            except Exception:
                pass
            if not a.run_id:
                candidates.append(repo / ".agent-loop" / "live" / live_mod.LIVE_SERVER_FILE)
            for meta_file in candidates:
                if not meta_file.is_file():
                    continue
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        url = url or str(meta.get("hook_url") or "")
                        tok = tok or str(meta.get("token") or "")
                    if url and tok:
                        break
                except Exception:
                    continue
        url = url or "http://127.0.0.1:8765/api/hooks/event"
        tok = tok or "<LIVE_SERVER_TOKEN>"
        res = live_mod.generate_hook_snippets(url, tok)
        _print_out(res, bool(a.json))
        return 0

    p_hks.set_defaults(func=_cmd_hooks_snippet)

    p_hke = hk_sub.add_parser(
        "emit",
        help="Emit live telemetry hook event to active LiveServer (degrades fast when absent)",
    )
    p_hke.add_argument("--repo", default=".")
    p_hke.add_argument("--harness", default="unknown")
    p_hke.add_argument("--event", default="")
    p_hke.add_argument("--status", default="")
    p_hke.add_argument("--session-id", default="")
    p_hke.add_argument("--job-id", default="")
    p_hke.add_argument("--tool-name", default="")
    p_hke.add_argument("payload_args", nargs="*", help="Optional trailing JSON payload (e.g. Codex notify)")
    p_hke.add_argument("--json", action="store_true")

    def _cmd_hooks_emit(a: argparse.Namespace) -> int:
        res = setup_mod.emit_live_hook(
            repo=a.repo,
            harness=a.harness,
            event=a.event,
            status=a.status,
            session_id=a.session_id,
            job_id=a.job_id,
            tool_name=a.tool_name,
            payload_args=a.payload_args,
        )
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    p_hke.set_defaults(func=_cmd_hooks_emit)

    # 10. `notify` subcommand
    p_nt = sub.add_parser("notify", help="Send macOS or Webhook/Lark notification (bounded timeout, non-fatal)")
    p_nt.add_argument("--title", required=True)
    p_nt.add_argument("--message", required=True)
    p_nt.add_argument("--level", choices=("info", "warning", "error"), default="info")
    p_nt.add_argument("--event", default="manual")
    p_nt.add_argument("--webhook", default="")
    p_nt.add_argument("--macos", action="store_true")
    p_nt.add_argument("--json", action="store_true")
    p_nt.set_defaults(
        func=lambda a: (
            _print_out(
                live_mod.dispatch_notification(
                    a.title,
                    a.message,
                    level=a.level,
                    event=a.event,
                    webhook_url=a.webhook,
                    enable_macos=bool(a.macos),
                ),
                bool(a.json),
            )
            or 0
        )
    )

    # 11. `context` subcommand (Cross-harness session context size & rotation advice)
    p_ctx = sub.add_parser("context", help="Measure live Claude/Codex session context tokens and flag rotation thresholds")
    p_ctx.add_argument("--repo", default=".")
    p_ctx.add_argument("--hours", type=float, default=3.0)
    p_ctx.add_argument("--over", type=int, default=None, help="Only show sessions >= N tokens")
    p_ctx.add_argument("--stage-threshold", type=int, default=cop_mod.DEFAULT_STAGE_ROTATE_TOKENS)
    p_ctx.add_argument("--hard-threshold", type=int, default=cop_mod.DEFAULT_HARD_ROTATE_TOKENS)
    p_ctx.add_argument("--json", action="store_true")

    def _cmd_context(a: argparse.Namespace) -> int:
        res = cop_mod.scan_context_sizes(
            Path(a.repo),
            hours=a.hours,
            over=a.over,
            stage_threshold=a.stage_threshold,
            hard_threshold=a.hard_threshold,
        )
        lines = [f"{'harness':<7} {'session':<8} {'dir':<24} {'context':>8}  {'advice':<16} last"]
        for s in res["sessions"]:
            lines.append(
                f"{s['harness']:<7} {s['session_short']:<8} {s['where'][:24]:<24} {s['context_k']:>7.0f}k  {s['advice']:<16} {s['last_change']}"
            )
        if not res["sessions"]:
            lines = [f"No active Claude/Codex sessions matched in the last {a.hours:g}h."]
        _print_out(res, bool(a.json), "\n".join(lines))
        return 0

    p_ctx.set_defaults(func=_cmd_context)

    # 12. `slot` subcommand (Machine-wide Heavy-Work Slot FIFO Queue)
    p_slot = sub.add_parser("slot", help="Manage heavy-work mutual-exclusion slot queue (cargo test / full build / e2e)")
    slot_sub = p_slot.add_subparsers(dest="slot_cmd", required=True)

    p_sreq = slot_sub.add_parser("request", help="Request heavy-work slot (grants immediately or queues FIFO)")
    p_sreq.add_argument("--repo", default=".")
    p_sreq.add_argument("--owner", required=True)
    p_sreq.add_argument("--command", default="")
    p_sreq.add_argument("--pid", type=int, default=0)
    p_sreq.add_argument("--ttl-sec", type=int, default=1800)
    p_sreq.add_argument("--capacity", type=int, default=None)
    p_sreq.add_argument("--json", action="store_true")
    p_sreq.set_defaults(
        func=lambda a: (
            _print_out(
                cop_mod.slot_request(
                    Path(a.repo), a.owner, command=a.command, pid=a.pid, ttl_sec=a.ttl_sec, capacity=a.capacity
                ),
                bool(a.json),
            )
            or 0
        )
    )

    p_srel = slot_sub.add_parser("release", help="Release held heavy-work slot and promote next queued worker")
    p_srel.add_argument("--repo", default=".")
    p_srel.add_argument("--owner", required=True)
    p_srel.add_argument("--result", default="")
    p_srel.add_argument("--json", action="store_true")
    p_srel.set_defaults(
        func=lambda a: (_print_out(cop_mod.slot_release(Path(a.repo), a.owner, result=a.result), bool(a.json)) or 0)
    )

    p_sstat = slot_sub.add_parser("status", help="Show active slot holders and waiting queue (auto-reclaims dead PIDs)")
    p_sstat.add_argument("--repo", default=".")
    p_sstat.add_argument("--json", action="store_true")
    p_sstat.set_defaults(func=lambda a: (_print_out(cop_mod.slot_status(Path(a.repo)), bool(a.json)) or 0))

    # 13. `git-guard` subcommand (Worker Git Policy checker + Claude PreToolUse Hook)
    p_gg = sub.add_parser("git-guard", help="Hard worker Git policy guard (check / Claude PreToolUse hook / snippet)")
    gg_sub = p_gg.add_subparsers(dest="git_guard_cmd", required=True)

    p_ggc = gg_sub.add_parser("check", help="Check whether a shell/git command obeys worker branch guardrails")
    p_ggc.add_argument("--cmd", required=True)
    p_ggc.add_argument("--branch", default="")
    p_ggc.add_argument("--base", default="")
    p_ggc.add_argument("--current-branch", default="")
    p_ggc.add_argument("--allow-push-own", action="store_true")
    p_ggc.add_argument("--json", action="store_true")

    def _cmd_gg_check(a: argparse.Namespace) -> int:
        res = cop_mod.check_git_policy(
            a.cmd,
            worker_branch=a.branch,
            base_branch=a.base,
            allow_push_own_branch=bool(a.allow_push_own),
            current_checked_out_branch=a.current_branch,
        )
        _print_out(res, bool(a.json), "ALLOW" if res["allowed"] else f"BLOCK: {res['reason']}")
        return 0 if res["allowed"] else 2

    p_ggc.set_defaults(func=_cmd_gg_check)

    p_ggh = gg_sub.add_parser("hook", help="Claude Code PreToolUse Bash hook entrypoint (reads JSON from stdin; exit 2 blocks)")

    def _cmd_gg_hook(_a: argparse.Namespace) -> int:
        code, msg = cop_mod.run_claude_pretooluse_hook(sys.stdin.read())
        if msg:
            sys.stderr.write(msg)
        return code

    p_ggh.set_defaults(func=_cmd_gg_hook)

    p_ggs = gg_sub.add_parser("snippet", help="Print Claude Code --settings PreToolUse hook JSON")
    p_ggs.add_argument("--json", action="store_true")
    p_ggs.set_defaults(
        func=lambda a: (_print_out(cop_mod.generate_git_guard_settings(LOOPCTL_PATH), True) or 0)
    )

    # 14. `batch` subcommand (Idempotent batch skeleton + black-box handoff pages)
    p_bt = sub.add_parser("batch", help="Generate idempotent wave briefs, first messages, and worker black-box handoff pages")
    bt_sub = p_bt.add_subparsers(dest="batch_cmd", required=True)
    p_bti = bt_sub.add_parser("init", help="Create common.md, <worker>.md, msg-<worker>.txt, and handoff/<worker>.md (never overwrites)")
    p_bti.add_argument("--repo", default=".")
    p_bti.add_argument("--run-id", default=None)
    p_bti.add_argument("--batch-dir", default="")
    p_bti.add_argument("--boss", default="coordinator")
    p_bti.add_argument("--workers", required=True, help="Comma-separated worker names")
    p_bti.add_argument("--intent", default="", help="Verbatim user intent")
    p_bti.add_argument("--dry-run", action="store_true")
    p_bti.add_argument("--json", action="store_true")

    def _cmd_batch_init(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        try:
            rd = resolve_run_dir(repo, a.run_id)
        except Exception:
            rd = repo / ".agent-loop" / "default"
        bdir = Path(a.batch_dir).resolve() if a.batch_dir else (rd / "batch")
        hdir = rd / "handoff"
        workers = [w.strip() for w in a.workers.split(",") if w.strip()]
        res = cop_mod.scaffold_batch(
            bdir, boss=a.boss, workers=workers, handoff_dir=hdir, intent=a.intent, dry_run=bool(a.dry_run)
        )
        _print_out(res, bool(a.json))
        return 0

    p_bti.set_defaults(func=_cmd_batch_init)

    # 15. `wrapup` subcommand (Structured acceptance pre-flight: allowlist + secrets + slots + rebase + findings)
    p_wu = sub.add_parser("wrapup", help="Run structured worker wrap-up gate (allowlist, secret scan, slots, base drift, findings)")
    p_wu.add_argument("--repo", default=".")
    p_wu.add_argument("--run-id", default=None)
    p_wu.add_argument("--workdir", default="")
    p_wu.add_argument("--base", default="")
    p_wu.add_argument("--allow", action="append", default=[], help="Allowed file glob/dir prefix (repeatable)")
    p_wu.add_argument("--handoff-file", default="")
    p_wu.add_argument("--json", action="store_true")

    def _cmd_wrapup(a: argparse.Namespace) -> int:
        repo = Path(a.repo).resolve()
        rd: Optional[Path] = None
        try:
            rd = resolve_run_dir(repo, a.run_id)
        except Exception:
            rd = None
        res = cop_mod.run_wrapup_check(
            repo,
            rd,
            workdir=Path(a.workdir) if a.workdir else None,
            base_ref=a.base,
            allowlist=a.allow or None,
            handoff_file=Path(a.handoff_file) if a.handoff_file else None,
        )
        _print_out(res, bool(a.json))
        return 0 if res["ok"] else 2

    p_wu.set_defaults(func=_cmd_wrapup)

    # 16. `scene` subcommand group (Declarative scene directory management & spoken routing)
    p_sc = sub.add_parser("scene", help="Inspect, customize, or create declarative Markdown scenes (scenes/*.md)")
    sc_sub = p_sc.add_subparsers(dest="scene_cmd", required=True)

    p_scshow = sc_sub.add_parser("show", help="Show spoken triggers, routing order, and effective model/effort per scene")
    p_scshow.add_argument("--me", default=None)
    p_scshow.add_argument("--json", action="store_true")

    def _cmd_scene_show(a: argparse.Namespace) -> int:
        reg = hr_mod.load_registry(auto_scan=True)
        res = sh_mod.render_spoken_guide(reg, me=a.me)
        _print_out(res, bool(a.json), res["guide_text"])
        return 0

    p_scshow.set_defaults(func=_cmd_scene_show)

    p_scset = sc_sub.add_parser("set", help="Persist per-scene preferred member order or per-member model/effort (use 'default' to reset)")
    p_scset.add_argument("scene_id")
    p_scset.add_argument("--first", default=None, help="Put this member first for this scene (or 'default')")
    p_scset.add_argument("--order", default=None, help="Explicit comma-separated member order (or 'default')")
    p_scset.add_argument("--for", dest="for_member", default=None, help="Target member for --model / --effort")
    p_scset.add_argument("--model", default=None, help="Model slug for --for member in this scene (or 'default')")
    p_scset.add_argument("--effort", default=None, help="Reasoning effort for --for member in this scene (or 'default')")
    p_scset.add_argument("--json", action="store_true")

    def _cmd_scene_set(a: argparse.Namespace) -> int:
        res = sh_mod.set_scene_config(
            a.scene_id,
            first=a.first,
            order=a.order,
            for_member=a.for_member,
            model=a.model,
            effort=a.effort,
        )
        _print_out(res, bool(a.json), f"Updated scene `{res['scene']}` ({res['scene_name']}): {res['summary_line']}")
        return 0

    p_scset.set_defaults(func=_cmd_scene_set)

    p_scnew = sc_sub.add_parser("new", help="Create a custom user scene under ~/.config/harness-loop/scenes/ (survives upgrades)")
    p_scnew.add_argument("scene_id")
    p_scnew.add_argument("--name", required=True)
    p_scnew.add_argument("--access", choices=("read", "write"), default="read")
    p_scnew.add_argument("--when", required=True)
    p_scnew.add_argument("--say", default="")
    p_scnew.add_argument("--gist", default="")
    p_scnew.add_argument("--body", default="")
    p_scnew.add_argument("--body-file", default="")
    p_scnew.add_argument("--again-body", default="")
    p_scnew.add_argument("--no-exec", action="store_true")
    p_scnew.add_argument("--diff", action="store_true")
    p_scnew.add_argument("--effort", default="high")
    p_scnew.add_argument("--max-rounds", type=int, default=None)
    p_scnew.add_argument("--prefer", default="", help="Space or comma separated member names")
    p_scnew.add_argument("--after", default="")
    p_scnew.add_argument("--overwrite", action="store_true")
    p_scnew.add_argument("--json", action="store_true")

    def _cmd_scene_new(a: argparse.Namespace) -> int:
        body_txt = read_prompt_or_body(a.body, a.body_file)
        pref = [x for x in re.split(r"[\s,]+", a.prefer.strip()) if x] if a.prefer.strip() else None
        res = sh_mod.create_user_scene(
            a.scene_id,
            name=a.name,
            access=a.access,
            when=a.when,
            body=body_txt,
            say=a.say,
            gist=a.gist,
            exec_allowed=not bool(a.no_exec),
            diff_auto=bool(a.diff),
            effort=a.effort,
            max_rounds=a.max_rounds,
            prefer=pref,
            after=a.after,
            again_body=a.again_body,
            overwrite=bool(a.overwrite),
        )
        _print_out(res, bool(a.json), f"Created user scene: {res['path']}")
        return 0

    p_scnew.set_defaults(func=_cmd_scene_new)

    p_scmatch = sc_sub.add_parser("match", help="Match a spoken natural-language request to a scene id")
    p_scmatch.add_argument("--text", required=True)
    p_scmatch.add_argument("--json", action="store_true")
    p_scmatch.set_defaults(
        func=lambda a: (_print_out(sh_mod.match_spoken_scene(a.text), bool(a.json)) or 0)
    )

    # 17. `ui` / `workbench` subcommand (Interactive Live Web Workbench)
    p_ui = sub.add_parser(
        "ui",
        aliases=["workbench"],
        help="Start interactive Live Web Workbench (127.0.0.1 with ephemeral port fallback)",
    )
    p_ui.add_argument("--repo", default=".")
    p_ui.add_argument("--run-id", default=None)
    p_ui.add_argument("--port", type=int, default=8765)
    p_ui.add_argument("--strict-port", action="store_true")
    p_ui.add_argument("--token", default="")
    ui_open_grp = p_ui.add_mutually_exclusive_group()
    ui_open_grp.add_argument("--open", dest="open_browser", action="store_true", default=None)
    ui_open_grp.add_argument("--no-open", dest="open_browser", action="store_false")
    p_ui.add_argument("--auto-init", action="store_true", help="Initialize a new run if repo has no active run")
    p_ui.add_argument("--json", action="store_true")

    def _cmd_ui(a: argparse.Namespace) -> int:
        repo = Path(a.repo).expanduser().resolve()
        rd: Optional[Path] = None
        if a.run_id:
            rd = resolve_run_dir(repo, a.run_id)
        else:
            try:
                rd = resolve_run_dir(repo, None)
            except FileNotFoundError:
                rd = None
            if rd is None and a.auto_init:
                slug = re.sub(r"[^A-Za-z0-9._-]+", "-", repo.name or "loop").strip(".-") or "loop"
                proc = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", slug, "--json"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"Auto-init failed: {(proc.stderr or proc.stdout).strip()}")
                rd = resolve_run_dir(repo, None)

        try:
            srv = live_mod.LiveServer(repo, rd, port=a.port, token=a.token)
        except OSError:
            if a.strict_port or a.port == 0:
                raise
            srv = live_mod.LiveServer(repo, rd, port=0, token=a.token)

        should_open = (
            a.open_browser
            if a.open_browser is not None
            else (sys.stdout.isatty() and not os.environ.get("HARNESS_LOOP_NO_OPEN"))
        )

        stop_event = threading.Event()
        prev_sigterm = None
        if threading.current_thread() is threading.main_thread():
            def _handle_sigterm(_signum: int, _frame: Any) -> None:
                stop_event.set()
                raise KeyboardInterrupt()

            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)

        bg_started = False
        try:
            bg_info = srv.start_background()
            bg_started = True
            has_active = bool(getattr(srv, "has_active_run", rd is not None))
            meta_file = str(
                bg_info.get("metadata_file")
                or getattr(srv, "metadata_file", None)
                or (srv.run_dir / live_mod.LIVE_SERVER_FILE)
            )
            info = {
                "ok": True,
                "dashboard_url": srv.base_url,
                "hook_url": srv.hook_url,
                "metadata_file": meta_file,
                "has_active_run": has_active,
                "port": srv.port,
            }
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
            if bg_started and getattr(srv, "_thread", None) is not None:
                srv.stop()
            else:
                try:
                    srv._httpd.server_close()
                except OSError:
                    pass
                srv.store.flush()
                for cand in (
                    srv.run_dir / live_mod.LIVE_SERVER_FILE,
                    repo / ".agent-loop" / "live" / live_mod.LIVE_SERVER_FILE,
                ):
                    if cand.exists():
                        try:
                            meta_obj = json.loads(cand.read_text(encoding="utf-8"))
                            if isinstance(meta_obj, dict) and meta_obj.get("pid") == os.getpid():
                                os.unlink(cand)
                        except (OSError, ValueError):
                            pass
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
        return 0

    p_ui.set_defaults(func=_cmd_ui)

    # 18. `setup` subcommand (Idempotent Host Onboarding Wizard)
    p_setup = sub.add_parser(
        "setup",
        help="Run idempotent host onboarding wizard (symlinks, CLI bin, Claude hooks, Codex notify)",
    )
    p_setup.add_argument("--dry-run", action="store_true")
    p_setup.add_argument("--yes", "--non-interactive", dest="yes", action="store_true")
    p_setup.add_argument("--skip-scan", action="store_true")
    p_setup.add_argument("--no-hooks", action="store_true")
    p_setup.add_argument("--no-symlinks", action="store_true")
    p_setup.add_argument("--no-bin", action="store_true")
    p_setup.add_argument("--force-codex-notify", action="store_true")
    p_setup.add_argument("--init-agents", default="")
    p_setup.add_argument("--json", action="store_true")

    def _cmd_setup(a: argparse.Namespace) -> int:
        res = setup_mod.run_setup(
            dry_run=bool(a.dry_run),
            yes=bool(a.yes),
            skip_scan=bool(a.skip_scan),
            no_hooks=bool(a.no_hooks),
            no_symlinks=bool(a.no_symlinks),
            no_bin=bool(a.no_bin),
            force_codex_notify=bool(a.force_codex_notify),
            init_agents=a.init_agents or None,
        )
        steps = res.get("steps") or {}
        mode_tag = " (dry-run)" if res.get("dry_run") else ""
        lines = [
            f"=== harness-loop setup{mode_tag} ===",
            f"Skill Root: {res.get('skill_root', '')}",
        ]
        for key, val in steps.items():
            if key == "skill_symlinks" and isinstance(val, dict) and "status" not in val:
                lines.append("  skill_symlinks:")
                for lbl, info in val.items():
                    lines.append(f"    - {lbl}: {info.get('status')} ({info.get('path', '')})")
            elif isinstance(val, dict):
                extra = ""
                if "notify_status" in val:
                    extra = f" [notify={val.get('notify_status')}]"
                elif "members_count" in val:
                    extra = f" [members={val.get('members_count')}]"
                lines.append(f"  {key}: {val.get('status')}{extra} ({val.get('path', val.get('config_path', ''))})")
        _print_out(res, bool(a.json), "\n".join(lines))
        return 0 if res.get("ok") else 1

    p_setup.set_defaults(func=_cmd_setup)

    # 19. `pick` subcommand (Interactive Terminal Picker)
    p_pick = sub.add_parser("pick", help="Interactive terminal picker (cast / resume / handoff / ui)")
    p_pick.add_argument("--repo", default=".")
    p_pick.add_argument("--run-id", default=None)
    p_pick.add_argument("--action", choices=("", "cast", "resume", "handoff", "ui"), default="")
    p_pick.add_argument("--task", default="")
    p_pick.add_argument("--plain", action="store_true")
    p_pick.add_argument("--dry-run", action="store_true")
    p_pick.add_argument("--json", action="store_true")

    def _cmd_pick(a: argparse.Namespace) -> int:
        res = picker_mod.run_picker(
            repo=a.repo,
            run_id=a.run_id,
            action=a.action,
            task=a.task,
            plain=bool(a.plain),
            dry_run=bool(a.dry_run),
            as_json=bool(a.json),
        )
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(res.get("message") or json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    p_pick.set_defaults(func=_cmd_pick)
