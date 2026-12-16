#!/usr/bin/env python3
"""Structured Task DAG workflow board, column handoff transitions (Multica pattern),
line-level review finding lifecycle (Orca / T3 Code pattern), and cross-run compound learnings.

Pure Python 3.9+ standard library.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Optional


BOARD_FILENAME = "board.json"
LEARNINGS_JSON = "learnings.json"
LEARNINGS_MD = "learnings.md"

COLUMN_ORDER: tuple[str, ...] = (
    "backlog",
    "todo",
    "in_progress",
    "in_review",
    "rework",
    "blocked",
    "done",
)
VALID_COLUMNS = frozenset(COLUMN_ORDER)
VALID_SEVERITIES = ("BLOCKING", "NON-BLOCKING", "TECH-DEBT")
VALID_FINDING_STATUSES = ("open", "fixed", "wontfix", "deferred")

DEFAULT_COLUMN_HANDOFFS: dict[str, dict[str, Any]] = {
    "todo": {"action": "queue", "next_on_done": "in_progress", "role": "executor"},
    "in_progress": {"action": "delegate", "next_on_done": "in_review", "role": "executor"},
    "in_review": {
        "action": "consult_review",
        "next_on_done": "done",
        "on_reject": "rework",
        "on_external_block": "blocked",
        "role": "verifier",
    },
    "rework": {"action": "delegate_rework", "next_on_done": "in_review", "role": "executor"},
    "blocked": {"action": "escalate_human", "role": "architect"},
    "done": {"action": "complete", "role": "architect"},
}


class BoardError(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".hl-board-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(path))
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def board_path(run_dir: Path) -> Path:
    return run_dir / BOARD_FILENAME


def load_board(run_dir: Path) -> dict[str, Any]:
    path = board_path(run_dir)
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("schema", "harness-loop.board.v1")
                raw.setdefault("tasks", [])
                raw.setdefault("findings", [])
                raw.setdefault("decisions", [])
                raw.setdefault("workflow", DEFAULT_COLUMN_HANDOFFS)
                return raw
        except (OSError, ValueError):
            pass
    return {
        "schema": "harness-loop.board.v1",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "workflow": dict(DEFAULT_COLUMN_HANDOFFS),
        "tasks": [],
        "findings": [],
        "decisions": [],
    }


def save_board(run_dir: Path, board: dict[str, Any]) -> None:
    board["updated_at"] = _now_iso()
    _write_json_atomic(board_path(run_dir), board)


def _find_task(board: dict[str, Any], task_id: str) -> dict[str, Any]:
    for t in board.get("tasks") or []:
        if t.get("id") == task_id:
            return t
    raise BoardError(f"Task not found: {task_id!r}", 1)


def _has_cycle(tasks: list[dict[str, Any]], new_id: str, new_deps: list[str]) -> bool:
    adj: dict[str, list[str]] = {t["id"]: list(t.get("depends_on") or []) for t in tasks}
    adj[new_id] = list(new_deps)
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in adj.get(node, []):
            if dfs(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    for n in list(adj):
        if dfs(n):
            return True
    return False


def add_task(
    run_dir: Path,
    title: str,
    *,
    task_id: str = "",
    description: str = "",
    depends_on: Optional[list[str]] = None,
    assignee: str = "",
    track: str = "",
    wave: str = "",
    column: str = "todo",
    worktree: str = "",
) -> dict[str, Any]:
    if not title.strip():
        raise BoardError("Task title cannot be empty", 1)
    if column not in VALID_COLUMNS:
        raise BoardError(f"Invalid column {column!r}; valid: {', '.join(COLUMN_ORDER)}", 1)
    board = load_board(run_dir)
    tasks = board["tasks"]
    tid = task_id.strip() if task_id.strip() else f"T-{len(tasks) + 1:03d}"
    if any(t["id"] == tid for t in tasks):
        raise BoardError(f"Duplicate task_id: {tid!r}", 1)

    deps = [d.strip() for d in (depends_on or []) if d.strip()]
    known_ids = {t["id"] for t in tasks}
    missing = [d for d in deps if d not in known_ids]
    if missing:
        raise BoardError(f"Unknown depends_on task IDs: {', '.join(missing)}", 1)
    if tid in deps or _has_cycle(tasks, tid, deps):
        raise BoardError(f"Cyclic dependency detected involving {tid!r}", 1)

    now = _now_iso()
    item = {
        "id": tid,
        "title": title.strip(),
        "description": description.strip(),
        "column": column,
        "depends_on": deps,
        "assignee": assignee.strip(),
        "track": track.strip(),
        "wave": wave.strip(),
        "worktree": worktree.strip(),
        "job_ids": [],
        "blocked_reason": "",
        "history": [{"at": now, "column": column, "note": "created"}],
        "created_at": now,
        "updated_at": now,
    }
    tasks.append(item)
    save_board(run_dir, board)
    return {"ok": True, "task": item}


def get_ready_tasks(run_dir: Path) -> dict[str, Any]:
    """Return tasks in todo/rework whose DAG dependencies are all in `done`."""
    board = load_board(run_dir)
    status_by_id = {t["id"]: t["column"] for t in board["tasks"]}
    ready: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    for t in board["tasks"]:
        if t["column"] not in ("todo", "rework"):
            continue
        unmet = [d for d in (t.get("depends_on") or []) if status_by_id.get(d) != "done"]
        if not unmet:
            ready.append(t)
        else:
            waiting.append({"id": t["id"], "title": t["title"], "unmet_dependencies": unmet})
    return {"ok": True, "ready": ready, "waiting": waiting, "total_tasks": len(board["tasks"])}


def move_task(
    run_dir: Path,
    task_id: str,
    to_column: str,
    *,
    note: str = "",
    assignee: Optional[str] = None,
    job_id: str = "",
    blocked_reason: str = "",
    force: bool = False,
) -> dict[str, Any]:
    if to_column not in VALID_COLUMNS:
        raise BoardError(f"Invalid target column {to_column!r}; valid: {', '.join(COLUMN_ORDER)}", 1)
    board = load_board(run_dir)
    task = _find_task(board, task_id)
    status_by_id = {t["id"]: t["column"] for t in board["tasks"]}

    if to_column == "in_progress" and not force:
        unmet = [d for d in (task.get("depends_on") or []) if status_by_id.get(d) != "done"]
        if unmet:
            raise BoardError(
                f"Cannot start {task_id}: unmet DAG dependencies {', '.join(unmet)} (pass --force to override)",
                2,
            )

    if to_column == "done" and not force:
        open_blocking = [
            f
            for f in board["findings"]
            if f.get("task_id") == task_id and f.get("status") == "open" and f.get("severity") == "BLOCKING"
        ]
        if open_blocking:
            ids = ", ".join(f["id"] for f in open_blocking)
            raise BoardError(
                f"Cannot mark {task_id} done while BLOCKING findings remain open: {ids}",
                2,
            )

    prev = task["column"]
    task["column"] = to_column
    task["updated_at"] = _now_iso()
    if assignee is not None:
        task["assignee"] = assignee.strip()
    if job_id.strip() and job_id.strip() not in task["job_ids"]:
        task["job_ids"].append(job_id.strip())
    if to_column == "blocked":
        task["blocked_reason"] = blocked_reason.strip() or note.strip()
    elif prev == "blocked":
        task["blocked_reason"] = ""
    task["history"].append({"at": task["updated_at"], "from": prev, "column": to_column, "note": note.strip()})
    save_board(run_dir, board)

    handoff_rule = (board.get("workflow") or DEFAULT_COLUMN_HANDOFFS).get(to_column, {})
    newly_unblocked: list[str] = []
    if to_column == "done":
        status_by_id[task_id] = "done"
        for other in board["tasks"]:
            if other["column"] == "todo" and task_id in (other.get("depends_on") or []):
                if all(status_by_id.get(d) == "done" for d in other.get("depends_on") or []):
                    newly_unblocked.append(other["id"])

    return {
        "ok": True,
        "task": task,
        "from_column": prev,
        "to_column": to_column,
        "handoff_recommendation": handoff_rule,
        "newly_unblocked_tasks": newly_unblocked,
    }


def list_board(run_dir: Path) -> dict[str, Any]:
    board = load_board(run_dir)
    by_col = {col: [] for col in COLUMN_ORDER}
    for t in board["tasks"]:
        by_col.setdefault(t.get("column", "todo"), []).append(t)
    open_blocking = [f for f in board["findings"] if f.get("status") == "open" and f.get("severity") == "BLOCKING"]
    pending_decisions = [d for d in (board.get("decisions") or []) if d.get("status") == "pending"]
    return {
        "ok": True,
        "board_path": str(board_path(run_dir)),
        "counts": {col: len(by_col[col]) for col in COLUMN_ORDER},
        "tasks": board["tasks"],
        "by_column": by_col,
        "findings_total": len(board["findings"]),
        "open_blocking_findings": len(open_blocking),
        "findings": board["findings"],
        "pending_decisions_count": len(pending_decisions),
        "decisions": board.get("decisions") or [],
    }


# ---------- Line-Level Review Findings Lifecycle ----------


def add_finding(
    run_dir: Path,
    *,
    file_path: str,
    line: int,
    severity: str,
    summary: str,
    root_cause: str = "",
    task_id: str = "",
    reviewer: str = "",
) -> dict[str, Any]:
    sev = severity.strip().upper()
    if sev not in VALID_SEVERITIES:
        raise BoardError(f"Invalid severity {severity!r}; valid: {', '.join(VALID_SEVERITIES)}", 1)
    if not file_path.strip() or not summary.strip():
        raise BoardError("file_path and summary are required for a finding", 1)
    board = load_board(run_dir)
    if task_id:
        _find_task(board, task_id)
    fid = f"F-{len(board['findings']) + 1:03d}"
    now = _now_iso()
    item = {
        "id": fid,
        "task_id": task_id.strip(),
        "file": file_path.strip(),
        "line": max(0, int(line)),
        "severity": sev,
        "root_cause": root_cause.strip() or "unspecified",
        "summary": summary.strip(),
        "reviewer": reviewer.strip(),
        "status": "open",
        "resolution": "",
        "created_at": now,
        "resolved_at": "",
    }
    board["findings"].append(item)
    save_board(run_dir, board)
    same_rc_count = sum(1 for f in board["findings"] if f.get("root_cause") == item["root_cause"] and item["root_cause"] != "unspecified")
    res: dict[str, Any] = {"ok": True, "finding": item, "same_root_cause_count": same_rc_count}
    if same_rc_count >= 3:
        res["rule_suggestion_triggered"] = True
        res["rule_suggestion"] = (
            f"Root cause '{item['root_cause']}' occurred {same_rc_count} times: "
            "convert into a mechanical guard test or handbook rule via `task retro`."
        )
    return res


def add_decision(
    run_dir: Path,
    question: str,
    *,
    options: list[str],
    recommended: str = "",
    raised_by: str = "",
    task_id: str = "",
) -> dict[str, Any]:
    """Queue a human decision item so parallel workers never interrupt the user one by one."""
    if not question.strip():
        raise BoardError("Decision question cannot be empty", 1)
    cleaned_opts = [o.strip() for o in options if o.strip()]
    if not cleaned_opts:
        raise BoardError("Decision must provide at least one option", 1)
    board = load_board(run_dir)
    decisions = board.setdefault("decisions", [])
    did = f"D-{len(decisions) + 1:03d}"
    item = {
        "id": did,
        "question": question.strip(),
        "options": cleaned_opts,
        "recommended": recommended.strip() or cleaned_opts[0],
        "raised_by": raised_by.strip(),
        "task_id": task_id.strip(),
        "status": "pending",
        "choice": "",
        "created_at": _now_iso(),
        "decided_at": "",
    }
    decisions.append(item)
    save_board(run_dir, board)
    return {"ok": True, "decision": item}


def resolve_decision(run_dir: Path, decision_id: str, *, choice: str) -> dict[str, Any]:
    if not choice.strip():
        raise BoardError("Decision choice cannot be empty", 1)
    board = load_board(run_dir)
    target = next((d for d in (board.get("decisions") or []) if d.get("id") == decision_id), None)
    if target is None:
        raise BoardError(f"Decision not found: {decision_id!r}", 1)
    target["status"] = "decided"
    target["choice"] = choice.strip()
    target["decided_at"] = _now_iso()
    save_board(run_dir, board)
    return {"ok": True, "decision": target}


def list_decisions(run_dir: Path, *, pending_only: bool = False) -> dict[str, Any]:
    board = load_board(run_dir)
    items = list(board.get("decisions") or [])
    if pending_only:
        items = [d for d in items if d.get("status") == "pending"]
    return {"ok": True, "count": len(items), "decisions": items}


def resolve_finding(
    run_dir: Path,
    finding_id: str,
    *,
    status: str = "fixed",
    resolution: str = "",
) -> dict[str, Any]:
    st = status.strip().lower()
    if st not in VALID_FINDING_STATUSES or st == "open":
        raise BoardError("status must be one of: fixed, wontfix, deferred", 1)
    board = load_board(run_dir)
    target = next((f for f in board["findings"] if f.get("id") == finding_id), None)
    if target is None:
        raise BoardError(f"Finding not found: {finding_id!r}", 1)
    target["status"] = st
    target["resolution"] = resolution.strip()
    target["resolved_at"] = _now_iso()
    save_board(run_dir, board)
    return {"ok": True, "finding": target}


def list_open_findings(run_dir: Path, *, task_id: str = "", severity: str = "") -> list[dict[str, Any]]:
    board = load_board(run_dir)
    out = [f for f in board["findings"] if f.get("status") == "open"]
    if task_id:
        out = [f for f in out if f.get("task_id") == task_id]
    if severity:
        sev = severity.strip().upper()
        out = [f for f in out if f.get("severity") == sev]
    return out


def count_open_blocking_findings(run_dir: Path) -> list[dict[str, Any]]:
    return list_open_findings(run_dir, severity="BLOCKING")


def build_rework_brief(run_dir: Path, *, task_id: str = "") -> dict[str, Any]:
    """Aggregate open findings grouped by root cause for disciplined non-bandaid rework."""
    items = list_open_findings(run_dir, task_id=task_id)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for f in items:
        rc = str(f.get("root_cause") or "unspecified")
        grouped.setdefault(rc, []).append(f)

    lines = [
        "# 定向返工清单（按根因聚合）",
        "",
        "请完整通读涉改文件全文与关联调用链，严格遵循「根因归类 → 确立统一系统不变量 → 同模块所有同类入口一次封死 → 五类对抗自检与行为回归测试 → 跑完完整相关测试至 0 失败」协议，严禁逐行点修补 `if` 或留问题到下一轮。",
        "",
    ]
    if not items:
        lines.append("当前无未闭环审查项。")
    else:
        for rc, group in grouped.items():
            lines.append(f"## 根因分类：{rc}（{len(group)} 项）")
            for f in group:
                loc = f"{f['file']}:{f['line']}" if f.get("line") else f["file"]
                lines.append(f"- `{f['id']}` **[{f['severity']}]** `{loc}` — {f['summary']}")
            lines.append("")
    brief = "\n".join(lines).strip() + "\n"
    return {"ok": True, "open_count": len(items), "root_causes": list(grouped.keys()), "brief": brief}


# ---------- Cross-Run Compound Learnings (Multica Compounding Pattern) ----------


def learnings_json_path(repo: Path) -> Path:
    return repo.resolve() / ".agent-loop" / LEARNINGS_JSON


def learnings_md_path(repo: Path) -> Path:
    return repo.resolve() / ".agent-loop" / LEARNINGS_MD


def load_learnings(repo: Path) -> list[dict[str, Any]]:
    path = learnings_json_path(repo)
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return raw
        except (OSError, ValueError):
            pass
    return []


def _render_learnings_md(items: list[dict[str, Any]]) -> str:
    lines = [
        "# Repository Learnings (Compound Engineering Memory)",
        "",
        "> Auto-maintained by `harness-loop`. Captures verified root causes, invariants, and pitfalls across runs.",
        "",
    ]
    if not items:
        lines.append("_No learnings recorded yet._\n")
        return "\n".join(lines)
    for item in items:
        tags = ", ".join(item.get("tags") or []) or "general"
        lines.append(f"## [{item.get('id', '-')}] {item.get('title', 'Learning')}")
        lines.append(f"- **Recorded**: `{item.get('recorded_at', '')}` | **Run**: `{item.get('run_id', '-')}` | **Tags**: `{tags}`")
        if item.get("files"):
            lines.append(f"- **Scope**: `{'`, `'.join(item['files'][:8])}`")
        lines.append(f"- **Lesson / Invariant**: {item.get('lesson', '')}")
        lines.append("")
    return "\n".join(lines)


def _learning_fingerprint(title: str, lesson: str) -> str:
    norm = re.sub(r"\s+", " ", f"{title.lower().strip()}|{lesson.lower().strip()}")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def run_retro(
    repo: Path,
    run_dir: Path,
    manifest: dict[str, Any],
    *,
    manual_lessons: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Extract durable learnings from resolved BLOCKING findings, circuit-breaker events,
    and manual notes, deduplicating into `.agent-loop/learnings.{json,md}`."""
    board = load_board(run_dir)
    existing = load_learnings(repo)
    known_fps = {str(x.get("fingerprint") or "") for x in existing}
    run_id = str(manifest.get("run_id") or run_dir.name)
    base_tags = [t.strip().lower() for t in (tags or []) if t.strip()]
    added: list[dict[str, Any]] = []

    def _add(title: str, lesson: str, *, files: Optional[list[str]] = None, extra_tags: Optional[list[str]] = None) -> None:
        fp = _learning_fingerprint(title, lesson)
        if fp in known_fps or not lesson.strip():
            return
        known_fps.add(fp)
        entry = {
            "id": f"L-{len(existing) + len(added) + 1:03d}",
            "fingerprint": fp,
            "run_id": run_id,
            "title": title.strip(),
            "lesson": lesson.strip(),
            "files": sorted(set(files or [])),
            "tags": sorted(set(base_tags + (extra_tags or []))),
            "recorded_at": _now_iso(),
        }
        added.append(entry)

    # 1. Extract from resolved BLOCKING findings (grouped by root_cause)
    resolved_blocking = [
        f for f in board["findings"] if f.get("severity") == "BLOCKING" and f.get("status") == "fixed"
    ]
    by_rc: dict[str, list[dict[str, Any]]] = {}
    for f in resolved_blocking:
        by_rc.setdefault(str(f.get("root_cause") or "blocking-fix"), []).append(f)
    for rc, group in by_rc.items():
        files = [str(f.get("file") or "") for f in group if f.get("file")]
        resolutions = [f"{f['summary']} -> {f.get('resolution') or 'fixed'}" for f in group]
        _add(
            f"Root cause: {rc}",
            "; ".join(resolutions),
            files=files,
            extra_tags=["review", "blocking"],
        )

    # 2. Extract from circuit-breaker / exit-policy escalation if any
    ep = manifest.get("exit_policy") or {}
    cb = ep.get("circuit_breaker") or {}
    if ep.get("last_exit_reason_code") and ep.get("last_exit_reason_code") not in ("COMPLETED", ""):
        reason = str(ep["last_exit_reason_code"])
        ctx = ep.get("escalation_context") or {}
        detail = str(ctx.get("summary") or ctx.get("reason") or f"Circuit state={cb.get('state', 'CLOSED')}")
        _add(f"Exit guard triggered: {reason}", detail, extra_tags=["exit-policy", reason.lower()])

    # 3. Manual lessons
    for note in manual_lessons or []:
        cleaned = note.strip()
        if cleaned:
            title, sep, body = cleaned.partition(":")
            if sep and body.strip():
                _add(title.strip(), body.strip(), extra_tags=["manual"])
            else:
                _add(cleaned[:60], cleaned, extra_tags=["manual"])

    if added:
        combined = existing + added
        _write_json_atomic(learnings_json_path(repo), combined)
        learnings_md_path(repo).parent.mkdir(parents=True, exist_ok=True)
        learnings_md_path(repo).write_text(_render_learnings_md(combined), encoding="utf-8")
    else:
        combined = existing

    return {
        "ok": True,
        "added_count": len(added),
        "total_learnings": len(combined),
        "added": added,
        "learnings_md": str(learnings_md_path(repo)),
    }


def _tokenize_query(text: str) -> set[str]:
    low = (text or "").lower()
    ascii_toks = set(re.findall(r"[a-z0-9_.-]{2,}", low))
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", low)
    cjk_toks: set[str] = set()
    for run in cjk_runs:
        if len(run) == 1:
            cjk_toks.add(run)
        else:
            for i in range(len(run) - 1):
                cjk_toks.add(run[i : i + 2])
    return ascii_toks | cjk_toks


def search_learnings(repo: Path, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
    items = load_learnings(repo)
    if not items:
        return []
    q_toks = _tokenize_query(query)
    if not q_toks:
        return items[-limit:]
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in items:
        haystack = " ".join(
            [
                str(item.get("title") or ""),
                str(item.get("lesson") or ""),
                " ".join(item.get("tags") or []),
                " ".join(item.get("files") or []),
            ]
        )
        overlap = len(q_toks & _tokenize_query(haystack))
        if overlap > 0:
            scored.append((overlap, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored[:limit]]


def format_learnings_injection(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""
    lines = ["[历史经验与踩坑约束（自动检索自 .agent-loop/learnings.md）]"]
    for item in items:
        lines.append(f"- ({item.get('id', '-')}) {item.get('title', '')}: {item.get('lesson', '')}")
    return "\n".join(lines)
