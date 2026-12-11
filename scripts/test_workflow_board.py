#!/usr/bin/env python3
"""Isolated tests for workflow_board.py: Task DAG, line-level findings signoff gate,
root-cause rework brief, and compound learnings (AC-13 ~ AC-15)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import loopctl
import workflow_board as wb

LOOPCTL = SCRIPTS_DIR / "loopctl.py"


class TestWorkflowBoard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-wb-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        (self.repo / "api.py").write_text("def handle():\n    return 200\n", encoding="utf-8")
        subprocess.run(["git", "add", "api.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "init", "--repo", str(self.repo), "--slug", "board-demo", "--json"],
            capture_output=True, text=True, check=True,
        )
        self.run_dir = loopctl.resolve_run_dir(self.repo, None)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_task_dag_dependencies_ready_and_unblock(self) -> None:
        t1 = wb.add_task(self.run_dir, "Build backend API", task_id="T-API", assignee="codex")
        t2 = wb.add_task(self.run_dir, "Build frontend UI", task_id="T-UI", depends_on=["T-API"], assignee="claude")
        self.assertEqual(t1["task"]["id"], "T-API")
        self.assertEqual(t2["task"]["depends_on"], ["T-API"])

        # Only T-API is ready
        ready = wb.get_ready_tasks(self.run_dir)
        self.assertEqual([t["id"] for t in ready["ready"]], ["T-API"])
        self.assertEqual(ready["waiting"][0]["id"], "T-UI")

        # Cannot move T-UI to in_progress while T-API is not done
        with self.assertRaises(wb.BoardError):
            wb.move_task(self.run_dir, "T-UI", "in_progress")

        # Complete T-API -> T-UI automatically unblocks
        wb.move_task(self.run_dir, "T-API", "in_progress")
        mv_rev = wb.move_task(self.run_dir, "T-API", "in_review")
        self.assertEqual(mv_rev["handoff_recommendation"]["role"], "verifier")
        mv_done = wb.move_task(self.run_dir, "T-API", "done")
        self.assertIn("T-UI", mv_done["newly_unblocked_tasks"])

        # Now T-UI can start
        mv_ui = wb.move_task(self.run_dir, "T-UI", "in_progress")
        self.assertEqual(mv_ui["to_column"], "in_progress")

    def test_line_level_findings_gate_task_done_and_loopctl_signoff(self) -> None:
        wb.add_task(self.run_dir, "Auth middleware", task_id="T-AUTH")
        wb.move_task(self.run_dir, "T-AUTH", "in_review")

        f1 = wb.add_finding(
            self.run_dir,
            task_id="T-AUTH",
            file_path="api.py",
            line=12,
            severity="BLOCKING",
            root_cause="missing-auth-check",
            summary="Admin endpoint skips JWT signature check",
            reviewer="codex",
        )
        fid = f1["finding"]["id"]

        # Task cannot be marked done while BLOCKING finding is open
        with self.assertRaises(wb.BoardError):
            wb.move_task(self.run_dir, "T-AUTH", "done")

        # Rework brief aggregates by root cause
        brief = wb.build_rework_brief(self.run_dir, task_id="T-AUTH")
        self.assertIn("missing-auth-check", brief["brief"])
        self.assertIn("api.py:12", brief["brief"])

        # Even if verifier_audit PASS + ux_walkthrough are recorded, signoff MUST be blocked by open BLOCKING finding
        subprocess.run(
            [
                sys.executable, "-B", str(LOOPCTL), "record",
                "--repo", str(self.repo), "--role", "agy", "--event", "verifier_audit",
                "--verdict", "PASS", "--summary", "pass",
            ],
            check=True, capture_output=True, text=True,
        )
        sign_blocked = subprocess.run(
            [
                sys.executable, "-B", str(LOOPCTL), "record",
                "--repo", str(self.repo), "--role", "agy", "--event", "signoff",
                "--skip-ux", "--audit-stage", "none", "--summary", "try signoff",
            ],
            capture_output=True, text=True,
        )
        self.assertNotEqual(sign_blocked.returncode, 0)
        self.assertIn(fid, sign_blocked.stdout + sign_blocked.stderr)

        # Resolve finding -> task done and signoff succeed!
        wb.resolve_finding(self.run_dir, fid, status="fixed", resolution="Enforced shared require_admin middleware")
        wb.move_task(self.run_dir, "T-AUTH", "done")
        sign_ok = subprocess.run(
            [
                sys.executable, "-B", str(LOOPCTL), "record",
                "--repo", str(self.repo), "--role", "agy", "--event", "signoff",
                "--skip-ux", "--audit-stage", "none", "--summary", "done cleanly",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(sign_ok.returncode, 0, sign_ok.stdout + sign_ok.stderr)

    def test_retro_extracts_compound_learnings_deduplicates_and_retrieves(self) -> None:
        wb.add_finding(
            self.run_dir,
            file_path="backend/auth.rs",
            line=45,
            severity="BLOCKING",
            root_cause="stale-session-epoch",
            summary="Late async callback overwrote logged-out state",
        )
        wb.resolve_finding(self.run_dir, "F-001", status="fixed", resolution="Use monotonic sessionEpoch guard")
        manifest = loopctl.load_manifest(self.run_dir)

        r1 = wb.run_retro(
            self.repo,
            self.run_dir,
            manifest,
            manual_lessons=["Worktree锁边界: Codex macOS workspace-write 下 .git 只读，由主控统一提交"],
        )
        self.assertEqual(r1["added_count"], 2)
        self.assertTrue(Path(r1["learnings_md"]).is_file())

        # Re-running retro must deduplicate (0 new additions)
        r2 = wb.run_retro(
            self.repo,
            self.run_dir,
            manifest,
            manual_lessons=["Worktree锁边界: Codex macOS workspace-write 下 .git 只读，由主控统一提交"],
        )
        self.assertEqual(r2["added_count"], 0)

        # Search retrieves relevant lesson for both English and Chinese queries
        hits_en = wb.search_learnings(self.repo, "sessionEpoch auth callback")
        self.assertGreaterEqual(len(hits_en), 1)
        self.assertIn("stale-session-epoch", hits_en[0]["title"])

        hits_zh = wb.search_learnings(self.repo, "macOS workspace-write 只读提交")
        self.assertGreaterEqual(len(hits_zh), 1)
        self.assertIn("Worktree", hits_zh[0]["title"])


if __name__ == "__main__":
    unittest.main()
