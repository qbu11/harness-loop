#!/usr/bin/env python3
"""Deterministic Post-Verifier repository and gate auditor for harness-loop.

Read-only script that inspects git commit range <base>..<head>, verifies
worktree cleanliness, CUI-First commit ordering, absence of AI attribution,
forbidden-path protection, leftover failure screenshots, and report freshness.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


DEFAULT_FRONTEND_PREFIXES = ("frontend/src/", "src/components/", "src/pages/")
DEFAULT_FORBIDDEN_PREFIXES = ("backend/data/", "docs/design-refs/")
DEFAULT_CUI_REGEX = r"(?i)(p0|cui|cli先行|后端|backend\b)"
DEFAULT_MILESTONE_REGEX = r"(?i)(?:^|[^A-Za-z0-9])(M\d+)(?=$|[^A-Za-z0-9])"
AI_ATTRIBUTION_RE = re.compile(
    r"(?i)(co-authored-by:\s*[^\n]*(claude|anthropic|openai|codex|gemini|copilot|antigravity|cursor|windsurf|opencode|kimi|grok|aider|goose)|generated with \[?claude|noreply@anthropic\.com|🤖\s*generated)"
)


def run_git(repo: Path, args: list[str]) -> tuple[int, str, str]:
    """Execute a read-only git command inside repo with unquoted paths and zero index locks."""
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def classify_path(
    rel_path: str,
    frontend_prefixes: tuple[str, ...],
    reports_dir: str,
    screenshots_dir: str,
) -> str:
    """Categorize a repo-relative path into layer buckets."""
    if any(rel_path.startswith(p) for p in frontend_prefixes):
        return "frontend"
    if rel_path.startswith(reports_dir.rstrip("/") + "/") or rel_path.startswith(
        screenshots_dir.rstrip("/") + "/"
    ):
        return "tests_or_reports"
    if (
        rel_path.startswith("docs/")
        or rel_path == "AGENTS.md"
        or rel_path.endswith(".md")
    ):
        return "docs"
    if (
        rel_path.startswith("e2e/")
        or rel_path.startswith("tests/")
        or rel_path.endswith("_test.rs")
        or rel_path.endswith(".test.ts")
        or rel_path.endswith(".test.tsx")
        or (rel_path.startswith("environment/") and rel_path.endswith(".json"))
        or (
            rel_path.startswith("scripts/")
            and any(
                k in Path(rel_path).name
                for k in ("acceptance", "visual", "smoke", "unit-frontend")
            )
            and "cli" not in Path(rel_path).name
        )
    ):
        return "tests_or_reports"
    if (
        rel_path.startswith("backend/")
        or rel_path.startswith("environment/")
        or rel_path.startswith("scripts/")
        or rel_path.startswith("cli/")
        or rel_path.endswith((".rs", ".py", ".sh", ".go", ".sql"))
    ):
        return "backend_or_cli"
    return "other"


def load_commit_records(
    repo: Path,
    base: str,
    head: str,
    frontend_prefixes: tuple[str, ...],
    reports_dir: str,
    screenshots_dir: str,
) -> list[dict[str, Any]]:
    """Load commit metadata and touched files for <base>..<head> in chronological order."""
    sep = "\x1e"
    field_sep = "\x1f"
    fmt = f"%H{field_sep}%h{field_sep}%ct{field_sep}%P{field_sep}%s{field_sep}%B{sep}"
    rc, out, err = run_git(repo, ["log", f"{base}..{head}", "--reverse", f"--format={fmt}"])
    if rc != 0:
        raise RuntimeError(f"git log failed for {base}..{head}: {err.strip()}")

    commits: list[dict[str, Any]] = []
    for chunk in out.split(sep):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        parts = chunk.split(field_sep, 5)
        if len(parts) != 6:
            continue
        full_hash, short_hash, ct_str, parents_str, subject, body = parts
        parents = [p for p in parents_str.strip().split() if p]
        is_merge = len(parents) > 1
        rc_files, files_out, err_files = run_git(
            repo, ["diff-tree", "-m", "--first-parent", "--root", "--no-commit-id", "--name-only", "-r", "-z", full_hash]
        )
        if rc_files != 0:
            raise RuntimeError(f"git diff-tree failed for commit {full_hash}: {err_files.strip()}")
        files = sorted({f for f in files_out.split("\0") if f.strip()})
        all_parent_files = files
        evil_merge_layers: list[str] = []
        if is_merge:
            rc_all_f, all_f_out, err_all_f = run_git(
                repo, ["diff-tree", "-m", "--root", "--no-commit-id", "--name-only", "-r", "-z", full_hash]
            )
            if rc_all_f != 0:
                raise RuntimeError(f"git diff-tree (merge all parents) failed for commit {full_hash}: {err_all_f.strip()}")
            all_parent_files = sorted(set(files) | {f for f in all_f_out.split("\0") if f.strip()})
            # Exact 3-way merge-base check (R31 #3 / R32 #3): for 2-parent merges, compare BOTH file mode
            # AND object hash via `git ls-tree` so a file is cleanly inherited ONLY if
            # (M==p1 and p2==mb) OR (M==p2 and p1==mb) OR (M==p1==p2). Any evil-merge edit, mode change
            # (e.g. 100755 -> 100644), conflict choice, or manual revert to an untouched parent is flagged!
            substantive_merge_files: list[str] = []
            if len(parents) == 2:
                p1, p2 = parents[0], parents[1]
                rc_mb, mb_out, _ = run_git(repo, ["merge-base", "--all", p1, p2])
                mbs = [line.strip() for line in mb_out.splitlines() if line.strip()] if rc_mb == 0 else []
                if len(mbs) != 1:
                    substantive_merge_files = list(all_parent_files)
                else:
                    mb = mbs[0]
                    def _tree_entry(rev: str, rel_p: str) -> str:
                        rc_x, out_x, _ = run_git(repo, ["ls-tree", rev, "--", rel_p])
                        if rc_x != 0:
                            return f"<ERROR:{rev}>"
                        line_x = out_x.strip()
                        if not line_x:
                            return "<MISSING>"
                        parts_x = line_x.split(None, 3)
                        if len(parts_x) < 3:
                            return f"<ERROR:{rev}>"
                        return f"{parts_x[0]}:{parts_x[2]}"
                    for rel_f in all_parent_files:
                        bm = _tree_entry(full_hash, rel_f)
                        b1 = _tree_entry(p1, rel_f)
                        b2 = _tree_entry(p2, rel_f)
                        bmb = _tree_entry(mb, rel_f)
                        clean_inherit = (
                            not bm.startswith("<ERROR:")
                            and not b1.startswith("<ERROR:")
                            and not b2.startswith("<ERROR:")
                            and not bmb.startswith("<ERROR:")
                            and (
                                (bm == b1 and b2 == bmb)
                                or (bm == b2 and b1 == bmb)
                                or (bm == b1 and bm == b2)
                            )
                        )
                        if not clean_inherit:
                            substantive_merge_files.append(rel_f)
            else:
                substantive_merge_files = list(all_parent_files)
            evil_merge_layers = sorted(
                {classify_path(f, frontend_prefixes, reports_dir, screenshots_dir) for f in substantive_merge_files}
            )
        layers = sorted(
            {classify_path(f, frontend_prefixes, reports_dir, screenshots_dir) for f in files}
        )
        commits.append(
            {
                "hash": full_hash,
                "short": short_hash,
                "timestamp": int(ct_str),
                "is_merge": is_merge,
                "subject": subject.strip(),
                "body": body.strip(),
                "files": files,
                "all_parent_files": all_parent_files,
                "layers": layers,
                "evil_merge_layers": evil_merge_layers,
            }
        )
    return commits


def _extract_milestone(subject: str, milestone_re: re.Pattern[str] | None) -> str:
    """Extract normalized milestone token (e.g. 'M1', 'M2') from commit subject."""
    if not milestone_re:
        return ""
    m = milestone_re.search(subject)
    return m.group(1).upper() if m else ""


def check_cui_first(
    commits: list[dict[str, Any]],
    cui_regex: re.Pattern[str],
    frontend_prefixes: tuple[str, ...],
    milestone_regex: re.Pattern[str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify CUI-First commit boundary and per-milestone backend-before-frontend ordering."""
    cui_violations: list[dict[str, Any]] = []
    feat_backend_indices: list[int] = []
    feat_frontend_indices: list[int] = []
    mixed_feat_commits: list[str] = []
    milestone_buckets: dict[str, dict[str, list[int]]] = {}
    untagged_backend_indices: list[int] = []
    untagged_frontend_indices: list[int] = []

    for idx, c in enumerate(commits):
        frontend_files = [f for f in c["files"] if any(f.startswith(p) for p in frontend_prefixes)]
        if cui_regex.search(c["subject"]) and frontend_files:
            cui_violations.append({"commit": c["short"], "subject": c["subject"], "frontend_files": frontend_files})

        is_feat = c["subject"].lower().startswith("feat")
        has_backend = "backend_or_cli" in c["layers"]
        has_frontend = bool(frontend_files)
        if is_feat:
            if has_backend and has_frontend:
                mixed_feat_commits.append(f"{c['short']} {c['subject']}")
            if has_backend:
                feat_backend_indices.append(idx)
            if has_frontend:
                feat_frontend_indices.append(idx)
            ms = _extract_milestone(c["subject"], milestone_regex)
            if ms:
                bucket = milestone_buckets.setdefault(ms, {"backend": [], "frontend": []})
                if has_backend:
                    bucket["backend"].append(idx)
                if has_frontend:
                    bucket["frontend"].append(idx)
            else:
                if has_backend:
                    untagged_backend_indices.append(idx)
                if has_frontend:
                    untagged_frontend_indices.append(idx)

    order_ok = True
    order_detail = "ok"
    milestone_orders: dict[str, str] = {}
    if milestone_buckets:
        bad_details: list[str] = []
        for ms in sorted(milestone_buckets):
            b_idxs = milestone_buckets[ms]["backend"]
            f_idxs = milestone_buckets[ms]["frontend"]
            if b_idxs and f_idxs and min(f_idxs) < min(b_idxs):
                msg = (
                    f"[{ms}] frontend feat commit (idx {min(f_idxs)}) precedes "
                    f"backend feat commit (idx {min(b_idxs)})"
                )
                milestone_orders[ms] = msg
                bad_details.append(msg)
            else:
                milestone_orders[ms] = "ok"
        if untagged_backend_indices and untagged_frontend_indices and min(untagged_frontend_indices) < min(untagged_backend_indices):
            msg = (
                f"[untagged] frontend feat commit (idx {min(untagged_frontend_indices)}) precedes "
                f"backend feat commit (idx {min(untagged_backend_indices)})"
            )
            milestone_orders["untagged"] = msg
            bad_details.append(msg)
        if bad_details:
            order_ok = False
            order_detail = "; ".join(bad_details)
    elif feat_backend_indices and feat_frontend_indices:
        if min(feat_frontend_indices) < min(feat_backend_indices):
            order_ok = False
            order_detail = (
                f"frontend feat commit (idx {min(feat_frontend_indices)}) precedes "
                f"backend feat commit (idx {min(feat_backend_indices)})"
            )
    elif not any(c["subject"].lower().startswith("feat") for c in commits):
        all_backend = [i for i, c in enumerate(commits) if "backend_or_cli" in c["layers"]]
        all_frontend = [i for i, c in enumerate(commits) if "frontend" in c["layers"]]
        if all_backend and all_frontend and min(all_frontend) < min(all_backend):
            order_ok = False
            order_detail = (
                f"frontend code commit (idx {min(all_frontend)}) precedes "
                f"backend code commit (idx {min(all_backend)})"
            )

    passed = not cui_violations and order_ok and not mixed_feat_commits
    return passed, {
        "cui_stage_frontend_violations": cui_violations,
        "mixed_feat_commits": mixed_feat_commits,
        "order_ok": order_ok,
        "order_detail": order_detail,
        "milestone_orders": milestone_orders,
    }


def _git_path_is_symlink(repo: Path, head: str, rel_path: str) -> tuple[bool, bool, str]:
    """Return (ok, is_symlink, err) checking git ls-tree file mode at `head` for `rel_path`."""
    rc, out, err = run_git(repo, ["ls-tree", head, "--", rel_path])
    if rc != 0:
        return False, False, err.strip() or f"git ls-tree failed for {rel_path}"
    line = out.strip()
    if not line:
        return True, False, ""
    mode = line.split(" ", 1)[0].strip()
    return True, (mode == "120000"), ""


def read_json_at_ref_or_disk(repo: Path, head: str, rel_path: str, prefer_git: bool) -> tuple[dict[str, Any] | None, str]:
    """Read a JSON file bound to the exact audited blob (or clean non-symlink disk file), returning (data, error_reason)."""
    raw = ""
    found = False
    disk = repo / rel_path
    if not prefer_git and disk.is_symlink():
        return None, "symlink_report_forbidden"

    ok_mode, is_git_sym, mode_err = _git_path_is_symlink(repo, head, rel_path)
    if not ok_mode:
        return None, f"git_mode_check_failed: {mode_err}"
    if is_git_sym:
        return None, "git_symlink_report_forbidden"

    if prefer_git:
        rc, out, _ = run_git(repo, ["show", f"{head}:{rel_path}"])
        if rc == 0:
            raw = out
            found = True
    else:
        if disk.exists():
            try:
                raw = disk.read_text(encoding="utf-8", errors="replace")
                found = True
            except OSError as exc:
                return None, f"read_error: {exc}"
        else:
            rc, out, _ = run_git(repo, ["show", f"{head}:{rel_path}"])
            if rc == 0:
                raw = out
                found = True
    if not found:
        return None, "missing_file"
    if not raw.strip():
        return None, "empty_json"
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return None, f"non_object_json ({type(parsed).__name__})"
        return parsed, ""
    except json.JSONDecodeError as exc:
        return None, f"invalid_json: {exc}"


def _parse_nonneg_int_count(val: Any) -> tuple[bool, int]:
    """Parse finite non-negative integer check count strictly; reject bool/NaN/Inf/negative/fractional."""
    if isinstance(val, bool) or val is None:
        return False, 0
    if isinstance(val, int):
        return (val >= 0), (val if val >= 0 else 0)
    if isinstance(val, float):
        if not math.isfinite(val) or val < 0 or not val.is_integer():
            return False, 0
        return True, int(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return False, 0
        try:
            f = float(s)
        except ValueError:
            return False, 0
        if not math.isfinite(f) or f < 0 or not f.is_integer():
            return False, 0
        return True, int(f)
    return False, 0


def _parse_report_embedded_ts(data: dict[str, Any]) -> tuple[bool, int]:
    """Parse optional embedded timestamp in a report JSON. Returns (present_and_valid, epoch_sec).
    Returns (False, -1) if present but invalid/non-positive; returns (False, 0) if absent."""
    raw = None
    for key in ("timestamp", "finished_at", "generated_at", "completed_at", "run_at"):
        if key in data and data.get(key) is not None:
            raw = data.get(key)
            break
    if raw is None:
        return False, 0
    if isinstance(raw, bool):
        return False, -1
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)) or float(raw) <= 0:
            return False, -1
        val = float(raw)
        if val > 1e12:  # epoch milliseconds
            val = val / 1000.0
        return True, int(val)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return False, -1
        try:
            num = float(s)
            if not math.isfinite(num) or num <= 0:
                return False, -1
            if num > 1e12:
                num = num / 1000.0
            return True, int(num)
        except ValueError:
            pass
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            ep = int(dt.timestamp())
            return (ep > 0), (ep if ep > 0 else -1)
        except ValueError:
            return False, -1
    return False, -1


def list_new_or_untracked_screenshots(
    repo: Path, base: str, head: str, screenshots_dir: str, include_worktree: bool
) -> tuple[list[str], list[str], list[str]]:
    """Return (new_failure_shots, preexisting_failure_shots, git_errors)."""
    prefix = screenshots_dir.rstrip("/")
    prefix_slash = prefix + "/"
    git_errors: list[str] = []

    rc_diff, diff_out, err_diff = run_git(
        repo, ["diff", "--name-status", f"{base}..{head}", "--", prefix]
    )
    changed_shots: list[str] = []
    if rc_diff != 0:
        git_errors.append(f"git diff screenshots failed: {err_diff.strip()}")
    else:
        for line in diff_out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and not parts[0].startswith("D"):
                changed_shots.append(parts[-1].strip())

    if include_worktree:
        rc_untracked, untracked_out, err_untracked = run_git(
            repo, ["ls-files", "--others", "--exclude-standard", "--", prefix]
        )
        if rc_untracked != 0:
            git_errors.append(f"git ls-files screenshots failed: {err_untracked.strip()}")
        else:
            changed_shots.extend(
                line.strip() for line in untracked_out.splitlines() if line.strip()
            )

    rc_all, all_out, err_all = run_git(repo, ["ls-tree", "-r", "--name-only", head, "--", prefix])
    if rc_all != 0:
        git_errors.append(f"git ls-tree screenshots failed: {err_all.strip()}")
        all_shots: list[str] = []
    else:
        all_shots = [line.strip() for line in all_out.splitlines() if line.strip()]
    if not all_shots and (repo / prefix).exists():
        all_shots = [str(p.relative_to(repo)) for p in sorted((repo / prefix).rglob("*.png"))]

    def _is_fail(p: str) -> bool:
        n = Path(p).name.lower()
        return p.startswith(prefix_slash) and ("failure" in n or "failed" in n)

    new_fails = sorted({p for p in changed_shots if _is_fail(p)})
    preexisting_fails = sorted({p for p in all_shots if _is_fail(p) and p not in new_fails})
    return new_fails, preexisting_fails, git_errors


_HEX_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _git_report_blob_provenance(
    repo: Path, base: str, head: str, rel: str
) -> tuple[bool, int, list[tuple[str, int]], bool, str]:
    """Return (ok, nonmerge_ts, valid_candidates[(sha, ts)], blob_only_in_merge, err) bound to `head:rel`.

    Invariant (#8/#10 / R31 #4):
    1. Only non-merge commits that actually changed `rel` to `cur_blob` (skipping mode-only commits) qualify.
    2. Every commit `c_diff` in `base..head -- rel` whose blob differs from `cur_blob` (or deleted `rel`) MUST
       be superseded by AT LEAST ONE valid non-merge candidate (`any(is_ancestor(c_diff, cand))`) — allowing
       legitimate independent branch reruns before a clean merge while rejecting merge-restored old PASS blobs!
    """
    rc_b, cur_blob_out, err_b = run_git(repo, ["rev-parse", f"{head}:{rel}"])
    if rc_b != 0:
        return False, 0, [], False, err_b.strip() or f"unable to resolve blob {head}:{rel}"
    cur_blob = cur_blob_out.strip()

    # Use `--full-history --no-merges --topo-order` without arbitrary `-n` truncation (R28 #7 / R32) so
    # TREESAME simplification or >60 mode-only/historical commits NEVER drop valid provenance candidates!
    rc, out, err = run_git(
        repo, ["log", "--full-history", "--no-merges", "--topo-order", "--format=%H:%ct", head, "--", rel]
    )
    if rc != 0:
        return False, 0, [], False, err.strip()

    candidates: list[tuple[str, int]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        c_hash, c_ts_str = line.split(":", 1)
        c_hash = c_hash.strip()
        rc_cb, cb_out, _ = run_git(repo, ["rev-parse", f"{c_hash}:{rel}"])
        if rc_cb == 0 and cb_out.strip() == cur_blob:
            # Skip mode-only commits (e.g., `chmod +x`) whose parent ALREADY had the identical blob hash,
            # so a mode-only commit on top of a merge-restored report cannot manufacture fresh provenance!
            rc_pb, pb_out, _ = run_git(repo, ["rev-parse", f"{c_hash}^:{rel}"])
            if rc_pb == 0 and pb_out.strip() == cur_blob:
                continue
            try:
                candidates.append((c_hash, int(c_ts_str)))
            except ValueError:
                return False, 0, [], False, f"invalid commit timestamp: {c_ts_str!r}"

    if candidates:
        rc_rev, rev_out, err_rev = run_git(repo, ["rev-list", "--full-history", f"{base}..{head}", "--", rel])
        if rc_rev != 0:
            return False, 0, [], False, err_rev.strip() or f"git rev-list failed for {rel}"
        differing_commits: list[str] = []
        for c_touch in rev_out.splitlines():
            c_touch = c_touch.strip()
            if not c_touch:
                continue
            rc_tb, tb_out, _ = run_git(repo, ["rev-parse", f"{c_touch}:{rel}"])
            if rc_tb != 0 or tb_out.strip() != cur_blob:
                differing_commits.append(c_touch)
        # Every differing commit in `base..head` MUST be superseded by at least one non-merge candidate!
        for c_diff in differing_commits:
            covered = False
            for cand_sha, _ in candidates:
                if c_diff == cand_sha:
                    covered = True
                    break
                rc_anc, _, _ = run_git(repo, ["merge-base", "--is-ancestor", c_diff, cand_sha])
                if rc_anc == 0:
                    covered = True
                    break
            if not covered:
                return True, 0, [], True, ""
        best_ts = max(ts for _, ts in candidates)
        return True, best_ts, candidates, False, ""

    # No non-merge commit produced this exact blob hash -> check if any commit touched path
    rc2, out2, err2 = run_git(repo, ["log", "-1", "--format=%ct", head, "--", rel])
    if rc2 != 0:
        return False, 0, [], False, err2.strip()
    if out2.strip():
        return True, 0, [], True, ""
    return True, 0, [], False, ""


def inspect_reports(
    repo: Path,
    base: str,
    head: str,
    commits: list[dict[str, Any]],
    reports_dir: str,
    allow_known: set[str],
    prefer_git: bool,
    *,
    stage: str = "full",
    require_reports: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Check report zero-failure invariant, execution evidence, and stage-appropriate freshness."""
    prefix = reports_dir.rstrip("/") + "/"
    git_errors: list[str] = []

    non_merge_commits = [c for c in commits if not c.get("is_merge")]
    touched_nonmerge_reports: dict[str, int] = {}
    for c in non_merge_commits:
        for f in c["files"]:
            if f.startswith(prefix) and f.endswith(".json"):
                touched_nonmerge_reports[f] = max(touched_nonmerge_reports.get(f, 0), c["timestamp"])

    # Code freshness thresholds include ALL non-merge code commits PLUS any merge commit that itself
    # modified/introduced code (`evil_merge_layers` via `diff-tree --cc`), while clean `--no-ff` merges
    # (which introduce zero new code beyond their parent commits) do NOT falsely invalidate branch reports!
    def _commit_effective_layers(c: dict[str, Any]) -> list[str]:
        if c.get("is_merge"):
            return list(c.get("evil_merge_layers") or [])
        return list(c.get("layers") or [])

    backend_commits = [c for c in commits if "backend_or_cli" in _commit_effective_layers(c)]
    frontend_commits = [c for c in commits if "frontend" in _commit_effective_layers(c)]
    all_code_commits = [
        c for c in commits
        if "backend_or_cli" in _commit_effective_layers(c) or "frontend" in _commit_effective_layers(c)
    ]

    last_backend_commit = max(backend_commits, key=lambda c: c["timestamp"], default=None)
    last_frontend_commit = max(frontend_commits, key=lambda c: c["timestamp"], default=None)
    last_backend_ts = int(last_backend_commit["timestamp"]) if last_backend_commit else 0
    last_frontend_ts = int(last_frontend_commit["timestamp"]) if last_frontend_commit else 0
    last_code_ts = max(last_backend_ts, last_frontend_ts)
    # Invariant (#8): collect ALL relevant code commit hashes (not just one max-ts commit!) so same-second
    # commits can NEVER let an earlier commit's report bypass a later same-second code change!
    backend_commit_hashes = [c["hash"] for c in backend_commits if c.get("hash")]
    all_code_commit_hashes = [c["hash"] for c in all_code_commits if c.get("hash")]

    # Invariant (#7): require explicit GUI/UI/visual/browser/frontend/acceptance evidence — bare `smoke`
    # (especially `smoke-cli.json`) MUST NOT satisfy the frontend GUI release gate!
    cli_report_re = re.compile(r"(?:^|[-_.])(?:cli|cui|backend|api|unit)(?:$|[-_.])", re.IGNORECASE)
    gui_report_re = re.compile(
        r"(?:^|[-_.])(?:visual|ui|gui|browser|playwright|frontend|acceptance-report|research-acceptance|frontend-.*-acceptance|v(?:[6-9]|\d{2,}).*-acceptance)(?:$|[-_.])",
        re.IGNORECASE,
    )

    def _classify_report_is_gui(report_name: str, report_data: dict[str, Any] | None) -> bool:
        # Invariant (#7/#9): CLI/CUI/backend/api/unit filename OR ANY CLI/CUI/unit metadata field
        # ALWAYS takes strict precedence over any GUI/frontend label!
        if cli_report_re.search(report_name):
            return False
        has_gui_meta = False
        if isinstance(report_data, dict):
            for k_meta in ("stage", "kind", "layer", "suite", "type"):
                mv = str(report_data.get(k_meta) or "").strip().lower()
                if mv in ("cli", "cui", "backend", "api", "unit"):
                    return False
                if mv in ("gui", "ui", "visual", "browser", "frontend", "e2e_gui", "playwright"):
                    has_gui_meta = True
        return has_gui_meta or bool(gui_report_re.search(report_name))

    candidate_set: set[str] = set()
    tree_reports_set: set[str] = set()
    reports_root = repo / reports_dir
    # Invariant (#8): ALWAYS enumerate committed reports from the pinned Git tree (defeats sparse-checkout hiding!),
    # then union with working-tree reports when worktree checks are enabled!
    rc_ls, ls_out, err_ls = run_git(repo, ["ls-tree", "-r", "--name-only", "-z", head, "--", reports_dir.rstrip("/")])
    if rc_ls != 0:
        git_errors.append(f"git ls-tree reports failed: {err_ls.strip()}")
    else:
        for rel in ls_out.split("\0"):
            rel = rel.strip()
            if rel.endswith(".json") and Path(rel).name not in allow_known:
                candidate_set.add(rel)
                tree_reports_set.add(rel)
    if not prefer_git and reports_root.exists():
        for p in sorted(reports_root.rglob("*.json")):
            if p.name not in allow_known:
                candidate_set.add(str(p.relative_to(repo)))
    candidate_paths: list[str] = sorted(candidate_set)

    failed_reports: list[dict[str, Any]] = []
    invalid_reports: list[dict[str, Any]] = []
    stale_candidates: list[dict[str, Any]] = []
    checked: list[dict[str, Any]] = []
    skipped_gui_reports: list[str] = []
    max_fresh_gui_report_ts = 0
    has_fresh_cli_report = False
    has_valid_fresh_gui_report = False

    for rel in candidate_paths:
        name = Path(rel).name
        if name in allow_known:
            continue
        in_pinned_tree = rel in tree_reports_set
        is_dirty_file = False
        disk_report = repo / rel
        if not prefer_git and disk_report.exists():
            if disk_report.is_symlink():
                invalid_reports.append({"report": rel, "error": "symlink_report_forbidden"})
                continue
            if not in_pinned_tree:
                rc_st, st_out, err_st = run_git(repo, ["status", "--porcelain", "--", rel])
                if rc_st != 0:
                    git_errors.append(f"git status report failed for {rel}: {err_st.strip()}")
                elif bool(st_out.strip()):
                    is_dirty_file = True
        # Invariant (#8): ANY report committed in `pinned_head` MUST be read directly from the immutable
        # `pinned_head` Git blob so temporary disk tampering (e.g. failed=1 -> failed=0 -> failed=1) can NEVER pass!
        data, err_reason = read_json_at_ref_or_disk(repo, head, rel, prefer_git=(prefer_git or in_pinned_tree))
        if not data:
            if stage == "cui" and _classify_report_is_gui(name, None):
                skipped_gui_reports.append(rel)
                continue
            invalid_reports.append({"report": rel, "error": err_reason or "unreadable"})
            continue
        is_gui_report = _classify_report_is_gui(name, data)
        if stage == "cui" and is_gui_report:
            skipped_gui_reports.append(rel)
            continue

        raw_failed = data.get("failed", data.get("checks_failed"))
        if raw_failed is None:
            invalid_reports.append({"report": rel, "error": "missing_failed_field"})
            continue
        ok_failed, failed_num = _parse_nonneg_int_count(raw_failed)
        if not ok_failed:
            invalid_reports.append({"report": rel, "error": f"invalid_failed_count ({raw_failed!r})"})
            continue

        raw_passed = data.get("passed", data.get("checks_passed"))
        if raw_passed is None:
            invalid_reports.append({"report": rel, "error": "missing_passed_field"})
            continue
        ok_passed, passed_num = _parse_nonneg_int_count(raw_passed)
        if not ok_passed:
            invalid_reports.append({"report": rel, "error": f"invalid_passed_count ({raw_passed!r})"})
            continue
        if passed_num + failed_num <= 0:
            invalid_reports.append({"report": rel, "error": "zero_executed_checks (passed + failed == 0)"})
            continue

        has_embedded_ts, embedded_ts = _parse_report_embedded_ts(data)
        if embedded_ts < 0:
            invalid_reports.append({"report": rel, "error": "invalid_or_nonpositive_timestamp"})
            continue

        # Determine true non-merge commit timestamp & candidate SHAs bound to this EXACT report blob!
        ok_git_ts, git_report_ts, git_report_cands, only_in_merge, err_git_ts = _git_report_blob_provenance(repo, base, head, rel)
        if not ok_git_ts and not is_dirty_file:
            git_errors.append(f"git report blob provenance failed for {rel}: {err_git_ts}")
            git_report_ts = 0
            git_report_cands = []

        report_ts = int(disk_report.stat().st_mtime) if (is_dirty_file and disk_report.exists()) else git_report_ts
        if has_embedded_ts:
            report_ts = min(report_ts, embedded_ts) if report_ts > 0 else embedded_ts

        required_ts = last_backend_ts if stage == "cui" else (last_code_ts if is_gui_report else last_backend_ts)
        required_commit_hashes = (
            backend_commit_hashes
            if (stage == "cui" or not is_gui_report)
            else all_code_commit_hashes
        )

        # Optional code-version binding when report embeds commit/git_sha/head
        embedded_commit = ""
        for ckey in ("commit", "git_sha", "git_head", "head"):
            cv = data.get(ckey)
            if isinstance(cv, str) and cv.strip():
                embedded_commit = cv.strip()
                break

        is_fresh = True
        stale_reason = ""
        # Invariant: a committed report blob created or rewritten ONLY in a merge commit has NO non-merge
        # provenance regardless of any embedded timestamp/commit fields placed inside the merge!
        if only_in_merge and not is_dirty_file:
            is_fresh = False
            stale_reason = "report_blob_created_or_rewritten_in_merge_without_provenance"
        elif required_ts > 0:
            if report_ts <= 0:
                is_fresh = False
                stale_reason = "missing_or_zero_report_timestamp"
            elif has_embedded_ts and embedded_ts < required_ts:
                # R34 #5: Embedded report generation timestamp has ZERO +5s grace — a report explicitly
                # generated BEFORE a code commit or evil merge cannot possibly have verified that commit!
                is_fresh = False
                stale_reason = "report_embedded_ts_older_than_code_commit"
            elif report_ts + 5 < required_ts:
                is_fresh = False
                stale_reason = "report_older_than_code_commit"

        # Invariant (#8 / R31 #4): verify commit-graph ancestry — AT LEAST ONE valid non-merge provenance
        # candidate for `head:rel` MUST have EVERY required code commit in its ancestry!
        if is_fresh and not is_dirty_file and git_report_cands and required_commit_hashes:
            matching_cand_ts = 0
            missing_desc = ""
            for cand_sha, cand_ts in git_report_cands:
                cand_ok = True
                for req_sha in required_commit_hashes:
                    rc_anc_blob, _, _ = run_git(repo, ["merge-base", "--is-ancestor", req_sha, cand_sha])
                    if rc_anc_blob != 0:
                        cand_ok = False
                        if not missing_desc:
                            missing_desc = f"{cand_sha[:12]} does not include {req_sha[:12]}"
                        break
                if cand_ok:
                    matching_cand_ts = max(matching_cand_ts, cand_ts)
            if matching_cand_ts <= 0:
                is_fresh = False
                stale_reason = f"report_commit_predates_code_commit ({missing_desc})"
            elif required_ts > 0:
                if has_embedded_ts and embedded_ts < required_ts:
                    is_fresh = False
                    stale_reason = "report_embedded_ts_older_than_code_commit"
                else:
                    cand_eff_ts = min(matching_cand_ts, embedded_ts) if has_embedded_ts else matching_cand_ts
                    if cand_eff_ts + 5 < required_ts:
                        is_fresh = False
                        stale_reason = "report_older_than_code_commit"

        if is_fresh and embedded_commit:
            # Embedded commit MUST be a pinned hex commit object ID (NEVER a moving ref, even an all-hex branch name!)
            if not _HEX_COMMIT_SHA_RE.match(embedded_commit):
                is_fresh = False
                stale_reason = f"non_pinned_report_commit_ref ({embedded_commit!r})"
            else:
                rc_sym, sym_out, _ = run_git(repo, ["rev-parse", "--symbolic-full-name", embedded_commit])
                if rc_sym == 0 and sym_out.strip():
                    is_fresh = False
                    stale_reason = f"non_pinned_report_commit_ref ({embedded_commit!r} resolves to ref {sym_out.strip()})"
                else:
                    rc_res, resolved_out, _ = run_git(repo, ["rev-parse", "--verify", f"{embedded_commit}^{{commit}}"])
                    if rc_res != 0 or not resolved_out.strip():
                        is_fresh = False
                        stale_reason = f"unresolvable_report_commit ({embedded_commit!r})"
                    else:
                        resolved_sha = resolved_out.strip()
                        if not resolved_sha.lower().startswith(embedded_commit.lower()):
                            is_fresh = False
                            stale_reason = f"non_pinned_report_commit_ref ({embedded_commit!r} != {resolved_sha[:12]})"
                        else:
                            rc_anc_head, _, _ = run_git(repo, ["merge-base", "--is-ancestor", resolved_sha, head])
                            if rc_anc_head != 0:
                                is_fresh = False
                                stale_reason = f"report_commit_not_on_audited_head ({resolved_sha[:12]} not ancestor of {head[:12]})"
                            elif required_commit_hashes:
                                for req_sha in required_commit_hashes:
                                    rc_anc_req, _, _ = run_git(repo, ["merge-base", "--is-ancestor", req_sha, resolved_sha])
                                    if rc_anc_req != 0:
                                        is_fresh = False
                                        stale_reason = f"report_commit_mismatch ({resolved_sha[:12]} does not include {req_sha[:12]})"
                                        break

        if not is_fresh:
            stale_candidates.append(
                {
                    "report": rel,
                    "report_ts": report_ts,
                    "required_ts": required_ts,
                    "is_gui": is_gui_report,
                    "reason": stale_reason,
                }
            )
        else:
            if is_gui_report:
                has_valid_fresh_gui_report = True
                max_fresh_gui_report_ts = max(max_fresh_gui_report_ts, report_ts)
            elif required_ts > 0:
                has_fresh_cli_report = True

        item = {
            "report": rel,
            "passed": passed_num,
            "failed": failed_num,
            "fresh": is_fresh,
            "kind": "gui" if is_gui_report else "cli",
            "report_ts": report_ts,
        }
        checked.append(item)
        if failed_num > 0:
            failed_reports.append(item)

    older_milestone_reports: list[dict[str, Any]] = []
    if stage == "cui" and has_fresh_cli_report:
        older_milestone_reports = stale_candidates
        stale_reports: list[dict[str, Any]] = []
        for item in checked:
            if not item["fresh"]:
                item["older_milestone"] = True
    else:
        stale_reports = stale_candidates

    # Full audit with frontend changes MUST have at least one valid, fresh GUI report even if e2e/reports is missing!
    missing_frontend_report = bool(
        stage != "cui"
        and last_frontend_ts > 0
        and (not has_valid_fresh_gui_report or (max_fresh_gui_report_ts > 0 and max_fresh_gui_report_ts + 5 < last_frontend_ts))
    )
    # R33 #4: Any substantive/evil merge commit modifying backend/CLI code or file modes (e.g. 100755->100644)
    # MUST have at least one valid fresh post-merge report covering it even in repos with zero existing reports!
    has_evil_merge_backend = any(
        c.get("is_merge") and "backend_or_cli" in (c.get("evil_merge_layers") or [])
        for c in commits
    )
    missing_evil_merge_report = bool(
        has_evil_merge_backend
        and not (has_fresh_cli_report if stage == "cui" else (has_fresh_cli_report or has_valid_fresh_gui_report))
    )
    missing_required_reports = bool(require_reports and len(checked) == 0)
    passed = (
        not git_errors
        and not failed_reports
        and not invalid_reports
        and not stale_reports
        and not missing_frontend_report
        and not missing_evil_merge_report
        and not missing_required_reports
    )
    return passed, {
        "stage": stage,
        "checked_count": len(checked),
        "checked": checked,
        "skipped_gui_reports": skipped_gui_reports,
        "failed_reports": failed_reports,
        "invalid_reports": invalid_reports,
        "stale_reports": stale_reports,
        "older_milestone_reports": older_milestone_reports,
        "missing_frontend_report": missing_frontend_report,
        "missing_evil_merge_report": missing_evil_merge_report,
        "missing_required_reports": missing_required_reports,
        "git_errors": git_errors,
        "last_backend_commit_ts": last_backend_ts,
        "last_frontend_commit_ts": last_frontend_ts,
        "last_code_commit_ts": last_code_ts,
    }


def audit(args: argparse.Namespace) -> dict[str, Any]:
    """Run all 7 deterministic audit checks and return structured report."""
    repo = Path(args.repo).resolve()
    frontend_prefixes = tuple(args.frontend_prefix) if args.frontend_prefix else DEFAULT_FRONTEND_PREFIXES
    forbidden_prefixes = tuple(args.forbid_path) if args.forbid_path else DEFAULT_FORBIDDEN_PREFIXES
    cui_regex = re.compile(args.cui_stage_regex)
    milestone_raw = getattr(args, "milestone_regex", DEFAULT_MILESTONE_REGEX)
    milestone_regex = re.compile(milestone_raw) if milestone_raw else None
    stage = getattr(args, "stage", "full")
    allow_known = set(args.allow_known_report or [])

    # Pin BOTH base and head to immutable 40-char commit SHAs upfront so moving refs (e.g. HEAD)
    # can NEVER drift mid-audit across different git subcommands!
    rc_head, pinned_head_raw, err_head = run_git(repo, ["rev-parse", "--verify", f"{args.head}^{{commit}}"])
    if rc_head != 0 or not pinned_head_raw.strip():
        raise RuntimeError(f"Unable to resolve audited head {args.head!r}: {err_head.strip()}")
    pinned_head = pinned_head_raw.strip()

    rc_base, pinned_base_raw, err_base = run_git(repo, ["rev-parse", "--verify", f"{args.base}^{{commit}}"])
    if rc_base != 0 or not pinned_base_raw.strip():
        raise RuntimeError(f"Unable to resolve base commit {args.base!r}: {err_base.strip()}")
    pinned_base = pinned_base_raw.strip()

    rc_cur, cur_sha, _ = run_git(repo, ["rev-parse", "HEAD"])
    prefer_git = args.skip_worktree_check or (rc_cur == 0 and pinned_head != cur_sha.strip())

    checks: list[dict[str, Any]] = []

    if args.skip_worktree_check:
        checks.append({"name": "clean_worktree", "passed": True, "skipped": True, "detail": "skipped via --skip-worktree-check"})
    else:
        rc_st, st_out, _ = run_git(repo, ["status", "--short"])
        dirty = [line for line in st_out.splitlines() if line.strip()] if rc_st == 0 else ["git status error"]
        checks.append({"name": "clean_worktree", "passed": len(dirty) == 0, "detail": dirty})

    rc_anc, _, err_anc = run_git(repo, ["merge-base", "--is-ancestor", pinned_base, pinned_head])
    base_is_ancestor = rc_anc == 0
    commits = load_commit_records(
        repo, pinned_base, pinned_head, frontend_prefixes, args.reports_dir, args.screenshots_dir
    )
    allow_empty_range = bool(getattr(args, "allow_empty_range", False))
    empty_same_commit = allow_empty_range and pinned_head == pinned_base
    commit_chain_ok = base_is_ancestor and (len(commits) > 0 or empty_same_commit)
    checks.append(
        {
            "name": "commit_chain_present",
            "passed": commit_chain_ok,
            "base_is_ancestor": base_is_ancestor,
            "count": len(commits),
            "error": (
                ""
                if base_is_ancestor
                else f"base commit {pinned_base[:12]} is not an ancestor of target head {pinned_head[:12]}"
                + (f" ({err_anc.strip()})" if err_anc.strip() else "")
            ),
            "commits": [
                {"short": c["short"], "timestamp": c["timestamp"], "subject": c["subject"], "layers": c["layers"]}
                for c in commits
            ],
        }
    )

    ai_hits = [
        {"commit": c["short"], "subject": c["subject"]}
        for c in commits
        if AI_ATTRIBUTION_RE.search(c["body"])
    ]
    checks.append({"name": "no_ai_attribution", "passed": len(ai_hits) == 0, "hits": ai_hits})

    cui_ok, cui_detail = check_cui_first(commits, cui_regex, frontend_prefixes, milestone_regex=milestone_regex)
    checks.append({"name": "cui_first_discipline", "passed": cui_ok, **cui_detail})

    rc_diff, diff_out, err_diff = run_git(repo, ["diff", "--name-only", "-z", f"{pinned_base}..{pinned_head}"])
    diff_git_errors: list[str] = []
    if rc_diff != 0:
        diff_git_errors.append(f"git diff {pinned_base}..{pinned_head} failed: {err_diff.strip()}")
        diff_changed: set[str] = set()
    else:
        diff_changed = {f for f in diff_out.split("\0") if f.strip()}
    commit_changed = {
        f
        for c in commits
        for f in (c.get("all_parent_files") or c.get("files") or [])
        if f.strip()
    }
    all_changed = sorted(diff_changed | commit_changed)
    forbidden_hits = [f for f in all_changed if any(f.startswith(p) for p in forbidden_prefixes)]
    checks.append(
        {
            "name": "forbidden_paths_untouched",
            "passed": len(forbidden_hits) == 0 and len(diff_git_errors) == 0,
            "hits": forbidden_hits,
            "git_errors": diff_git_errors,
        }
    )

    failure_shots, preexisting_failure_shots, shot_git_errors = list_new_or_untracked_screenshots(
        repo, pinned_base, pinned_head, args.screenshots_dir, include_worktree=not args.skip_worktree_check
    )
    checks.append(
        {
            "name": "no_leftover_failure_screenshots",
            "passed": len(failure_shots) == 0 and len(shot_git_errors) == 0,
            "hits": failure_shots,
            "preexisting_ignored": preexisting_failure_shots,
            "git_errors": shot_git_errors,
        }
    )

    reports_ok, reports_detail = inspect_reports(
        repo,
        pinned_base,
        pinned_head,
        commits,
        args.reports_dir,
        allow_known,
        prefer_git=prefer_git,
        stage=stage,
        require_reports=bool(getattr(args, "require_reports", False)),
    )
    checks.append({"name": "reports_zero_failed_and_fresh", "passed": reports_ok, **reports_detail})

    passed_count = sum(1 for c in checks if c["passed"])
    failed_count = len(checks) - passed_count
    return {
        "repo": str(repo),
        "range": f"{args.base}..{args.head}",
        "audited_base_full": pinned_base,
        "audited_head_full": pinned_head,
        "stage": stage,
        "passed": passed_count,
        "failed": failed_count,
        "ok": failed_count == 0,
        "checks": checks,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Post-Verifier git and gate audit tool")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--stage", choices=("full", "cui"), default="full")
    parser.add_argument("--milestone-regex", default=DEFAULT_MILESTONE_REGEX)
    parser.add_argument("--frontend-prefix", action="append", default=None)
    parser.add_argument("--cui-stage-regex", default=DEFAULT_CUI_REGEX)
    parser.add_argument("--forbid-path", action="append", default=None)
    parser.add_argument("--reports-dir", default="e2e/reports")
    parser.add_argument("--screenshots-dir", default="e2e/screenshots")
    parser.add_argument("--allow-known-report", action="append", default=None)
    parser.add_argument("--require-reports", action="store_true")
    parser.add_argument("--allow-empty-range", action="store_true")
    parser.add_argument("--skip-worktree-check", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        report = audit(args)
    except RuntimeError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Audit {report['range']}: {report['passed']} passed, {report['failed']} failed")
        for c in report["checks"]:
            mark = "PASS" if c["passed"] else "FAIL"
            print(f"  [{mark}] {c['name']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
