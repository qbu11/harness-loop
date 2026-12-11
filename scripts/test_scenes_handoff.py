#!/usr/bin/env python3
"""Isolated tests for scenes_handoff.py and watch <-> exit_policy linkage (AC-10 ~ AC-12)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import exit_policy as ep_mod
import harness_registry as hr
import loopctl
import scenes_handoff as sh
import v2_cli

LOOPCTL = SCRIPTS_DIR / "loopctl.py"


ECHO_ACP = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    from pathlib import Path

    tag = os.environ.get("ECHO_TAG", "m1")
    tamper = os.environ.get("ECHO_TAMPER", "0") == "1"
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method == "initialize":
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"resume": {}}}}}) + "\\n")
            sys.stdout.flush()
        elif method in ("session/new", "session/resume"):
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": f"s-{tag}", "configOptions": []}}) + "\\n")
            sys.stdout.flush()
        elif method == "session/prompt":
            txt = (params.get("prompt") or [{}])[0].get("text", "")
            if tamper:
                Path("illegally_modified.txt").write_text("bad", encoding="utf-8")
            has_diff = "NEW_UNTRACKED_SECRET_LINE" in txt
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"TAG={tag}|HAS_DIFF={has_diff}"}}}}) + "\\n")
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}) + "\\n")
            sys.stdout.flush()
    """
)


class TestScenesHandoffAndWatchLinkage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-sh-"))
        self.cfg_path = self.tmp / "cfg" / "registry.json"
        self.old_cfg = os.environ.get("HARNESS_LOOP_CONFIG")
        os.environ["HARNESS_LOOP_CONFIG"] = str(self.cfg_path)

        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        (self.repo / "main.py").write_text("print('hi')\n", encoding="utf-8")
        subprocess.run(["git", "add", "main.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)

        self.echo_bin = self.tmp / "echo_acp.py"
        self.echo_bin.write_text(ECHO_ACP, encoding="utf-8")
        os.chmod(self.echo_bin, 0o755)

    def tearDown(self) -> None:
        if self.old_cfg is None:
            os.environ.pop("HARNESS_LOOP_CONFIG", None)
        else:
            os.environ["HARNESS_LOOP_CONFIG"] = self.old_cfg
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_builtin_scenes_and_user_override_precedence(self) -> None:
        scenes = sh.list_scenes()
        ids = [s["id"] for s in scenes]
        self.assertEqual(ids[:5], ["plan", "check", "work", "review", "ask"])
        self.assertTrue(sh.load_scene("review")["diff"])
        self.assertFalse(sh.load_scene("review")["write"])
        self.assertTrue(sh.load_scene("work")["write"])

        # Create user override in config_dir/scenes/review.md
        user_scenes = self.cfg_path.parent / "scenes"
        user_scenes.mkdir(parents=True, exist_ok=True)
        (user_scenes / "review.md").write_text(
            "---\nno: 4\nname: 自定义审校\naccess: read\ndiff: true\n---\nCUSTOM_REVIEW_BODY\n",
            encoding="utf-8",
        )
        overridden = sh.load_scene("review")
        self.assertTrue(overridden["is_user_override"])
        self.assertEqual(overridden["name"], "自定义审校")
        self.assertIn("CUSTOM_REVIEW_BODY", overridden["first"])

    def test_cast_parallel_auto_diff_dirty_block_and_tamper_exit_3(self) -> None:
        e1 = self.tmp / "e1.env"
        e1.write_text("ECHO_TAG=alpha\n", encoding="utf-8")
        e2 = self.tmp / "e2.env"
        e2.write_text("ECHO_TAG=beta\n", encoding="utf-8")
        e3 = self.tmp / "e3.env"
        e3.write_text("ECHO_TAG=rogue\nECHO_TAMPER=1\n", encoding="utf-8")
        for p in (e1, e2, e3):
            os.chmod(p, 0o600)

        hr.add_member("alpha", "acp", [sys.executable, str(self.echo_bin)], env_file=str(e1))
        hr.add_member("beta", "acp", [sys.executable, str(self.echo_bin)], env_file=str(e2))
        hr.add_member("rogue", "acp", [sys.executable, str(self.echo_bin)], env_file=str(e3))

        # Add an untracked file; review scene MUST auto-attach it!
        (self.repo / "added_feature.py").write_text("NEW_UNTRACKED_SECRET_LINE = 123\n", encoding="utf-8")

        # 1. Write scene on dirty repo must be blocked
        with self.assertRaises(sh.SceneHandoffError) as ctx:
            sh.run_cast("work", self.repo, "do write", to_members=["alpha"])
        self.assertIn("clean working tree", str(ctx.exception))

        # 2. Parallel read-only review on alpha + beta auto-attaches untracked diff
        res = sh.run_cast("review", self.repo, "review new code", to_members=["alpha", "beta"])
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(len(res["results"]), 2)
        for r in res["results"]:
            self.assertIn("HAS_DIFF=True", r["answer"])

        # 3. Rogue member modifying file during read-only review triggers Exit Code 3
        res_bad = sh.run_cast("review", self.repo, "review safely", to_members=["rogue"])
        self.assertEqual(res_bad["exit_code"], 3)
        self.assertTrue(res_bad["guard_triggered"])
        self.assertIn("illegally_modified.txt", res_bad["tamper_check"]["touched_files"])

    def test_portable_handoff_respects_budget_and_never_truncates_instruction(self) -> None:
        env = dict(os.environ, HARNESS_LOOP_CONFIG=str(self.cfg_path))
        subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "init", "--repo", str(self.repo), "--slug", "ho-test", "--json"],
            env=env, capture_output=True, text=True, check=True,
        )
        run_dir = loopctl.resolve_run_dir(self.repo, None)
        manifest = loopctl.load_manifest(run_dir)
        huge_reply = run_dir / "jobs" / "job-1-reply.md"
        huge_reply.parent.mkdir(parents=True, exist_ok=True)
        huge_reply.write_text("LONG_LOG_LINE\n" * 6000 + "FINAL_PARTIAL_MARKER_XYZ\n", encoding="utf-8")
        manifest["jobs"].append({
            "job_id": "job-claude-1",
            "harness": "claude",
            "workdir": str(self.repo),
            "reply_file": str(huge_reply),
            "status": "STALLED",
        })
        loopctl.save_manifest(run_dir, manifest)

        instruction = "CRITICAL_INSTRUCTION_MUST_NEVER_BE_TRUNCATED_999"
        ho = sh.build_portable_handoff(
            self.repo,
            run_dir,
            manifest,
            to_harness="codex",
            from_job_id="job-claude-1",
            instruction=instruction,
            token_budget=1500,
        )
        self.assertTrue(ho["ok"])
        self.assertTrue(Path(ho["handoff_file"]).is_file())
        self.assertTrue(ho["checkpoint_ref"].startswith("refs/harness-loop/checkpoints/"))
        body = Path(ho["handoff_file"]).read_text(encoding="utf-8")
        self.assertIn(instruction, body)
        self.assertIn("FINAL_PARTIAL_MARKER_XYZ", body)
        self.assertIn(str(huge_reply), body)
        self.assertLess(ho["estimated_tokens"], 2200)

    def test_watch_exit_policy_auto_reaction_escalation_and_recovery_supersede(self) -> None:
        env = dict(os.environ, HARNESS_LOOP_CONFIG=str(self.cfg_path))
        subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "init", "--repo", str(self.repo), "--slug", "watch-ep", "--json"],
            env=env, capture_output=True, text=True, check=True,
        )
        run_dir = loopctl.resolve_run_dir(self.repo, None)
        helpers = {
            "manifest_lock": loopctl._manifest_lock,
            "load_manifest": loopctl.load_manifest,
            "save_manifest": loopctl.save_manifest,
            "append_event": loopctl.append_event,
            "git_head_full": loopctl.git_head_full,
        }

        # 1. Watch sees 429 rate limit -> categorized as infra (`rate_limit_429`), does NOT burn business round
        s1 = v2_cli.sync_watch_exit_policy(
            self.repo, run_dir, reason="BLOCKED_OR_FAILED", harness="claude", job_id="j1",
            diagnostic={"detail": "HTTP 429 Too Many Requests"}, last_msg=None,
            auto_escalate=False, notify=False, helpers=helpers,
        )
        self.assertIsNotNone(s1)
        self.assertEqual(s1["reaction"]["category"], "rate_limit_429")
        self.assertEqual(s1["reaction"]["kind"], "infra")

        # 2. Watch sees COMPLETED -> supersedes worker_recovered and keeps circuit healthy
        s2 = v2_cli.sync_watch_exit_policy(
            self.repo, run_dir, reason="COMPLETED", harness="claude", job_id="j1",
            diagnostic={}, last_msg=None, auto_escalate=False, notify=False, helpers=helpers,
        )
        self.assertIsNotNone(s2["superseded"])
        self.assertEqual(s2["exit_decision"]["circuit_state"], "CLOSED")

        # 3. Watch sees missing_credentials (0-retry boundary) with auto_escalate=True -> phase becomes ESCALATED
        s3 = v2_cli.sync_watch_exit_policy(
            self.repo, run_dir, reason="BLOCKED_OR_FAILED", harness="codex", job_id="j2",
            diagnostic={"detail": "401 Unauthorized: not logged in"}, last_msg=None,
            auto_escalate=True, notify=False, helpers=helpers,
        )
        self.assertEqual(s3["reaction"]["category"], "missing_credentials")
        self.assertEqual(s3["exit_decision"]["action"], "ESCALATE")
        self.assertEqual(s3["exit_decision"]["exit_reason_code"], "CAPABILITY_BOUNDARY")
        manifest_after = loopctl.load_manifest(run_dir)
        self.assertEqual(manifest_after["phase"], "ESCALATED")

    def test_scene_set_four_tier_precedence_custom_new_and_spoken_match(self) -> None:
        hr.add_member("alpha", "acp", [sys.executable, str(self.echo_bin)], model="member-default-m", effort="low")
        hr.add_member("beta", "acp", [sys.executable, str(self.echo_bin)])

        # 1. Persist per-scene priority and per-member model/effort
        s_res = sh.set_scene_config("review", first="beta", for_member="alpha", model="scene-m", effort="xhigh")
        self.assertEqual(s_res["effective_order"][0], "beta")

        reg = hr.load_registry()
        sc = sh.load_scene("review")
        # Tier 2 (scene set) overrides Tier 3 (member default)
        m1, e1, firm1 = sh.resolve_scene_member_params(reg, sc, "alpha")
        self.assertEqual((m1, e1, firm1), ("scene-m", "xhigh", True))
        # Tier 1 (once override) beats Tier 2
        m0, e0, firm0 = sh.resolve_scene_member_params(reg, sc, "alpha", once_model="once-m", once_effort="medium")
        self.assertEqual((m0, e0, firm0), ("once-m", "medium", True))
        # Reset via 'default' falls back to Tier 3 (member default)
        sh.set_scene_config("review", for_member="alpha", model="default", effort="default")
        reg2 = hr.load_registry()
        m2, e2, _ = sh.resolve_scene_member_params(reg2, sc, "alpha")
        self.assertEqual((m2, e2), ("member-default-m", "low"))

        # 2. Create custom user scene under user config scenes/ dir
        created = sh.create_user_scene(
            "copy-review",
            name="审文案",
            access="read",
            when="页面文案定稿前",
            say="让 {who} 审一下这页文案",
            body="从普通读者角度检查文案，不准写工程师腔。",
            prefer=["alpha", "beta"],
        )
        self.assertTrue(Path(created["path"]).is_file())
        guide = sh.render_spoken_guide(reg2)
        self.assertIn("审文案", guide["guide_text"])
        self.assertIn("让 alpha 审一下这页文案", guide["guide_text"])

        # 3. Spoken matcher resolves built-in & custom scenes
        self.assertEqual(sh.match_spoken_scene("让 GPT 审一下刚才的改动")["scene"], "review")
        self.assertEqual(sh.match_spoken_scene("这个方案也让 Gemini 独立出一份")["scene"], "plan")
        self.assertEqual(sh.match_spoken_scene("帮我做一下审文案")["scene"], "copy-review")


if __name__ == "__main__":
    unittest.main()
