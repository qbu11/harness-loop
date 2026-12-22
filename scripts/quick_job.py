#!/usr/bin/env python3
"""`harness-loop do` / `ship`: one command per step, short output, full logs on disk.

do:   new branch + worktree -> write task to one member -> run the check -> short summary.
ship: secret scan -> commit exactly that worktree's changes -> push its branch (never main).
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Any

from _common import read_json_dict
import coordinator_ops as cop
import harness_registry as hr
import scenes_handoff as sh
import workspace_ops as wops

REPORT_CHARS = 1500
CHECK_LINES = 15
SECRET_FILE_RE = re.compile(r"(^|/)(\.env(\..+)?|.*\.(pem|p12|key)|credentials\.json|id_(rsa|ed25519))$")
AI_SIGNATURE_RE = re.compile(r"co-authored-by:.*(claude|codex|gemini|anthropic|openai)|generated with \[?claude", re.I)


def _git(folder: Path, *args: str) -> str:
    rc, out, err = wops.run_git(folder, list(args))
    if rc != 0:
        raise ValueError(f"git {args[0]} failed: {(err or out).strip()[:600]}")
    return out


def _main_checkout(repo: Path) -> Path:
    """Jobs always hang off the main checkout, also when called from inside a worktree."""
    return Path(_git(repo, "worktree", "list", "--porcelain").splitlines()[0][len("worktree "):])


def _worktree(root: Path, name: str) -> Path:
    """Next to the repo, not in a hidden directory: Antigravity asks for approval on edits under one."""
    if not wops.SAFE_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid name {name!r} (letters, digits and ._- only)")
    return root.parent / f"{root.name}-{name}"


def _state_dir(root: Path, name: str) -> Path:
    common = Path(_git(root, "rev-parse", "--git-common-dir").strip())
    d = (common if common.is_absolute() else root / common) / "harness-loop-jobs" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def changed_files(wt: Path) -> list[str]:
    parts = _git(wt, "status", "--porcelain", "-uall", "-z").split("\0")
    files, i = [], 0
    while i < len(parts):
        entry = parts[i]
        if entry:
            files.append(entry[3:])
            if entry[0] in "RC":  # rename/copy: the source path follows
                i += 1
                files.append(parts[i])
        i += 1
    return files


def run_check(cmd: str, wt: Path, log: Path, timeout: int) -> dict[str, Any]:
    with log.open("w", encoding="utf-8") as fh:
        proc = subprocess.Popen(cmd, shell=True, cwd=wt, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            rc = 124
    tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-CHECK_LINES:]
    return {"cmd": cmd, "exit_code": rc, "log": str(log), "tail": [] if rc == 0 else [x[:300] for x in tail]}


def do_job(
    repo: Path, name: str, task: str, *, to: str = "", base: str = "HEAD", branch: str = "",
    check: str = "", check_timeout: int = 600, again: bool = False, timeout_minutes: float | None = None,
) -> dict[str, Any]:
    root = _main_checkout(repo)
    wt, state = _worktree(root, name), _state_dir(root, name)
    saved = read_json_dict(state / "job.json") or {}
    if again:
        if not wt.is_dir() or not saved.get("member"):
            raise ValueError(f"No job {name!r} to continue; run without --again first")
        if to and to != saved["member"]:
            raise ValueError(f"--again continues {saved['member']}; drop --to or start a new --name")
        check = check or str(saved.get("check") or "")
    else:
        branch = branch or f"feat/{name}"
        if branch in wops.PROTECTED_BRANCHES:
            raise ValueError(f"Refusing to work on {branch}")
        if wops.run_git(root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])[0] == 0:
            raise ValueError(f"Branch {branch} already exists; use --again, or pick another --name/--branch")
        made = wops.create_worktree(root, name, base_ref=base, branch=branch, target_dir=wt)
        saved = {"name": name, "branch": branch, "base_sha": made["base_sha"]}
        hr.write_json_atomic(state / "job.json", saved)

    res = sh.run_cast(
        "work", wt, task, to_members=[to or saved["member"]] if to or again else None, resume_ref=saved.get("session_ref", ""),
        allow_dirty=again, timeout_minutes=timeout_minutes,
    )
    got = res["results"][0]
    report = str(got.get("answer") or got.get("error") or "").strip()
    (state / "report.md").write_text(report + "\n", encoding="utf-8")
    saved.update(member=got["member"], check=check)
    if got.get("session_ref"):
        saved["session_ref"] = got["session_ref"]
    hr.write_json_atomic(state / "job.json", saved)

    checked = run_check(check, wt, state / "check.log", check_timeout) if check and got["ok"] else None
    code = int(res["exit_code"]) or (5 if checked and checked["exit_code"] else 0)
    return {
        "ok": code == 0, "exit_code": code, "name": name, "branch": saved["branch"], "worktree": str(wt),
        "member": got["member"], "seconds": got["duration_sec"], "problems": res["guard_reasons"], "warnings": list(got.get("warnings") or []),
        "changed": changed_files(wt), "report": report, "report_file": str(state / "report.md"), "check": checked,
    }


def format_job(r: dict[str, Any]) -> str:
    c = r["check"]
    lines = [f"{'OK' if r['ok'] else 'FAILED'} · {r['member']} · {r['seconds']:.0f}s · {r['branch']}", f"目录: {r['worktree']}"]
    lines += [f"越界: {p}" for p in r["problems"]]
    lines += [f"提醒: {w}" for w in r["warnings"]]
    extra = len(r["changed"]) - 20
    lines.append(f"改动({len(r['changed'])}): " + (", ".join(r["changed"][:20]) or "无") + (f" …另 {extra} 个" if extra > 0 else ""))
    if c:
        lines.append(f"检查: {'通过' if c['exit_code'] == 0 else '失败 exit=' + str(c['exit_code'])} · {c['cmd']}")
        lines += c["tail"] + ([f"完整日志: {c['log']}"] if c["tail"] else [])
    text = r["report"]
    lines += ["---", text[-REPORT_CHARS:]]
    if len(text) > REPORT_CHARS:
        lines.append(f"（只显示末尾，全文 {r['report_file']}）")
    return "\n".join(lines)


def ship_job(repo: Path, name: str, message: str, *, push: bool = True) -> dict[str, Any]:
    root = _main_checkout(repo)
    wt = _worktree(root, name)
    if not wt.is_dir():
        raise ValueError(f"No worktree named {name!r}")
    branch = _git(wt, "symbolic-ref", "--short", "HEAD").strip()
    if branch in wops.PROTECTED_BRANCHES:
        raise ValueError(f"Refusing to commit or push {branch}")
    if AI_SIGNATURE_RE.search(message):
        raise ValueError("Commit message must not carry an AI signature")
    _git(wt, "reset", "-q")  # restage from scratch: a staged rename has no source path left to add
    files = changed_files(wt)
    for f in files:
        if SECRET_FILE_RE.search(f) and not f.endswith(".example"):
            raise ValueError(f"Refusing to commit a likely secret file: {f}")
    if files:
        _git(wt, "add", "-A", "--", *[f":(literal){f}" for f in files])
        added = "\n".join(x[1:] for x in _git(wt, "diff", "--cached", "-U0").splitlines() if x.startswith("+"))
        hits = cop.scan_text_for_secrets(added)
        if hits:
            _git(wt, "reset", "-q")
            raise ValueError(f"Possible secret in the added lines ({', '.join(sorted({h['kind'] for h in hits}))}); remove it first")
        _git(wt, "commit", "-q", "-m", message)
    if push:
        _git(wt, "push", "-q", "-u", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
    return {
        "ok": True, "branch": branch, "commit": _git(wt, "rev-parse", "--short", "HEAD").strip(),
        "files": len(files), "pushed": push,
    }
