#!/usr/bin/env python3
"""Isolated tests for workspace_ops.py: managed worktrees, Arena compare,
hidden Git Ref checkpoints (non-polluting), tamper guard, and complete diff (AC-06 ~ AC-09)."""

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

import workspace_ops as wops

LOOPCTL = SCRIPTS_DIR / "loopctl.py"


class TestWorkspaceOps(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-ws-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        (self.repo / "core.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        subprocess.run(["git", "add", "core.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: init core"], cwd=self.repo, check=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_worktree_lifecycle_arena_compare_merge_and_cleanup(self) -> None:
        wt_a = wops.create_worktree(self.repo, "sol-a", slug="demo")
        wt_b = wops.create_worktree(self.repo, "sol-b", slug="demo")
        self.assertTrue(Path(wt_a["path"]).is_dir())
        self.assertTrue(Path(wt_b["path"]).is_dir())

        # Main repo must remain clean because .worktrees/ was auto-excluded
        rc, st_main, _ = wops.run_git(self.repo, ["status", "--porcelain"])
        self.assertEqual(rc, 0)
        self.assertEqual(st_main.strip(), "")

        # Implement two competing solutions in sol-a (passing test) and sol-b (failing test)
        p_a = Path(wt_a["path"])
        (p_a / "core.py").write_text("def add(a, b):\n    return a + b\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
        subprocess.run(["git", "add", "core.py"], cwd=p_a, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: add mul"], cwd=p_a, check=True)

        p_b = Path(wt_b["path"])
        (p_b / "core.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        subprocess.run(["git", "add", "core.py"], cwd=p_b, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "bad: wrong add"], cwd=p_b, check=True)

        cmp_res = wops.compare_worktrees(
            self.repo,
            ["sol-a", "sol-b"],
            check_cmd=f'{sys.executable} -B -c "import core; assert core.add(2, 3) == 5"',
        )
        self.assertEqual(cmp_res["shared_files"], ["core.py"])
        by_name = {c["name"]: c for c in cmp_res["candidates"]}
        self.assertTrue(by_name["sol-a"]["check"]["passed"])
        self.assertFalse(by_name["sol-b"]["check"]["passed"])
        self.assertIn("| `sol-a` |", cmp_res["markdown_table"])

        # Merge winner sol-a and cleanup both worktrees
        merged = wops.merge_worktree(self.repo, "sol-a", strategy="ff-only")
        self.assertTrue(merged["ok"])
        self.assertIn("def mul", (self.repo / "core.py").read_text(encoding="utf-8"))

        cl_a = wops.cleanup_worktree(self.repo, "sol-a", delete_branch=True)
        cl_b = wops.cleanup_worktree(self.repo, "sol-b", force=True, delete_branch=True)
        self.assertTrue(cl_a["branch_deleted"])
        self.assertTrue(cl_b["branch_deleted"])
        self.assertFalse(p_a.exists())
        self.assertFalse(p_b.exists())

    def test_hidden_ref_checkpoints_non_polluting_diff_and_lossless_restore(self) -> None:
        _, log_before, _ = wops.run_git(self.repo, ["log", "--oneline"])
        # Save checkpoint 1 on clean state + an untracked note
        (self.repo / "draft.txt").write_text("v1 draft\n", encoding="utf-8")
        c1 = wops.save_checkpoint(self.repo, "run-1", "before-edit")
        self.assertTrue(c1["ref"].startswith("refs/harness-loop/checkpoints/run-1/"))

        # Modify tracked file and create an extra file after checkpoint 1
        (self.repo / "core.py").write_text("BROKEN CODE\n", encoding="utf-8")
        (self.repo / "extra_after.txt").write_text("created later\n", encoding="utf-8")
        c2 = wops.save_checkpoint(self.repo, "run-1", "after-bad-edit")

        # User's branch git log must be 100% untouched!
        _, log_after, _ = wops.run_git(self.repo, ["log", "--oneline"])
        self.assertEqual(log_before, log_after)

        # Checkpoint diff must show exact turn changes
        cdiff = wops.diff_checkpoints(self.repo, c1["ref"], c2["ref"])
        self.assertIn("BROKEN CODE", cdiff["diff"])
        self.assertIn("extra_after.txt", cdiff["diff"])

        # Restore back to c1: core.py restored, draft.txt kept, extra_after.txt safely quarantined (not rm'd!)
        restored = wops.restore_checkpoint(self.repo, c1["ref"], run_id="run-1")
        self.assertTrue(restored["ok"])
        self.assertIn("return a + b", (self.repo / "core.py").read_text(encoding="utf-8"))
        self.assertEqual((self.repo / "draft.txt").read_text(encoding="utf-8"), "v1 draft\n")
        self.assertFalse((self.repo / "extra_after.txt").exists())
        self.assertEqual(restored["relocated_extra_files"], ["extra_after.txt"])
        q_file = Path(restored["quarantine_dir"]) / "extra_after.txt"
        self.assertTrue(q_file.exists())
        self.assertEqual(q_file.read_text(encoding="utf-8"), "created later\n")
        # Safety backup checkpoint must have been saved automatically
        self.assertIsNotNone(restored["safety_backup"])

    def test_tamper_guard_ignores_agent_loop_and_complete_diff_includes_untracked(self) -> None:
        before = wops.snapshot_workspace(self.repo)
        # Writing inside .agent-loop/ must NOT trip tamper guard
        al_dir = self.repo / ".agent-loop" / "run-x"
        al_dir.mkdir(parents=True)
        (al_dir / "DIALOGUE.md").write_text("ledger\n", encoding="utf-8")
        mid = wops.snapshot_workspace(self.repo)
        self.assertFalse(wops.detect_workspace_tampering(before, mid)["tampered"])

        # Modifying tracked file + creating untracked source file MUST trip guard & appear in complete diff
        (self.repo / "core.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        (self.repo / "new_mod.py").write_text("HELLO = 'world'\n", encoding="utf-8")
        after = wops.snapshot_workspace(self.repo)
        tamper = wops.detect_workspace_tampering(before, after)
        self.assertTrue(tamper["tampered"])
        self.assertEqual(set(tamper["touched_files"]), {"core.py", "new_mod.py"})

        diff_info = wops.collect_complete_diff(self.repo)
        self.assertTrue(diff_info["has_diff"])
        self.assertIn("return a + b + 0", diff_info["block"])
        self.assertIn("HELLO = 'world'", diff_info["block"])

        # CLI worktree & checkpoint smoke check
        cli_chk = subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "checkpoint", "list", "--repo", str(self.repo), "--json"],
            capture_output=True, text=True, check=True,
        )
        self.assertTrue(json.loads(cli_chk.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
