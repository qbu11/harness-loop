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
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from _common import emit_json, run_git as _common_run_git

DEFAULT_FRONTEND_PREFIXES = ("frontend/src/", "src/components/", "src/pages/")
DEFAULT_FORBIDDEN_PREFIXES = ("backend/data/", "docs/design-refs/")
DEFAULT_CUI_REGEX = r"(?i)(p0|cui|cli先行|后端|backend\b)"
DEFAULT_MILESTONE_REGEX = r"(?i)(?:^|[^A-Za-z0-9])(M\d+)(?=$|[^A-Za-z0-9])"
AI_ATTRIBUTION_RE = re.compile(
    r"(?i)(co-authored-by:\s*[^\n]*(claude|anthropic|openai|codex|gemini|copilot|antigravity|cursor|windsurf|opencode|kimi|grok|aider|goose)|generated with \[?claude|noreply@anthropic\.com|🤖\s*generated)"
)
_HEX_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_CLI_REPORT_RE = re.compile(r"(?:^|[-_.])(?:cli|cui|backend|api|unit)(?:$|[-_.])", re.IGNORECASE)
_GUI_REPORT_RE = re.compile(
    r"(?:^|[-_.])(?:visual|ui|gui|browser|playwright|frontend|acceptance-report|research-acceptance|frontend-.*-acceptance|v(?:[6-9]|\d{2,}).*-acceptance)(?:$|[-_.])",
    re.IGNORECASE,
)


def run_git(repo: Path, args: list[str]) -> tuple[int, str, str]:
    """Execute a read-only git command inside repo with unquoted paths and zero index locks."""
    return _common_run_git(repo, args, quotepath=True)


def _is_ancestor(repo: Path, anc: str, desc: str) -> bool:
    return run_git(repo, ["merge-base", "--is-ancestor", anc, desc])[0] == 0


def _resolve_commit(repo: Path, ref: str, label: str) -> str:
    rc, out, err = run_git(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if rc != 0 or not out.strip():
        raise RuntimeError(f"Unable to resolve {label} {ref!r}: {err.strip()}")
    return out.strip()


def _tree_entry(repo: Path, rev: str, rel_p: str) -> str:
    rc, out, _ = run_git(repo, ["ls-tree", rev, "--", rel_p])
    if rc != 0:
        return f"<ERROR:{rev}>"
    line = out.strip()
    if not line:
        return "<MISSING>"
    parts = line.split(None, 3)
    return f"{parts[0]}:{parts[2]}" if len(parts) >= 3 else f"<ERROR:{rev}>"


def _diff_tree_files(repo: Path, full_hash: str, *, first_parent: bool) -> list[str]:
    args = ["diff-tree", "-m"] + (["--first-parent"] if first_parent else []) + ["--root", "--no-commit-id", "--name-only", "-r", "-z", full_hash]
    rc, out, err = run_git(repo, args)
    if rc != 0:
        suffix = "" if first_parent else " (merge all parents)"
        raise RuntimeError(f"git diff-tree{suffix} failed for commit {full_hash}: {err.strip()}")
    return sorted({f for f in out.split("\0") if f.strip()})


def classify_path(
    rel_path: str, frontend_prefixes: tuple[str, ...], reports_dir: str, screenshots_dir: str,
) -> str:
    """Categorize a repo-relative path into layer buckets."""
    if any(rel_path.startswith(p) for p in frontend_prefixes):
        return "frontend"
    if rel_path.startswith((reports_dir.rstrip("/") + "/", screenshots_dir.rstrip("/") + "/")):
        return "tests_or_reports"
    if rel_path.startswith("docs/") or rel_path == "AGENTS.md" or rel_path.endswith(".md"):
        return "docs"
    name = Path(rel_path).name
    if (
        rel_path.startswith(("e2e/", "tests/"))
        or rel_path.endswith(("_test.rs", ".test.ts", ".test.tsx"))
        or (rel_path.startswith("environment/") and rel_path.endswith(".json"))
        or (rel_path.startswith("scripts/") and any(k in name for k in ("acceptance", "visual", "smoke", "unit-frontend")) and "cli" not in name)
    ):
        return "tests_or_reports"
    if rel_path.startswith(("backend/", "environment/", "scripts/", "cli/")) or rel_path.endswith((".rs", ".py", ".sh", ".go", ".sql")):
        return "backend_or_cli"
    return "other"


def _substantive_merge_files(repo: Path, full_hash: str, parents: list[str], all_parent_files: list[str]) -> list[str]:
    """3-way merge-base check comparing BOTH mode & blob hash via `ls-tree` to catch evil merges, mode flips, or reverts."""
    if len(parents) != 2:
        return list(all_parent_files)
    p1, p2 = parents
    rc_mb, mb_out, _ = run_git(repo, ["merge-base", "--all", p1, p2])
    mbs = [ln.strip() for ln in mb_out.splitlines() if ln.strip()] if rc_mb == 0 else []
    if len(mbs) != 1:
        return list(all_parent_files)
    mb = mbs[0]
    substantive: list[str] = []
    for rel_f in all_parent_files:
        bm, b1, b2, bmb = (_tree_entry(repo, rev, rel_f) for rev in (full_hash, p1, p2, mb))
        clean = (
            not any(x.startswith("<ERROR:") for x in (bm, b1, b2, bmb))
            and ((bm == b1 and b2 == bmb) or (bm == b2 and b1 == bmb) or (bm == b1 == b2))
        )
        if not clean:
            substantive.append(rel_f)
    return substantive


def load_commit_records(
    repo: Path, base: str, head: str, frontend_prefixes: tuple[str, ...], reports_dir: str, screenshots_dir: str,
) -> list[dict[str, Any]]:
    """Load commit metadata and touched files for <base>..<head> in chronological order."""
    sep, field_sep = "\x1e", "\x1f"
    fmt = f"%H{field_sep}%h{field_sep}%ct{field_sep}%P{field_sep}%s{field_sep}%B{sep}"
    rc, out, err = run_git(repo, ["log", f"{base}..{head}", "--reverse", f"--format={fmt}"])
    if rc != 0:
        raise RuntimeError(f"git log failed for {base}..{head}: {err.strip()}")

    commits: list[dict[str, Any]] = []
    for chunk in out.split(sep):
        parts = chunk.strip("\n").split(field_sep, 5)
        if len(parts) != 6:
            continue
        full_hash, short_hash, ct_str, parents_str, subject, body = parts
        parents = [p for p in parents_str.strip().split() if p]
        is_merge = len(parents) > 1
        files = _diff_tree_files(repo, full_hash, first_parent=True)
        all_parent_files = files
        evil_merge_layers: list[str] = []
        if is_merge:
            all_parent_files = sorted(set(files) | set(_diff_tree_files(repo, full_hash, first_parent=False)))
            sub_files = _substantive_merge_files(repo, full_hash, parents, all_parent_files)
            evil_merge_layers = sorted({classify_path(f, frontend_prefixes, reports_dir, screenshots_dir) for f in sub_files})
        commits.append({
            "hash": full_hash, "short": short_hash, "timestamp": int(ct_str), "is_merge": is_merge,
            "subject": subject.strip(), "body": body.strip(), "files": files, "all_parent_files": all_parent_files,
            "layers": sorted({classify_path(f, frontend_prefixes, reports_dir, screenshots_dir) for f in files}),
            "evil_merge_layers": evil_merge_layers,
        })
    return commits


def _extract_milestone(subject: str, milestone_re: re.Pattern[str] | None) -> str:
    m = milestone_re.search(subject) if milestone_re else None
    return m.group(1).upper() if m else ""


def _order_violation(b_idxs: list[int], f_idxs: list[int], prefix: str = "", noun: str = "feat") -> str:
    if b_idxs and f_idxs and min(f_idxs) < min(b_idxs):
        return f"{prefix}frontend {noun} commit (idx {min(f_idxs)}) precedes backend {noun} commit (idx {min(b_idxs)})"
    return ""


def check_cui_first(
    commits: list[dict[str, Any]], cui_regex: re.Pattern[str],
    frontend_prefixes: tuple[str, ...], milestone_regex: re.Pattern[str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify CUI-First commit boundary and per-milestone backend-before-frontend ordering."""
    cui_violations: list[dict[str, Any]] = []
    feat_backend: list[int] = []
    feat_frontend: list[int] = []
    mixed_feat: list[str] = []
    milestone_buckets: dict[str, dict[str, list[int]]] = {}
    untagged_b: list[int] = []
    untagged_f: list[int] = []

    for idx, c in enumerate(commits):
        frontend_files = [f for f in c["files"] if any(f.startswith(p) for p in frontend_prefixes)]
        if cui_regex.search(c["subject"]) and frontend_files:
            cui_violations.append({"commit": c["short"], "subject": c["subject"], "frontend_files": frontend_files})
        if not c["subject"].lower().startswith("feat"):
            continue
        has_b, has_f = "backend_or_cli" in c["layers"], bool(frontend_files)
        if has_b and has_f:
            mixed_feat.append(f"{c['short']} {c['subject']}")
        if has_b:
            feat_backend.append(idx)
        if has_f:
            feat_frontend.append(idx)
        ms = _extract_milestone(c["subject"], milestone_regex)
        target_b, target_f = (
            (milestone_buckets.setdefault(ms, {"backend": [], "frontend": []})["backend"], milestone_buckets[ms]["frontend"])
            if ms else (untagged_b, untagged_f)
        )
        if has_b:
            target_b.append(idx)
        if has_f:
            target_f.append(idx)

    order_ok, order_detail, milestone_orders = True, "ok", {}
    if milestone_buckets:
        bad_details: list[str] = []
        for ms in sorted(milestone_buckets):
            msg = _order_violation(milestone_buckets[ms]["backend"], milestone_buckets[ms]["frontend"], f"[{ms}] ")
            milestone_orders[ms] = msg or "ok"
            if msg:
                bad_details.append(msg)
        u_msg = _order_violation(untagged_b, untagged_f, "[untagged] ")
        if u_msg:
            milestone_orders["untagged"] = u_msg
            bad_details.append(u_msg)
        if bad_details:
            order_ok, order_detail = False, "; ".join(bad_details)
    elif feat_backend and feat_frontend:
        msg = _order_violation(feat_backend, feat_frontend)
        if msg:
            order_ok, order_detail = False, msg
    elif not any(c["subject"].lower().startswith("feat") for c in commits):
        msg = _order_violation(
            [i for i, c in enumerate(commits) if "backend_or_cli" in c["layers"]],
            [i for i, c in enumerate(commits) if "frontend" in c["layers"]],
            noun="code",
        )
        if msg:
            order_ok, order_detail = False, msg

    return (not cui_violations and order_ok and not mixed_feat), {
        "cui_stage_frontend_violations": cui_violations, "mixed_feat_commits": mixed_feat,
        "order_ok": order_ok, "order_detail": order_detail, "milestone_orders": milestone_orders,
    }


def _git_path_is_symlink(repo: Path, head: str, rel_path: str) -> tuple[bool, bool, str]:
    """Return (ok, is_symlink, err) checking git ls-tree file mode at `head` for `rel_path`."""
    rc, out, err = run_git(repo, ["ls-tree", head, "--", rel_path])
    if rc != 0:
        return False, False, err.strip() or f"git ls-tree failed for {rel_path}"
    line = out.strip()
    return True, bool(line and line.split(" ", 1)[0].strip() == "120000"), ""


def read_json_at_ref_or_disk(repo: Path, head: str, rel_path: str, prefer_git: bool) -> tuple[dict[str, Any] | None, str]:
    """Read a JSON file bound to the exact audited blob (or clean non-symlink disk file), returning (data, error_reason)."""
    disk = repo / rel_path
    if not prefer_git and disk.is_symlink():
        return None, "symlink_report_forbidden"

    ok_mode, is_git_sym, mode_err = _git_path_is_symlink(repo, head, rel_path)
    if not ok_mode:
        return None, f"git_mode_check_failed: {mode_err}"
    if is_git_sym:
        return None, "git_symlink_report_forbidden"

    raw: str | None = None
    if not prefer_git and disk.exists():
        try:
            raw = disk.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return None, f"read_error: {exc}"
    else:
        rc, out, _ = run_git(repo, ["show", f"{head}:{rel_path}"])
        if rc == 0:
            raw = out
    if raw is None:
        return None, "missing_file"
    if not raw.strip():
        return None, "empty_json"
    try:
        parsed = json.loads(raw)
        return (parsed, "") if isinstance(parsed, dict) else (None, f"non_object_json ({type(parsed).__name__})")
    except json.JSONDecodeError as exc:
        return None, f"invalid_json: {exc}"


def _parse_nonneg_int_count(val: Any) -> tuple[bool, int]:
    """Parse finite non-negative integer check count strictly; reject bool/NaN/Inf/negative/fractional."""
    if isinstance(val, bool) or val is None:
        return False, 0
    if isinstance(val, int):
        return (val >= 0), max(val, 0)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return False, 0
        try:
            val = float(s)
        except ValueError:
            return False, 0
    if isinstance(val, float) and math.isfinite(val) and val >= 0 and val.is_integer():
        return True, int(val)
    return False, 0


def _epoch_from_num(val: float) -> tuple[bool, int]:
    if not math.isfinite(val) or val <= 0:
        return False, -1
    return True, int(val / 1000.0 if val > 1e12 else val)


def _parse_report_embedded_ts(data: dict[str, Any]) -> tuple[bool, int]:
    """Parse optional embedded timestamp in a report JSON -> (present_and_valid, epoch_sec; -1 invalid, 0 absent)."""
    raw = next((data.get(k) for k in ("timestamp", "finished_at", "generated_at", "completed_at", "run_at") if data.get(k) is not None), None)
    if raw is None:
        return False, 0
    if isinstance(raw, bool):
        return False, -1
    if isinstance(raw, (int, float)):
        return _epoch_from_num(float(raw))
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return False, -1
        try:
            return _epoch_from_num(float(s))
        except ValueError:
            pass
        try:
            ep = int(datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s).timestamp())
            return (ep > 0), (ep if ep > 0 else -1)
        except ValueError:
            return False, -1
    return False, -1


def list_new_or_untracked_screenshots(
    repo: Path, base: str, head: str, screenshots_dir: str, include_worktree: bool,
) -> tuple[list[str], list[str], list[str]]:
    """Return (new_failure_shots, preexisting_failure_shots, git_errors)."""
    prefix = screenshots_dir.rstrip("/")
    prefix_slash = prefix + "/"
    git_errors: list[str] = []
    changed_shots: list[str] = []

    rc_diff, diff_out, err_diff = run_git(repo, ["diff", "--name-status", f"{base}..{head}", "--", prefix])
    if rc_diff != 0:
        git_errors.append(f"git diff screenshots failed: {err_diff.strip()}")
    else:
        for line in diff_out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and not parts[0].startswith("D"):
                changed_shots.append(parts[-1].strip())

    if include_worktree:
        rc_un, un_out, err_un = run_git(repo, ["ls-files", "--others", "--exclude-standard", "--", prefix])
        if rc_un != 0:
            git_errors.append(f"git ls-files screenshots failed: {err_un.strip()}")
        else:
            changed_shots.extend(ln.strip() for ln in un_out.splitlines() if ln.strip())

    rc_all, all_out, err_all = run_git(repo, ["ls-tree", "-r", "--name-only", head, "--", prefix])
    if rc_all != 0:
        git_errors.append(f"git ls-tree screenshots failed: {err_all.strip()}")
        all_shots: list[str] = []
    else:
        all_shots = [ln.strip() for ln in all_out.splitlines() if ln.strip()]
    if not all_shots and (repo / prefix).exists():
        all_shots = [str(p.relative_to(repo)) for p in sorted((repo / prefix).rglob("*.png"))]

    def _is_fail(p: str) -> bool:
        n = Path(p).name.lower()
        return p.startswith(prefix_slash) and ("failure" in n or "failed" in n)

    new_fails = sorted({p for p in changed_shots if _is_fail(p)})
    preexisting_fails = sorted({p for p in all_shots if _is_fail(p) and p not in new_fails})
    return new_fails, preexisting_fails, git_errors


def _git_report_blob_provenance(
    repo: Path, base: str, head: str, rel: str,
) -> tuple[bool, int, list[tuple[str, int]], bool, str]:
    """Return (ok, nonmerge_ts, valid_candidates[(sha, ts)], blob_only_in_merge, err) bound to `head:rel`."""
    rc_b, cur_blob_out, err_b = run_git(repo, ["rev-parse", f"{head}:{rel}"])
    if rc_b != 0:
        return False, 0, [], False, err_b.strip() or f"unable to resolve blob {head}:{rel}"
    cur_blob = cur_blob_out.strip()

    rc, out, err = run_git(repo, ["log", "--full-history", "--no-merges", "--topo-order", "--format=%H:%ct", head, "--", rel])
    if rc != 0:
        return False, 0, [], False, err.strip()

    candidates: list[tuple[str, int]] = []
    for line in out.splitlines():
        if ":" not in line:
            continue
        c_hash, c_ts_str = (s.strip() for s in line.split(":", 1))
        rc_cb, cb_out, _ = run_git(repo, ["rev-parse", f"{c_hash}:{rel}"])
        if rc_cb == 0 and cb_out.strip() == cur_blob:
            rc_pb, pb_out, _ = run_git(repo, ["rev-parse", f"{c_hash}^:{rel}"])
            if rc_pb == 0 and pb_out.strip() == cur_blob:
                continue  # skip mode-only commit
            try:
                candidates.append((c_hash, int(c_ts_str)))
            except ValueError:
                return False, 0, [], False, f"invalid commit timestamp: {c_ts_str!r}"

    if candidates:
        rc_rev, rev_out, err_rev = run_git(repo, ["rev-list", "--full-history", f"{base}..{head}", "--", rel])
        if rc_rev != 0:
            return False, 0, [], False, err_rev.strip() or f"git rev-list failed for {rel}"
        for c_touch in (ln.strip() for ln in rev_out.splitlines() if ln.strip()):
            rc_tb, tb_out, _ = run_git(repo, ["rev-parse", f"{c_touch}:{rel}"])
            if rc_tb != 0 or tb_out.strip() != cur_blob:
                if not any(c_touch == sha or _is_ancestor(repo, c_touch, sha) for sha, _ in candidates):
                    return True, 0, [], True, ""
        return True, max(ts for _, ts in candidates), candidates, False, ""

    rc2, out2, err2 = run_git(repo, ["log", "-1", "--format=%ct", head, "--", rel])
    if rc2 != 0:
        return False, 0, [], False, err2.strip()
    return True, 0, [], bool(out2.strip()), ""


def _classify_report_is_gui(report_name: str, report_data: dict[str, Any] | None) -> bool:
    """CLI/CUI/backend/api/unit filename OR metadata ALWAYS takes strict precedence over GUI/frontend labels."""
    if _CLI_REPORT_RE.search(report_name):
        return False
    has_gui_meta = False
    if isinstance(report_data, dict):
        for k in ("stage", "kind", "layer", "suite", "type"):
            mv = str(report_data.get(k) or "").strip().lower()
            if mv in ("cli", "cui", "backend", "api", "unit"):
                return False
            if mv in ("gui", "ui", "visual", "browser", "frontend", "e2e_gui", "playwright"):
                has_gui_meta = True
    return has_gui_meta or bool(_GUI_REPORT_RE.search(report_name))


def _read_count_field(data: dict[str, Any], primary: str, alt: str) -> tuple[int | None, str]:
    raw = data.get(primary, data.get(alt))
    if raw is None:
        return None, f"missing_{primary}_field"
    ok, num = _parse_nonneg_int_count(raw)
    return (num, "") if ok else (None, f"invalid_{primary}_count ({raw!r})")


def _validate_embedded_commit(
    repo: Path, head: str, embedded_commit: str, required_commit_hashes: list[str],
) -> str:
    """Validate optional report-embedded commit SHA (must be pinned hex commit on head covering all required commits)."""
    if not _HEX_COMMIT_SHA_RE.match(embedded_commit):
        return f"non_pinned_report_commit_ref ({embedded_commit!r})"
    rc_sym, sym_out, _ = run_git(repo, ["rev-parse", "--symbolic-full-name", embedded_commit])
    if rc_sym == 0 and sym_out.strip():
        return f"non_pinned_report_commit_ref ({embedded_commit!r} resolves to ref {sym_out.strip()})"
    rc_res, resolved_out, _ = run_git(repo, ["rev-parse", "--verify", f"{embedded_commit}^{{commit}}"])
    if rc_res != 0 or not resolved_out.strip():
        return f"unresolvable_report_commit ({embedded_commit!r})"
    resolved_sha = resolved_out.strip()
    if not resolved_sha.lower().startswith(embedded_commit.lower()):
        return f"non_pinned_report_commit_ref ({embedded_commit!r} != {resolved_sha[:12]})"
    if not _is_ancestor(repo, resolved_sha, head):
        return f"report_commit_not_on_audited_head ({resolved_sha[:12]} not ancestor of {head[:12]})"
    for req_sha in required_commit_hashes:
        if not _is_ancestor(repo, req_sha, resolved_sha):
            return f"report_commit_mismatch ({resolved_sha[:12]} does not include {req_sha[:12]})"
    return ""


def inspect_reports(
    repo: Path, base: str, head: str, commits: list[dict[str, Any]], reports_dir: str,
    allow_known: set[str], prefer_git: bool, *, stage: str = "full", require_reports: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Check report zero-failure invariant, execution evidence, and stage-appropriate freshness."""
    git_errors: list[str] = []

    def _eff_layers(c: dict[str, Any]) -> list[str]:
        return list(c.get("evil_merge_layers") or []) if c.get("is_merge") else list(c.get("layers") or [])

    backend_commits = [c for c in commits if "backend_or_cli" in _eff_layers(c)]
    frontend_commits = [c for c in commits if "frontend" in _eff_layers(c)]
    all_code_commits = [c for c in commits if "backend_or_cli" in _eff_layers(c) or "frontend" in _eff_layers(c)]

    last_backend_ts = max((int(c["timestamp"]) for c in backend_commits), default=0)
    last_frontend_ts = max((int(c["timestamp"]) for c in frontend_commits), default=0)
    last_code_ts = max(last_backend_ts, last_frontend_ts)
    backend_hashes = [c["hash"] for c in backend_commits if c.get("hash")]
    all_code_hashes = [c["hash"] for c in all_code_commits if c.get("hash")]

    # Always enumerate committed reports from the pinned Git tree (defeats sparse-checkout hiding)
    candidate_set: set[str] = set()
    tree_reports_set: set[str] = set()
    rc_ls, ls_out, err_ls = run_git(repo, ["ls-tree", "-r", "--name-only", "-z", head, "--", reports_dir.rstrip("/")])
    if rc_ls != 0:
        git_errors.append(f"git ls-tree reports failed: {err_ls.strip()}")
    else:
        for rel in (s.strip() for s in ls_out.split("\0")):
            if rel.endswith(".json") and Path(rel).name not in allow_known:
                candidate_set.add(rel)
                tree_reports_set.add(rel)
    reports_root = repo / reports_dir
    if not prefer_git and reports_root.exists():
        for p in sorted(reports_root.rglob("*.json")):
            if p.name not in allow_known:
                candidate_set.add(str(p.relative_to(repo)))

    failed_reports: list[dict[str, Any]] = []
    invalid_reports: list[dict[str, Any]] = []
    stale_candidates: list[dict[str, Any]] = []
    checked: list[dict[str, Any]] = []
    skipped_gui_reports: list[str] = []
    max_fresh_gui_ts = 0
    has_fresh_cli = has_valid_fresh_gui = False

    for rel in sorted(candidate_set):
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
                elif st_out.strip():
                    is_dirty_file = True

        # Committed reports in pinned_head MUST be read from the immutable Git blob
        data, err_reason = read_json_at_ref_or_disk(repo, head, rel, prefer_git=(prefer_git or in_pinned_tree))
        if not data:
            if stage == "cui" and _classify_report_is_gui(name, None):
                skipped_gui_reports.append(rel)
            else:
                invalid_reports.append({"report": rel, "error": err_reason or "unreadable"})
            continue
        is_gui = _classify_report_is_gui(name, data)
        if stage == "cui" and is_gui:
            skipped_gui_reports.append(rel)
            continue

        failed_num, err_f = _read_count_field(data, "failed", "checks_failed")
        if failed_num is None:
            invalid_reports.append({"report": rel, "error": err_f})
            continue
        passed_num, err_p = _read_count_field(data, "passed", "checks_passed")
        if passed_num is None:
            invalid_reports.append({"report": rel, "error": err_p})
            continue
        if passed_num + failed_num <= 0:
            invalid_reports.append({"report": rel, "error": "zero_executed_checks (passed + failed == 0)"})
            continue

        has_embedded_ts, embedded_ts = _parse_report_embedded_ts(data)
        if embedded_ts < 0:
            invalid_reports.append({"report": rel, "error": "invalid_or_nonpositive_timestamp"})
            continue

        ok_git_ts, git_report_ts, git_cands, only_in_merge, err_git_ts = _git_report_blob_provenance(repo, base, head, rel)
        if not ok_git_ts and not is_dirty_file:
            git_errors.append(f"git report blob provenance failed for {rel}: {err_git_ts}")
            git_report_ts, git_cands = 0, []

        report_ts = int(disk_report.stat().st_mtime) if (is_dirty_file and disk_report.exists()) else git_report_ts
        if has_embedded_ts:
            report_ts = min(report_ts, embedded_ts) if report_ts > 0 else embedded_ts

        required_ts = last_backend_ts if stage == "cui" else (last_code_ts if is_gui else last_backend_ts)
        required_hashes = backend_hashes if (stage == "cui" or not is_gui) else all_code_hashes
        embedded_commit = next(
            (cv.strip() for k in ("commit", "git_sha", "git_head", "head") if isinstance((cv := data.get(k)), str) and cv.strip()),
            "",
        )

        stale_reason = ""
        if only_in_merge and not is_dirty_file:
            stale_reason = "report_blob_created_or_rewritten_in_merge_without_provenance"
        elif required_ts > 0:
            if report_ts <= 0:
                stale_reason = "missing_or_zero_report_timestamp"
            elif has_embedded_ts and embedded_ts < required_ts:
                stale_reason = "report_embedded_ts_older_than_code_commit"
            elif report_ts + 5 < required_ts:
                stale_reason = "report_older_than_code_commit"

        if not stale_reason and not is_dirty_file and git_cands and required_hashes:
            matching_ts, missing_desc = 0, ""
            for cand_sha, cand_ts in git_cands:
                missing_req = next((r for r in required_hashes if not _is_ancestor(repo, r, cand_sha)), "")
                if not missing_req:
                    matching_ts = max(matching_ts, cand_ts)
                elif not missing_desc:
                    missing_desc = f"{cand_sha[:12]} does not include {missing_req[:12]}"
            if matching_ts <= 0:
                stale_reason = f"report_commit_predates_code_commit ({missing_desc})"
            elif required_ts > 0:
                cand_eff_ts = min(matching_ts, embedded_ts) if has_embedded_ts else matching_ts
                if has_embedded_ts and embedded_ts < required_ts:
                    stale_reason = "report_embedded_ts_older_than_code_commit"
                elif cand_eff_ts + 5 < required_ts:
                    stale_reason = "report_older_than_code_commit"

        if not stale_reason and embedded_commit:
            stale_reason = _validate_embedded_commit(repo, head, embedded_commit, required_hashes)

        is_fresh = not stale_reason
        if not is_fresh:
            stale_candidates.append({"report": rel, "report_ts": report_ts, "required_ts": required_ts, "is_gui": is_gui, "reason": stale_reason})
        elif is_gui:
            has_valid_fresh_gui = True
            max_fresh_gui_ts = max(max_fresh_gui_ts, report_ts)
        elif required_ts > 0:
            has_fresh_cli = True

        item: dict[str, Any] = {
            "report": rel, "passed": passed_num, "failed": failed_num,
            "fresh": is_fresh, "kind": "gui" if is_gui else "cli", "report_ts": report_ts,
        }
        checked.append(item)
        if failed_num > 0:
            failed_reports.append(item)

    older_milestone_reports: list[dict[str, Any]] = []
    if stage == "cui" and has_fresh_cli:
        older_milestone_reports, stale_reports = stale_candidates, []
        for item in checked:
            if not item["fresh"]:
                item["older_milestone"] = True
    else:
        stale_reports = stale_candidates

    missing_frontend_report = bool(
        stage != "cui" and last_frontend_ts > 0
        and (not has_valid_fresh_gui or (max_fresh_gui_ts > 0 and max_fresh_gui_ts + 5 < last_frontend_ts))
    )
    has_evil_merge_backend = any(c.get("is_merge") and "backend_or_cli" in (c.get("evil_merge_layers") or []) for c in commits)
    missing_evil_merge_report = bool(
        has_evil_merge_backend and not (has_fresh_cli if stage == "cui" else (has_fresh_cli or has_valid_fresh_gui))
    )
    missing_required_reports = bool(require_reports and not checked)
    passed = not any((
        git_errors, failed_reports, invalid_reports, stale_reports,
        missing_frontend_report, missing_evil_merge_report, missing_required_reports,
    ))
    return passed, {
        "stage": stage, "checked_count": len(checked), "checked": checked,
        "skipped_gui_reports": skipped_gui_reports, "failed_reports": failed_reports,
        "invalid_reports": invalid_reports, "stale_reports": stale_reports,
        "older_milestone_reports": older_milestone_reports,
        "missing_frontend_report": missing_frontend_report,
        "missing_evil_merge_report": missing_evil_merge_report,
        "missing_required_reports": missing_required_reports,
        "git_errors": git_errors, "last_backend_commit_ts": last_backend_ts,
        "last_frontend_commit_ts": last_frontend_ts, "last_code_commit_ts": last_code_ts,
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

    # Pin BOTH base and head to immutable 40-char commit SHAs upfront so moving refs can never drift mid-audit
    pinned_head = _resolve_commit(repo, args.head, "audited head")
    pinned_base = _resolve_commit(repo, args.base, "base commit")
    rc_cur, cur_sha, _ = run_git(repo, ["rev-parse", "HEAD"])
    prefer_git = args.skip_worktree_check or (rc_cur == 0 and pinned_head != cur_sha.strip())

    checks: list[dict[str, Any]] = []
    if args.skip_worktree_check:
        checks.append({"name": "clean_worktree", "passed": True, "skipped": True, "detail": "skipped via --skip-worktree-check"})
    else:
        rc_st, st_out, _ = run_git(repo, ["status", "--short"])
        dirty = [ln for ln in st_out.splitlines() if ln.strip()] if rc_st == 0 else ["git status error"]
        checks.append({"name": "clean_worktree", "passed": not dirty, "detail": dirty})

    rc_anc, _, err_anc = run_git(repo, ["merge-base", "--is-ancestor", pinned_base, pinned_head])
    base_is_ancestor = rc_anc == 0
    commits = load_commit_records(repo, pinned_base, pinned_head, frontend_prefixes, args.reports_dir, args.screenshots_dir)
    empty_same = bool(getattr(args, "allow_empty_range", False)) and pinned_head == pinned_base
    checks.append({
        "name": "commit_chain_present", "passed": base_is_ancestor and (bool(commits) or empty_same),
        "base_is_ancestor": base_is_ancestor, "count": len(commits),
        "error": (
            "" if base_is_ancestor else
            f"base commit {pinned_base[:12]} is not an ancestor of target head {pinned_head[:12]}"
            + (f" ({err_anc.strip()})" if err_anc.strip() else "")
        ),
        "commits": [{"short": c["short"], "timestamp": c["timestamp"], "subject": c["subject"], "layers": c["layers"]} for c in commits],
    })

    ai_hits = [{"commit": c["short"], "subject": c["subject"]} for c in commits if AI_ATTRIBUTION_RE.search(c["body"])]
    checks.append({"name": "no_ai_attribution", "passed": not ai_hits, "hits": ai_hits})

    cui_ok, cui_detail = check_cui_first(commits, cui_regex, frontend_prefixes, milestone_regex=milestone_regex)
    checks.append({"name": "cui_first_discipline", "passed": cui_ok, **cui_detail})

    rc_diff, diff_out, err_diff = run_git(repo, ["diff", "--name-only", "-z", f"{pinned_base}..{pinned_head}"])
    diff_git_errors = [] if rc_diff == 0 else [f"git diff {pinned_base}..{pinned_head} failed: {err_diff.strip()}"]
    diff_changed = {f for f in diff_out.split("\0") if f.strip()} if rc_diff == 0 else set()
    commit_changed = {f for c in commits for f in (c.get("all_parent_files") or c.get("files") or []) if f.strip()}
    forbidden_hits = [f for f in sorted(diff_changed | commit_changed) if any(f.startswith(p) for p in forbidden_prefixes)]
    checks.append({"name": "forbidden_paths_untouched", "passed": not forbidden_hits and not diff_git_errors, "hits": forbidden_hits, "git_errors": diff_git_errors})

    failure_shots, preexisting_shots, shot_git_errors = list_new_or_untracked_screenshots(
        repo, pinned_base, pinned_head, args.screenshots_dir, include_worktree=not args.skip_worktree_check,
    )
    checks.append({
        "name": "no_leftover_failure_screenshots", "passed": not failure_shots and not shot_git_errors,
        "hits": failure_shots, "preexisting_ignored": preexisting_shots, "git_errors": shot_git_errors,
    })

    reports_ok, reports_detail = inspect_reports(
        repo, pinned_base, pinned_head, commits, args.reports_dir, allow_known,
        prefer_git=prefer_git, stage=stage, require_reports=bool(getattr(args, "require_reports", False)),
    )
    checks.append({"name": "reports_zero_failed_and_fresh", "passed": reports_ok, **reports_detail})

    passed_count = sum(1 for c in checks if c["passed"])
    failed_count = len(checks) - passed_count
    return {
        "repo": str(repo), "range": f"{args.base}..{args.head}",
        "audited_base_full": pinned_base, "audited_head_full": pinned_head, "stage": stage,
        "passed": passed_count, "failed": failed_count, "ok": failed_count == 0, "checks": checks,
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
    args = build_parser().parse_args()
    try:
        report = audit(args)
    except RuntimeError as exc:
        emit_json({"ok": False, "error": str(exc)}, stderr=True, indent=None)
        return 2

    if args.json:
        emit_json(report)
    else:
        print(f"Audit {report['range']}: {report['passed']} passed, {report['failed']} failed")
        for c in report["checks"]:
            print(f"  [{'PASS' if c['passed'] else 'FAIL'}] {c['name']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
