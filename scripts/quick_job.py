#!/usr/bin/env python3
"""`harness-loop do` / `ship`: one command per step, short output, full logs on disk.

do:   new branch + worktree -> write task to one member -> run the check -> short summary.
ship: secret scan -> commit exactly that worktree's changes -> push its branch (never main).
"""
from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Any, Iterator

from _common import read_json_dict

try:
    import fcntl
except ImportError:  # Windows: the rest of the CLI must still load
    fcntl = None  # type: ignore[assignment]

import coordinator_ops as cop
import harness_registry as hr
import scenes_handoff as sh
import workspace_ops as wops

REPORT_CHARS = 1500
CHECK_LINES = 15
FILES_SHOWN = 20
SECRET_FILE_RE = re.compile(r"(^|/)(\.env(\..+)?|.*\.(pem|p12|key)|credentials\.json|id_(rsa|ed25519))$", re.I)
AI_SIGNATURE_RE = re.compile(r"co-authored-by:.*(claude|codex|gemini|anthropic|openai)|generated with \[?claude", re.I)
PATCH = ("--no-ext-diff", "--no-textconv", "--no-color", "--text", "-U0")  # user git config must not hide lines from the scan


def _git(folder: Path, *args: str, timeout: int = 120, env: dict[str, str] | None = None, stdin: str | None = None) -> str:
    try:
        rc, out, err = wops.run_git(folder, list(args), timeout=timeout, env=env, input_text=stdin)
    except subprocess.TimeoutExpired:
        raise ValueError(f"git {args[0]} did not finish within {timeout}s") from None
    if rc != 0:
        text = f"{out.strip()}\n{err.strip()}".strip()
        raise ValueError(f"git {args[0]} failed: {'…' if len(text) > 1200 else ''}{text[-1200:]}")  # hooks print the verdict last
    return out


def _require_posix() -> None:
    if fcntl is None:
        raise ValueError("`do` and `ship` need macOS or Linux")


def _checkouts(repo: Path) -> list[Path]:
    return [Path(x[len("worktree "):]) for x in _git(repo, "worktree", "list", "--porcelain").splitlines() if x.startswith("worktree ")]


def _main_checkout(repo: Path) -> Path:
    """Jobs always hang off the main checkout, also when called from inside a worktree."""
    if _git(repo, "rev-parse", "--show-superproject-working-tree").strip():
        raise ValueError(f"{repo} is a git submodule; run this on a normal clone")
    return _checkouts(repo)[0]


def _worktree(root: Path, name: str) -> Path:
    """Next to the repo, not in a hidden directory: Antigravity asks for approval on edits under one."""
    if not wops.SAFE_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid name {name!r} (letters, digits and ._- only)")
    return root.parent / f"{root.name}-{name}"


def _state_dir(root: Path, name: str) -> Path:
    common = Path(_git(root, "rev-parse", "--git-common-dir").strip())
    return (common if common.is_absolute() else root / common) / "harness-loop-jobs" / name


def _existing_job(root: Path, name: str) -> tuple[Path, Path, dict[str, Any]]:
    """The job `do` created: right directory, a worktree of this very repo, still on the job's branch."""
    wt, state = _worktree(root, name), _state_dir(root, name)
    saved = read_json_dict(state / "job.json") or {}
    if not saved or wt.resolve() not in [p.resolve() for p in _checkouts(root)] or not wt.is_dir():
        raise ValueError(f"No job {name!r} in {root}; start it with `harness-loop do` first")
    now = wops.current_branch(wt)
    if now != saved["branch"]:
        raise ValueError(f"{wt} is on {now or 'a detached HEAD'}, but job {name!r} belongs to {saved['branch']}; switch it back first")
    if now in wops.protected_branches(wt):
        raise ValueError(f"Refusing to work on {now}")
    return wt, state, saved


def _refuse_running_gemini(wt: Path) -> None:
    marker = Path(_git(wt, "rev-parse", "--absolute-git-dir").strip()) / "agy-worker.json"
    if marker.exists():
        raise ValueError(f"Gemini was cut off here and may still be writing; continue it with `do --again`, or stop it in Antigravity and delete {marker}")


@contextlib.contextmanager
def _exclusive(state: Path, name: str) -> Iterator[None]:
    with (state / "lock").open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Job {name!r} is still running") from None
        yield


def _status(wt: Path) -> list[tuple[str, str]]:
    """(XY, path) per changed file; a rename shows up as one delete plus one add."""
    out = _git(wt, "-c", "status.renames=false", "status", "--porcelain", "-uall", "-z")
    return [(x[:2], x[3:]) for x in out.split("\0") if x]


def changed_files(wt: Path) -> list[str]:
    return [f for _, f in _status(wt)]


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


def _pick_member(to: str, again: bool) -> str:
    """Fail on an unknown or cooling-down member before a branch and worktree exist."""
    reg = hr.load_registry(auto_scan=True)
    order = [to] if to else sh.member_order_for_scene(reg, sh.load_scene("work"), hr.detect_host_member(reg, None))
    if not order or order[0] not in reg["members"]:
        raise ValueError(f"Unknown member {to!r}; available: {', '.join(reg['members'])}")
    cool = None if again else hr.check_member_cooldown(order[0])
    if cool:
        raise ValueError(f"{order[0]} just failed and rests for {cool['remaining_sec']}s ({str(cool['why'])[:200]}); pick another --to or wait")
    return order[0]


def do_job(
    repo: Path, name: str, task: str, *, to: str = "", base: str = "HEAD", branch: str = "",
    check: str = "", check_timeout: int = 600, again: bool = False, timeout_minutes: float | None = None,
) -> dict[str, Any]:
    if not task.strip():
        raise ValueError("Empty task")
    _require_posix()
    root = _main_checkout(repo)
    if again:
        wt, state, saved = _existing_job(root, name)
        if to and to != saved["member"] and saved.get("session_ref"):
            raise ValueError(f"--again continues {saved['member']}; drop --to or start a new --name")
        member = _pick_member(to or saved["member"], True)
    else:
        wt, state, branch = _worktree(root, name), _state_dir(root, name), branch or f"feat/{name}"
        if branch in wops.protected_branches(root):
            raise ValueError(f"Refusing to work on {branch}")
        if wops.run_git(root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])[0] == 0:
            raise ValueError(f"Branch {branch} already exists; use --again, or pick another --name/--branch")
        member = _pick_member(to, False)
        base_sha = _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}").strip()  # HEAD means the caller's checkout
        wops.create_worktree(root, name, base_ref=base_sha, branch=branch, target_dir=wt)
        state.mkdir(parents=True, exist_ok=True)
        saved = {"name": name, "branch": branch, "base_sha": base_sha}
    with _exclusive(state, name):
        if again and hr.load_registry(auto_scan=False)["members"][member]["kind"] != "agy":
            _refuse_running_gemini(wt)  # agy-worker checks this itself
        saved.update(member=member, check=check or saved.get("check", ""), check_timeout=check_timeout)
        hr.write_json_atomic(state / "job.json", saved)
        # An explicit --again is a retry: it overrides the cooldown left by the failure it follows.
        res = sh.run_cast(
            "work", wt, task, to_members=[member], resume_ref=saved.get("session_ref", ""),
            allow_dirty=again, force=again, timeout_minutes=timeout_minutes,
        )
        got = res["results"][0]
        report = str(got.get("answer") or got.get("error") or "").strip()
        (state / "report.md").write_text(report + "\n", encoding="utf-8")
        if got.get("session_ref"):
            saved["session_ref"] = got["session_ref"]
            hr.write_json_atomic(state / "job.json", saved)
        code = int(res["exit_code"])
        checked = run_check(saved["check"], wt, state / "check.log", check_timeout) if saved["check"] and code == 0 else None
        files = changed_files(wt)
    code = code or (5 if checked and checked["exit_code"] else 0)
    return {
        "ok": code == 0, "exit_code": code, "name": name, "branch": saved["branch"], "base": saved["base_sha"][:10],
        "worktree": str(wt), "member": member, "seconds": got["duration_sec"],
        "problems": res["guard_reasons"], "warnings": list(got.get("warnings") or []),
        "changed_count": len(files), "changed": files[:FILES_SHOWN], "report": report[-REPORT_CHARS:],
        "report_truncated": len(report) > REPORT_CHARS, "report_file": str(state / "report.md"), "check": checked,
    }


def format_job(r: dict[str, Any]) -> str:
    c = r["check"]
    lines = [f"{'OK' if r['ok'] else 'FAILED'} · {r['member']} · {r['seconds']:.0f}s · {r['branch']}（起点 {r['base']}）", f"目录: {r['worktree']}"]
    lines += [f"越界: {p}" for p in r["problems"]] + [f"提醒: {w}" for w in r["warnings"]]
    extra = r["changed_count"] - len(r["changed"])
    lines.append(f"改动({r['changed_count']}): " + (", ".join(r["changed"]) or "无") + (f" …另 {extra} 个" if extra else ""))
    if c:
        lines.append(f"检查: {'通过' if c['exit_code'] == 0 else '失败 exit=' + str(c['exit_code'])} · {c['cmd']}")
        lines += c["tail"] + ([f"完整日志: {c['log']}"] if c["exit_code"] else [])
    lines += ["---", r["report"]]
    if r["report_truncated"]:
        lines.append(f"（只显示末尾，全文 {r['report_file']}）")
    return "\n".join(lines)


def _unpublished(wt: Path) -> Iterator[list[str]]:
    """Per push destination: revision arguments for the commits it does not have right now."""
    for url in dict.fromkeys(_git(wt, "remote", "get-url", "--push", "--all", "origin").splitlines()):
        # This URL is final; an identity rule keeps url.*.insteadOf from rewriting it a second time.
        n = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
        env = {**os.environ, "GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": f"url.{url}.insteadOf", f"GIT_CONFIG_VALUE_{n}": url}
        if _git(wt, "ls-remote", "--get-url", url, env=env).strip() != url:
            raise ValueError("Git rewrites the push URL twice (url.*.insteadOf); cannot tell what is already published there")
        tips = dict(x.split("\t") for x in _git(wt, "ls-remote", "--heads", "--", url, env=env, timeout=600).splitlines())

        def missing() -> set[str]:
            found = _git(wt, "cat-file", "--batch-check", stdin="".join(f"{sha}\n" for sha in tips)) if tips else ""
            return {x.split()[0] for x in found.splitlines() if x.endswith(" missing")}

        if gone := missing():  # objects only: no local branch, tag or FETCH_HEAD changes
            _git(wt, "fetch", "-q", "--no-tags", "--no-prune", "--no-prune-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                 "--", url, *(tips[sha] for sha in sorted(gone)), env=env, timeout=600)
        gone = missing()
        yield ["HEAD", *(f"^{sha}" for sha in tips if sha not in gone)]


def _lost_by_staging(status: list[tuple[str, str]]) -> list[str]:
    """Paths whose staged state exists nowhere else, so `git add -A` would silently replace it."""
    untracked = {f for xy, f in status if xy == "??"}
    return [f for xy, f in status if (xy[0] in "AMT" and xy[1] != " ") or (xy[0] == "D" and f in untracked)]


def _refuse_secrets(patch: str, paths: list[str], where: str) -> None:
    named = [f for f in paths if SECRET_FILE_RE.search(f) and not f.endswith(".example")]
    if named:
        raise ValueError(f"Likely secret file in {where}: {', '.join(named[:5])}")
    added = "\n".join(x.lstrip("+ ") for x in patch.splitlines() if x[:1] == "+" or x[:2] == " +")
    kinds = sorted({h["kind"] for h in cop.scan_text_for_secrets(added)})
    if kinds:
        raise ValueError(f"Possible secret in {where} ({', '.join(kinds)}); remove it first")


def ship_job(repo: Path, name: str, message: str, *, push: bool = True) -> dict[str, Any]:
    _require_posix()
    root = _main_checkout(repo)
    wt, state, saved = _existing_job(root, name)
    branch = saved["branch"]
    if AI_SIGNATURE_RE.search(message):
        raise ValueError("Commit message must not carry an AI signature")
    with _exclusive(state, name):
        _refuse_running_gemini(wt)
        if _git(wt, "ls-files", "-u"):
            raise ValueError("Unresolved merge conflicts; resolve them first")
        status = _status(wt)
        lost = _lost_by_staging(status)
        if lost:
            raise ValueError(f"Staged content differs from the file on disk: {', '.join(lost[:5])}; `git add` the version you want, or unstage it")
        _refuse_secrets("", [f for xy, f in status if "D" not in xy], "the changes")
        index = _git(wt, "write-tree").strip()
        try:
            if status:
                _git(wt, "add", "-A", "--", ":/")  # keeps what is staged and any merge in progress
            nested = [x.split("\t", 1)[1] for x in _git(wt, "diff", "--cached", "--raw", "--no-renames").splitlines() if x.startswith(":000000 160000")]
            if nested:
                raise ValueError(f"Nested git repository would be committed as an empty link: {', '.join(nested)}")
            _refuse_secrets(_git(wt, "diff", "--cached", *PATCH), [], "the changes")
            if saved["check"]:  # on exactly what is about to be committed; the code may have changed since `do`
                before = _git(wt, "write-tree"), _git(wt, "diff")
                checked = run_check(saved["check"], wt, state / "check.log", saved.get("check_timeout", 600))
                if checked["exit_code"]:
                    tail = "\n".join(checked["tail"])
                    raise ValueError(f"Check failed (exit {checked['exit_code']}): {saved['check']}\n{tail}\nFull log: {checked['log']}")
                if (_git(wt, "write-tree"), _git(wt, "diff")) != before:
                    raise ValueError(f"The check changed files; read the diff and ship again: {saved['check']}")
        except BaseException:
            _git(wt, "read-tree", index)  # a refusal leaves the index as it was
            raise
        if status or wops.run_git(wt, ["rev-parse", "-q", "--verify", "MERGE_HEAD"])[0] == 0:
            _git(wt, "commit", "-q", "-m", message, timeout=900)
        if push:
            # The push publishes every commit origin lacks, not just this one.
            log = ("-c", "log.showRoot=true", "log", "--cc", "--format=")
            for span in _unpublished(wt):
                names = _git(wt, *log, "--name-only", "--diff-filter=d", "-z", *span, timeout=600)
                _refuse_secrets(_git(wt, *log, *PATCH, *span, timeout=600), [x.strip("\n") for x in names.split("\0") if x.strip()], "commits not yet on origin")
            # One branch only, whatever push.followTags or push.recurseSubmodules say.
            _git(wt, "push", "-q", "--no-follow-tags", "--recurse-submodules=check", "-u", "origin", f"refs/heads/{branch}:refs/heads/{branch}", timeout=900)
    return {
        "ok": True, "branch": branch, "commit": _git(wt, "rev-parse", "--short", "HEAD").strip(),
        "files": len(status), "pushed": push,
    }
