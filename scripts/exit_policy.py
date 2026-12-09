#!/usr/bin/env python3
"""Deterministic exit-policy, circuit-breaker, reaction-dedup, and machine-contract engine.

Inspired by:
  - ComposioHQ/agent-orchestrator: fingerprinted event dedup, event superseding,
    tiered escalation (auto_retry -> orchestrator_review -> human_escalation),
    and rich structured escalation context.
  - ralph-claude-code / ralph-orchestrator: three-state circuit breaker
    (CLOSED -> HALF_OPEN -> OPEN), objective git diff/HEAD progress tracking,
    and backpressure gates.
  - loop-eng: SHA-256 hash-locked verification contracts and machine-written
    verification results (evidence logs + results JSON) that agents cannot forge.

Zero external dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONTRACT_FILE = "contract.json"
CONTRACT_HASH_FILE = "contract.sha256"
VERIFICATION_RESULTS_FILE = "verification_results.json"
EVIDENCE_DIR_NAME = "evidence"

CIRCUIT_CLOSED = "CLOSED"
CIRCUIT_HALF_OPEN = "HALF_OPEN"
CIRCUIT_OPEN = "OPEN"
CIRCUIT_STATES = (CIRCUIT_CLOSED, CIRCUIT_HALF_OPEN, CIRCUIT_OPEN)

TIER_AUTO_RETRY = "auto_retry"
TIER_ORCHESTRATOR_REVIEW = "orchestrator_review"
TIER_HUMAN_ESCALATION = "human_escalation"
ESCALATION_TIERS = (TIER_AUTO_RETRY, TIER_ORCHESTRATOR_REVIEW, TIER_HUMAN_ESCALATION)

EXIT_REASON_CODES = (
    "COMPLETED",
    "FORCED_SIGNOFF",
    "USER_ABORTED",
    "MAX_ROUNDS",
    "MAX_INFRA_RETRIES",
    "WALL_TIMEOUT",
    "STALLED",
    "SAME_ROOT_CAUSE",
    "NO_PROGRESS",
    "REGRESSION",
    "CAPABILITY_BOUNDARY",
    "CIRCUIT_OPEN",
    "REACTION_ESCALATED",
    "CONTRACT_DRIFT",
    "MANUAL_ESCALATION",
)

# Composio AO-inspired reaction categories:
#   - business: code/review/CI failures (participate in circuit breaker & escalation)
#   - infra: transient provider/rate-limit/network/stall errors (counted in infra_retries, never burn business rounds)
#   - boundary: non-retryable capability/credential/contract conflicts (0 retries -> immediate human_escalation)
DEFAULT_REACTION_RULES: dict[str, dict[str, Any]] = {
    "ci_failed": {"kind": "business", "max_retries": 2, "escalate_after_sec": 1800},
    "review_changes_requested": {"kind": "business", "max_retries": 2, "escalate_after_sec": 1800},
    "verifier_needs_fix": {"kind": "business", "max_retries": 2, "escalate_after_sec": 0},
    "merge_conflict": {"kind": "business", "max_retries": 2, "escalate_after_sec": 1200},
    "contract_failed": {"kind": "business", "max_retries": 2, "escalate_after_sec": 0},
    "rate_limit_429": {"kind": "infra", "max_retries": 4, "escalate_after_sec": 1800},
    "provider_failover": {"kind": "infra", "max_retries": 4, "escalate_after_sec": 1800},
    "network_error": {"kind": "infra", "max_retries": 4, "escalate_after_sec": 1200},
    "worker_stalled": {"kind": "infra", "max_retries": 2, "escalate_after_sec": 1800},
    "worker_timeout": {"kind": "infra", "max_retries": 2, "escalate_after_sec": 0},
    "capability_boundary": {"kind": "boundary", "max_retries": 0, "escalate_after_sec": 0},
    "missing_credentials": {"kind": "boundary", "max_retries": 0, "escalate_after_sec": 0},
    "contract_conflict": {"kind": "boundary", "max_retries": 0, "escalate_after_sec": 0},
}

REACTION_CATEGORIES = tuple(DEFAULT_REACTION_RULES.keys())

# Composio AO-inspired event superseding: recovery events clear pending retry trackers for superseded categories.
SUPERSEDING_EVENTS: dict[str, tuple[str, ...]] = {
    "ci_recovery": ("ci_failed", "contract_failed"),
    "contract_passed": ("contract_failed", "ci_failed"),
    "verifier_pass": ("verifier_needs_fix", "review_changes_requested", "ci_failed", "contract_failed"),
    "merge_ready": ("merge_conflict",),
    "worker_recovered": ("worker_stalled", "worker_timeout", "rate_limit_429", "network_error", "provider_failover"),
    "delivery_completed": ("worker_stalled", "worker_timeout", "rate_limit_429", "network_error", "provider_failover"),
}

SUPERSEDING_EVENT_NAMES = tuple(SUPERSEDING_EVENTS.keys())

DEFAULT_NO_PROGRESS_THRESHOLD = 2
DEFAULT_SAME_ROOT_CAUSE_THRESHOLD = 2
DEFAULT_MAX_INFRA_RETRIES = 4
DEFAULT_DEDUP_WINDOW_SEC = 300
DEFAULT_ORCHESTRATOR_TIMEOUT_SEC = 600
DEFAULT_MAX_WALL_SECONDS = 0  # 0 means disabled unless configured


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_ts(value: str) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return None


def default_exit_policy_dict(
    *,
    max_wall_seconds: int | None = None,
    no_progress_threshold: int | None = None,
    same_root_cause_threshold: int | None = None,
    max_infra_retries: int | None = None,
    dedup_window_sec: int | None = None,
    orchestrator_timeout_sec: int | None = None,
    require_contract: bool = False,
) -> dict[str, Any]:
    return {
        "version": 1,
        "config": {
            "max_wall_seconds": max(int(DEFAULT_MAX_WALL_SECONDS if max_wall_seconds is None else max_wall_seconds), 0),
            "no_progress_threshold": max(int(DEFAULT_NO_PROGRESS_THRESHOLD if no_progress_threshold is None else no_progress_threshold), 1),
            "same_root_cause_threshold": max(int(DEFAULT_SAME_ROOT_CAUSE_THRESHOLD if same_root_cause_threshold is None else same_root_cause_threshold), 1),
            "max_infra_retries": max(int(DEFAULT_MAX_INFRA_RETRIES if max_infra_retries is None else max_infra_retries), 0),
            "dedup_window_sec": max(int(DEFAULT_DEDUP_WINDOW_SEC if dedup_window_sec is None else dedup_window_sec), 0),
            "orchestrator_timeout_sec": max(int(DEFAULT_ORCHESTRATOR_TIMEOUT_SEC if orchestrator_timeout_sec is None else orchestrator_timeout_sec), 0),
            "require_contract": bool(require_contract),
        },
        "circuit_breaker": {
            "state": CIRCUIT_CLOSED,
            "consecutive_no_progress": 0,
            "consecutive_same_error": 0,
            "consecutive_regressions": 0,
            "last_error_fingerprint": "",
            "last_head_full": "",
            "last_diff_hash": "",
            "last_test_passed": None,
            "best_test_passed": None,
            "opened_reason": "",
            "opened_at": "",
            "half_open_since": "",
            "transitions": [],
        },
        "reaction_trackers": {},
        "infra_retries": 0,
        "contract_sha256": "",
        "contract_armed_at": "",
        "last_verification": {},
        "exit_reason_code": "",
        "escalation_context": {},
    }


def ensure_exit_policy(manifest: dict[str, Any]) -> dict[str, Any]:
    """Ensure manifest['exit_policy'] exists with all required nested keys (backward compatible)."""
    defaults = default_exit_policy_dict()
    ep = manifest.get("exit_policy")
    if not isinstance(ep, dict):
        manifest["exit_policy"] = defaults
        return manifest["exit_policy"]
    for k, v in defaults.items():
        if k not in ep or (isinstance(v, dict) and not isinstance(ep.get(k), dict)):
            ep[k] = json.loads(json.dumps(v)) if isinstance(v, (dict, list)) else v
    for k, v in defaults["config"].items():
        ep["config"].setdefault(k, v)
    for k, v in defaults["circuit_breaker"].items():
        ep["circuit_breaker"].setdefault(k, json.loads(json.dumps(v)) if isinstance(v, (dict, list)) else v)
    if ep["circuit_breaker"].get("state") not in CIRCUIT_STATES:
        ep["circuit_breaker"]["state"] = CIRCUIT_CLOSED
    if not isinstance(ep["circuit_breaker"].get("transitions"), list):
        ep["circuit_breaker"]["transitions"] = []
    return ep


_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?", re.IGNORECASE)
_HEX_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_PID_RE = re.compile(r"\bpid[=: ]+\d+\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def compute_fingerprint(category: str, text: str, scope: str = "") -> str:
    """Compute a stable 16-char SHA-256 fingerprint for deduplication & same-root-cause detection."""
    norm = str(text or "").strip().lower()
    norm = _TS_RE.sub("<ts>", norm)
    norm = _PID_RE.sub("pid=<n>", norm)
    norm = _HEX_RE.sub("<hex>", norm)
    norm = _WS_RE.sub(" ", norm)[:500]
    payload = f"{str(category or '').strip().lower()}|{str(scope or '').strip().lower()}|{norm}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def compute_worktree_diff_hash(repo: Path) -> str:
    """Return a deterministic SHA-256 hash of working-tree + staged diff (empty string if git unavailable)."""
    try:
        p = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain=v1"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if p.returncode != 0:
            return ""
        d = subprocess.run(
            ["git", "-C", str(repo), "diff", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        combined = (p.stdout or "") + "\n---\n" + (d.stdout or "")
        return hashlib.sha256(combined.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def _record_cb_transition(cb: dict[str, Any], from_state: str, to_state: str, reason: str, now_s: str) -> None:
    if from_state == to_state:
        return
    transitions = cb.setdefault("transitions", [])
    transitions.append({"from": from_state, "to": to_state, "reason": reason, "at": now_s})
    if len(transitions) > 20:
        del transitions[:-20]
    cb["state"] = to_state
    if to_state == CIRCUIT_HALF_OPEN:
        cb["half_open_since"] = now_s
    elif to_state == CIRCUIT_OPEN:
        cb["opened_reason"] = reason
        cb["opened_at"] = now_s
    elif to_state == CIRCUIT_CLOSED:
        cb["opened_reason"] = ""
        cb["opened_at"] = ""
        cb["half_open_since"] = ""


def build_escalation_context(
    manifest: dict[str, Any],
    *,
    exit_reason_code: str,
    summary: str,
    category: str = "",
    attempts: int = 0,
    fingerprint: str = "",
    last_error: str = "",
    tier: str = TIER_HUMAN_ESCALATION,
) -> dict[str, Any]:
    """Build rich, actionable escalation context (avoids generic contextless notifications)."""
    return {
        "run_id": str(manifest.get("run_id") or ""),
        "slug": str(manifest.get("slug") or ""),
        "phase": str(manifest.get("phase") or ""),
        "round": int(manifest.get("round") or 0),
        "max_rounds": int(manifest.get("max_rounds") or 0),
        "exit_reason_code": exit_reason_code,
        "tier": tier,
        "category": category,
        "attempts": attempts,
        "fingerprint": fingerprint,
        "summary": str(summary or "")[:400],
        "last_error": str(last_error or "")[:600],
        "actions_available": ["retry_with_force", "switch_track_or_model", "adjust_contract", "abort"],
        "recorded_at": utc_now_iso(),
    }


def record_progress_snapshot(
    manifest: dict[str, Any],
    *,
    head_full: str,
    diff_hash: str,
    test_passed: int | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Sample objective progress (HEAD SHA + diff hash + test pass count) and update three-state circuit breaker."""
    ep = ensure_exit_policy(manifest)
    cfg = ep["config"]
    cb = ep["circuit_breaker"]
    now_s = now_iso or utc_now_iso()

    prev_head = str(cb.get("last_head_full") or "")
    prev_diff = str(cb.get("last_diff_hash") or "")
    best_passed = cb.get("best_test_passed")
    cur_state = str(cb.get("state") or CIRCUIT_CLOSED)

    has_baseline = bool(prev_head or prev_diff)
    made_code_progress = (not has_baseline) or (head_full != prev_head) or (diff_hash != prev_diff)
    regression_detected = False

    if test_passed is not None:
        if isinstance(best_passed, int) and test_passed < best_passed:
            regression_detected = True
            cb["consecutive_regressions"] = int(cb.get("consecutive_regressions") or 0) + 1
        else:
            cb["consecutive_regressions"] = 0
            if best_passed is None or test_passed > best_passed:
                cb["best_test_passed"] = test_passed
        cb["last_test_passed"] = test_passed

    if made_code_progress and not regression_detected:
        cb["consecutive_no_progress"] = 0
        if cur_state == CIRCUIT_HALF_OPEN:
            _record_cb_transition(cb, cur_state, CIRCUIT_CLOSED, "objective_progress_restored", now_s)
    elif not made_code_progress:
        cb["consecutive_no_progress"] = int(cb.get("consecutive_no_progress") or 0) + 1

    cb["last_head_full"] = head_full
    cb["last_diff_hash"] = diff_hash

    no_prog_limit = int(cfg.get("no_progress_threshold") or DEFAULT_NO_PROGRESS_THRESHOLD)
    triggered_code = ""
    if cb["consecutive_no_progress"] >= no_prog_limit:
        triggered_code = "NO_PROGRESS"
        _record_cb_transition(
            cb,
            str(cb.get("state") or CIRCUIT_CLOSED),
            CIRCUIT_OPEN,
            f"no_progress ({cb['consecutive_no_progress']}/{no_prog_limit})",
            now_s,
        )
    elif cb["consecutive_no_progress"] == 1 and str(cb.get("state") or CIRCUIT_CLOSED) == CIRCUIT_CLOSED:
        _record_cb_transition(cb, CIRCUIT_CLOSED, CIRCUIT_HALF_OPEN, "first_no_progress_cycle", now_s)

    if regression_detected:
        if int(cb.get("consecutive_regressions") or 0) >= 2:
            triggered_code = triggered_code or "REGRESSION"
            _record_cb_transition(
                cb,
                str(cb.get("state") or CIRCUIT_CLOSED),
                CIRCUIT_OPEN,
                f"repeated_regression (passed={test_passed} < best={best_passed})",
                now_s,
            )
        elif str(cb.get("state") or CIRCUIT_CLOSED) == CIRCUIT_CLOSED:
            _record_cb_transition(
                cb,
                CIRCUIT_CLOSED,
                CIRCUIT_HALF_OPEN,
                f"test_regression (passed={test_passed} < best={best_passed})",
                now_s,
            )

    if triggered_code:
        ep["exit_reason_code"] = triggered_code
        ep["escalation_context"] = build_escalation_context(
            manifest,
            exit_reason_code=triggered_code,
            summary=f"熔断器触发 {triggered_code}（state={cb['state']}）",
            category=triggered_code.lower(),
            attempts=cb["consecutive_no_progress"] if triggered_code == "NO_PROGRESS" else cb["consecutive_regressions"],
        )

    return {
        "made_code_progress": made_code_progress,
        "regression_detected": regression_detected,
        "circuit_state": cb["state"],
        "consecutive_no_progress": cb["consecutive_no_progress"],
        "consecutive_regressions": cb["consecutive_regressions"],
        "triggered_code": triggered_code,
    }


def apply_superseding_event(
    manifest: dict[str, Any],
    event_name: str,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Composio AO-style Event Superseding: clear retry trackers for recovered categories & reset HALF_OPEN."""
    ep = ensure_exit_policy(manifest)
    cb = ep["circuit_breaker"]
    now_s = now_iso or utc_now_iso()
    targets = SUPERSEDING_EVENTS.get(event_name, ())
    cleared: list[str] = []
    trackers = ep.setdefault("reaction_trackers", {})
    for cat in targets:
        if cat in trackers:
            del trackers[cat]
            cleared.append(cat)
    if event_name in ("verifier_pass", "contract_passed", "ci_recovery"):
        cb["consecutive_same_error"] = 0
        cb["last_error_fingerprint"] = ""
        if str(cb.get("state") or CIRCUIT_CLOSED) == CIRCUIT_HALF_OPEN:
            _record_cb_transition(cb, CIRCUIT_HALF_OPEN, CIRCUIT_CLOSED, f"superseded_by:{event_name}", now_s)
    return {
        "event": event_name,
        "cleared_categories": cleared,
        "circuit_state": cb["state"],
    }


def record_reaction(
    manifest: dict[str, Any],
    *,
    category: str,
    summary: str,
    error_text: str = "",
    scope: str = "",
    fingerprint: str = "",
    now_ts: float | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Record a failure/review/infra/boundary reaction with fingerprinting, dedup, and tiered escalation."""
    ep = ensure_exit_policy(manifest)
    cfg = ep["config"]
    cb = ep["circuit_breaker"]
    now_t = float(now_ts if now_ts is not None else time.time())
    now_s = now_iso or utc_now_iso()

    rule = DEFAULT_REACTION_RULES.get(
        category,
        {"kind": "business", "max_retries": 2, "escalate_after_sec": 0},
    )
    kind = str(rule["kind"])
    max_retries = int(rule["max_retries"])
    escalate_after_sec = int(rule.get("escalate_after_sec") or 0)

    fp = fingerprint.strip() or compute_fingerprint(category, error_text or summary, scope=scope)
    trackers = ep.setdefault("reaction_trackers", {})
    tracker = trackers.get(category)
    raw_dedup = cfg.get("dedup_window_sec")
    dedup_window = int(DEFAULT_DEDUP_WINDOW_SEC if raw_dedup is None else raw_dedup)

    # Event deduplication within sliding window (same category + same fingerprint + same delivery_generation)
    cur_gen = int(manifest.get("delivery_generation") or 0)
    if isinstance(tracker, dict) and dedup_window > 0:
        last_ts = parse_iso_ts(str(tracker.get("last_triggered_at") or ""))
        if (
            tracker.get("last_fingerprint") == fp
            and tracker.get("last_generation") == cur_gen
            and last_ts is not None
            and (now_t - last_ts) < dedup_window
        ):
            return {
                "ok": True,
                "deduplicated": True,
                "category": category,
                "kind": kind,
                "fingerprint": fp,
                "attempts": int(tracker.get("attempts") or 1),
                "tier": str(tracker.get("tier") or TIER_AUTO_RETRY),
                "should_escalate": str(tracker.get("tier") or "") == TIER_HUMAN_ESCALATION,
                "exit_reason_code": str(ep.get("exit_reason_code") or ""),
                "circuit_state": cb["state"],
            }

    if not isinstance(tracker, dict):
        tracker = {
            "category": category,
            "kind": kind,
            "attempts": 0,
            "first_triggered_at": now_s,
            "last_triggered_at": now_s,
            "last_fingerprint": fp,
            "last_generation": cur_gen,
            "tier": TIER_AUTO_RETRY,
            "last_error": "",
        }
        trackers[category] = tracker

    tracker["attempts"] = int(tracker.get("attempts") or 0) + 1
    tracker["last_triggered_at"] = now_s
    tracker["last_fingerprint"] = fp
    tracker["last_generation"] = cur_gen
    tracker["last_error"] = str(error_text or summary)[:600]

    if kind == "infra":
        ep["infra_retries"] = int(ep.get("infra_retries") or 0) + 1

    # Same-root-cause tracking across rounds for business categories
    same_error_threshold = int(cfg.get("same_root_cause_threshold") or DEFAULT_SAME_ROOT_CAUSE_THRESHOLD)
    if kind == "business":
        if cb.get("last_error_fingerprint") == fp:
            cb["consecutive_same_error"] = int(cb.get("consecutive_same_error") or 0) + 1
        else:
            cb["last_error_fingerprint"] = fp
            cb["consecutive_same_error"] = 1

    # Determine escalation tier & exit_reason_code
    first_ts = parse_iso_ts(str(tracker.get("first_triggered_at") or ""))
    elapsed_in_cat = (now_t - first_ts) if first_ts is not None else 0.0
    raw_max_infra = cfg.get("max_infra_retries")
    max_infra = int(DEFAULT_MAX_INFRA_RETRIES if raw_max_infra is None else raw_max_infra)

    tier = TIER_AUTO_RETRY
    exit_code = ""
    should_escalate = False

    if kind == "boundary":
        tier = TIER_HUMAN_ESCALATION
        exit_code = "CAPABILITY_BOUNDARY"
        should_escalate = True
        _record_cb_transition(cb, str(cb.get("state") or CIRCUIT_CLOSED), CIRCUIT_OPEN, f"boundary:{category}", now_s)
    elif kind == "business" and int(cb.get("consecutive_same_error") or 0) >= same_error_threshold:
        tier = TIER_HUMAN_ESCALATION
        exit_code = "SAME_ROOT_CAUSE"
        should_escalate = True
        _record_cb_transition(
            cb,
            str(cb.get("state") or CIRCUIT_CLOSED),
            CIRCUIT_OPEN,
            f"same_root_cause:{fp} ({cb['consecutive_same_error']}/{same_error_threshold})",
            now_s,
        )
    elif kind == "infra" and int(ep.get("infra_retries") or 0) > max_infra:
        tier = TIER_HUMAN_ESCALATION
        exit_code = "MAX_INFRA_RETRIES"
        should_escalate = True
    elif tracker["attempts"] > max_retries or (escalate_after_sec > 0 and elapsed_in_cat >= escalate_after_sec):
        tier = TIER_HUMAN_ESCALATION
        exit_code = "REACTION_ESCALATED"
        should_escalate = True
        if kind == "business":
            _record_cb_transition(
                cb,
                str(cb.get("state") or CIRCUIT_CLOSED),
                CIRCUIT_OPEN,
                f"reaction_escalated:{category} (attempts={tracker['attempts']})",
                now_s,
            )
    elif kind == "business" and tracker["attempts"] >= max(max_retries, 1):
        tier = TIER_ORCHESTRATOR_REVIEW
        if str(cb.get("state") or CIRCUIT_CLOSED) == CIRCUIT_CLOSED:
            _record_cb_transition(cb, CIRCUIT_CLOSED, CIRCUIT_HALF_OPEN, f"reaction_review:{category}", now_s)

    tracker["tier"] = tier
    escalation_ctx: dict[str, Any] = {}
    if should_escalate and exit_code:
        ep["exit_reason_code"] = exit_code
        escalation_ctx = build_escalation_context(
            manifest,
            exit_reason_code=exit_code,
            summary=summary,
            category=category,
            attempts=tracker["attempts"],
            fingerprint=fp,
            last_error=error_text or summary,
            tier=tier,
        )
        ep["escalation_context"] = escalation_ctx

    return {
        "ok": True,
        "deduplicated": False,
        "category": category,
        "kind": kind,
        "fingerprint": fp,
        "attempts": tracker["attempts"],
        "tier": tier,
        "should_escalate": should_escalate,
        "exit_reason_code": exit_code,
        "circuit_state": cb["state"],
        "infra_retries": ep["infra_retries"],
        "escalation_context": escalation_ctx,
    }


def _canonical_contract_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, path)


def arm_contract(
    run_dir: Path,
    manifest: dict[str, Any],
    checks: list[dict[str, Any]],
    *,
    default_timeout_sec: int = 120,
) -> dict[str, Any]:
    """Freeze machine-verifiable acceptance checks with a SHA-256 hash lock."""
    if not checks:
        raise ValueError("Contract requires at least one check (--check id=command)")
    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for item in checks:
        cid = str(item.get("id") or "").strip()
        cmd = str(item.get("cmd") or "").strip()
        if not cid or not re.fullmatch(r"[A-Za-z0-9_.-]+", cid):
            raise ValueError(f"Invalid check id: {cid!r} (use [A-Za-z0-9_.-]+)")
        if cid in seen_ids:
            raise ValueError(f"Duplicate check id: {cid}")
        if not cmd:
            raise ValueError(f"Empty command for check id: {cid}")
        seen_ids.add(cid)
        normalized.append(
            {
                "id": cid,
                "cmd": cmd,
                "timeout_sec": max(int(item.get("timeout_sec") or default_timeout_sec), 1),
            }
        )

    armed_at = utc_now_iso()
    contract_payload = {
        "version": 1,
        "armed_at": armed_at,
        "checks": normalized,
    }
    raw = _canonical_contract_bytes(contract_payload)
    digest = hashlib.sha256(raw).hexdigest()
    _atomic_write_bytes(run_dir / CONTRACT_FILE, raw)
    _atomic_write_bytes(run_dir / CONTRACT_HASH_FILE, (digest + "\n").encode("utf-8"))

    ep = ensure_exit_policy(manifest)
    ep["contract_sha256"] = digest
    ep["contract_armed_at"] = armed_at
    ep["config"]["require_contract"] = True
    return {
        "ok": True,
        "contract_path": str(run_dir / CONTRACT_FILE),
        "contract_sha256": digest,
        "armed_at": armed_at,
        "checks_count": len(normalized),
        "checks": normalized,
    }


def verify_contract_integrity(run_dir: Path, manifest: dict[str, Any]) -> tuple[bool, str, str]:
    """Verify contract.json exists and matches the SHA-256 hash locked in manifest."""
    ep = ensure_exit_policy(manifest)
    expected = str(ep.get("contract_sha256") or "").strip()
    contract_path = run_dir / CONTRACT_FILE
    if not expected:
        if contract_path.exists():
            return False, "CONTRACT_DRIFT", "检测到未通过 `contract arm` 锁定的 contract.json"
        if bool(ep["config"].get("require_contract")):
            return False, "CONTRACT_MISSING", "当前闭环要求机器验收合约，但尚未执行 `contract arm`"
        return True, "NOT_ARMED", ""
    if not contract_path.exists():
        return False, "CONTRACT_DRIFT", f"已锁定的验收合约文件缺失: {contract_path}"
    actual = hashlib.sha256(contract_path.read_bytes()).hexdigest()
    if actual != expected:
        return False, "CONTRACT_DRIFT", f"验收合约被篡改 (expected={expected[:12]}, actual={actual[:12]})"
    return True, "OK", actual


def run_contract_verification(
    repo: Path,
    run_dir: Path,
    manifest: dict[str, Any],
    *,
    cur_head_full: str,
    timeout_override: int | None = None,
) -> dict[str, Any]:
    """Execute frozen contract checks, write evidence logs + verification_results.json, and update exit policy."""
    ok_hash, status_code, detail = verify_contract_integrity(run_dir, manifest)
    if not ok_hash:
        ep = ensure_exit_policy(manifest)
        ep["exit_reason_code"] = "CONTRACT_DRIFT" if status_code == "CONTRACT_DRIFT" else ep.get("exit_reason_code", "")
        return {
            "ok": False,
            "all_green": False,
            "exit_reason_code": status_code,
            "error": detail,
        }
    if status_code == "NOT_ARMED":
        return {
            "ok": False,
            "all_green": False,
            "exit_reason_code": "CONTRACT_MISSING",
            "error": "当前闭环尚未执行 `contract arm` 冻结验收命令",
        }

    contract_path = run_dir / CONTRACT_FILE
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract_sha = detail
    evidence_dir = run_dir / EVIDENCE_DIR_NAME
    evidence_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    passed_count = 0
    failed_summaries: list[str] = []

    for chk in contract.get("checks") or []:
        cid = str(chk["id"])
        cmd = str(chk["cmd"])
        t_sec = max(int(timeout_override or chk.get("timeout_sec") or 120), 1)
        t0 = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=t_sec,
                check=False,
            )
            rc = int(proc.returncode)
            out_txt = proc.stdout or ""
            err_txt = proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            rc = 124
            out_txt = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            err_txt = (exc.stderr or "") if isinstance(exc.stderr, str) else f"timed out after {t_sec}s"
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        log_path = evidence_dir / f"{cid}.log"
        log_body = (
            f"# check_id: {cid}\n"
            f"# cmd: {cmd}\n"
            f"# exit_code: {rc}\n"
            f"# timed_out: {timed_out}\n"
            f"# elapsed_ms: {elapsed_ms}\n\n"
            f"--- STDOUT ---\n{out_txt}\n"
            f"--- STDERR ---\n{err_txt}\n"
        )
        _atomic_write_bytes(log_path, log_body.encode("utf-8", errors="replace"))
        passed = rc == 0 and not timed_out
        if passed:
            passed_count += 1
        else:
            snippet = (err_txt.strip() or out_txt.strip()).splitlines()
            tail = snippet[-1][:180] if snippet else f"exit={rc}"
            failed_summaries.append(f"{cid}(rc={rc}): {tail}")
        results.append(
            {
                "id": cid,
                "cmd": cmd,
                "exit_code": rc,
                "timed_out": timed_out,
                "passed": passed,
                "elapsed_ms": elapsed_ms,
                "log_file": str(log_path),
            }
        )

    total_count = len(results)
    all_green = total_count > 0 and passed_count == total_count
    verified_at = utc_now_iso()
    cur_gen = int(manifest.get("delivery_generation") or 0)
    verification_payload = {
        "version": 1,
        "generated_by": "loopctl.contract.verify",
        "verified_at": verified_at,
        "contract_sha256": contract_sha,
        "git_head_full": cur_head_full,
        "delivery_generation": cur_gen,
        "passed_count": passed_count,
        "total_count": total_count,
        "all_green": all_green,
        "results": results,
    }
    _atomic_write_bytes(run_dir / VERIFICATION_RESULTS_FILE, _canonical_contract_bytes(verification_payload))

    ep = ensure_exit_policy(manifest)
    ep["last_verification"] = {
        "verified_at": verified_at,
        "contract_sha256": contract_sha,
        "git_head_full": cur_head_full,
        "delivery_generation": cur_gen,
        "passed_count": passed_count,
        "total_count": total_count,
        "all_green": all_green,
    }

    diff_hash = compute_worktree_diff_hash(repo)
    progress_info = record_progress_snapshot(
        manifest,
        head_full=cur_head_full,
        diff_hash=diff_hash,
        test_passed=passed_count,
        now_iso=verified_at,
    )

    reaction_info: dict[str, Any]
    if all_green:
        reaction_info = apply_superseding_event(manifest, "contract_passed", now_iso=verified_at)
    else:
        reaction_info = record_reaction(
            manifest,
            category="contract_failed",
            summary=f"验收合约未通过 ({passed_count}/{total_count})",
            error_text="; ".join(failed_summaries),
            scope="contract",
            now_iso=verified_at,
        )

    return {
        "ok": True,
        "all_green": all_green,
        "passed_count": passed_count,
        "total_count": total_count,
        "results_path": str(run_dir / VERIFICATION_RESULTS_FILE),
        "contract_sha256": contract_sha,
        "git_head_full": cur_head_full,
        "delivery_generation": cur_gen,
        "results": results,
        "progress": progress_info,
        "reaction": reaction_info,
    }


def check_contract_signoff_gate(
    run_dir: Path,
    manifest: dict[str, Any],
    *,
    cur_head_full: str,
    cur_gen: int | None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Enforce machine-written contract evidence during signoff when a contract is armed."""
    ep = ensure_exit_policy(manifest)
    expected_sha = str(ep.get("contract_sha256") or "").strip()
    contract_path = run_dir / CONTRACT_FILE
    require_contract = bool(ep["config"].get("require_contract"))

    if not expected_sha and not contract_path.exists() and not require_contract:
        return True, [], {"contract_armed": False}

    ok_hash, code, detail = verify_contract_integrity(run_dir, manifest)
    if not ok_hash:
        return False, [f"验收合约校验失败 [{code}]: {detail}"], {"contract_armed": True, "code": code}

    results_path = run_dir / VERIFICATION_RESULTS_FILE
    if not results_path.exists():
        return (
            False,
            ["已锁定验收合约，但缺少机器生成的 verification_results.json，请先运行 `loopctl.py contract verify`"],
            {"contract_armed": True, "all_green": False},
        )

    try:
        res = json.loads(results_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, [f"无法解析 verification_results.json: {exc}"], {"contract_armed": True, "all_green": False}

    blockers: list[str] = []
    if res.get("generated_by") != "loopctl.contract.verify":
        blockers.append("verification_results.json 缺少合法机器签名 (generated_by != loopctl.contract.verify)")
    if str(res.get("contract_sha256") or "") != expected_sha:
        blockers.append("verification_results.json 对应的合约哈希已过期，请重新运行 `contract verify`")
    if cur_gen is not None and res.get("delivery_generation") != cur_gen:
        blockers.append(
            f"verification_results.json 对应旧交付代次 (gen={res.get('delivery_generation')!r} != cur={cur_gen})"
        )
    if cur_head_full and str(res.get("git_head_full") or "") != cur_head_full:
        blockers.append(
            f"verification_results.json 对应旧提交 ({str(res.get('git_head_full') or '')[:12]} != {cur_head_full[:12]})，请重新运行 `contract verify`"
        )
    if res.get("all_green") is not True:
        blockers.append(
            f"验收合约未全绿 ({res.get('passed_count', 0)}/{res.get('total_count', 0)})，禁止放行 signoff"
        )

    return (
        len(blockers) == 0,
        blockers,
        {
            "contract_armed": True,
            "contract_sha256": expected_sha,
            "all_green": bool(res.get("all_green")),
            "passed_count": res.get("passed_count", 0),
            "total_count": res.get("total_count", 0),
            "verified_at": res.get("verified_at", ""),
        },
    )


def evaluate_exit_policy(
    run_dir: Path,
    manifest: dict[str, Any],
    *,
    cur_head_full: str = "",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Six-rule deterministic exit evaluator combining Composio AO + Ralph + loop-eng guards.

    Returns:
      {
        "action": "DONE" | "CONTINUE" | "HALF_OPEN_REVIEW" | "ESCALATE",
        "exit_reason_code": str,
        "tier": str,
        "circuit_state": str,
        "blockers": list[str],
        "escalation_context": dict,
        "elapsed_wall_seconds": int,
      }
    """
    ep = ensure_exit_policy(manifest)
    cfg = ep["config"]
    cb = ep["circuit_breaker"]
    now_t = float(now_ts if now_ts is not None else time.time())
    cur_phase = str(manifest.get("phase") or "")

    created_ts = parse_iso_ts(str(manifest.get("created_at") or ""))
    elapsed_wall = int(max(now_t - created_ts, 0)) if created_ts is not None else 0

    if cur_phase == "DONE":
        return {
            "action": "DONE",
            "exit_reason_code": str(ep.get("exit_reason_code") or "COMPLETED"),
            "tier": TIER_AUTO_RETRY,
            "circuit_state": cb["state"],
            "blockers": [],
            "escalation_context": {},
            "elapsed_wall_seconds": elapsed_wall,
        }
    if cur_phase == "ABORTED":
        return {
            "action": "ESCALATE",
            "exit_reason_code": "USER_ABORTED",
            "tier": TIER_HUMAN_ESCALATION,
            "circuit_state": cb["state"],
            "blockers": [f"闭环已中止: {manifest.get('terminal_reason', '')}"],
            "escalation_context": ep.get("escalation_context") or {},
            "elapsed_wall_seconds": elapsed_wall,
        }

    # Rule 1: Capability boundary (0 retries -> immediate escalate)
    for cat, tr in (ep.get("reaction_trackers") or {}).items():
        if isinstance(tr, dict) and tr.get("kind") == "boundary":
            return {
                "action": "ESCALATE",
                "exit_reason_code": "CAPABILITY_BOUNDARY",
                "tier": TIER_HUMAN_ESCALATION,
                "circuit_state": cb["state"],
                "blockers": [f"命中不可重试能力边界 [{cat}]: {tr.get('last_error', '')}"],
                "escalation_context": ep.get("escalation_context")
                or build_escalation_context(
                    manifest,
                    exit_reason_code="CAPABILITY_BOUNDARY",
                    summary=f"命中能力边界 [{cat}]",
                    category=cat,
                    attempts=int(tr.get("attempts") or 1),
                    fingerprint=str(tr.get("last_fingerprint") or ""),
                    last_error=str(tr.get("last_error") or ""),
                ),
                "elapsed_wall_seconds": elapsed_wall,
            }

    # Rule 2: Contract integrity drift
    ok_hash, hash_code, hash_detail = verify_contract_integrity(run_dir, manifest)
    if not ok_hash and hash_code == "CONTRACT_DRIFT":
        return {
            "action": "ESCALATE",
            "exit_reason_code": "CONTRACT_DRIFT",
            "tier": TIER_HUMAN_ESCALATION,
            "circuit_state": cb["state"],
            "blockers": [hash_detail],
            "escalation_context": build_escalation_context(
                manifest,
                exit_reason_code="CONTRACT_DRIFT",
                summary=hash_detail,
                category="contract_drift",
            ),
            "elapsed_wall_seconds": elapsed_wall,
        }

    # Rule 3: Wall-clock budget exhausted
    max_wall = int(cfg.get("max_wall_seconds") or 0)
    if max_wall > 0 and elapsed_wall >= max_wall:
        msg = f"闭环总壁钟耗时已达上限 ({elapsed_wall}s >= {max_wall}s)"
        return {
            "action": "ESCALATE",
            "exit_reason_code": "WALL_TIMEOUT",
            "tier": TIER_HUMAN_ESCALATION,
            "circuit_state": cb["state"],
            "blockers": [msg],
            "escalation_context": build_escalation_context(
                manifest,
                exit_reason_code="WALL_TIMEOUT",
                summary=msg,
                category="wall_timeout",
            ),
            "elapsed_wall_seconds": elapsed_wall,
        }

    # Rule 4: Circuit breaker OPEN (same root cause / no progress / regression)
    if str(cb.get("state") or CIRCUIT_CLOSED) == CIRCUIT_OPEN:
        reason_code = str(ep.get("exit_reason_code") or "CIRCUIT_OPEN")
        msg = f"熔断器已断开 [{reason_code}]: {cb.get('opened_reason') or 'repeated stagnation/errors'}"
        return {
            "action": "ESCALATE",
            "exit_reason_code": reason_code,
            "tier": TIER_HUMAN_ESCALATION,
            "circuit_state": CIRCUIT_OPEN,
            "blockers": [msg],
            "escalation_context": ep.get("escalation_context")
            or build_escalation_context(
                manifest,
                exit_reason_code=reason_code,
                summary=msg,
                category=reason_code.lower(),
            ),
            "elapsed_wall_seconds": elapsed_wall,
        }

    # Rule 5: Round / infra retry / escalated reaction limits
    cur_round = int(manifest.get("round") or 0)
    max_rounds = int(manifest.get("max_rounds") or 2)
    raw_max_infra = cfg.get("max_infra_retries")
    max_infra = int(DEFAULT_MAX_INFRA_RETRIES if raw_max_infra is None else raw_max_infra)
    infra_retries = int(ep.get("infra_retries") or 0)

    if infra_retries > max_infra:
        msg = f"基础设施重试次数超限 ({infra_retries}/{max_infra})"
        return {
            "action": "ESCALATE",
            "exit_reason_code": "MAX_INFRA_RETRIES",
            "tier": TIER_HUMAN_ESCALATION,
            "circuit_state": cb["state"],
            "blockers": [msg],
            "escalation_context": build_escalation_context(
                manifest,
                exit_reason_code="MAX_INFRA_RETRIES",
                summary=msg,
                category="infra",
                attempts=infra_retries,
            ),
            "elapsed_wall_seconds": elapsed_wall,
        }

    for cat, tr in (ep.get("reaction_trackers") or {}).items():
        if isinstance(tr, dict) and tr.get("tier") == TIER_HUMAN_ESCALATION:
            msg = f"Reaction [{cat}] 已达升级阈值 (attempts={tr.get('attempts', 0)}): {tr.get('last_error', '')}"
            return {
                "action": "ESCALATE",
                "exit_reason_code": str(ep.get("exit_reason_code") or "REACTION_ESCALATED"),
                "tier": TIER_HUMAN_ESCALATION,
                "circuit_state": cb["state"],
                "blockers": [msg],
                "escalation_context": ep.get("escalation_context")
                or build_escalation_context(
                    manifest,
                    exit_reason_code="REACTION_ESCALATED",
                    summary=msg,
                    category=cat,
                    attempts=int(tr.get("attempts") or 0),
                    fingerprint=str(tr.get("last_fingerprint") or ""),
                    last_error=str(tr.get("last_error") or ""),
                ),
                "elapsed_wall_seconds": elapsed_wall,
            }

    if cur_phase == "ESCALATED":
        return {
            "action": "ESCALATE",
            "exit_reason_code": str(ep.get("exit_reason_code") or "MANUAL_ESCALATION"),
            "tier": TIER_HUMAN_ESCALATION,
            "circuit_state": cb["state"],
            "blockers": [str(manifest.get("terminal_reason") or "已处于 ESCALATED 终态")],
            "escalation_context": ep.get("escalation_context") or {},
            "elapsed_wall_seconds": elapsed_wall,
        }

    if cur_round >= max_rounds and str(manifest.get("verdict") or "") == "NEEDS_FIX":
        msg = f"自动返工轮次已达上限 ({cur_round}/{max_rounds}) 且终审仍为 NEEDS_FIX"
        return {
            "action": "ESCALATE",
            "exit_reason_code": "MAX_ROUNDS",
            "tier": TIER_HUMAN_ESCALATION,
            "circuit_state": cb["state"],
            "blockers": [msg],
            "escalation_context": build_escalation_context(
                manifest,
                exit_reason_code="MAX_ROUNDS",
                summary=msg,
                category="max_rounds",
                attempts=cur_round,
            ),
            "elapsed_wall_seconds": elapsed_wall,
        }

    # Orchestrator review tier (HALF_OPEN) with timeout escalation (Composio AO: 10m default -> human)
    if str(cb.get("state") or CIRCUIT_CLOSED) == CIRCUIT_HALF_OPEN:
        raw_orch_to = cfg.get("orchestrator_timeout_sec")
        orch_timeout = int(DEFAULT_ORCHESTRATOR_TIMEOUT_SEC if raw_orch_to is None else raw_orch_to)
        ho_ts = parse_iso_ts(str(cb.get("half_open_since") or ""))
        if orch_timeout > 0 and ho_ts is not None and (now_t - ho_ts) >= orch_timeout:
            msg = f"HALF_OPEN 主控复核超时 ({int(now_t - ho_ts)}s >= {orch_timeout}s)，自动升级人工裁决"
            return {
                "action": "ESCALATE",
                "exit_reason_code": "CIRCUIT_OPEN",
                "tier": TIER_HUMAN_ESCALATION,
                "circuit_state": CIRCUIT_HALF_OPEN,
                "blockers": [msg],
                "escalation_context": build_escalation_context(
                    manifest,
                    exit_reason_code="CIRCUIT_OPEN",
                    summary=msg,
                    category="orchestrator_timeout",
                ),
                "elapsed_wall_seconds": elapsed_wall,
            }
        return {
            "action": "HALF_OPEN_REVIEW",
            "exit_reason_code": "",
            "tier": TIER_ORCHESTRATOR_REVIEW,
            "circuit_state": CIRCUIT_HALF_OPEN,
            "blockers": ["熔断器处于 HALF_OPEN：建议主控介入更换排查思路、模型或赛道后再继续"],
            "escalation_context": {},
            "elapsed_wall_seconds": elapsed_wall,
        }

    # Rule 6: Check if ready for DONE (contract green + verifier PASS)
    cur_gen = int(manifest.get("delivery_generation") or 0)
    ok_contract, contract_blockers, contract_info = check_contract_signoff_gate(
        run_dir,
        manifest,
        cur_head_full=cur_head_full,
        cur_gen=cur_gen,
    )
    if str(manifest.get("verdict") or "") == "PASS" and ok_contract:
        return {
            "action": "DONE",
            "exit_reason_code": "COMPLETED",
            "tier": TIER_AUTO_RETRY,
            "circuit_state": cb["state"],
            "blockers": [],
            "escalation_context": {},
            "contract": contract_info,
            "elapsed_wall_seconds": elapsed_wall,
        }

    return {
        "action": "CONTINUE",
        "exit_reason_code": "",
        "tier": TIER_AUTO_RETRY,
        "circuit_state": cb["state"],
        "blockers": contract_blockers,
        "escalation_context": {},
        "contract": contract_info,
        "elapsed_wall_seconds": elapsed_wall,
    }
