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
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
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
        kimi_match = sh.match_spoken_scene("让 Kimi Code 用 max 深度审一下刚才的改动")
        self.assertEqual(kimi_match["scene"], "review")
        self.assertIn("kimi", kimi_match["targets"])
        self.assertEqual(kimi_match["effort"], "max")
        kimi_short = sh.match_spoken_scene("让 Kimi Code 审一下")
        self.assertTrue(kimi_short["matched"])
        self.assertEqual(kimi_short["scene"], "review")
        self.assertIn("kimi", kimi_short["targets"])
        # Code identifiers containing `max` must NEVER falsely trigger effort="max"
        for code_phrase in ("让 Kimi Code 审一下 max-retries 改动", "让 Kimi Code 审一下 max() 的改动"):
            cm = sh.match_spoken_scene(code_phrase)
            self.assertEqual(cm["scene"], "review", cm)
            self.assertEqual(cm["effort"], "", f"False max effort on {code_phrase!r}: {cm}")
        k31_match = sh.match_spoken_scene("这块交给 k3.1-pro-highspeed 去做")
        self.assertEqual(k31_match["scene"], "work")
        self.assertIn("kimi", k31_match["targets"])

    def test_full_sweep_anti_bandaid_discipline_and_4_harness_defaults(self) -> None:
        # 1. Built-in scenes route by role (Gemini plans, Codex writes/reviews, never Claude); scene-accurate protocol & mode-aware dedup
        for sid in ("plan", "check", "work", "review", "ask"):
            sc = sh.load_scene(sid)
            self.assertEqual(sc["prefer"], {"plan": ["carbon", "agy"], "ask": ["codex", "carbon", "agy"], "work": ["codex", "agy"]}.get(sid, ["codex"]))
            composed = sh.compose_scene_prompt(sc, self.repo, "verify everything")
            self.assertIn(sh.DISCIPLINE_MARKER, composed)
            # Idempotent re-application keeps exactly 1 protocol envelope
            self.assertEqual(
                sh.apply_dispatch_discipline(composed, "delegate" if sc["write"] else sid, exec_allowed=sc["exec"]).count(sh.DISCIPLINE_MARKER),
                1,
            )
        review_sc = sh.load_scene("review")
        self.assertTrue(review_sc["exec"], "review scene must allow read-only test execution")
        review_prompt = sh.compose_scene_prompt(review_sc, self.repo, "audit diff")
        self.assertIn("一次性指出全部问题", review_prompt)
        self.assertIn("实跑只读验证", review_prompt)

        check_prompt = sh.compose_scene_prompt(sh.load_scene("check"), self.repo, "check plan")
        self.assertIn("静态深度核验", check_prompt)
        self.assertNotIn("实跑只读验证", check_prompt)

        plan_prompt = sh.compose_scene_prompt(sh.load_scene("plan"), self.repo, "design system")
        self.assertIn("静态全量核验", plan_prompt)
        self.assertNotIn("本次完整 Diff", plan_prompt)

        work_prompt = sh.compose_scene_prompt(sh.load_scene("work"), self.repo, "fix bug")
        self.assertIn("拒绝点修", work_prompt)
        self.assertIn("跑完完整测试再交卷", work_prompt)

        # Protocol dedup guards: quoted marker in prose must NOT skip injection; mode switch replaces header; ultracode stays line 1
        quoted = sh.apply_dispatch_discipline("example [harness-loop 协作硬协议 in prose", "delegate")
        self.assertTrue(quoted.startswith("<!-- harness-loop:protocol:delegate:"))
        switched = sh.apply_dispatch_discipline(sh.apply_dispatch_discipline("task X", "consult"), "delegate")
        self.assertEqual(switched.count(sh.DISCIPLINE_MARKER), 1)
        self.assertIn("拒绝点修", switched)
        self.assertNotIn("全量审校与一次性暴露全部问题", switched)
        uc_wrapped = sh.apply_dispatch_discipline("ultracode\n\nBuild module cleanly", "delegate")
        self.assertTrue(uc_wrapped.startswith("ultracode\n\n<!-- harness-loop:protocol:delegate:"))

        # 2. ACP read-only exec guard: allows read-only test commands, denies mutating commands
        self.assertIsNone(
            hr._acp_permission_is_denied(
                {"kind": "execute", "title": "bash", "rawInput": {"command": "python3 -B -m unittest discover -s scripts"}},
                write=False,
                exec_allowed=True,
            )
        )
        for bad_cmd in (
            "pytest --snapshot-update",
            "jest -u",
            "sed -i 's/a/b/' foo.py",
            "git commit -m x",
            "echo dirty > file.txt",
        ):
            reason = hr._acp_permission_is_denied(
                {"kind": "execute", "title": "bash", "rawInput": {"command": bad_cmd}},
                write=False,
                exec_allowed=True,
            )
            self.assertIsNotNone(reason, f"read-only ACP guard must deny mutating command: {bad_cmd}")

        # 3. Configure isolated registry with all 4 local harness defaults
        hr.add_member("codex", "codex", ["codex"], model="gpt-6.3-astra", effort="high")
        hr.add_member("agy", "agy", ["agy"], model="gemini-4-neon", effort="xhigh")
        hr.add_member("claude", "claude", ["claude"], model="deepseek-v4.1-flash", effort="max")
        hr.add_member("kimi", "acp", [sys.executable, str(self.echo_bin)], model="cc-switch-kimi-for-coding/k3.1-pro-highspeed")

        # 4. parse_role_spec, init, and set-roster support kimi with explicit model (no KeyError!)
        parsed_kimi = loopctl.parse_role_spec("kimi:k3.1-pro-highspeed")
        self.assertEqual(parsed_kimi, {"harness": "kimi", "model": "cc-switch-kimi-for-coding/k3.1-pro-highspeed"})

        # 5. AGY argv places -p immediately before prompt & reconciles model-suffix effort; Claude filters unsupported 'none'
        agy_c = loopctl.build_consult_argv("agy", self.repo, "check code", model="gemini-4-neon", reasoning_effort="xhigh")
        self.assertEqual(agy_c[-2:], ["-p", "check code"])
        self.assertIn("--effort", agy_c)
        self.assertEqual(agy_c[agy_c.index("--effort") + 1], "xhigh")

        agy_dash = loopctl.build_consult_argv("agy", self.repo, "- lead dash prompt", model="gemini-4-neon-xhigh", reasoning_effort="xhigh")
        self.assertEqual(agy_dash[-1], "-p=- lead dash prompt")
        self.assertNotIn("--effort", agy_dash, "must not duplicate --effort when model already has -xhigh suffix")

        claude_d = loopctl.build_delegate_argv("claude", self.repo, "impl", model="deepseek-v4.1-flash", reasoning_effort="max", sync=True)
        self.assertEqual(claude_d[claude_d.index("--model") + 1], "deepseek-v4.1-flash")
        self.assertEqual(claude_d[claude_d.index("--effort") + 1], "max")
        claude_none = loopctl.build_consult_argv("claude", self.repo, "check", reasoning_effort="none")
        self.assertNotIn("--effort", claude_none)

        # 6. End-to-end CLI: init & set-roster with kimi, unified model resolution, reconciled AGY effort, and 4-harness dry-run
        env = dict(os.environ, HARNESS_LOOP_CONFIG=str(self.cfg_path))
        init_out = json.loads(
            subprocess.check_output(
                [
                    sys.executable, "-B", str(LOOPCTL), "init",
                    "--repo", str(self.repo), "--slug", "four-h",
                    "--track", "review_kimi=kimi:k3.1-pro",
                    "--json",
                ],
                env=env, text=True,
            )
        )
        self.assertIn("kimi", init_out["manifest"]["sessions"])
        self.assertEqual(init_out["manifest"]["sessions"]["kimi"]["model"], "cc-switch-kimi-for-coding/k3.1-pro")

        sr_out = json.loads(
            subprocess.check_output(
                [
                    sys.executable, "-B", str(LOOPCTL), "set-roster",
                    "--repo", str(self.repo), "--executor", "kimi:k3.1-pro-highspeed", "--json",
                ],
                env=env, text=True,
            )
        )
        self.assertEqual(sr_out["roster"]["executor"]["model"], "cc-switch-kimi-for-coding/k3.1-pro-highspeed")

        # Track-scoped model override applies to extended member (kimi) as well!
        track_kimi = json.loads(
            subprocess.check_output(
                [
                    sys.executable, "-B", str(LOOPCTL), "delegate",
                    "--repo", str(self.repo), "--from", "kimi", "--track", "review_kimi",
                    "--prompt", "UNIQUE_KIMI_TASK", "--dry-run", "--json",
                ],
                env=env, text=True,
            )
        )
        self.assertEqual(track_kimi["model"], "cc-switch-kimi-for-coding/k3.1-pro")
        self.assertIn("UNIQUE_KIMI_TASK", track_kimi["task_preview"])

        # AGY fallback model with baked-in -medium suffix reconciles receipt reasoning_effort to 'medium'
        agy_med = json.loads(
            subprocess.check_output(
                [
                    sys.executable, "-B", str(LOOPCTL), "consult",
                    "--repo", str(self.repo), "--from", "user", "--to", "agy",
                    "--model", "neon medium", "--prompt", "check fallback", "--dry-run", "--json",
                ],
                env=env, text=True,
            )
        )
        self.assertEqual(agy_med["model"], "gemini-4-neon-medium")
        self.assertEqual(agy_med["reasoning_effort"], "medium")
        self.assertNotIn("--effort", agy_med["argv"])

        for target, exp_model, exp_effort in (
            ("codex", "gpt-6.3-astra", "high"),
            ("agy", "gemini-4-neon", "xhigh"),
            ("claude", "deepseek-v4.1-flash", "max"),
            ("kimi", "cc-switch-kimi-for-coding/k3.1-pro-highspeed", ""),
        ):
            c_out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL), "consult",
                        "--repo", str(self.repo), "--from", "user", "--to", target,
                        "--prompt", "check all files", "--dry-run", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(c_out["model"], exp_model, c_out)
            self.assertEqual(c_out["reasoning_effort"], exp_effort, c_out)
            if "argv" in c_out:
                self.assertIn(sh.DISCIPLINE_MARKER, c_out["argv"][-1])
                self.assertIn("一次性指出全部问题", c_out["argv"][-1])
            else:
                self.assertIn(sh.DISCIPLINE_MARKER, c_out["prompt_preview"])
                self.assertIn("check all files", c_out["task_preview"])

            d_out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL), "delegate",
                        "--repo", str(self.repo), "--from", "user", "--to", target,
                        "--prompt", "implement cleanly", "--dry-run", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(d_out["model"], exp_model, d_out)
            self.assertEqual(d_out["reasoning_effort"], exp_effort, d_out)
            if "argv" in d_out:
                self.assertIn(sh.DISCIPLINE_MARKER, d_out["argv"][-1])
                self.assertIn("拒绝点修", d_out["argv"][-1])
                if target == "claude":
                    self.assertTrue(d_out["argv"][-1].startswith("ultracode\n\n"))
            else:
                self.assertIn(sh.DISCIPLINE_MARKER, d_out["prompt_preview"])
                self.assertIn("implement cleanly", d_out["task_preview"])

        # 7. Handoff strips prior protocol from source prompt so small budgets preserve the real task body!
        run_dir = loopctl.resolve_run_dir(self.repo, None)
        manifest = loopctl.load_manifest(run_dir)
        wrapped_src = run_dir / "DELEGATE-prev.md"
        wrapped_src.write_text(sh.apply_dispatch_discipline("UNIQUE_PRIOR_TASK_BODY_777", "delegate"), encoding="utf-8")
        manifest["jobs"].append({
            "job_id": "job-prev-1",
            "harness": "claude",
            "workdir": str(self.repo),
            "prompt_file": str(wrapped_src),
            "status": "STALLED",
        })
        loopctl.save_manifest(run_dir, manifest)
        ho = sh.build_portable_handoff(
            self.repo, run_dir, manifest, to_harness="codex", from_job_id="job-prev-1", instruction="Finish it", token_budget=1024
        )
        ho_body = Path(ho["handoff_file"]).read_text(encoding="utf-8")
        self.assertEqual(ho_body.count(sh.DISCIPLINE_MARKER), 1, "handoff must not duplicate protocol block")
        self.assertIn("UNIQUE_PRIOR_TASK_BODY_777", ho_body, "small-budget handoff must preserve original task body")
        # Feeding HANDOFF-*.md back into `delegate --prompt-file` must still keep exactly 1 protocol envelope
        ho_del = json.loads(
            subprocess.check_output(
                [
                    sys.executable, "-B", str(LOOPCTL), "delegate",
                    "--repo", str(self.repo), "--from", "user", "--to", "codex",
                    "--prompt-file", str(ho["handoff_file"]), "--dry-run", "--json",
                ],
                env=env, text=True,
            )
        )
        self.assertEqual(ho_del["argv"][-1].count(sh.DISCIPLINE_MARKER), 1)

        # 8. --raw-prompt opt-out omits protocol banner
        raw_out = json.loads(
            subprocess.check_output(
                [
                    sys.executable, "-B", str(LOOPCTL), "consult",
                    "--repo", str(self.repo), "--from", "user", "--to", "codex",
                    "--prompt", "raw only", "--raw-prompt", "--dry-run", "--json",
                ],
                env=env, text=True,
            )
        )
        self.assertNotIn(sh.DISCIPLINE_MARKER, raw_out["argv"][-1])
        self.assertEqual(raw_out["timeout_sec"], 1200)

    def test_scene_review_and_check_time_budget_and_round_cap(self) -> None:
        rev = sh.load_scene("review")
        chk = sh.load_scene("check")
        self.assertEqual(rev["max_rounds"], 2)
        self.assertEqual(rev["timeout_minutes"], 20.0)
        self.assertEqual(chk["max_rounds"], 2)
        self.assertEqual(chk["timeout_minutes"], 20.0)
        with self.assertRaises(sh.SceneHandoffError):
            sh.parse_scene_text("bad-budget", "---\nname: X\naccess: read\ntimeout_minutes: 0\n---\nbody\n")
        created = sh.create_user_scene(
            "fast-audit", name="Fast Audit", access="read", when="quick check",
            body="Inspect quickly", max_rounds=2, timeout_minutes=3.5, overwrite=True,
        )
        self.assertEqual(created["spec"]["timeout_minutes"], 3.5)
        self.assertEqual(created["spec"]["max_rounds"], 2)
        captured: list[float] = []

        def _fake_call(*args, **kwargs):
            captured.append(float(kwargs.get("timeout_minutes", -1)))
            return {"answer": "OK", "session": "s-1", "kind": "codex", "problems": [], "warnings": [], "log_path": ""}

        hr.add_member("alpha", "acp", [sys.executable, str(self.echo_bin)])
        with mock.patch.object(hr, "call_registered_member", side_effect=_fake_call):
            res_default = sh.run_cast("review", self.repo, "review diff", to_members=["alpha"])
            res_override = sh.run_cast("review", self.repo, "review diff", to_members=["alpha"], timeout_minutes=2.5)
        self.assertEqual(res_default["timeout_minutes"], 20.0)
        self.assertEqual(res_override["timeout_minutes"], 2.5)
        self.assertEqual(captured, [20.0, 2.5])
        with self.assertRaises(sh.SceneHandoffError):
            sh.run_cast("review", self.repo, "review diff", to_members=["alpha"], timeout_minutes=0)


if __name__ == "__main__":
    unittest.main()
