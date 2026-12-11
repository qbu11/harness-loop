#!/usr/bin/env python3
"""Managed Git Worktree lifecycle, multi-solution Arena comparison,
non-polluting hidden Git Ref checkpoints (T3 Code pattern),
read-only workspace tamper guard, and complete diff collector (incl. untracked files).

Pure Python 3.9+ standard library + native git CLI. Never invokes shell `rm`.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional


CHECKPOINT_REF_PREFIX = "refs/harness-loop/checkpoints"
SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
MAX_INLINE_DIFF_BYTES = 60000


class WorkspaceError(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _slugify(text: str, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", (text or "").strip()).strip("-._")
    return (cleaned[:max_len] or "item").lower()


def run_git(
    cwd: Path,
    args: list[str],
    *,
    env: Optional[dict[str, str]] = None,
    input_text: Optional[str] = None,
    timeout: int = 120,
) -> tuple[int, str, str]:
    cmd = ["git", "--no-optional-locks", "-C", str(cwd), "-c", "core.quotePath=false"] + list(args)
    proc = subprocess.run(
        cmd,
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _ensure_git_repo(repo: Path) -> Path:
    rc, out, err = run_git(repo, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not out.strip():
        raise WorkspaceError(f"Not a git repository: {repo} ({err.strip()})")
    return Path(out.strip()).resolve()


def _ensure_exclude_entry(repo_root: Path, pattern: str) -> None:
    rc, git_common, _ = run_git(repo_root, ["rev-parse", "--git-common-dir"])
    if rc != 0 or not git_common.strip():
        return
    common_dir = Path(git_common.strip())
    if not common_dir.is_absolute():
        common_dir = (repo_root / common_dir).resolve()
    exclude_file = common_dir / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8", errors="replace") if exclude_file.exists() else ""
    lines = [l.strip() for l in existing.splitlines()]
    if pattern not in lines:
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        with open(exclude_file, "a", encoding="utf-8") as f:
            f.write(f"{sep}{pattern}\n")


def _head_sha(cwd: Path) -> str:
    rc, out, _ = run_git(cwd, ["rev-parse", "HEAD"])
    return out.strip() if rc == 0 else ""


def _current_branch(cwd: Path) -> str:
    rc, out, _ = run_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"])
    return out.strip() if rc == 0 else ""


# ---------- 1. Read-Only Tamper Guard (Directory Snapshot) ----------


def snapshot_workspace(folder: Path) -> dict[str, Any]:
    """Capture HEAD + tracked/untracked working-tree stat signature without touching git index lock."""
    target = folder.resolve()

    def _stat(rel: str) -> Optional[list[int]]:
        try:
            st = os.stat(target / rel)
            return [st.st_size, st.st_mtime_ns]
        except OSError:
            return None

    rc, out, _ = run_git(target, ["status", "--porcelain", "-uall", "-z"])
    if rc == 0:
        head = _head_sha(target)
        entries: dict[str, list[Any]] = {}
        tokens = out.split("\0")
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) <= 3:
                continue
            status, rel = entry[:2], entry[3:]
            if rel == ".agent-loop" or rel.startswith(".agent-loop/"):
                if ("R" in status or "C" in status) and idx < len(tokens):
                    idx += 1
                continue
            entries[rel] = [status, _stat(rel)]
            if ("R" in status or "C" in status) and idx < len(tokens):
                old_rel = tokens[idx]
                idx += 1
                if old_rel:
                    entries[old_rel] = [status + "<-", _stat(old_rel)]
        return {"is_git": True, "head": head, "entries": entries}

    files: dict[str, list[Any]] = {}
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".agent-loop"}
    for root, dirs, names in os.walk(target):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for name in names:
            if name == ".DS_Store":
                continue
            rel = os.path.relpath(os.path.join(root, name), target)
            files[rel] = ["", _stat(rel)]
    return {"is_git": False, "head": "", "entries": files}


def detect_workspace_tampering(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare before/after workspace snapshots and report unauthorized edits or HEAD drift."""
    head_before = str(before.get("head") or "")
    head_after = str(after.get("head") or "")
    head_changed = bool(head_before != head_after)
    b_entries = before.get("entries") or {}
    a_entries = after.get("entries") or {}
    touched = sorted(p for p in (set(b_entries) | set(a_entries)) if b_entries.get(p) != a_entries.get(p))
    violations: list[str] = []
    if head_changed:
        violations.append(f"HEAD changed ({head_before[:8] or 'none'} -> {head_after[:8] or 'none'})")
    if touched:
        preview = ", ".join(touched[:20])
        suffix = f" (+{len(touched) - 20} more)" if len(touched) > 20 else ""
        violations.append(f"files modified/created/deleted during read-only run: {preview}{suffix}")
    return {
        "tampered": bool(violations),
        "head_changed": head_changed,
        "head_before": head_before,
        "head_after": head_after,
        "touched_files": touched,
        "violations": violations,
    }


# ---------- 2. Complete Diff Collector (Tracked + Untracked) ----------


def _collect_untracked_diffs(folder: Path, max_bytes: int) -> str:
    rc, listed, _ = run_git(folder, ["ls-files", "--others", "--exclude-standard", "-z"])
    if rc != 0 or not listed:
        return ""
    chunks: list[str] = []
    skipped: list[str] = []
    total_bytes = 0
    for rel in [p for p in listed.split("\0") if p]:
        full = folder / rel
        try:
            size = full.stat().st_size
        except OSError:
            continue
        if len(chunks) >= 50 or total_bytes + size > max_bytes * 2:
            skipped.append(rel)
            continue
        _, diff_out, _ = run_git(folder, ["diff", "--no-index", "--", os.devnull, rel])
        if diff_out.strip():
            chunks.append(diff_out.rstrip())
            total_bytes += len(diff_out.encode("utf-8", errors="replace"))
    if skipped:
        chunks.append(f"# {len(skipped)} additional untracked files omitted: {', '.join(skipped[:20])}")
    return "\n".join(chunks)


def collect_complete_diff(
    folder: Path,
    *,
    diff_base: Optional[str] = None,
    max_inline_bytes: int = MAX_INLINE_DIFF_BYTES,
) -> dict[str, Any]:
    """Collect unified diff including newly created untracked files; spill huge diffs to temp file."""
    target = folder.resolve()
    if diff_base and diff_base != "HEAD":
        spec = ["diff", f"{diff_base}...HEAD"]
        rc, tracked, err = run_git(target, spec)
        if rc != 0:
            raise WorkspaceError(f"git {' '.join(spec)} failed: {err.strip()[:240]}")
        combined = tracked.rstrip()
        label = f"git {' '.join(spec)}"
    else:
        rc, tracked, err = run_git(target, ["diff", "HEAD"])
        if rc != 0:
            # Handle unborn HEAD (fresh git repo before first commit)
            rc2, cached, _ = run_git(target, ["diff", "--cached"])
            tracked = cached.rstrip() if rc2 == 0 else ""
        else:
            tracked = tracked.rstrip()
        untracked = _collect_untracked_diffs(target, max_inline_bytes)
        combined = (tracked + "\n" + untracked).strip() if tracked and untracked else (tracked or untracked)
        label = "git diff HEAD (+untracked)"

    if not combined.strip():
        return {"has_diff": False, "label": label, "block": "", "temp_file": None, "bytes": 0}

    byte_len = len(combined.encode("utf-8", errors="replace"))
    if byte_len <= max_inline_bytes:
        return {
            "has_diff": True,
            "label": label,
            "block": f"Diff ({label}):\n```diff\n{combined}\n```",
            "temp_file": None,
            "bytes": byte_len,
        }
    fd, temp_path = tempfile.mkstemp(prefix="hl-diff-", suffix=".diff")
    os.close(fd)
    Path(temp_path).write_text(combined + "\n", encoding="utf-8")
    return {
        "has_diff": True,
        "label": label,
        "block": f"Diff file ({label}, {byte_len} bytes): {temp_path}",
        "temp_file": temp_path,
        "bytes": byte_len,
    }


# ---------- 3. Managed Git Worktrees & Multi-Solution Arena Compare ----------


def create_worktree(
    repo: Path,
    name: str,
    *,
    base_ref: str = "HEAD",
    target_dir: Optional[Path] = None,
    branch: Optional[str] = None,
    slug: str = "loop",
) -> dict[str, Any]:
    root = _ensure_git_repo(repo)
    if not SAFE_NAME_RE.fullmatch(name):
        raise WorkspaceError(f"Invalid worktree name {name!r} (alphanumeric and ._- only)")
    wt_dir = target_dir.resolve() if target_dir else (root / ".worktrees" / name).resolve()
    if wt_dir.exists():
        raise WorkspaceError(f"Worktree directory already exists: {wt_dir}")
    if target_dir is None:
        _ensure_exclude_entry(root, ".worktrees/")
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    branch_name = branch or f"hl/{_slugify(slug, 24)}/{_slugify(name, 32)}"

    rc_base, base_sha, err_base = run_git(root, ["rev-parse", "--verify", base_ref])
    if rc_base != 0:
        raise WorkspaceError(f"Invalid base ref {base_ref!r}: {err_base.strip()}")

    # Check if branch already exists
    rc_br, _, _ = run_git(root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"])
    if rc_br == 0:
        cmd = ["worktree", "add", str(wt_dir), branch_name]
    else:
        cmd = ["worktree", "add", "-b", branch_name, str(wt_dir), base_sha.strip()]
    rc, out, err = run_git(root, cmd)
    if rc != 0:
        raise WorkspaceError(f"git worktree add failed: {err.strip() or out.strip()}")
    return {
        "ok": True,
        "name": name,
        "path": str(wt_dir),
        "branch": branch_name,
        "base_ref": base_ref,
        "base_sha": base_sha.strip(),
        "created_at": _now_iso(),
    }


def list_worktrees(repo: Path) -> dict[str, Any]:
    root = _ensure_git_repo(repo)
    rc, out, err = run_git(root, ["worktree", "list", "--porcelain"])
    if rc != 0:
        raise WorkspaceError(f"git worktree list failed: {err.strip()}")
    items: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in out.splitlines() + [""]:
        if not line.strip():
            if cur:
                p = Path(cur["path"])
                cur["is_main"] = p.resolve() == root
                cur["name"] = p.name
                if p.exists():
                    rc_st, st_out, _ = run_git(p, ["status", "--porcelain"])
                    cur["dirty_files"] = len([l for l in st_out.splitlines() if l.strip()]) if rc_st == 0 else -1
                else:
                    cur["dirty_files"] = -1
                items.append(cur)
                cur = {}
            continue
        k, _, v = line.partition(" ")
        if k == "worktree":
            cur["path"] = v.strip()
        elif k == "HEAD":
            cur["head"] = v.strip()
        elif k == "branch":
            cur["branch"] = v.strip().removeprefix("refs/heads/")
        elif k == "detached":
            cur["detached"] = True
        elif k == "locked":
            cur["locked"] = True
    return {"ok": True, "repo": str(root), "worktrees": items}


def _find_worktree(repo: Path, name_or_path: str) -> dict[str, Any]:
    listed = list_worktrees(repo)["worktrees"]
    candidate_path = Path(name_or_path).expanduser()
    for wt in listed:
        if wt["name"] == name_or_path or wt.get("branch") == name_or_path:
            return wt
        if candidate_path.exists() and Path(wt["path"]).resolve() == candidate_path.resolve():
            return wt
    raise WorkspaceError(f"Worktree not found: {name_or_path!r}")


def diff_worktree(repo: Path, name_or_path: str, *, base_ref: Optional[str] = None) -> dict[str, Any]:
    root = _ensure_git_repo(repo)
    wt = _find_worktree(root, name_or_path)
    wt_path = Path(wt["path"])
    base = base_ref or _head_sha(root)
    rc_stat, stat_out, _ = run_git(wt_path, ["diff", "--stat", base])
    rc_num, num_out, _ = run_git(wt_path, ["diff", "--numstat", base])
    rc_log, log_out, _ = run_git(wt_path, ["log", f"{base}..HEAD", "--oneline"])
    rc_un, un_out, _ = run_git(wt_path, ["ls-files", "--others", "--exclude-standard"])
    added_lines = 0
    deleted_lines = 0
    changed_files: list[str] = []
    if rc_num == 0:
        for row in num_out.splitlines():
            parts = row.split("\t")
            if len(parts) >= 3:
                if parts[0].isdigit():
                    added_lines += int(parts[0])
                if parts[1].isdigit():
                    deleted_lines += int(parts[1])
                changed_files.append(parts[2])
    untracked = [l.strip() for l in un_out.splitlines() if l.strip()] if rc_un == 0 else []
    commits = [l.strip() for l in log_out.splitlines() if l.strip()] if rc_log == 0 else []
    return {
        "ok": True,
        "name": wt["name"],
        "path": wt["path"],
        "branch": wt.get("branch", ""),
        "head": wt.get("head", ""),
        "base_ref": base,
        "commits": commits,
        "commit_count": len(commits),
        "changed_files": changed_files,
        "untracked_files": untracked,
        "added_lines": added_lines,
        "deleted_lines": deleted_lines,
        "diff_stat": stat_out.strip() if rc_stat == 0 else "",
    }


def compare_worktrees(
    repo: Path,
    names: list[str],
    *,
    base_ref: Optional[str] = None,
    check_cmd: str = "",
    check_timeout: int = 120,
) -> dict[str, Any]:
    """Compare multiple candidate worktrees side-by-side (Orca Arena Compare pattern)."""
    root = _ensure_git_repo(repo)
    base = base_ref or _head_sha(root)
    entries: list[dict[str, Any]] = []
    for name in names:
        info = diff_worktree(root, name, base_ref=base)
        if check_cmd:
            t0 = time.monotonic()
            try:
                proc = subprocess.run(
                    check_cmd,
                    shell=True,
                    cwd=info["path"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=check_timeout,
                )
                info["check"] = {
                    "cmd": check_cmd,
                    "exit_code": proc.returncode,
                    "passed": proc.returncode == 0,
                    "duration_sec": round(time.monotonic() - t0, 2),
                    "output_tail": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:],
                }
            except subprocess.TimeoutExpired:
                info["check"] = {
                    "cmd": check_cmd,
                    "exit_code": -1,
                    "passed": False,
                    "duration_sec": round(time.monotonic() - t0, 2),
                    "output_tail": f"timed out after {check_timeout}s",
                }
        entries.append(info)

    # Compute file overlap across candidates
    file_sets = {e["name"]: set(e["changed_files"]) | set(e["untracked_files"]) for e in entries}
    shared_files = sorted(set.intersection(*file_sets.values())) if len(file_sets) >= 2 else []
    md_lines = [
        "| Worktree | Branch | Commits | Files (+Untracked) | +/- Lines | Check |",
        "|---|---|---:|---:|---:|---|",
    ]
    for e in entries:
        chk = "-"
        if "check" in e:
            chk = f"{'PASS' if e['check']['passed'] else 'FAIL'} ({e['check']['duration_sec']}s)"
        md_lines.append(
            f"| `{e['name']}` | `{e['branch']}` | {e['commit_count']} | "
            f"{len(e['changed_files'])} (+{len(e['untracked_files'])}) | "
            f"+{e['added_lines']}/-{e['deleted_lines']} | {chk} |"
        )
    return {
        "ok": True,
        "base_ref": base,
        "candidates": entries,
        "shared_files": shared_files,
        "markdown_table": "\n".join(md_lines),
    }


def merge_worktree(
    repo: Path,
    name_or_path: str,
    *,
    strategy: str = "merge",
    commit_message: str = "",
) -> dict[str, Any]:
    root = _ensure_git_repo(repo)
    wt = _find_worktree(root, name_or_path)
    branch = wt.get("branch")
    if not branch:
        raise WorkspaceError(f"Worktree {name_or_path!r} is detached; cannot merge by branch")
    rc_st, st_out, _ = run_git(root, ["status", "--porcelain"])
    if rc_st == 0 and st_out.strip():
        raise WorkspaceError("Main repository working tree is dirty; commit or stash before merging a worktree")
    if wt.get("dirty_files", 0) > 0:
        raise WorkspaceError(f"Worktree {wt['name']!r} has uncommitted changes; commit them before merging")

    if strategy == "ff-only":
        cmd = ["merge", "--ff-only", branch]
    elif strategy == "no-ff":
        msg = commit_message or f"merge: integrate worktree {wt['name']} ({branch})"
        cmd = ["merge", "--no-ff", "-m", msg, branch]
    elif strategy == "merge":
        cmd = ["merge", branch]
        if commit_message:
            cmd = ["merge", "-m", commit_message, branch]
    else:
        raise WorkspaceError(f"Unsupported merge strategy: {strategy!r} (use merge|ff-only|no-ff)")

    rc, out, err = run_git(root, cmd)
    if rc != 0:
        raise WorkspaceError(f"git {' '.join(cmd)} failed: {err.strip() or out.strip()}")
    return {
        "ok": True,
        "merged_worktree": wt["name"],
        "branch": branch,
        "strategy": strategy,
        "new_head": _head_sha(root),
        "output": out.strip(),
    }


def cleanup_worktree(
    repo: Path,
    name_or_path: str,
    *,
    force: bool = False,
    delete_branch: bool = False,
) -> dict[str, Any]:
    root = _ensure_git_repo(repo)
    wt = _find_worktree(root, name_or_path)
    if wt.get("is_main"):
        raise WorkspaceError("Refusing to remove the main repository worktree")
    cmd = ["worktree", "remove"] + (["--force"] if force else []) + [wt["path"]]
    rc, out, err = run_git(root, cmd)
    if rc != 0:
        raise WorkspaceError(f"git worktree remove failed: {err.strip() or out.strip()}")
    branch_deleted = False
    branch = wt.get("branch") or ""
    if delete_branch and branch:
        flag = "-D" if force else "-d"
        rc_b, _, _ = run_git(root, ["branch", flag, branch])
        branch_deleted = rc_b == 0
    return {
        "ok": True,
        "removed_worktree": wt["name"],
        "removed_path": wt["path"],
        "branch": branch,
        "branch_deleted": branch_deleted,
    }


# ---------- 4. Non-Polluting Hidden Git Ref Checkpoints (T3 Code Pattern) ----------


def _checkpoint_prefix(run_id: str) -> str:
    return f"{CHECKPOINT_REF_PREFIX}/{_slugify(run_id, 48)}"


def list_checkpoints(repo: Path, *, run_id: Optional[str] = None) -> dict[str, Any]:
    root = _ensure_git_repo(repo)
    prefix = _checkpoint_prefix(run_id) if run_id else CHECKPOINT_REF_PREFIX
    rc, out, err = run_git(
        root,
        ["for-each-ref", "--sort=-creatordate", "--format=%(refname)\t%(objectname)\t%(creatordate:iso-strict)", prefix],
    )
    if rc != 0:
        raise WorkspaceError(f"git for-each-ref failed: {err.strip()}")
    items: list[dict[str, Any]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        ref, sha, created = parts[0], parts[1], parts[2]
        rc_m, msg, _ = run_git(root, ["show", "-s", "--format=%B", sha])
        meta: dict[str, Any] = {}
        if rc_m == 0:
            try:
                parsed = json.loads(msg.strip())
                if isinstance(parsed, dict):
                    meta = parsed
            except ValueError:
                meta = {"message": msg.strip()}
        items.append({"ref": ref, "sha": sha, "created_at": created, "meta": meta})
    return {"ok": True, "repo": str(root), "checkpoints": items}


def save_checkpoint(
    repo: Path,
    run_id: str,
    label: str,
    *,
    workdir: Optional[Path] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Snapshot entire working tree (tracked + untracked) into a hidden Git ref
    without adding commits to any branch or touching the user's real `.git/index`."""
    target = (workdir or repo).resolve()
    root = _ensure_git_repo(target)
    head = _head_sha(target)
    branch = _current_branch(target)

    existing = list_checkpoints(root, run_id=run_id)["checkpoints"]
    seq = len(existing) + 1
    parent_sha = existing[0]["sha"] if existing else (head if head else "")

    fd, tmp_index = tempfile.mkstemp(prefix="hl-chk-idx-")
    os.close(fd)
    # git requires the temporary index file not to exist initially (or be empty valid index)
    os.unlink(tmp_index)
    try:
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = tmp_index
        # Load current HEAD into temp index if available, then add working tree
        if head:
            run_git(target, ["read-tree", head], env=env)
        rc_add, _, err_add = run_git(target, ["add", "-A", "--", "."], env=env)
        if rc_add != 0:
            raise WorkspaceError(f"checkpoint staging failed: {err_add.strip()}")
        rc_tree, tree_out, err_tree = run_git(target, ["write-tree"], env=env)
        if rc_tree != 0 or not tree_out.strip():
            raise WorkspaceError(f"checkpoint write-tree failed: {err_tree.strip()}")
        tree_sha = tree_out.strip()
    finally:
        if os.path.exists(tmp_index):
            os.unlink(tmp_index)

    payload = {
        "schema": "harness-loop.checkpoint.v1",
        "run_id": run_id,
        "seq": seq,
        "label": label,
        "workdir": str(target),
        "branch": branch,
        "head": head,
        "created_at": _now_iso(),
        **(metadata or {}),
    }
    commit_args = ["commit-tree", tree_sha]
    if parent_sha:
        commit_args += ["-p", parent_sha]
    rc_ct, commit_out, err_ct = run_git(
        target,
        commit_args,
        input_text=json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )
    if rc_ct != 0 or not commit_out.strip():
        raise WorkspaceError(f"checkpoint commit-tree failed: {err_ct.strip()}")
    commit_sha = commit_out.strip()
    ref_name = f"{_checkpoint_prefix(run_id)}/{seq:04d}-{_slugify(label, 36)}"
    rc_ref, _, err_ref = run_git(target, ["update-ref", ref_name, commit_sha])
    if rc_ref != 0:
        raise WorkspaceError(f"checkpoint update-ref failed: {err_ref.strip()}")
    return {
        "ok": True,
        "ref": ref_name,
        "sha": commit_sha,
        "tree_sha": tree_sha,
        "seq": seq,
        "meta": payload,
    }


def diff_checkpoints(repo: Path, from_ref: str, to_ref: str) -> dict[str, Any]:
    root = _ensure_git_repo(repo)
    rc_stat, stat_out, err = run_git(root, ["diff", "--stat", from_ref, to_ref])
    if rc_stat != 0:
        raise WorkspaceError(f"checkpoint diff failed: {err.strip()}")
    rc_diff, diff_out, _ = run_git(root, ["diff", from_ref, to_ref])
    return {
        "ok": True,
        "from_ref": from_ref,
        "to_ref": to_ref,
        "diff_stat": stat_out.strip(),
        "diff": diff_out,
    }


def restore_checkpoint(
    repo: Path,
    ref: str,
    *,
    run_id: str = "restore",
    workdir: Optional[Path] = None,
    safety_backup: bool = True,
) -> dict[str, Any]:
    """Restore working tree to exact hidden-ref checkpoint without rewriting git branch history.
    Extra files created after the checkpoint are safely relocated (never `rm`-ed)."""
    target = (workdir or repo).resolve()
    root = _ensure_git_repo(target)
    rc_ver, chk_sha, err_ver = run_git(target, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if rc_ver != 0:
        raise WorkspaceError(f"Invalid checkpoint ref {ref!r}: {err_ver.strip()}")
    chk_sha = chk_sha.strip()

    backup_info = None
    if safety_backup:
        backup_info = save_checkpoint(root, run_id, "pre-restore-safety", workdir=target, metadata={"target_ref": ref})

    # List files present in the target checkpoint tree
    rc_ls, chk_files_out, err_ls = run_git(target, ["ls-tree", "-r", "-z", "--name-only", chk_sha])
    if rc_ls != 0:
        raise WorkspaceError(f"Failed to inspect checkpoint tree: {err_ls.strip()}")
    chk_files = {p for p in chk_files_out.split("\0") if p}

    # List currently present tracked + non-ignored untracked files
    rc_cur1, cur_tracked, _ = run_git(target, ["ls-files", "-z"])
    rc_cur2, cur_untracked, _ = run_git(target, ["ls-files", "--others", "--exclude-standard", "-z"])
    current_files = {p for p in (cur_tracked.split("\0") + cur_untracked.split("\0")) if p}

    extra_files = sorted(current_files - chk_files)
    relocated_dir: Optional[Path] = None
    relocated: list[str] = []
    if extra_files:
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        relocated_dir = root / ".agent-loop" / "_restore_quarantine" / f"{ts}-{_slugify(ref.split('/')[-1], 24)}"
        for rel in extra_files:
            src = target / rel
            if src.exists() or src.is_symlink():
                dst = relocated_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                relocated.append(rel)

    # Restore exact file contents from checkpoint tree via isolated temp index
    fd, tmp_index = tempfile.mkstemp(prefix="hl-restore-idx-")
    os.close(fd)
    os.unlink(tmp_index)
    try:
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = tmp_index
        rc_rt, _, err_rt = run_git(target, ["read-tree", chk_sha], env=env)
        if rc_rt != 0:
            raise WorkspaceError(f"checkpoint read-tree failed: {err_rt.strip()}")
        rc_co, _, err_co = run_git(target, ["checkout-index", "-a", "-f"], env=env)
        if rc_co != 0:
            raise WorkspaceError(f"checkpoint checkout-index failed: {err_co.strip()}")
    finally:
        if os.path.exists(tmp_index):
            os.unlink(tmp_index)

    return {
        "ok": True,
        "restored_ref": ref,
        "restored_sha": chk_sha,
        "restored_file_count": len(chk_files),
        "relocated_extra_files": relocated,
        "quarantine_dir": str(relocated_dir) if relocated_dir else "",
        "safety_backup": backup_info,
    }
