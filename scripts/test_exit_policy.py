#!/usr/bin/env python3
"""Unit and end-to-end CLI tests for exit_policy.py & loopctl.py exit/circuit-breaker/contract integration."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import os
os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
SCRIPTS_DIR = Path(__file__).resolve().parent
LOOPCTL = SCRIPTS_DIR / "loopctl.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import exit_policy as ep  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return p.stdout.strip()


def _init_git_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "chore: initial commit")
    return repo


def _run_cli(*args: str) -> tuple[int, str, str]:
    p = subprocess.run(
        [sys.executable, "-B", str(LOOPCTL), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return p.returncode, p.stdout, p.stderr


class TestExitPolicyUnit(unittest.TestCase):
    def test_fingerprint_normalization_is_stable_across_noise(self) -> None:
        fp1 = ep.compute_fingerprint(
            "ci_failed",
            "2026-12-09T12:00:01Z pid=12345 AssertionError at commit a1b2c3d4: expected 200",
            scope="backend",
        )
        fp2 = ep.compute_fingerprint(
            "ci_failed",
            "2026-12-09T12:05:59Z pid=99887 AssertionError at commit deadbeef: expected 200",
            scope="backend",
        )
        fp3 = ep.compute_fingerprint("ci_failed", "TypeError: cannot read property foo", scope="backend")
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp3)

    def test_reaction_dedup_and_superseding_and_infra_decoupling(self) -> None:
        manifest = {
            "run_id": "r1",
            "slug": "demo",
            "phase": "EXECUTING",
            "round": 0,
            "max_rounds": 2,
            "delivery_generation": 1,
            "created_at": "2026-12-09T10:00:00Z",
        }
        # First CI failure
        r1 = ep.record_reaction(
            manifest,
            category="ci_failed",
            summary="unit test failed",
            error_text="AssertionError in test_auth",
            now_ts=1000.0,
            now_iso="2026-12-09T10:16:40Z",
        )
        self.assertFalse(r1["deduplicated"])
        self.assertEqual(r1["attempts"], 1)
        self.assertEqual(r1["tier"], ep.TIER_AUTO_RETRY)

        # Duplicate within 300s sliding window on same delivery_generation -> deduplicated
        r2 = ep.record_reaction(
            manifest,
            category="ci_failed",
            summary="unit test failed",
            error_text="AssertionError in test_auth",
            now_ts=1100.0,
            now_iso="2026-12-09T10:18:20Z",
        )
        self.assertTrue(r2["deduplicated"])
        self.assertEqual(r2["attempts"], 1)

        # Infra failure (429) increments infra_retries, does NOT burn business round
        r_infra = ep.record_reaction(
            manifest,
            category="rate_limit_429",
            summary="upstream 429",
            now_ts=1120.0,
            now_iso="2026-12-09T10:18:40Z",
        )
        self.assertEqual(r_infra["kind"], "infra")
        self.assertEqual(r_infra["infra_retries"], 1)
        self.assertEqual(manifest["round"], 0)

        # Event superseding: ci_recovery clears ci_failed tracker
        sup = ep.apply_superseding_event(manifest, "ci_recovery", now_iso="2026-12-09T10:20:00Z")
        self.assertIn("ci_failed", sup["cleared_categories"])
        self.assertNotIn("ci_failed", manifest["exit_policy"]["reaction_trackers"])

    def test_three_state_circuit_breaker_no_progress_and_recovery_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            manifest = {
                "run_id": "r2",
                "slug": "cb",
                "phase": "EXECUTING",
                "round": 0,
                "max_rounds": 3,
                "delivery_generation": 1,
                "created_at": "2026-12-09T10:00:00Z",
            }
            # Baseline snapshot
            p0 = ep.record_progress_snapshot(manifest, head_full="a" * 40, diff_hash="d0", test_passed=5, now_iso="2026-12-09T10:01:00Z")
            self.assertEqual(p0["circuit_state"], ep.CIRCUIT_CLOSED)

            # 1st no-progress -> HALF_OPEN
            p1 = ep.record_progress_snapshot(manifest, head_full="a" * 40, diff_hash="d0", test_passed=5, now_iso="2026-12-09T10:02:00Z")
            self.assertEqual(p1["circuit_state"], ep.CIRCUIT_HALF_OPEN)
            dec_ho = ep.evaluate_exit_policy(run_dir, manifest, now_ts=ep.parse_iso_ts("2026-12-09T10:03:00Z"))
            self.assertEqual(dec_ho["action"], "HALF_OPEN_REVIEW")
            self.assertEqual(dec_ho["tier"], ep.TIER_ORCHESTRATOR_REVIEW)

            # HALF_OPEN orchestrator timeout (>= 600s) -> auto ESCALATE
            dec_ho_to = ep.evaluate_exit_policy(run_dir, manifest, now_ts=ep.parse_iso_ts("2026-12-09T10:15:00Z"))
            self.assertEqual(dec_ho_to["action"], "ESCALATE")
            self.assertEqual(dec_ho_to["exit_reason_code"], "CIRCUIT_OPEN")

            # Objective progress restores HALF_OPEN -> CLOSED
            p2 = ep.record_progress_snapshot(manifest, head_full="b" * 40, diff_hash="d1", test_passed=6, now_iso="2026-12-09T10:04:00Z")
            self.assertEqual(p2["circuit_state"], ep.CIRCUIT_CLOSED)

            # 2 consecutive no-progress -> OPEN (NO_PROGRESS)
            ep.record_progress_snapshot(manifest, head_full="b" * 40, diff_hash="d1", test_passed=6, now_iso="2026-12-09T10:05:00Z")
            p4 = ep.record_progress_snapshot(manifest, head_full="b" * 40, diff_hash="d1", test_passed=6, now_iso="2026-12-09T10:06:00Z")
            self.assertEqual(p4["circuit_state"], ep.CIRCUIT_OPEN)
            self.assertEqual(p4["triggered_code"], "NO_PROGRESS")
            dec_open = ep.evaluate_exit_policy(run_dir, manifest, now_ts=ep.parse_iso_ts("2026-12-09T10:06:30Z"))
            self.assertEqual(dec_open["action"], "ESCALATE")
            self.assertEqual(dec_open["exit_reason_code"], "NO_PROGRESS")

    def test_capability_boundary_zero_retries_and_wall_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            manifest = {
                "run_id": "r3",
                "slug": "bnd",
                "phase": "EXECUTING",
                "round": 0,
                "max_rounds": 3,
                "delivery_generation": 1,
                "created_at": "2026-12-09T10:00:00Z",
                "exit_policy": ep.default_exit_policy_dict(max_wall_seconds=3600),
            }
            # Wall timeout check
            dec_wt = ep.evaluate_exit_policy(run_dir, manifest, now_ts=ep.parse_iso_ts("2026-12-09T11:05:00Z"))
            self.assertEqual(dec_wt["action"], "ESCALATE")
            self.assertEqual(dec_wt["exit_reason_code"], "WALL_TIMEOUT")

            # Capability boundary check (0 retries)
            rx = ep.record_reaction(
                manifest,
                category="missing_credentials",
                summary="AWS token missing",
                now_ts=ep.parse_iso_ts("2026-12-09T10:05:00Z"),
                now_iso="2026-12-09T10:05:00Z",
            )
            self.assertTrue(rx["should_escalate"])
            self.assertEqual(rx["exit_reason_code"], "CAPABILITY_BOUNDARY")
            dec_b = ep.evaluate_exit_policy(run_dir, manifest, now_ts=ep.parse_iso_ts("2026-12-09T10:06:00Z"))
            self.assertEqual(dec_b["action"], "ESCALATE")
            self.assertEqual(dec_b["exit_reason_code"], "CAPABILITY_BOUNDARY")


class TestLoopctlExitPolicyCLI(unittest.TestCase):
    def test_contract_arm_verify_tamper_and_signoff_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(Path(td))
            rc, out, err = _run_cli("init", "--repo", str(repo), "--slug", "contract-demo", "--json")
            self.assertEqual(rc, 0, err)
            init_data = json.loads(out)
            run_dir = Path(init_data["run_dir"])

            # Arm contract with 2 checks (one fails initially until marker file exists)
            marker = repo / "ready.txt"
            rc, out, err = _run_cli(
                "contract",
                "arm",
                "--repo",
                str(repo),
                "--check",
                "ok_check=python3 -c \"print('ok')\"",
                "--check",
                f"marker_check=python3 -c \"import pathlib,sys; sys.exit(0 if pathlib.Path('{marker}').exists() else 1)\"",
                "--json",
            )
            self.assertEqual(rc, 0, err)
            arm_data = json.loads(out)
            self.assertEqual(arm_data["checks_count"], 2)
            self.assertTrue(len(arm_data["contract_sha256"]) == 64)

            # Record verifier_audit PASS and ux_walkthrough
            rc, _, err = _run_cli(
                "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit",
                "--verdict", "PASS", "--summary", "audit pass", "--json",
            )
            self.assertEqual(rc, 0, err)

            # Signoff MUST fail because contract verify has not been run yet
            rc, out, _ = _run_cli(
                "record", "--repo", str(repo), "--role", "agy", "--event", "signoff",
                "--summary", "try signoff before verify", "--skip-ux", "--audit-stage", "none", "--json",
            )
            self.assertEqual(rc, 2)
            self.assertIn("verification_results.json", out)

            # Run contract verify -> marker_check fails (1/2)
            rc, out, _ = _run_cli("contract", "verify", "--repo", str(repo), "--json")
            self.assertEqual(rc, 2)
            ver_fail = json.loads(out)
            self.assertFalse(ver_fail["all_green"])
            self.assertEqual(ver_fail["passed_count"], 1)

            # Forging verification_results.json (bad generated_by) must still be blocked by signoff
            (run_dir / ep.VERIFICATION_RESULTS_FILE).write_text(
                json.dumps({"generated_by": "forged", "all_green": True, "contract_sha256": arm_data["contract_sha256"]}),
                encoding="utf-8",
            )
            rc, out, _ = _run_cli(
                "record", "--repo", str(repo), "--role", "agy", "--event", "signoff",
                "--summary", "try forged signoff", "--skip-ux", "--audit-stage", "none", "--json",
            )
            self.assertEqual(rc, 2)
            self.assertIn("generated_by", out)

            # Tampering with contract.json must trigger CONTRACT_DRIFT
            orig_contract = (run_dir / ep.CONTRACT_FILE).read_text(encoding="utf-8")
            (run_dir / ep.CONTRACT_FILE).write_text(orig_contract + "\n", encoding="utf-8")
            rc, out, _ = _run_cli("contract", "verify", "--repo", str(repo), "--json")
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(out)["exit_reason_code"], "CONTRACT_DRIFT")
            # Restore valid contract
            (run_dir / ep.CONTRACT_FILE).write_text(orig_contract, encoding="utf-8")

            # Make marker exist and commit cleanly, then re-audit + contract verify -> ALL GREEN -> signoff passes
            marker.write_text("ready\n", encoding="utf-8")
            _git(repo, "add", "ready.txt")
            _git(repo, "commit", "-q", "-m", "feat: add ready marker")
            rc, _, err = _run_cli(
                "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit",
                "--verdict", "PASS", "--summary", "re-audit on latest HEAD", "--json",
            )
            self.assertEqual(rc, 0, err)
            rc, out, err = _run_cli("contract", "verify", "--repo", str(repo), "--json")
            self.assertEqual(rc, 0, err)
            ver_ok = json.loads(out)
            self.assertTrue(ver_ok["all_green"])
            self.assertEqual(ver_ok["passed_count"], 2)

            rc, out, err = _run_cli(
                "record", "--repo", str(repo), "--role", "agy", "--event", "signoff",
                "--summary", "all green signoff", "--skip-ux", "--audit-stage", "none", "--json",
            )
            self.assertEqual(rc, 0, err)
            signoff_data = json.loads(out)
            self.assertEqual(signoff_data["event"].get("exit_reason_code"), "COMPLETED")

    def test_same_root_cause_blocks_delegate_and_react_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(Path(td))
            rc, out, err = _run_cli(
                "init", "--repo", str(repo), "--slug", "src-demo", "--same-error-limit", "2", "--dedup-window-sec", "0", "--json"
            )
            self.assertEqual(rc, 0, err)

            # 1st NEEDS_FIX with root cause X
            rc, out, err = _run_cli(
                "record", "--repo", str(repo), "--role", "codex", "--event", "verifier_audit",
                "--verdict", "NEEDS_FIX", "--summary", "null pointer in auth handler", "--json",
            )
            self.assertEqual(rc, 0, err)
            d1 = json.loads(out)
            self.assertEqual(d1["exit_decision"]["action"], "CONTINUE")

            # 2nd NEEDS_FIX with SAME root cause X -> triggers SAME_ROOT_CAUSE & CIRCUIT_OPEN
            rc, out, err = _run_cli(
                "record", "--repo", str(repo), "--role", "codex", "--event", "verifier_audit",
                "--verdict", "NEEDS_FIX", "--summary", "null pointer in auth handler", "--json",
            )
            self.assertEqual(rc, 0, err)
            d2 = json.loads(out)
            self.assertEqual(d2["exit_decision"]["action"], "ESCALATE")
            self.assertEqual(d2["exit_decision"]["exit_reason_code"], "SAME_ROOT_CAUSE")

            # Attempting delegate without --force MUST be blocked by exit policy
            rc, out, _ = _run_cli(
                "delegate", "--repo", str(repo), "--from", "agy", "--to", "claude",
                "--prompt", "try again", "--dry-run", "--json",
            )
            self.assertEqual(rc, 2)
            del_data = json.loads(out)
            self.assertEqual(del_data["reason"], "exit_policy_escalated")
            self.assertEqual(del_data["exit_reason_code"], "SAME_ROOT_CAUSE")

    def test_react_capability_boundary_auto_escalate_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(Path(td))
            rc, _, err = _run_cli("init", "--repo", str(repo), "--slug", "react-demo", "--json")
            self.assertEqual(rc, 0, err)

            rc, out, _ = _run_cli(
                "react", "--repo", str(repo), "--category", "missing_credentials",
                "--summary", "Missing Stripe API key", "--auto-escalate", "--json",
            )
            self.assertEqual(rc, 2)
            payload = json.loads(out)
            self.assertTrue(payload["auto_escalated"])
            self.assertEqual(payload["exit_decision"]["exit_reason_code"], "CAPABILITY_BOUNDARY")

            rc, out, err = _run_cli("status", "--repo", str(repo), "--json")
            self.assertEqual(rc, 0, err)
            st = json.loads(out)
            self.assertEqual(st["phase"], "ESCALATED")
            self.assertEqual(st["exit_policy"]["exit_reason_code"], "CAPABILITY_BOUNDARY")

    def test_compute_worktree_diff_hash_binary_and_error_handling(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(Path(td))
            bin_file = repo / "non_utf8.txt"
            bin_file.write_bytes(b"hello\n")
            subprocess.run(["git", "add", "non_utf8.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "add text file"], cwd=repo, check=True)
            # Introduce non-UTF-8 bytes into tracked file diff (N2)
            bin_file.write_bytes(b"hello\n\xff\xfe\xfd-invalid-utf8\n")
            digest = ep.compute_worktree_diff_hash(repo)
            self.assertEqual(len(digest), 16)
            self.assertTrue(ep.utc_now_iso().endswith("Z"))

            # When `git diff HEAD` times out, diff hash MUST return "" (not hash empty diff)
            orig_run = ep.subprocess.run
            def _timeout_on_diff(cmd, *args, **kwargs):
                if isinstance(cmd, list) and "diff" in cmd:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)
                return orig_run(cmd, *args, **kwargs)
            with mock.patch.object(ep.subprocess, "run", side_effect=_timeout_on_diff):
                self.assertEqual(ep.compute_worktree_diff_hash(repo), "")


if __name__ == "__main__":
    unittest.main()
