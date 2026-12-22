#!/usr/bin/env python3
"""Isolated unit & CLI end-to-end tests for coordinator_ops.py and coordinator-dispatch features."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
sys.path.insert(0, str(SCRIPTS_DIR))

import coordinator_ops as cop
import loopctl
import workflow_board as wb

LOOPCTL = SCRIPTS_DIR / "loopctl.py"


class TestCoordinatorOps(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-cop-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/app.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "init", "--repo", str(self.repo), "--slug", "cop-demo", "--json"],
            capture_output=True, text=True, check=True,
        )
        self.run_dir = loopctl.resolve_run_dir(self.repo, None)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_context_size_scanner_claude_and_codex_thresholds(self) -> None:
        fake_claude = self.tmp / "claude_projects"
        fake_codex = self.tmp / "codex_sessions"
        prefix = cop._encode_claude_project_prefix(str(self.repo.resolve()))

        # Main repo Claude session at 420k (ROTATE_NOW), ignoring trailing sidechain and zero-usage lines
        proj_dir = fake_claude / prefix
        proj_dir.mkdir(parents=True)
        c_log = proj_dir / "aaaaaaaa-1111.jsonl"
        c_log.write_text(
            "\n".join([
                json.dumps({"type": "assistant", "cwd": str(self.repo), "message": {"usage": {"input_tokens": 20000, "cache_read_input_tokens": 390000, "cache_creation_input_tokens": 10000}}}),
                json.dumps({"type": "assistant", "isSidechain": True, "cwd": str(self.repo), "message": {"usage": {"input_tokens": 100}}}),
                json.dumps({"type": "assistant", "cwd": str(self.repo), "message": {"usage": {"input_tokens": 0}}}),
            ]) + "\n",
            encoding="utf-8",
        )

        # Worktree Claude session at 280k (ROTATE_AT_STAGE)
        wt_dir = fake_claude / f"{prefix}--wt-api"
        wt_dir.mkdir(parents=True)
        (wt_dir / "bbbbbbbb-2222.jsonl").write_text(
            json.dumps({"type": "assistant", "cwd": str(self.repo) + "/.worktrees/api", "message": {"usage": {"input_tokens": 80000, "cache_read_input_tokens": 200000}}}) + "\n",
            encoding="utf-8",
        )

        # Codex rollout session at 150k (OK)
        cx_day = fake_codex / "2026" / "12" / "12"
        cx_day.mkdir(parents=True)
        (cx_day / "rollout-2026-12-12-cccccccc.jsonl").write_text(
            "\n".join([
                json.dumps({"type": "session_meta", "payload": {"cwd": str(self.repo)}}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"total_tokens": 150000}}}}),
            ]) + "\n",
            encoding="utf-8",
        )

        res = cop.scan_context_sizes(
            self.repo, hours=3.0, claude_projects_dir=fake_claude, codex_sessions_dir=fake_codex
        )
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["rotate_now_count"], 1)
        self.assertEqual(res["rotate_stage_count"], 1)
        self.assertEqual(res["sessions"][0]["advice"], "ROTATE_NOW")
        self.assertEqual(res["sessions"][0]["context_tokens"], 420000)
        self.assertEqual(res["sessions"][1]["advice"], "ROTATE_AT_STAGE")
        self.assertEqual(res["sessions"][2]["harness"], "codex")
        self.assertEqual(res["sessions"][2]["advice"], "OK")

        # --over filter
        over_res = cop.scan_context_sizes(
            self.repo, hours=3.0, over=400000, claude_projects_dir=fake_claude, codex_sessions_dir=fake_codex
        )
        self.assertEqual(over_res["count"], 1)

    def test_heavy_work_slot_fifo_queue_release_and_dead_pid_reclaim(self) -> None:
        now = 10000.0
        # Worker A acquires sole slot
        r1 = cop.slot_request(self.repo, "worker-a", command="cargo test", pid=os.getpid(), ttl_sec=600, capacity=1, now_ts=now)
        self.assertTrue(r1["granted"])

        # Worker B queues at position 1
        r2 = cop.slot_request(self.repo, "worker-b", command="npm run e2e", ttl_sec=600, now_ts=now + 5)
        self.assertFalse(r2["granted"])
        self.assertTrue(r2["queued"])
        self.assertEqual(r2["queue_position"], 1)

        # Worker A releases -> Worker B automatically promoted
        rel = cop.slot_release(self.repo, "worker-a", result="passed", now_ts=now + 10)
        self.assertTrue(rel["released"])
        self.assertEqual([h["owner"] for h in rel["promoted"]], ["worker-b"])

        # TTL expiry reclaims Worker B automatically when Worker C requests
        r3 = cop.slot_request(self.repo, "worker-c", command="cargo build", ttl_sec=600, now_ts=now + 1000)
        self.assertTrue(r3["granted"])
        self.assertEqual(r3["reclaimed"][0]["owner"], "worker-b")
        self.assertEqual(r3["reclaimed"][0]["reclaim_reason"], "ttl_expired")

        # Dead PID reclaims immediately on status check
        cop.slot_release(self.repo, "worker-c", now_ts=now + 1001)
        cop.slot_request(self.repo, "ghost", command="dead-proc", pid=9999999, ttl_sec=3600, now_ts=now + 1002)
        st = cop.slot_status(self.repo, reclaim=True, now_ts=now + 1003)
        self.assertEqual(len(st["state"]["holders"]), 0)
        self.assertEqual(st["reclaimed"][0]["owner"], "ghost")

    def test_git_policy_guard_and_claude_pretooluse_hook_subprocess(self) -> None:
        blocked_cases = [
            ("git push origin main", True),
            ("git push origin w/other", True),
            ("git push --force origin w/api", True),
            ("git push -f origin w/api", True),
            ("git push origin +w/api", True),
            ("git push origin :w/api", True),
            ("git push --delete origin w/api", True),
            ("git push --all", True),
            ("git push origin w/api", False),  # blocked when push not explicitly allowed
            ("git branch -D w/old", True),
            ("git tag v1.0.0", True),
            ("git config user.name hacker", True),
            ("git worktree add ../evil", True),
            ("git switch main", True),
            ("git checkout master", True),
            ("gh pr merge 12 --squash", True),
            ("gh release create v1", True),
            ("rm -rf src/app.py", True),
            ("echo hi && git push origin main 2>&1", True),
        ]
        for cmd, allow_own in blocked_cases:
            res = cop.check_git_policy(cmd, worker_branch="w/api", base_branch="origin/main", allow_push_own_branch=allow_own)
            self.assertFalse(res["allowed"], f"Expected BLOCK for: {cmd}")

        allowed_cases = [
            ("git status -sb", False),
            ("git add src/app.py && git commit -m 'feat: ok'", False),
            ("git push --force-with-lease origin w/api", True),
            ("git config --get user.name", False),
            ("git worktree list", False),
            ("git checkout -- src/app.py", False),
            ("mv old.tmp ~/.Trash/", False),
        ]
        for cmd, allow_own in allowed_cases:
            res = cop.check_git_policy(cmd, worker_branch="w/api", base_branch="origin/main", allow_push_own_branch=allow_own)
            self.assertTrue(res["allowed"], f"Expected ALLOW for {cmd}, got: {res['reason']}")

        # Pinned-branch drift guard: while off w/api, commit blocked, switch back allowed
        drift_block = cop.check_git_policy("git commit -m 'oops'", worker_branch="w/api", current_checked_out_branch="main")
        self.assertFalse(drift_block["allowed"])
        drift_back = cop.check_git_policy("git switch w/api", worker_branch="w/api", current_checked_out_branch="main")
        self.assertTrue(drift_back["allowed"])

        # Real CLI subprocess PreToolUse Hook test (exit 2 blocks, exit 0 allows)
        hook_env = dict(os.environ, HL_WORKER_BRANCH="w/api", HL_WORKER_BASE="origin/main")
        p_blk = subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "git-guard", "hook"],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push origin main"}, "cwd": str(self.repo)}),
            env=hook_env, capture_output=True, text=True,
        )
        self.assertEqual(p_blk.returncode, 2)
        self.assertIn("Git policy", p_blk.stderr)

        p_ok = subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "git-guard", "hook"],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(self.repo)}),
            env=hook_env, capture_output=True, text=True,
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)

    def test_coordinator_handover_decisions_rule_ratchet_and_idempotent_batch(self) -> None:
        # 1. Trigger 3rd occurrence of same root_cause -> rule_suggestion_triggered
        for i in range(1, 4):
            f_res = wb.add_finding(
                self.run_dir,
                file_path=f"src/mod{i}.py",
                line=i * 10,
                severity="BLOCKING",
                root_cause="missing-auth-guard",
                summary=f"Endpoint {i} missing auth",
            )
        self.assertTrue(f_res.get("rule_suggestion_triggered"))
        self.assertEqual(f_res["same_root_cause_count"], 3)

        # 2. Queue pending human decision
        dec = wb.add_decision(
            self.run_dir,
            "Choose billing rounding policy",
            options=["Half-up", "Banker's rounding"],
            recommended="Half-up",
            raised_by="worker-api",
        )
        self.assertEqual(dec["decision"]["id"], "D-001")

        # 3. Coordinator self-handover via CLI
        ho_proc = subprocess.run(
            [
                sys.executable, "-B", str(LOOPCTL), "handoff",
                "--repo", str(self.repo), "--coordinator", "--doing-now", "Reviewing wave1", "--json",
            ],
            capture_output=True, text=True, check=True,
        )
        ho = json.loads(ho_proc.stdout)
        self.assertTrue(ho["ok"])
        self.assertEqual(ho["pending_decisions"], 1)
        self.assertEqual(ho["open_blocking_findings"], 3)
        ho_text = Path(ho["latest_handover_file"]).read_text(encoding="utf-8")
        self.assertIn("Choose billing rounding policy", ho_text)
        self.assertIn("missing-auth-guard", ho_text)
        self.assertIn("NO SECRETS", ho_text)

        # 4. Idempotent batch skeleton never overwrites edited files
        bdir = self.run_dir / "batch-1"
        hdir = self.run_dir / "handoff"
        b1 = cop.scaffold_batch(bdir, boss="demo-meta", workers=["api", "ui"], handoff_dir=hdir, intent="Ship v2")
        self.assertEqual(len(b1["written"]), 7)  # common + 2*(brief + msg + handoff)
        (bdir / "api.md").write_text("CUSTOM EDITED BRIEF\n", encoding="utf-8")
        b2 = cop.scaffold_batch(bdir, boss="demo-meta", workers=["api", "ui"], handoff_dir=hdir, intent="Ship v2")
        self.assertEqual(len(b2["written"]), 0)
        self.assertEqual(len(b2["skipped"]), 7)
        self.assertEqual((bdir / "api.md").read_text(encoding="utf-8"), "CUSTOM EDITED BRIEF\n")

    def test_wrapup_check_catches_allowlist_violation_and_secret_leak(self) -> None:
        # Modify allowed file with a leaked secret + modify out-of-bounds file
        (self.repo / "src" / "app.py").write_text("KEY = 'sk-1234567890abcdefghijklmnop'\n", encoding="utf-8")
        (self.repo / "forbidden.txt").write_text("oops\n", encoding="utf-8")
        cop.slot_request(self.repo, "worker-api", command="pytest")

        bad = cop.run_wrapup_check(self.repo, self.run_dir, allowlist=["src/*"])
        self.assertFalse(bad["ok"])
        self.assertIn("forbidden.txt", bad["out_of_bounds_files"])
        self.assertEqual(len(bad["secret_hits"]), 1)
        self.assertEqual(bad["secret_hits"][0]["kind"], "openai_or_sk_key")
        self.assertTrue(any("Heavy-work slot still held" in w for w in bad["warnings"]))

        # Fix secret, remove out-of-bounds file via move to tmp, release slot -> wrapup passes
        (self.repo / "src" / "app.py").write_text("print('clean')\n", encoding="utf-8")
        shutil.move(str(self.repo / "forbidden.txt"), str(self.tmp / "forbidden.moved"))
        cop.slot_release(self.repo, "worker-api")

        good = cop.run_wrapup_check(self.repo, self.run_dir, allowlist=["src/*"])
        self.assertTrue(good["ok"], good)
        self.assertEqual(good["secret_hits"], [])
        self.assertEqual(good["out_of_bounds_files"], [])
        self.assertEqual(good["warnings"], [])


if __name__ == "__main__":
    unittest.main()
