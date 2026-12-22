#!/usr/bin/env python3
"""Zero-dependency isolated unit test suite for harness-loop scripts."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import loopctl  # noqa: E402


LOOPCTL_PATH = SCRIPTS_DIR / "loopctl.py"


class ModelAliasAndArgvTests(unittest.TestCase):
    def test_normalize_model_codex_and_agy(self) -> None:
        cases = [
            ("codex", "Codex GPT 6.2 Sol", "gpt-6.2-sol"),
            ("codex", "GPT-6.2-Sol", "gpt-6.2-sol"),
            ("codex", "GPT 6.2 Sol", "gpt-6.2-sol"),
            ("codex", "6.2-sol", "gpt-6.2-sol"),
            ("codex", "GPT-6.1-Sol", "gpt-6.1-sol"),
            ("codex", "Codex GPT 6.1 Sol", "gpt-6.1-sol"),
            ("codex", "GPT-6-Astra", "gpt-6-astra"),
            ("codex", "Codex Auto Review", "codex-auto-review"),
            ("codex", "default", ""),
            ("codex", None, ""),
            ("agy", "Gemini 4 Neon XHigh", "gemini-4-neon-xhigh"),
            ("agy", "Claude Opus 5.5 High", "claude-opus-5-5-high"),
        ]
        for harness, raw, expected in cases:
            with self.subTest(harness=harness, raw=raw):
                self.assertEqual(loopctl.normalize_model(harness, raw), expected)

    def test_codex_exec_resume_options_precede_positionals(self) -> None:
        sid = "00000000-1111-2222-3333-444444444444"
        for builder, args, expected_sb in (
            (
                loopctl.build_consult_argv,
                ("codex", Path("/tmp/demo"), "check diff"),
                "read-only",
            ),
            (
                loopctl.build_delegate_argv,
                ("codex", Path("/tmp/demo"), "fix bug"),
                "workspace-write",
            ),
        ):
            argv = builder(*args, model="gpt-6.2-sol", session_id=sid)
            self.assertEqual(argv[1], "exec")
            self.assertIn("resume", argv)
            self.assertIn("-s", argv)
            self.assertEqual(argv[argv.index("-s") + 1], expected_sb)
            self.assertLess(argv.index("-s"), argv.index("resume"))
            self.assertIn(f'sandbox_mode="{expected_sb}"', argv)
            self.assertLess(argv.index("-m"), argv.index(sid))
            self.assertEqual(argv[-2:], [sid, args[2]])

    def test_codex_reasoning_effort_argv_and_dry_run(self) -> None:
        sid = "00000000-1111-2222-3333-444444444444"
        c_argv = loopctl.build_consult_argv(
            "codex",
            Path("/tmp/demo"),
            "review diff",
            model="gpt-6.2-sol",
            reasoning_effort="high",
        )
        self.assertIn("-m", c_argv)
        self.assertEqual(c_argv[c_argv.index("-m") + 1], "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="high"', c_argv)
        self.assertLess(c_argv.index('model_reasoning_effort="high"'), c_argv.index("review diff"))

        c_res_argv = loopctl.build_consult_argv(
            "codex",
            Path("/tmp/demo"),
            "round 2",
            model="gpt-6.2-sol",
            session_id=sid,
            reasoning_effort="xhigh",
        )
        self.assertEqual(c_res_argv[1], "exec")
        self.assertIn("resume", c_res_argv)
        self.assertEqual(c_res_argv[c_res_argv.index("-s") + 1], "read-only")
        self.assertIn('sandbox_mode="read-only"', c_res_argv)
        self.assertIn('model_reasoning_effort="xhigh"', c_res_argv)
        self.assertLess(c_res_argv.index('model_reasoning_effort="xhigh"'), c_res_argv.index(sid))
        self.assertEqual(c_res_argv[-2:], [sid, "round 2"])

        d_argv = loopctl.build_delegate_argv(
            "codex",
            Path("/tmp/demo"),
            "impl",
            model="gpt-6.2-sol",
            reasoning_effort="xhigh",
        )
        self.assertIn('model_reasoning_effort="xhigh"', d_argv)
        self.assertLess(d_argv.index('model_reasoning_effort="xhigh"'), d_argv.index("impl"))

        for harness in ("agy", "claude"):
            non_codex_c = loopctl.build_consult_argv(
                harness,
                Path("/tmp/demo"),
                "check",
                reasoning_effort="xhigh",
            )
            non_codex_d = loopctl.build_delegate_argv(
                harness,
                Path("/tmp/demo"),
                "do work",
                reasoning_effort="high",
            )
            self.assertNotIn("-c", non_codex_c)
            self.assertNotIn("-c", non_codex_d)
            self.assertEqual(non_codex_c[-1], "check")
            self.assertEqual(non_codex_d[-1], "do work")
            if harness == "agy":
                self.assertIn("--sandbox", non_codex_c)
                self.assertNotIn("--dangerously-skip-permissions", non_codex_c)
                self.assertIn("--dangerously-skip-permissions", non_codex_d)
                self.assertIn("--effort", non_codex_c)
                self.assertIn("stream-json", non_codex_c)
                self.assertIn("stream-json", non_codex_d)
            else:
                self.assertIn("stream-json", non_codex_c)
                self.assertIn("--verbose", non_codex_c)

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            env = dict(os.environ, HOME=str(fake_home))

            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "effort-smoke", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            dry_c = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--model", "6.2-sol", "--reasoning-effort", "xhigh",
                    "--prompt", "review", "--dry-run", "--json",
                ],
                env=env, capture_output=True, text=True, check=True,
            )
            cdata = json.loads(dry_c.stdout)
            self.assertTrue(cdata["ok"])
            self.assertEqual(cdata["model"], "gpt-6.2-sol")
            self.assertEqual(cdata["reasoning_effort"], "xhigh")
            self.assertIn("-c", cdata["argv"])
            self.assertEqual(cdata["argv"][cdata["argv"].index("-c") + 1], 'model_reasoning_effort="xhigh"')

            dry_d = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--model", "6.2-sol", "--reasoning-effort", "high",
                    "--prompt", "implement module", "--dry-run", "--json",
                ],
                env=env, capture_output=True, text=True, check=True,
            )
            ddata = json.loads(dry_d.stdout)
            self.assertTrue(ddata["ok"])
            self.assertEqual(ddata["model"], "gpt-6.2-sol")
            self.assertEqual(ddata["reasoning_effort"], "high")
            self.assertIn("-c", ddata["argv"])
            self.assertEqual(ddata["argv"][ddata["argv"].index("-c") + 1], 'model_reasoning_effort="high"')

    def test_ultracode_prefix_applied_by_complexity(self) -> None:
        self.assertTrue(loopctl.apply_ultracode_prefix("do work", True).startswith("ultracode\n\n"))
        self.assertEqual(loopctl.apply_ultracode_prefix("do work", False), "do work")
        self.assertEqual(loopctl.apply_ultracode_prefix("ultracode\n\nalready", True), "ultracode\n\nalready")

    def test_format_all_harness_commands_portable(self) -> None:
        manifest = {
            "repo": "/tmp/sample-repo",
            "sessions": {
                "agy": {"session_id": "aaaa1111-bbbb-cccc-dddd-eeeeffff0000"},
                "claude": {},
                "codex": {"session_id": "11112222-3333-4444-5555-666677778888"},
            },
        }
        cmds = loopctl.format_all_harness_commands(manifest)
        self.assertEqual(cmds["agy"]["uri"], "conversation://aaaa1111-bbbb-cccc-dddd-eeeeffff0000")
        self.assertIn("python3 -B", cmds["agy"]["terminal_view"])
        self.assertIn("harness-loop", cmds["agy"]["terminal_view"])
        self.assertEqual(
            cmds["codex"]["resume"],
            'cd "/tmp/sample-repo" && codex resume 11112222-3333-4444-5555-666677778888',
        )

    def test_recursion_depth_guardrail_and_legacy_fallback(self) -> None:
        orig_new = os.environ.pop("HARNESS_LOOP_DEPTH", None)
        orig_old = os.environ.pop("AGY_LOOP_DEPTH", None)
        try:
            ok, depth, env = loopctl.check_recursion_depth(False)
            self.assertTrue(ok)
            self.assertEqual(depth, 0)
            self.assertEqual(env["HARNESS_LOOP_DEPTH"], "1")
            self.assertEqual(env["AGY_LOOP_DEPTH"], "1")

            os.environ["AGY_LOOP_DEPTH"] = "2"
            ok2, depth2, _ = loopctl.check_recursion_depth(False)
            self.assertFalse(ok2)
            self.assertEqual(depth2, 2)

            os.environ.pop("AGY_LOOP_DEPTH", None)
            os.environ["HARNESS_LOOP_DEPTH"] = "2"
            ok3, depth3, env3 = loopctl.check_recursion_depth(True)
            self.assertTrue(ok3)
            self.assertEqual(depth3, 2)
            self.assertEqual(env3["HARNESS_LOOP_DEPTH"], "3")
        finally:
            os.environ.pop("HARNESS_LOOP_DEPTH", None)
            os.environ.pop("AGY_LOOP_DEPTH", None)
            if orig_new is not None:
                os.environ["HARNESS_LOOP_DEPTH"] = orig_new
            if orig_old is not None:
                os.environ["AGY_LOOP_DEPTH"] = orig_old


class CliWorkflowAndSnippetTests(unittest.TestCase):
    def test_init_roster_status_view_and_snippet_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            env = dict(os.environ, HOME=str(fake_home))

            init_res = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH),
                    "init", "--repo", str(repo), "--slug", "unit-smoke",
                    "--architect", "agy", "--executor", "codex:Codex GPT 6.2 Sol", "--verifier", "claude",
                    "--json",
                ],
                env=env, capture_output=True, text=True, check=True,
            )
            init_data = json.loads(init_res.stdout)
            self.assertEqual(init_data["manifest"]["roster"]["executor"], {"harness": "codex", "model": "gpt-6.2-sol"})
            self.assertTrue((repo / ".agent-loop" / "LATEST.md").exists())

            roster_res = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH),
                    "set-roster", "--repo", str(repo), "--advisor", "codex:Codex Auto Review", "--json",
                ],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(roster_res.stdout)["roster"]["advisor"], {"harness": "codex", "model": "codex-auto-review"})

            status_res = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo), "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(status_res.stdout)["slug"], "unit-smoke")

            view_res = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "view", "--repo", str(repo), "--target", "dialogue"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn("unit-smoke", view_res.stdout)

            # snippet --append is idempotent
            s1 = json.loads(
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "snippet", "--append", str(repo), "--json"],
                    env=env, capture_output=True, text=True, check=True,
                ).stdout
            )
            self.assertEqual(s1["status"], "created")
            s2 = json.loads(
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "snippet", "--append", str(repo), "--json"],
                    env=env, capture_output=True, text=True, check=True,
                ).stdout
            )
            self.assertEqual(s2["status"], "already_present")
            agents_txt = (repo / "AGENTS.md").read_text(encoding="utf-8")
            self.assertEqual(agents_txt.count("## 多 Harness 协作角色"), 1)
            self.assertIn("harness-loop", agents_txt)

    def test_doctor_json_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            env = dict(os.environ, HOME=str(fake_home))
            res = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "doctor", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            doc = json.loads(res.stdout)
            self.assertTrue(doc["ok"])
            self.assertIn("binaries", doc)
            self.assertIn("tmux", doc["binaries"])
            self.assertIn("skill_mounts", doc)
            self.assertIn("agy_brain_roots", doc)
            self.assertIn("harness-loop", doc["skill_mounts"]["canonical"]["path"])
            self.assertEqual(Path(doc["skill_root"]).resolve(), SCRIPTS_DIR.parent.resolve())


class WatchAndAuditTests(unittest.TestCase):
    def test_watch_detects_process_crash_and_zombie(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            env = dict(os.environ, HOME=str(fake_home))
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "crash", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            # Parent intentionally does not wait until watch finishes to test zombie-reaping protection
            p_fail = subprocess.Popen([sys.executable, "-c", "import time,sys; time.sleep(0.35); sys.exit(1)"])
            try:
                res = subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "watch",
                        "--repo", str(repo), "--harness", "codex", "--pid", str(p_fail.pid),
                        "--interval", "0.2", "--settle-seconds", "0.2", "--stall-timeout", "5", "--json",
                    ],
                    env=env, capture_output=True, text=True, check=False,
                )
            finally:
                p_fail.wait(timeout=5)
            data = json.loads(res.stdout)
            self.assertEqual(res.returncode, 1)
            self.assertEqual(data["reason"], "PROCESS_EXITED_FAILED")

    def test_watch_stall_and_stale_rollout_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)

            sess_dir = fake_home / ".codex" / "sessions" / "2026" / "11" / "23"
            sess_dir.mkdir(parents=True)
            old_sid = "11111111-2222-3333-4444-555555555555"
            old_rollout = sess_dir / f"rollout-2026-11-23T10-00-00-{old_sid}.jsonl"
            old_ts = "2026-11-23T02:00:00Z"
            old_rollout.write_text(
                "\n".join([
                    json.dumps({"timestamp": old_ts, "type": "session_meta", "payload": {"id": old_sid, "cwd": str(repo.resolve())}}),
                    json.dumps({"timestamp": old_ts, "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "stale"}}),
                ]) + "\n",
                encoding="utf-8",
            )
            stale_epoch = time.time() - 600
            os.utime(old_rollout, (stale_epoch, stale_epoch))

            env = dict(os.environ, HOME=str(fake_home))
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "stale", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "bind-session", "--repo", str(repo), "--harness", "codex", "--session-id", old_sid],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            res = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "watch",
                    "--repo", str(repo), "--harness", "codex", "--session-id", old_sid,
                    "--since-epoch", str(time.time()), "--interval", "0.2",
                    "--stall-timeout", "1", "--timeout", "3", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            data = json.loads(res.stdout)
            self.assertEqual(res.returncode, 2)
            self.assertEqual(data["reason"], "STALLED")

    def test_audit_commits_clean_cui_first(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "chore: base"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            (repo / "cli").mkdir()
            (repo / "cli" / "app.py").write_text("print('ok')\n", encoding="utf-8")
            subprocess.run(["git", "add", "cli/app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "feat(p0): add cli entrypoint"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

            (repo / "frontend" / "src").mkdir(parents=True)
            (repo / "frontend" / "src" / "App.tsx").write_text("export {};\n", encoding="utf-8")
            subprocess.run(["git", "add", "frontend/src/App.tsx"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "feat: add frontend view"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

            (repo / "e2e" / "reports").mkdir(parents=True)
            (repo / "e2e" / "reports" / "smoke-ui.json").write_text(json.dumps({"passed": 3, "failed": 0}), encoding="utf-8")
            subprocess.run(["git", "add", "e2e/reports/smoke-ui.json"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "test: record gui smoke report"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

            report = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(repo), "--base", base_sha, "--json"],
                capture_output=True, text=True, check=True,
            )
            data = json.loads(report.stdout)
            self.assertTrue(data["ok"], data)
            self.assertEqual(data["failed"], 0, data)

    def test_audit_commits_multimilestone_cui_stage_and_m2_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "good-ms"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)

            def _commit(msg: str, offset_sec: int) -> str:
                env = dict(os.environ, GIT_AUTHOR_DATE=f"{1700000000 + offset_sec} +0000", GIT_COMMITTER_DATE=f"{1700000000 + offset_sec} +0000")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", msg], cwd=repo, env=env, check=True)
                return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            (repo / "README.md").write_text("base\n", encoding="utf-8")
            base_sha = _commit("chore: base", 0)

            (repo / "backend").mkdir()
            (repo / "backend" / "a.rs").write_text("// m1 backend\n", encoding="utf-8")
            _commit("feat: M1-P0 backend api", 100)

            (repo / "e2e" / "reports").mkdir(parents=True)
            (repo / "e2e" / "reports" / "cli-acceptance.json").write_text(json.dumps({"passed": 10, "failed": 0}), encoding="utf-8")
            _commit("test: M1 cli report", 120)

            (repo / "frontend" / "src").mkdir(parents=True)
            (repo / "frontend" / "src" / "App.tsx").write_text("export {};\n", encoding="utf-8")
            _commit("feat: M1-GUI app shell", 200)

            (repo / "e2e" / "reports" / "visual-acceptance.json").write_text(json.dumps({"passed": 20, "failed": 0}), encoding="utf-8")
            _commit("test: M1 visual report", 220)

            (repo / "backend" / "b.rs").write_text("// m2 backend\n", encoding="utf-8")
            _commit("feat: M2-P0 triage engine", 300)

            (repo / "e2e" / "reports" / "v2-m2-cli.json").write_text(json.dumps({"passed": 15, "failed": 0}), encoding="utf-8")
            _commit("test: M2 cli acceptance", 320)

            cui_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(repo), "--base", base_sha, "--stage", "cui", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(cui_rep.returncode, 0, cui_rep.stdout)
            cui_data = json.loads(cui_rep.stdout)
            self.assertTrue(cui_data["ok"], cui_data)
            self.assertEqual(cui_data["checks"][3]["milestone_orders"], {"M1": "ok", "M2": "ok"})

            full_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(repo), "--base", base_sha, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(full_rep.returncode, 1, full_rep.stdout)
            full_data = json.loads(full_rep.stdout)
            rep_chk = next(c for c in full_data["checks"] if c["name"] == "reports_zero_failed_and_fresh")
            stale_names = [s["report"] for s in rep_chk.get("stale_reports") or []]
            self.assertIn("e2e/reports/visual-acceptance.json", stale_names)

            bad_repo = Path(td) / "bad-ms"
            bad_repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=bad_repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=bad_repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=bad_repo, check=True)
            (bad_repo / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=bad_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=bad_repo, check=True)
            bad_base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=bad_repo, text=True).strip()

            (bad_repo / "backend").mkdir()
            (bad_repo / "backend" / "m1.rs").write_text("// m1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=bad_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: M1-P0"], cwd=bad_repo, check=True)
            (bad_repo / "frontend" / "src").mkdir(parents=True)
            (bad_repo / "frontend" / "src" / "M1.tsx").write_text("export {};\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=bad_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: M1-GUI"], cwd=bad_repo, check=True)

            (bad_repo / "frontend" / "src" / "M2.tsx").write_text("export {};\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=bad_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: M2-GUI jumped ahead"], cwd=bad_repo, check=True)
            (bad_repo / "backend" / "m2.rs").write_text("// m2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=bad_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: M2-P0 late"], cwd=bad_repo, check=True)

            bad_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(bad_repo), "--base", bad_base, "--stage", "cui", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(bad_rep.returncode, 1)
            bad_data = json.loads(bad_rep.stdout)
            cui_chk = next(c for c in bad_data["checks"] if c["name"] == "cui_first_discipline")
            self.assertFalse(cui_chk["passed"])
            self.assertIn("[M2]", cui_chk["order_detail"])


class V2WorktreeTmuxAndViewTests(unittest.TestCase):
    def test_track_roster_and_model_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            env = dict(os.environ, HOME=str(fake_home))

            init_out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "init",
                        "--repo", str(repo), "--slug", "track-demo",
                        "--track", "backend_codex=codex:GPT-6.2-Sol",
                        "--track", "frontend=claude",
                        "--json",
                    ],
                    env=env, text=True,
                )
            )
            tracks = init_out["manifest"]["roster"]["tracks"]
            self.assertEqual(tracks["backend_codex"], {"harness": "codex", "model": "gpt-6.2-sol"})
            self.assertEqual(tracks["frontend"], {"harness": "claude", "model": ""})

            roster_out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "set-roster",
                        "--repo", str(repo), "--track", "reviewer=codex:Codex Auto Review", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(roster_out["roster"]["tracks"]["reviewer"], {"harness": "codex", "model": "codex-auto-review"})

            d_codex = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--track", "backend_codex",
                        "--prompt", "build backend", "--dry-run", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(d_codex["to"], "codex")
            self.assertEqual(d_codex["model"], "gpt-6.2-sol")

            d_fe = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--track", "frontend",
                        "--prompt", "build ui", "--dry-run", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(d_fe["to"], "claude")
            self.assertEqual(d_fe["model"], "")

    def test_worktree_scoped_write_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "main"
            wt_other = Path(td) / "wt-other"
            repo.mkdir()
            wt_other.mkdir()
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
            try:
                manifest = {
                    "jobs": [
                        {
                            "job_id": "codex-main-1",
                            "harness": "codex",
                            "mode": "write",
                            "workdir": str(repo),
                            "pid": proc.pid,
                            "status": "RUNNING",
                        }
                    ]
                }
                self.assertEqual(len(loopctl.find_active_write_conflicts(repo, manifest, target_workdir=repo)), 1)
                self.assertEqual(loopctl.find_active_write_conflicts(repo, manifest, target_workdir=wt_other), [])
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    def test_tmux_session_run_job_dashboard_tail_and_wave_watch(self) -> None:
        if not loopctl.tmux_bin():
            self.skipTest("tmux not installed")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "repo"
            wt_a = root / "wt-a"
            wt_b = root / "wt-b"
            for d in (repo, wt_a, wt_b):
                d.mkdir()
                subprocess.run(["git", "init", "-b", "main", "-q"], cwd=d, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=d, check=True)
                subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=d, check=True)
                (d / "README.md").write_text("ok\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=d, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=d, check=True)

            fake_bin = root / "bin"
            fake_bin.mkdir()
            mock_codex = fake_bin / "codex"
            mock_codex.write_text(
                "\n".join([
                    f"#!{sys.executable}",
                    "import json, os, sys, time, pathlib",
                    "out_file = ''",
                    "args = sys.argv[1:]",
                    "if '-o' in args:",
                    "    out_file = args[args.index('-o') + 1]",
                    "tid = f'01a2ffff-0000-{os.getpid() % 10000:04d}-0000-{int(time.time() * 1000) % 10**12:012d}'",
                    "print(json.dumps({'type': 'thread.started', 'thread_id': tid}), flush=True)",
                    "time.sleep(0.5)",
                    "cwd_name = pathlib.Path.cwd().name",
                    "msg = f'Completed work in {cwd_name}'",
                    "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': msg}}), flush=True)",
                    "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}), flush=True)",
                    "if out_file:",
                    "    pathlib.Path(out_file).write_text(msg + '\\n', encoding='utf-8')",
                ]) + "\n",
                encoding="utf-8",
            )
            mock_codex.chmod(0o755)

            sock = f"hl-test-{os.getpid()}-{int(time.time() * 1000) % 100000}"
            env = dict(
                os.environ,
                HOME=str(fake_home),
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                HARNESS_LOOP_TMUX_SOCKET=sock,
            )
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "tmux-wave", "--json"],
                    env=env, check=True, stdout=subprocess.DEVNULL,
                )
                d1 = json.loads(
                    subprocess.check_output(
                        [
                            sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                            "--repo", str(repo), "--workdir", str(wt_a), "--wave", "w1",
                            "--label", "worker-a", "--from", "agy", "--to", "codex",
                            "--prompt", "task a", "--json",
                        ],
                        env=env, text=True,
                    )
                )
                d2 = json.loads(
                    subprocess.check_output(
                        [
                            sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                            "--repo", str(repo), "--workdir", str(wt_b), "--wave", "w1",
                            "--label", "worker-b", "--from", "agy", "--to", "codex",
                            "--prompt", "task b", "--json",
                        ],
                        env=env, text=True,
                    )
                )
                self.assertTrue(d1["tmux_session"])
                self.assertEqual(d1["tmux_session"], d2["tmux_session"])

                st = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "tmux", "status", "--repo", str(repo), "--json"],
                        env=env, text=True,
                    )
                )
                self.assertTrue(st["tmux_session_alive"])
                self.assertGreaterEqual(len(st["windows"]), 3)
                self.assertEqual(len(st["jobs"]), 2)

                tail_out = subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "tmux", "tail", "--repo", str(repo), "--job-id", d1["job_id"], "--lines", "30"],
                    env=env, text=True,
                )
                self.assertIn("[harness-loop] Job:", tail_out)

                w_res = subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "watch",
                        "--repo", str(repo), "--wave", "w1",
                        "--interval", "0.2", "--settle-seconds", "0.1", "--stall-timeout", "10", "--timeout", "20", "--json",
                    ],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(w_res.returncode, 0, w_res.stdout + w_res.stderr)
                w_data = json.loads(w_res.stdout)
                self.assertTrue(w_data["ok"])
                self.assertEqual(w_data["reason"], "WAVE_COMPLETED")
                self.assertEqual(w_data["completed_count"], 2)

                latest_txt = (repo / ".agent-loop" / "LATEST.md").read_text(encoding="utf-8")
                self.assertIn("Completed work in wt-a", latest_txt)
                self.assertIn("Completed work in wt-b", latest_txt)
                self.assertIn("tmux -L", latest_txt)
            finally:
                subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, check=False)

    def test_universal_view_claude_codex_job_and_deleted_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)

            cc_sid = "aaaa1111-2222-3333-4444-555566667777"
            cc_dir = fake_home / ".claude" / "projects" / "-tmp-deleted-wt-alpha"
            cc_dir.mkdir(parents=True)
            cc_jsonl = cc_dir / f"{cc_sid}.jsonl"
            cc_jsonl.write_text(
                "\n".join([
                    json.dumps({
                        "type": "user",
                        "timestamp": "2026-11-24T01:00:00Z",
                        "sessionId": cc_sid,
                        "cwd": "/tmp/nonexistent-deleted-wt-alpha",
                        "gitBranch": "feat/demo",
                        "message": {"role": "user", "content": "check module A"},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "timestamp": "2026-11-24T01:00:05Z",
                        "sessionId": cc_sid,
                        "cwd": "/tmp/nonexistent-deleted-wt-alpha",
                        "gitBranch": "feat/demo",
                        "message": {
                            "role": "assistant",
                            "stop_reason": "end_turn",
                            "content": [
                                {"type": "tool_use", "name": "Read"},
                                {"type": "text", "text": "Module A verified CLEAN."},
                            ],
                        },
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            codex_sid = "99990000-1111-2222-3333-444455556666"
            codex_dir = fake_home / ".codex" / "sessions" / "2026" / "11" / "24"
            codex_dir.mkdir(parents=True)
            codex_rollout = codex_dir / f"rollout-2026-11-24T01-00-00-{codex_sid}.jsonl"
            codex_rollout.write_text(
                "\n".join([
                    json.dumps({
                        "timestamp": "2026-11-24T01:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": codex_sid, "cwd": "/tmp/nonexistent-deleted-wt-beta"},
                    }),
                    json.dumps({
                        "timestamp": "2026-11-24T01:00:08Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "Codex batch verified cleanly."}],
                        },
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            env = dict(os.environ, HOME=str(fake_home))
            cc_prefix_view = subprocess.check_output(
                [sys.executable, "-B", str(LOOPCTL_PATH), "view", "--claude-id", "aaaa1111", "--last", "5", "--full"],
                env=env, text=True,
            )
            self.assertIn(cc_sid, cc_prefix_view)
            self.assertIn("Module A verified CLEAN.", cc_prefix_view)
            self.assertIn("Read", cc_prefix_view)

            codex_view = subprocess.check_output(
                [sys.executable, "-B", str(LOOPCTL_PATH), "view", "--codex-id", codex_sid, "--last", "5"],
                env=env, text=True,
            )
            self.assertIn("codex resume --all", codex_view)
            self.assertIn("Codex batch verified cleanly.", codex_view)


class ExitCriteriaAndGatesTests(unittest.TestCase):
    def test_rework_round_cap_escalation_and_abort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            for tool_name in ("codex", "claude"):
                shim = fake_bin / tool_name
                shim.write_text("#!/bin/sh\necho '{\"result\":\"ok\",\"session_id\":\"s1\"}'\n", encoding="utf-8")
                shim.chmod(0o755)
            env = dict(os.environ, HOME=str(fake_home), PATH=f"{fake_bin}:{os.environ.get('PATH', '')}", HARNESS_LOOP_NO_TMUX="1")

            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "exit-cap", "--max-rounds", "2", "--json"],
                    env=env, text=True,
                )
            )
            self.assertEqual(init_out["manifest"]["max_rounds"], 2)
            run_dir = Path(init_out["run_dir"])

            # --dry-run MUST have zero disk/manifest/round side effects
            before_manifest = (run_dir / "manifest.json").read_text(encoding="utf-8")
            before_events = (run_dir / "events.jsonl").read_text(encoding="utf-8")
            dry_r = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "codex",
                        "--rework", "--prompt", "dry preview", "--dry-run", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertTrue(dry_r["dry_run"])
            self.assertEqual((run_dir / "manifest.json").read_text(encoding="utf-8"), before_manifest)
            self.assertEqual((run_dir / "events.jsonl").read_text(encoding="utf-8"), before_events)

            r1 = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "codex",
                        "--rework", "--sync", "--no-tmux", "--prompt", "fix 1", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertTrue(r1["rework"])
            self.assertEqual(r1["round"], 1)

            r2 = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "claude",
                        "--rework", "--sync", "--no-tmux", "--prompt", "fix 2", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(r2["round"], 2)

            st_mid = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_mid["round"], 2)
            self.assertEqual(st_mid["verdict"], "NEEDS_FIX")

            r3 = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--rework", "--prompt", "fix 3", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r3.returncode, 2, r3.stdout + r3.stderr)
            r3_data = json.loads(r3.stdout)
            self.assertEqual(r3_data["reason"], "max_rework_rounds_reached")
            self.assertEqual(r3_data["phase"], "ESCALATED")

            st_esc = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_esc["phase"], "ESCALATED")
            self.assertIn("auto_rework_cap", st_esc["terminal_reason"])

            blocked_norm = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--prompt", "resume blocked", "--dry-run", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(blocked_norm.returncode, 2, blocked_norm.stdout)
            self.assertEqual(json.loads(blocked_norm.stdout)["reason"], "run_already_terminal")

            forced = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "codex",
                        "--rework", "--force", "--sync", "--no-tmux", "--prompt", "fix 3 forced", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(forced["round"], 3)

            subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "record",
                    "--repo", str(repo), "--role", "agy", "--event", "escalate",
                    "--summary", "need user choice", "--json",
                ],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            st_esc2 = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_esc2["phase"], "ESCALATED")
            self.assertEqual(st_esc2["terminal_reason"], "need user choice")

            subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "record",
                    "--repo", str(repo), "--role", "user", "--event", "abort",
                    "--summary", "user stopped", "--json",
                ],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            st_abt = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_abt["phase"], "ABORTED")
            self.assertEqual(st_abt["terminal_reason"], "user stopped")

    def test_signoff_exit_gate_and_stale_pass_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)
            env = dict(os.environ, HOME=str(fake_home))

            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "gate-run", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )

            s_fail1 = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--summary", "done?", "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(s_fail1.returncode, 2)
            d1 = json.loads(s_fail1.stdout)
            self.assertEqual(d1["reason"], "signoff_gate_failed")
            self.assertEqual(len(d1["blockers"]), 2)

            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "all clear", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            s_fail2 = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--summary", "done?", "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(s_fail2.returncode, 2)
            self.assertIn("ux_walkthrough", " ".join(json.loads(s_fail2.stdout)["blockers"]))

            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--skip-ux", "--summary", "cli complete", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            st_done = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_done["phase"], "DONE")
            self.assertEqual(st_done["terminal_reason"], "completed")

            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_codex = fake_bin / "codex"
            fake_codex.write_text("#!/bin/sh\necho '{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":\"ok\"}}'\n", encoding="utf-8")
            fake_codex.chmod(0o755)
            env_exec = dict(env, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}", HARNESS_LOOP_NO_TMUX="1")
            subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--force", "--sync", "--no-tmux", "--prompt", "next wave", "--json",
                ],
                env=env_exec, check=True, stdout=subprocess.DEVNULL,
            )
            st_reset = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_reset["verdict"], "PENDING")
            self.assertEqual(st_reset["terminal_reason"], "")

            init2 = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "jobs-gate", "--json"],
                    env=env, text=True,
                )
            )
            run_dir2 = Path(init2["run_dir"])
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "pass", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "ux_walkthrough", "--summary", "ux ok", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )

            m_path = run_dir2 / "manifest.json"
            m_data = json.loads(m_path.read_text(encoding="utf-8"))
            wt1 = str((root / "wt1").resolve())
            wt2 = str((root / "wt2").resolve())
            m_data["jobs"] = [
                {"job_id": "j-fail", "workdir": wt1, "label": "w1", "status": "PROCESS_EXITED_FAILED"},
                {"job_id": "j-run", "workdir": wt2, "label": "w2", "status": "RUNNING", "pid": os.getpid()},
            ]
            m_path.write_text(json.dumps(m_data, ensure_ascii=False, indent=2), encoding="utf-8")

            s_fail3 = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--summary", "try", "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(s_fail3.returncode, 2)
            d3 = json.loads(s_fail3.stdout)
            self.assertTrue(d3["details"]["active_jobs"])
            self.assertTrue(d3["details"]["unresolved_failed_jobs"])

            head_sha_done = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            m_data["jobs"][1]["status"] = "COMPLETED"
            m_data["jobs"][1]["delivery_commit_full"] = head_sha_done
            m_data["jobs"].append({"job_id": "j-retry-ok", "workdir": wt1, "label": "w1", "status": "COMPLETED", "delivery_commit_full": head_sha_done})
            m_path.write_text(json.dumps(m_data, ensure_ascii=False, indent=2), encoding="utf-8")

            # R2 #11: Even if job status is COMPLETED, a still-live PID MUST block signoff!
            s_fail_live = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--summary", "live completed", "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(s_fail_live.returncode, 2)
            self.assertTrue(json.loads(s_fail_live.stdout)["details"]["active_jobs"])

            # Once worker process actually exited (pid=0), signoff succeeds!
            m_data["jobs"][1]["pid"] = 0
            m_path.write_text(json.dumps(m_data, ensure_ascii=False, indent=2), encoding="utf-8")
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--summary", "all superseded & done", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            st_done2 = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_done2["phase"], "DONE")

    def test_codex_watch_resumed_session_ignores_prior_turn_task_complete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            repo = root / "repo"
            repo.mkdir(parents=True)
            codex_sid = "aaaa1111-2222-3333-4444-555566667777"
            codex_dir = fake_home / ".codex" / "sessions" / "2026" / "11" / "28"
            codex_dir.mkdir(parents=True)
            rollout = codex_dir / f"rollout-2026-11-28T01-00-00-{codex_sid}.jsonl"
            records = [
                {
                    "timestamp": "2026-11-28T01:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": codex_sid, "cwd": str(repo.resolve())},
                },
                {
                    "timestamp": "2026-11-28T01:00:10Z",
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "last_agent_message": "TURN_1_OLD_MSG"},
                },
                {
                    "timestamp": "2026-11-28T02:00:00Z",
                    "type": "turn_context",
                    "payload": {"cwd": str(repo.resolve())},
                },
                {
                    "timestamp": "2026-11-28T02:00:01Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Fix backend items"}],
                    },
                },
            ]
            rollout.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            parsed_mid = loopctl.parse_codex_rollout_tail(rollout, 5)
            self.assertFalse(parsed_mid["has_task_complete"])
            self.assertIsNone(parsed_mid["task_complete_ts"])

            t2_epoch = loopctl.parse_iso_epoch("2026-11-28T01:59:59Z")
            old_sessions_root = loopctl.CODEX_SESSIONS_ROOT
            loopctl.CODEX_SESSIONS_ROOT = fake_home / ".codex" / "sessions"
            try:
                tracker = loopctl._WatchTarget(
                    repo=repo,
                    workdir=repo,
                    harness="codex",
                    sid=codex_sid,
                    bg_id="",
                    tracked_pid=os.getpid(),
                    effective_since=t2_epoch,
                    job_meta={},
                    settle_sec=0.0,
                    stall_timeout=600,
                )
                self.assertIsNone(tracker.poll_once())

                with rollout.open("a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            {
                                "timestamp": "2026-11-28T02:05:00Z",
                                "type": "event_msg",
                                "payload": {"type": "task_complete", "last_agent_message": "TURN_2_DONE_MSG"},
                            }
                        )
                        + "\n"
                    )
                # While tracked PID is still alive, watch continues waiting cleanly.
                self.assertIsNone(tracker.poll_once())
                # Once PID exits (simulated by clearing tracked_pid), watch completes with Turn 2's message.
                tracker.tracked_pid = 0
                res = tracker.poll_once()
                self.assertIsNotNone(res)
                self.assertEqual(res["reason"], "COMPLETED")
                self.assertEqual(res["last_msg"]["text"], "TURN_2_DONE_MSG")
            finally:
                loopctl.CODEX_SESSIONS_ROOT = old_sessions_root

    def test_claude_omits_model_by_default_and_delegate_returns_watch_protocol(self) -> None:
        for empty_model in ("", None):
            d_argv = loopctl.build_delegate_argv(
                "claude",
                Path("/tmp"),
                "implement feature",
                model=empty_model or "",
                sync=False,
            )
            self.assertNotIn("--model", d_argv)
            c_argv = loopctl.build_consult_argv(
                "claude",
                Path("/tmp"),
                "review feature",
                model=empty_model or "",
            )
            self.assertNotIn("--model", c_argv)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_claude = fake_bin / "claude"
            fake_claude.write_text(
                "#!/bin/sh\n"
                "echo '{\"session_id\": \"cc-bg-1\", \"bg_id\": \"bg-1\"}'\n",
                encoding="utf-8",
            )
            fake_claude.chmod(0o755)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            env = dict(os.environ, HOME=str(fake_home), PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "watch-proto", "--json"],
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-B",
                        str(LOOPCTL_PATH),
                        "delegate",
                        "--repo",
                        str(repo),
                        "--from",
                        "agy",
                        "--to",
                        "claude",
                        "--wave",
                        "wave1",
                        "--no-tmux",
                        "--prompt",
                        "hello",
                        "--json",
                    ],
                    env=env,
                    text=True,
                )
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["model"], "")
            self.assertIn("watch_cmd", out)
            self.assertIn("--run-id", out["watch_cmd"])
            self.assertIn("--job-id", out["watch_cmd"])
            self.assertIn("watch_wave_cmd", out)
            self.assertIn("--run-id", out["watch_wave_cmd"])
            self.assertIn("--wave \"wave1\"", out["watch_wave_cmd"])
            self.assertIn("do NOT set schedule timers", out["wait_protocol"])
            self.assertIn("严禁设定时器或轮询", loopctl.AGENTS_SNIPPET)
            self.assertIn("需要先想透再动手的用 `carbon`", loopctl.AGENTS_SNIPPET)

    def test_watch_fast_path_honors_nonzero_exit_file_and_safe_runtime_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            env = dict(os.environ, HOME=str(fake_home))
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "exit-race", "--json"],
                    env=env, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # 1. Codex task_complete fast path must honor nonzero exit_file (exit_code=7)
            codex_sid = "11111111-2222-3333-4444-555555555555"
            sess_dir = fake_home / ".codex" / "sessions" / "2026" / "11" / "28"
            sess_dir.mkdir(parents=True)
            rollout = sess_dir / f"rollout-2026-11-28T03-00-00-{codex_sid}.jsonl"
            rollout.write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": "2026-11-28T03:00:00Z", "type": "session_meta", "payload": {"id": codex_sid, "cwd": str(repo.resolve())}}),
                        json.dumps({"timestamp": "2026-11-28T03:00:01Z", "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            exit_file = run_dir / "jobs" / "j-race.exit.json"
            exit_file.parent.mkdir(parents=True, exist_ok=True)
            exit_file.write_text(json.dumps({"exit_code": 7}), encoding="utf-8")

            old_sessions_root = loopctl.CODEX_SESSIONS_ROOT
            loopctl.CODEX_SESSIONS_ROOT = fake_home / ".codex" / "sessions"
            try:
                tracker = loopctl._WatchTarget(
                    repo=repo,
                    workdir=repo,
                    harness="codex",
                    sid=codex_sid,
                    bg_id="",
                    tracked_pid=0,
                    effective_since=loopctl.parse_iso_epoch("2026-11-28T02:59:59Z"),
                    job_meta={"job_id": "j-race", "exit_file": str(exit_file)},
                    settle_sec=0.0,
                    stall_timeout=600,
                )
                res = tracker.poll_once()
                self.assertIsNotNone(res)
                self.assertEqual(res["reason"], "PROCESS_EXITED_FAILED")
                self.assertEqual(res["proc_exit_code"], 7)
            finally:
                loopctl.CODEX_SESSIONS_ROOT = old_sessions_root

            # 2. _update_job_terminal_state preserves runtime_dir if pid is alive or cleanup raises ValueError
            foreign_rt = root / "foreign-rt"
            foreign_rt.mkdir()
            manifest = loopctl.load_manifest(run_dir)
            manifest["jobs"] = [
                {"job_id": "j-alive", "pid": os.getpid(), "runtime_dir": str(foreign_rt), "status": "RUNNING"},
                {"job_id": "j-valerr", "pid": 0, "runtime_dir": str(foreign_rt), "status": "RUNNING"},
            ]
            loopctl.save_manifest(run_dir, manifest)

            loopctl._update_job_terminal_state(
                repo, run_dir, "j-alive", reason="BLOCKED_OR_FAILED", sid="", log_path=None, exit_code=1
            )
            loopctl._update_job_terminal_state(
                repo, run_dir, "j-valerr", reason="COMPLETED", sid="", log_path=None, exit_code=0
            )
            self.assertTrue(foreign_rt.exists())
            reloaded = loopctl.load_manifest(run_dir)
            by_id = {j["job_id"]: j for j in reloaded["jobs"]}
            self.assertEqual(by_id["j-alive"]["runtime_dir"], str(foreign_rt))
            self.assertEqual(by_id["j-valerr"]["runtime_dir"], str(foreign_rt))


class Phase1InvariantHardeningTests(unittest.TestCase):
    """Behavior regressions covering all Phase-1 tri-harness audit invariants."""

    def _init_git_repo(self, path: Path) -> str:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main", "-q"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
        (path / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=path, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()

    def test_consult_nonzero_fails_and_sessions_do_not_bleed_across_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "repo"
            wt_b = root / "wt-b"
            self._init_git_repo(repo)
            self._init_git_repo(wt_b)

            fake_bin = root / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text(
                "#!/bin/sh\necho '{\"result\":\"partial error output\",\"session_id\":\"bad-sid\"}'\nexit 1\n",
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)
            codex_log = root / "codex_calls.jsonl"
            (fake_bin / "codex").write_text(
                f"#!{sys.executable}\n"
                "import json, sys, pathlib\n"
                f"pathlib.Path({str(codex_log)!r}).open('a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "print(json.dumps({'type':'thread.started','thread_id':'01a20000-0000-0000-0000-000000000001'}))\n"
                "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'ok'}}))\n",
                encoding="utf-8",
            )
            (fake_bin / "codex").chmod(0o755)
            env = dict(os.environ, HOME=str(fake_home), PATH=f"{fake_bin}:{os.environ.get('PATH', '')}", HARNESS_LOOP_NO_TMUX="1")

            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "no-bleed", "--json"],
                    env=env, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # 1. consult nonzero exit with stdout MUST fail and NOT record cross_feedback or bind bad-sid
            bad_c = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "claude",
                    "--no-tmux", "--prompt", "check", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(bad_c.returncode, 1)
            self.assertFalse(json.loads(bad_c.stdout)["ok"])
            m_after = loopctl.load_manifest(run_dir)
            self.assertEqual(m_after["sessions"]["claude"]["session_id"], "")
            evs = loopctl.load_events(run_dir)
            self.assertFalse(any(e.get("event") == "cross_feedback" for e in evs))

            # 2. First consult on codex binds session_id in manifest; subsequent consult & wt-b delegate MUST NOT reuse it
            subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--no-tmux", "--prompt", "first review", "--json",
                ],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--no-tmux", "--prompt", "second review", "--json",
                ],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                    "--repo", str(repo), "--workdir", str(wt_b), "--from", "agy", "--to", "codex",
                    "--sync", "--no-tmux", "--prompt", "wt-b task", "--json",
                ],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            calls = [json.loads(l) for l in codex_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 3)
            for argv in calls:
                self.assertNotIn("resume", argv)

    def test_agy_no_tmux_background_completes_via_run_job_wrapper(self) -> None:
        from test_quick_job import FAKE_AGENTAPI  # writes go through bin/agy-worker, so fake Antigravity itself

        for mode, reason, deliveries in (("ok", "COMPLETED", 1), ("commit", "PROCESS_EXITED_FAILED", 0)):
            with self.subTest(mode), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                repo = root / "repo"
                self._init_git_repo(repo)
                subprocess.run(["git", "switch", "-q", "-c", "feat/x"], cwd=repo, check=True)
                agy = root / "home/.gemini/antigravity"
                (agy / "bin").mkdir(parents=True)
                (agy / "daemon").mkdir()
                (agy / "bin/agentapi").write_text(FAKE_AGENTAPI, encoding="utf-8")
                (agy / "bin/agentapi").chmod(0o755)
                (agy / "daemon/hub_1.json").write_text(json.dumps({"pid": os.getpid(), "httpPort": 1, "csrfToken": "t"}))
                env = dict(
                    os.environ, HOME=str(root / "home"), HARNESS_LOOP_NO_TMUX="1", HARNESS_LOOP_ALLOW_MAIN="",
                    FAKE_MODE=mode, FAKE_WT=str(repo), FAKE_MAIN=str(repo), AGY_WORKER_QUIET="1",
                    GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                )
                cli = [sys.executable, "-B", str(LOOPCTL_PATH)]
                init_out = json.loads(subprocess.check_output([*cli, "init", "--repo", str(repo), "--slug", "agy-notmux", "--json"], env=env, text=True))
                run_dir = Path(init_out["run_dir"])
                d_out = json.loads(subprocess.check_output(
                    [*cli, "delegate", "--repo", str(repo), "--from", "claude", "--to", "agy", "--no-tmux", "--prompt", "do agy work", "--json"],
                    env=env, text=True,
                ))
                self.assertTrue(d_out["job"]["exit_file"])
                w_out = json.loads(subprocess.run(
                    [*cli, "watch", "--repo", str(repo), "--job-id", d_out["job_id"], "--interval", "0.2", "--settle-seconds", "0.1", "--json"],
                    env=env, text=True, capture_output=True,
                ).stdout)
                self.assertEqual(w_out["reason"], reason)
                if mode == "ok":
                    self.assertEqual(w_out["session_id"], "c1")
                    self.assertEqual(w_out["last_assistant_message"]["text"], "done ok")
                deliv = [e for e in loopctl.load_events(run_dir) if e.get("role") == "agy" and e.get("event") in ("delivery", "cc_delivery")]
                self.assertEqual(len(deliv), deliveries)

    def test_claude_strict_session_lookup_and_user_turn_freshness_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            repo = root / "repo"
            repo.mkdir(parents=True)
            encoded = loopctl.re.sub(r"[^A-Za-z0-9]", "-", str(repo.resolve()))
            proj = fake_home / ".claude" / "projects" / encoded
            proj.mkdir(parents=True)

            other_sid = "22222222-2222-2222-2222-222222222222"
            (proj / f"{other_sid}.jsonl").write_text(
                json.dumps({"type": "assistant", "timestamp": "2026-12-08T10:00:00Z", "sessionId": other_sid, "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "OTHER_SESSION"}]}}) + "\n",
                encoding="utf-8",
            )
            target_sid = "11111111-1111-1111-1111-111111111111"
            old_root = loopctl.CLAUDE_PROJECTS_ROOT
            loopctl.CLAUDE_PROJECTS_ROOT = fake_home / ".claude" / "projects"
            try:
                # Explicit missing session_id MUST NOT fall back to other_sid
                self.assertIsNone(loopctl.find_cc_jsonl(repo, target_sid))
                _, disc_path, _ = loopctl._discover_fresh_log("claude", repo, target_sid, time.time() - 60)
                self.assertIsNone(disc_path)

                # Resumed session with OLD assistant (t=01:00) + NEW user prompt (t=02:00): MUST NOT complete!
                target_jsonl = proj / f"{target_sid}.jsonl"
                target_jsonl.write_text(
                    "\n".join([
                        json.dumps({"type": "assistant", "timestamp": "2026-12-08T01:00:00Z", "sessionId": target_sid, "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "OLD_REPLY"}]}}),
                        json.dumps({"type": "user", "timestamp": "2026-12-08T02:00:00Z", "sessionId": target_sid, "message": {"role": "user", "content": "new round prompt"}}),
                    ]) + "\n",
                    encoding="utf-8",
                )
                tracker = loopctl._WatchTarget(
                    repo=repo,
                    workdir=repo,
                    harness="claude",
                    sid=target_sid,
                    bg_id="",
                    tracked_pid=0,
                    effective_since=loopctl.parse_iso_epoch("2026-12-08T01:59:55Z"),
                    job_meta={"job_id": "cc-resume-1"},
                    settle_sec=0.0,
                    stall_timeout=600,
                )
                self.assertIsNone(tracker.poll_once())
            finally:
                loopctl.CLAUDE_PROJECTS_ROOT = old_root

    def test_cross_run_writer_lock_signoff_hard_gates_and_abort_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "repo"
            self._init_git_repo(repo)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            (fake_bin / "codex").write_text(
                f"#!{sys.executable}\nimport time\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            (fake_bin / "codex").chmod(0o755)
            env = dict(os.environ, HOME=str(fake_home), PATH=f"{fake_bin}:{os.environ.get('PATH', '')}", HARNESS_LOOP_NO_TMUX="1")

            r1 = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "run-a", "--run-id", "run-a", "--json"],
                    env=env, text=True,
                )
            )
            # Duplicate init with same --run-id MUST fail
            dup = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "run-a", "--run-id", "run-a", "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(dup.returncode, 0)

            d1 = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--run-id", "run-a", "--from", "agy", "--to", "codex",
                        "--no-tmux", "--prompt", "long job", "--json",
                    ],
                    env=env, text=True,
                )
            )
            worker_pid = int(d1["job"]["pid"])
            self.assertTrue(loopctl.is_pid_alive(worker_pid))

            # Second run targeting SAME repo workdir MUST hit cross-run active_writer_conflict
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "run-b", "--run-id", "run-b", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            d2 = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                    "--repo", str(repo), "--run-id", "run-b", "--from", "agy", "--to", "codex",
                    "--no-tmux", "--prompt", "competing job", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(d2.returncode, 2)
            self.assertEqual(json.loads(d2.stdout)["reason"], "active_writer_conflict")

            # record --phase DONE bypass MUST be rejected
            bypass = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "record",
                    "--repo", str(repo), "--run-id", "run-b", "--role", "agy",
                    "--event", "audit_summary", "--phase", "DONE", "--summary", "cheat", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(bypass.returncode, 0)

            # record --event abort on run-a MUST actually stop the running worker process!
            abt = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "record",
                    "--repo", str(repo), "--run-id", "run-a", "--role", "user",
                    "--event", "abort", "--summary", "cancel run-a", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(abt.returncode, 0, abt.stdout + abt.stderr)
            self.assertFalse(loopctl.is_pid_alive(worker_pid))

            # Verify LATEST.md still points to run-b (older run-a update must NOT clobber LATEST.md)
            latest_md = (repo / ".agent-loop" / "LATEST.md").read_text(encoding="utf-8")
            self.assertIn("run-b", latest_md)
            self.assertNotIn("run-a", latest_md.splitlines()[2])

            # Cross-worktree same-label completion MUST NOT supersede failed job in wt1; STOPPED blocks signoff
            run_b_dir = repo / ".agent-loop" / "run-b"
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "run-b", "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "ok", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            m_b = loopctl.load_manifest(run_b_dir)
            m_b["jobs"] = [
                {"job_id": "j-fail-wt1", "mode": "write", "workdir": str(root / "wt1"), "label": "shared", "status": "PROCESS_EXITED_FAILED"},
                {"job_id": "j-ok-wt2", "mode": "write", "workdir": str(root / "wt2"), "label": "shared", "status": "COMPLETED"},
            ]
            loopctl.save_manifest(run_b_dir, m_b)
            s_blk = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "run-b", "--role", "agy", "--event", "signoff", "--skip-ux", "--summary", "try", "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(s_blk.returncode, 2)
            self.assertIn("j-fail-wt1(PROCESS_EXITED_FAILED)", json.loads(s_blk.stdout)["details"]["unresolved_failed_jobs"])

            # Verify append_event redacts secrets
            loopctl.append_event(
                repo, run_b_dir, role="agy", event="audit_summary",
                summary="key sk-secret1234567890", body="Bearer tokenabcdefghij12345",
            )
            ev_text = (run_b_dir / "events.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("sk-secret1234567890", ev_text)
            self.assertNotIn("tokenabcdefghij12345", ev_text)

    def test_audit_commits_rejects_corrupt_string_failed_and_missing_gui(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            base = self._init_git_repo(repo)
            (repo / "backend").mkdir()
            (repo / "backend" / "api.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: M1 backend"], cwd=repo, check=True)

            (repo / "frontend" / "src").mkdir(parents=True)
            (repo / "frontend" / "src" / "App.tsx").write_text("export {};\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: M1 frontend"], cwd=repo, check=True)

            # Corrupt JSON + string "7" failed count MUST fail
            (repo / "e2e" / "reports").mkdir(parents=True)
            (repo / "e2e" / "reports" / "cli-check.json").write_text(json.dumps({"passed": 1, "failed": "7"}), encoding="utf-8")
            (repo / "e2e" / "reports" / "smoke-ui.json").write_text("{broken json", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "test: bad reports"], cwd=repo, check=True)

            rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(repo), "--base", base, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(rep.returncode, 1)
            data = json.loads(rep.stdout)
            chk = next(c for c in data["checks"] if c["name"] == "reports_zero_failed_and_fresh")
            self.assertFalse(chk["passed"])
            self.assertTrue(chk["failed_reports"])
            self.assertTrue(chk["invalid_reports"])

            # Untagged commits MUST NOT bypass order check when a milestone-tagged commit exists
            repo2 = Path(td) / "repo2"
            base2 = self._init_git_repo(repo2)
            (repo2 / "backend").mkdir()
            (repo2 / "backend" / "m1.py").write_text("1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo2, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: M1 backend"], cwd=repo2, check=True)
            (repo2 / "frontend" / "src").mkdir(parents=True)
            (repo2 / "frontend" / "src" / "U.tsx").write_text("1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo2, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: untagged ui before api"], cwd=repo2, check=True)
            (repo2 / "backend" / "u.py").write_text("2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo2, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: untagged api late"], cwd=repo2, check=True)

            rep2 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(repo2), "--base", base2, "--stage", "cui", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(rep2.returncode, 1)
            cui2 = next(c for c in json.loads(rep2.stdout)["checks"] if c["name"] == "cui_first_discipline")
            self.assertIn("[untagged]", cui2["order_detail"])

    def test_run_job_signal_escalation_missing_bin_and_pgid_group_stop(self) -> None:
        """Real subprocess tests: SIGTERM-ignoring child with open stdout, missing binary exit_file, PGID orphan stop, PGID mismatch."""
        import signal
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Child ignores SIGTERM and holds stdout open -> _run-job MUST escalate to SIGKILL on deadline!
            spec1 = root / "sigign.spec.json"
            pid1 = root / "sigign.pid.json"
            exit1 = root / "sigign.exit.json"
            log1 = root / "sigign.jsonl"
            spec1.write_text(
                json.dumps(
                    {
                        "job_id": "j-sigign",
                        "harness": "codex",
                        "workdir": str(root),
                        "argv": [
                            sys.executable,
                            "-c",
                            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)",
                        ],
                        "stdout_jsonl": str(log1),
                        "pid_file": str(pid1),
                        "exit_file": str(exit1),
                        "quiet_console": True,
                    }
                ),
                encoding="utf-8",
            )
            env_fast = dict(os.environ, HARNESS_LOOP_KILL_GRACE_SEC="0.4")
            wrapper = subprocess.Popen(
                [sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec1)],
                cwd=root,
                env=env_fast,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and not (pid1.exists() and log1.exists() and "ready" in log1.read_text(encoding="utf-8", errors="replace")):
                    time.sleep(0.05)
                self.assertTrue(pid1.exists())
                self.assertIn("ready", log1.read_text(encoding="utf-8", errors="replace"))
                pmeta = json.loads(pid1.read_text(encoding="utf-8"))
                child_pid = int(pmeta["child_pid"])
                t0 = time.monotonic()
                wrapper.send_signal(signal.SIGTERM)
                wrapper.wait(timeout=4.0)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 3.0)
                self.assertTrue(exit1.exists())
                ex_data = json.loads(exit1.read_text(encoding="utf-8"))
                self.assertTrue(ex_data.get("killed_hard"))
                self.assertEqual(loopctl._probe_process_group_state(child_pid, child_pid)[0], "STOPPED")
            finally:
                if wrapper.poll() is None:
                    wrapper.kill()
                    wrapper.wait(timeout=3.0)

            # 2. Missing executable -> deterministic exit_file with exit_code=127 and error
            spec2 = root / "missing.spec.json"
            exit2 = root / "missing.exit.json"
            spec2.write_text(
                json.dumps(
                    {
                        "job_id": "j-missing",
                        "harness": "codex",
                        "workdir": str(root),
                        "argv": [str(root / "definitely-does-not-exist-bin")],
                        "stdout_jsonl": str(root / "missing.jsonl"),
                        "pid_file": str(root / "missing.pid.json"),
                        "exit_file": str(exit2),
                        "quiet_console": True,
                    }
                ),
                encoding="utf-8",
            )
            miss_proc = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec2)],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(miss_proc.returncode, 127)
            self.assertTrue(exit2.exists())
            ex2 = json.loads(exit2.read_text(encoding="utf-8"))
            self.assertEqual(ex2["exit_code"], 127)
            self.assertIn("FileNotFoundError", ex2.get("error", ""))

            # 3. Group leader exits while descendant stays alive in PGID -> _stop_job_worker_checked kills descendant!
            orphan_p = subprocess.Popen(["sh", "-c", "sleep 30 & exit 0"], start_new_session=True)
            orphan_pgid = os.getpgid(orphan_p.pid)
            orphan_p.wait(timeout=3.0)
            self.assertEqual(loopctl._probe_process_group_state(orphan_p.pid, orphan_pgid)[0], "ALIVE")
            ok_s, _, err_s = loopctl._stop_job_worker_checked(
                {"pid": orphan_p.pid, "child_pgid": orphan_pgid}, "codex", root, ""
            )
            self.assertTrue(ok_s, err_s)
            self.assertEqual(loopctl._probe_process_group_state(orphan_p.pid, orphan_pgid)[0], "STOPPED")

            # 4. PGID mismatch refuses to silently succeed
            other_p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            try:
                fake_pgid = other_p.pid + 999999
                ok_mm, _, err_mm = loopctl._stop_job_worker_checked(
                    {"pid": other_p.pid, "child_pgid": fake_pgid}, "codex", root, ""
                )
                self.assertFalse(ok_mm)
                self.assertIn("expected pgid=", err_mm.lower())
            finally:
                other_p.terminate()
                other_p.wait(timeout=3.0)

    def test_atomic_dispatch_vs_abort_rework_cap_and_cross_worktree_claim(self) -> None:
        """Barrier-tested rework cap, dispatch-vs-abort race, terminal phase guard, unified worktree lock, and conservative Claude claim."""
        import threading
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            self._init_git_repo(repo)
            wt = root / "wt-a"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/a", str(wt)], cwd=repo, check=True)
            try:
                init_out = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "atomic", "--max-rounds", "1", "--json"],
                        text=True,
                    )
                )
                run_dir = Path(init_out["run_dir"])

                # 1. Parallel rework calls racing on max_rounds=1: strictly ONE succeeds!
                barrier = threading.Barrier(2)
                results: list[bool] = []

                def _worker(tag: str) -> None:
                    barrier.wait()
                    ok, _, _, _ = loopctl._reserve_dispatch_slot(
                        repo, run_dir, job_id=f"j-rw-{tag}", harness="codex", workdir=wt, branch="feat/a",
                        spawn_token=f"tok-{tag}", from_role="agy", is_rework=True, force=False,
                    )
                    results.append(ok)

                t1 = threading.Thread(target=_worker, args=("1",))
                t2 = threading.Thread(target=_worker, args=("2",))
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
                self.assertEqual(sorted(results), [False, True])

                # 2. Dispatch-vs-abort race (R2 #1): while launcher_pid is ALIVE and has not ACKed cancel,
                #    `abort` MUST write cancel_requested=True, fail with ABORT_FAILED (rc=1), and KEEP writer claim!
                init2 = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "race-abort", "--run-id", "run-race", "--json"],
                        text=True,
                    )
                )
                rd2 = Path(init2["run_dir"])
                ok_cl_s, _, tok_s = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="run-race", job_id="j-starting", harness="codex",
                )
                self.assertTrue(ok_cl_s)
                ok_r, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, rd2, job_id="j-starting", harness="codex", workdir=repo, branch="main",
                    spawn_token=tok_s, from_role="agy", is_rework=False, force=False,
                )
                self.assertTrue(ok_r)
                abt_live = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "run-race", "--role", "user", "--event", "abort", "--summary", "cancel", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(abt_live.returncode, 1, abt_live.stdout + abt_live.stderr)
                self.assertEqual(json.loads(abt_live.stdout)["reason"], "abort_stop_failed")
                # Claim MUST remain held while launcher has not ACKed cancel!
                self.assertTrue(loopctl._writer_claim_path(repo, repo).exists())
                self.assertTrue(loopctl._is_dispatch_slot_cancelled(rd2, job_id="j-starting", spawn_token=tok_s))
                committed, _ = loopctl._commit_started_job(
                    repo, rd2, {"job_id": "j-starting", "status": "RUNNING", "mode": "write", "workdir": str(repo)},
                    harness="codex", spawn_token=tok_s,
                )
                self.assertFalse(committed)
                # Job persisted as STOPPING (never prematurely STOPPED!) until launcher stops & finalizes
                self.assertEqual(loopctl.load_manifest(rd2)["jobs"][0]["status"], "STOPPING")
                loopctl._cancel_reserved_dispatch_slot(repo, rd2, job_id="j-starting", spawn_token=tok_s, final_status="STOPPED")
                loopctl._release_workdir_writer_claim(repo, repo, job_id="j-starting", spawn_token=tok_s)
                # Re-running abort once launcher acknowledged & stopped transitions cleanly to ABORTED
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "run-race", "--role", "user", "--event", "abort", "--summary", "cancel2", "--json"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                # Late append_event after ABORTED MUST NOT regress phase!
                loopctl.append_event(repo, rd2, role="codex", event="delivery", summary="late", body="late", phase="POST_VERIFIER")
                self.assertEqual(loopctl.load_manifest(rd2)["phase"], "ABORTED")

                # 3. Unified lock namespace: claim acquired via --repo repo for workdir wt blocks --repo wt for workdir wt!
                self.assertEqual(loopctl._writer_claim_path(repo, wt), loopctl._writer_claim_path(wt, wt))
                ok_c1, _, tok1 = loopctl._acquire_workdir_writer_claim(
                    repo, wt, run_id="run-race", job_id="j-wt-1", harness="codex",
                )
                self.assertTrue(ok_c1)
                ok_c2, conf2, _ = loopctl._acquire_workdir_writer_claim(
                    wt, wt, run_id="run-other", job_id="j-wt-2", harness="codex",
                )
                self.assertFalse(ok_c2)
                self.assertTrue(conf2)
                loopctl._release_workdir_writer_claim(repo, wt, job_id="j-wt-1", spawn_token=tok1)

                # 4. Dead-launcher Claude STARTING claim with failing `claude agents` MUST NOT be reclaimed!
                claim_p = loopctl._writer_claim_path(repo, wt)
                claim_p.parent.mkdir(parents=True, exist_ok=True)
                claim_p.write_text(
                    json.dumps({
                        "run_id": "run-old", "job_id": "j-cc-start", "harness": "claude", "backend": "claude_bg",
                        "workdir": str(wt.resolve()), "state": "STARTING", "owner_pid": 999998, "pid": 0, "pgid": 0,
                        "bg_id": "", "session_id": "", "spawn_token": "oldtok",
                    }),
                    encoding="utf-8",
                )
                ok_reclaim, conf_reclaim, _ = loopctl._acquire_workdir_writer_claim(
                    repo, wt, run_id="run-new", job_id="j-new", harness="codex",
                    claude_agents_checked=(False, [], "claude agents timeout"),
                )
                self.assertFalse(ok_reclaim)
                self.assertEqual(conf_reclaim[0].get("liveness"), "UNKNOWN")
            finally:
                subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, check=False)

    def test_strict_explicit_session_isolation_codex(self) -> None:
        """Explicit missing Codex session_id MUST NOT fall back to another thread's rollout or last_msg_file."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            self._init_git_repo(repo)
            sess_root = root / "codex_sessions"
            sess_root.mkdir()
            roll_b = sess_root / "rollout-2026-12-09-sid-B.jsonl"
            roll_b.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "sid-B-other", "cwd": str(repo.resolve())}}) + "\n"
                + json.dumps({"type": "event_msg", "timestamp": "2026-12-09T01:00:00Z", "payload": {"type": "task_complete", "last_agent_message": "B done"}}) + "\n",
                encoding="utf-8",
            )
            orig_root = loopctl.CODEX_SESSIONS_ROOT
            loopctl.CODEX_SESSIONS_ROOT = sess_root
            try:
                sid_out, path_out, _ = loopctl._discover_fresh_log("codex", repo, "sid-missing-A", time.time() - 60.0)
                self.assertEqual(sid_out, "sid-missing-A")
                self.assertIsNone(path_out)
            finally:
                loopctl.CODEX_SESSIONS_ROOT = orig_root

    def test_audit_commits_nan_missing_dir_merge_stale_and_forbidden_merge(self) -> None:
        """Audit rejects missing e2e/reports on frontend changes, NaN/neg/zero counts, merge-spoofed stale reports, and merge forbidden paths."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Frontend change with NO e2e/reports dir -> MUST fail full audit
            r1 = root / "no-reports"
            b1 = self._init_git_repo(r1)
            (r1 / "backend").mkdir()
            (r1 / "backend" / "a.py").write_text("1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r1, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: backend"], cwd=r1, check=True)
            (r1 / "frontend" / "src").mkdir(parents=True)
            (r1 / "frontend" / "src" / "App.tsx").write_text("export {};\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r1, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: frontend"], cwd=r1, check=True)
            p1 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r1), "--base", b1, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 1)
            rep1 = next(c for c in json.loads(p1.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
            self.assertTrue(rep1["missing_frontend_report"])

            # 2. NaN / negative / zero-executed / timestamp=0 reports -> MUST fail invalid_reports
            (r1 / "e2e" / "reports").mkdir(parents=True)
            (r1 / "e2e" / "reports" / "smoke-nan.json").write_text(json.dumps({"passed": 5, "failed": "NaN"}), encoding="utf-8")
            (r1 / "e2e" / "reports" / "smoke-neg.json").write_text(json.dumps({"passed": 5, "failed": -1}), encoding="utf-8")
            (r1 / "e2e" / "reports" / "smoke-zero.json").write_text(json.dumps({"passed": 0, "failed": 0}), encoding="utf-8")
            (r1 / "e2e" / "reports" / "smoke-ts0.json").write_text(json.dumps({"passed": 5, "failed": 0, "timestamp": 0}), encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r1, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "test: bogus reports"], cwd=r1, check=True)
            p2 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r1), "--base", b1, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 1)
            rep2 = next(c for c in json.loads(p2.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
            self.assertEqual(len(rep2["invalid_reports"]), 4)

            # 3. Merge-spoofed stale report + merge-introduced forbidden path
            r2 = root / "merge-stale"
            r2.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=r2, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r2, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=r2, check=True)

            def _c(msg: str, ts: int) -> None:
                e = dict(os.environ, GIT_AUTHOR_DATE=f"{ts} +0000", GIT_COMMITTER_DATE=f"{ts} +0000")
                subprocess.run(["git", "add", "."], cwd=r2, check=True)
                subprocess.run(["git", "commit", "-q", "-m", msg], cwd=r2, env=e, check=True)

            (r2 / "README.md").write_text("init\n", encoding="utf-8")
            _c("chore: base", 1700000000)
            b2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r2, text=True).strip()
            subprocess.run(["git", "checkout", "-q", "-b", "old-rep"], cwd=r2, check=True)
            (r2 / "e2e" / "reports").mkdir(parents=True)
            (r2 / "e2e" / "reports" / "smoke-ui.json").write_text(json.dumps({"passed": 5, "failed": 0}), encoding="utf-8")
            _c("test: old gui report", 1700000100)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=r2, check=True)
            (r2 / "backend").mkdir()
            (r2 / "backend" / "api.py").write_text("1\n", encoding="utf-8")
            _c("feat: backend", 1700000150)
            (r2 / "frontend" / "src").mkdir(parents=True)
            (r2 / "frontend" / "src" / "App.tsx").write_text("export {};\n", encoding="utf-8")
            _c("feat: frontend", 1700000200)
            e_merge = dict(os.environ, GIT_AUTHOR_DATE="1700000300 +0000", GIT_COMMITTER_DATE="1700000300 +0000")
            subprocess.run(["git", "merge", "--no-ff", "--no-commit", "old-rep"], cwd=r2, env=e_merge, check=True)
            (r2 / "backend" / "data").mkdir(parents=True)
            (r2 / "backend" / "data" / "leak.db").write_text("x\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r2, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "merge old-rep"], cwd=r2, env=e_merge, check=True)

            p3 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r2), "--base", b2, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p3.returncode, 1)
            d3 = json.loads(p3.stdout)
            rep3 = next(c for c in d3["checks"] if c["name"] == "reports_zero_failed_and_fresh")
            forb3 = next(c for c in d3["checks"] if c["name"] == "forbidden_paths_untouched")
            self.assertTrue(rep3["stale_reports"])
            self.assertIn("backend/data/leak.db", forb3["hits"])

    def test_signoff_rejects_spoofed_pass_post_delivery_wt_commit_and_missing_base_audit(self) -> None:
        """Signoff blocks non-verifier PASS, post-delivery worktree commits, dirty worktrees, deleted worktrees without SHA, and explicit audit with missing base."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            self._init_git_repo(repo)
            wt = root / "wt-s"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/s", str(wt)], cwd=repo, check=True)
            try:
                init_out = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "sig-hard", "--json"],
                        text=True,
                    )
                )
                run_dir = Path(init_out["run_dir"])
                # 1. Spoofing --verdict PASS via non-verifier_audit event MUST fail!
                spoof = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "codex", "--event", "delivery", "--verdict", "PASS", "--summary", "fake", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(spoof.returncode, 0)

                # 2. Worktree delivers commit C1 (merged into main), then gets a NEW unmerged commit C2 -> signoff MUST reject!
                (wt / "c1.txt").write_text("c1\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=wt, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: c1"], cwd=wt, check=True)
                c1_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt, text=True).strip()
                subprocess.run(["git", "merge", "--ff-only", "feat/s"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

                m = loopctl.load_manifest(run_dir)
                m["jobs"] = [{"job_id": "j-wt", "mode": "write", "harness": "codex", "workdir": str(wt.resolve()), "status": "COMPLETED", "delivery_commit_full": c1_sha}]
                loopctl.save_manifest(run_dir, m)
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "ok", "--json"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                # Append unmerged C2 in worktree!
                (wt / "c2.txt").write_text("c2\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=wt, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: c2 unmerged"], cwd=wt, check=True)
                blk_c2 = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--skip-ux", "--summary", "done", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(blk_c2.returncode, 2)
                self.assertTrue(json.loads(blk_c2.stdout)["details"]["unmerged_worktrees"])

                # 3. Explicit --audit-stage full when base_commit is missing MUST fail instead of silently skipping!
                m2 = loopctl.load_manifest(run_dir)
                m2["base_commit"] = ""
                m2["base_commit_full"] = ""
                m2["jobs"] = []
                loopctl.save_manifest(run_dir, m2)
                blk_base = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--skip-ux", "--audit-stage", "full", "--summary", "done", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(blk_base.returncode, 2)
                self.assertFalse(json.loads(blk_base.stdout)["details"]["audit_result"]["ok"])
            finally:
                subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, check=False)

    def test_r2_starting_pidfile_recovery_version_cas_nongit_lock_and_monotonic_sync(self) -> None:
        """R2 #1 & #2: dead launcher with live pid_file wrapper, claim version CAS, non-git cross-repo lock, unindexed Claude RUNNING claim, and monotonic sync."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            nongit_wd = root / "shared-nongit-workdir"
            for d in (repo_a, repo_b, nongit_wd):
                d.mkdir()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(root / "rt_global")
            bg_proc = None
            try:
                # 1. Two distinct repos targeting the SAME non-git workdir MUST share the exact same claim path!
                self.assertEqual(
                    loopctl._writer_claim_path(repo_a, nongit_wd),
                    loopctl._writer_claim_path(repo_b, nongit_wd),
                )
                ok_a, _, tok_a = loopctl._acquire_workdir_writer_claim(
                    repo_a, nongit_wd, run_id="r-a", job_id="j-a", harness="codex",
                )
                self.assertTrue(ok_a)
                ok_b, conf_b, _ = loopctl._acquire_workdir_writer_claim(
                    repo_b, nongit_wd, run_id="r-b", job_id="j-b", harness="codex",
                )
                self.assertFalse(ok_b)
                self.assertTrue(conf_b)
                loopctl._release_workdir_writer_claim(repo_a, nongit_wd, job_id="j-a", spawn_token=tok_a)

                # 2. Dead launcher in STARTING + pre-published pid_file pointing to LIVE worker -> MUST block reclaim!
                bg_proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True,
                )
                pf_path = root / "late.pid.json"
                pf_path.write_text(
                    json.dumps({"child_pid": bg_proc.pid, "child_pgid": bg_proc.pid, "wrapper_pid": 0}),
                    encoding="utf-8",
                )
                claim_p = loopctl._writer_claim_path(repo_a, nongit_wd)
                claim_p.parent.mkdir(parents=True, exist_ok=True)
                claim_p.write_text(
                    json.dumps({
                        "run_id": "r-dead-launcher", "job_id": "j-live-wrap", "harness": "codex", "backend": "wrapper",
                        "workdir": str(nongit_wd.resolve()), "state": "STARTING", "version": 1,
                        "owner_pid": 999999, "pid": 0, "pgid": 0, "pid_file": str(pf_path), "spawn_token": "tok-live",
                    }),
                    encoding="utf-8",
                )
                ok_steal, conf_steal, _ = loopctl._acquire_workdir_writer_claim(
                    repo_b, nongit_wd, run_id="r-steal", job_id="j-steal", harness="codex",
                )
                self.assertFalse(ok_steal)
                self.assertEqual(conf_steal[0].get("liveness"), "ALIVE")

                # 3. Same-token STARTING -> RUNNING update during probe invalidates stale CAS!
                claim_p.write_text(
                    json.dumps({
                        "run_id": "r-cas", "job_id": "j-cas", "harness": "codex", "backend": "wrapper",
                        "workdir": str(nongit_wd.resolve()), "state": "STARTING", "version": 1,
                        "owner_pid": 999999, "pid": 0, "pgid": 0, "spawn_token": "same-tok",
                    }),
                    encoding="utf-8",
                )
                orig_probe = loopctl._probe_writer_claim_state
                promoted_once = [False]

                def _promote_during_probe(c: dict, **kw):
                    if not promoted_once[0]:
                        promoted_once[0] = True
                        loopctl._update_workdir_writer_claim(
                            repo_a, nongit_wd, job_id="j-cas", spawn_token="same-tok",
                            state="RUNNING", pid=bg_proc.pid, pgid=bg_proc.pid,
                        )
                    return orig_probe(c, **kw)

                loopctl._probe_writer_claim_state = _promote_during_probe
                try:
                    ok_cas, conf_cas, _ = loopctl._acquire_workdir_writer_claim(
                        repo_b, nongit_wd, run_id="r-cas2", job_id="j-cas2", harness="codex",
                    )
                    self.assertFalse(ok_cas)
                    self.assertTrue(conf_cas)
                finally:
                    loopctl._probe_writer_claim_state = orig_probe

                # 4. RUNNING Claude claim missing bg_id & session_id MUST NOT be assumed STOPPED!
                st_u, _ = loopctl._probe_writer_claim_state(
                    {"harness": "claude", "backend": "claude_bg", "state": "RUNNING", "workdir": str(nongit_wd), "bg_id": "", "session_id": ""},
                    claude_agents_checked=(False, [], "cli timeout"),
                )
                self.assertEqual(st_u, "UNKNOWN")
                st_a, _ = loopctl._probe_writer_claim_state(
                    {"harness": "claude", "backend": "claude_bg", "state": "RUNNING", "workdir": str(nongit_wd), "bg_id": "", "session_id": ""},
                    claude_agents_checked=(True, [{"id": "abcd1234", "status": "busy", "state": "running"}], ""),
                )
                self.assertEqual(st_a, "ALIVE")

                # 5. Late sync result via _record_job_in_manifest MUST NOT overwrite STOPPED!
                self._init_git_repo(repo_a)
                init_a = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo_a), "--slug", "mono", "--json"],
                        text=True,
                    )
                )
                rd_a = Path(init_a["run_dir"])
                m = loopctl.load_manifest(rd_a)
                m["jobs"] = [{"job_id": "j-sync-late", "harness": "codex", "mode": "write", "workdir": str(repo_a), "status": "STOPPED"}]
                loopctl.save_manifest(rd_a, m)
                loopctl._record_job_in_manifest(
                    repo_a, rd_a,
                    {"job_id": "j-sync-late", "harness": "codex", "mode": "write", "workdir": str(repo_a), "status": "COMPLETED"},
                    harness="codex",
                )
                self.assertEqual(loopctl.load_manifest(rd_a)["jobs"][0]["status"], "STOPPED")
            finally:
                if bg_proc is not None and bg_proc.poll() is None:
                    try:
                        os.killpg(bg_proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    bg_proc.wait(timeout=3)
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt

    def test_r2_supervisor_lingering_descendant_setup_failure_and_cancel_zero_exit(self) -> None:
        """R2 #3: leader exits 0 with detached-fd grandchild, on_spawn failure, and SIGTERM-caught exit 0 MUST NOT report clean COMPLETED."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Leader spawns grandchild that closes stdout/stderr and sleeps, then leader exits 0:
            #    supervisor MUST terminate remaining group member so NO live descendant survives!
            gc_pid_file = root / "gc.pid"
            exit_f1 = root / "e1.json"
            leader_code = (
                "import subprocess, sys, pathlib\n"
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                f"pathlib.Path({str(gc_pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
                "sys.exit(0)\n"
            )
            res1 = loopctl._run_supervised_process(
                [sys.executable, "-c", leader_code],
                workdir=root,
                env=dict(os.environ),
                exit_file=exit_f1,
                quiet_console=True,
                grace_sec=0.4,
            )
            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            self.assertTrue(res1["group_stopped"])
            self.assertFalse(loopctl._pid_exists_syscall(gc_pid), "Grandchild MUST be cleaned up before supervisor returns!")

            # 2. If group cannot be confirmed stopped, supervisor MUST mark SUPERVISION_FAILED & rc != 0!
            orig_pg = loopctl._probe_process_group_state
            loopctl._probe_process_group_state = lambda pid, pgid: ("ALIVE", "mock stubborn member")
            try:
                exit_f2 = root / "e2.json"
                res2 = loopctl._run_supervised_process(
                    [sys.executable, "-c", "import sys; sys.exit(0)"],
                    workdir=root,
                    env=dict(os.environ),
                    exit_file=exit_f2,
                    quiet_console=True,
                    grace_sec=0.2,
                )
                self.assertFalse(res2["group_stopped"])
                self.assertEqual(res2["outcome"], "SUPERVISION_FAILED")
                self.assertNotEqual(res2["exit_code"], 0)
                self.assertFalse(loopctl._exit_data_is_clean_completed(json.loads(exit_f2.read_text(encoding="utf-8"))))
            finally:
                loopctl._probe_process_group_state = orig_pg

            # 3. on_spawn failure MUST abort child and return SUPERVISION_FAILED (never rc=0)!
            exit_f3 = root / "e3.json"
            res3 = loopctl._run_supervised_process(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                workdir=root,
                env=dict(os.environ),
                exit_file=exit_f3,
                quiet_console=True,
                grace_sec=0.3,
                on_spawn=lambda cpid, cpgid: (_ for _ in ()).throw(RuntimeError("injected on_spawn failure")),
            )
            self.assertEqual(res3["outcome"], "SUPERVISION_FAILED")
            self.assertNotEqual(res3["exit_code"], 0)
            self.assertFalse(loopctl._exit_data_is_clean_completed(json.loads(exit_f3.read_text(encoding="utf-8"))))

            # 4. Child catches SIGTERM and exits 0 -> supervisor MUST report CANCELLED & non-zero exit_code!
            exit_f4 = root / "e4.json"
            out_f4 = root / "e4.jsonl"
            spec_f4 = root / "e4.spec.json"
            spec_f4.write_text(
                json.dumps({
                    "job_id": "j-cancel0",
                    "harness": "codex",
                    "workdir": str(root),
                    "argv": [
                        sys.executable, "-c",
                        "import signal, sys, time\n"
                        "signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))\n"
                        "print('ready', flush=True)\n"
                        "time.sleep(20)\n",
                    ],
                    "quiet_console": True,
                    "stdout_jsonl": str(out_f4),
                    "exit_file": str(exit_f4),
                }),
                encoding="utf-8",
            )
            run_p4 = subprocess.Popen(
                [sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec_f4)],
                env=dict(os.environ, HARNESS_LOOP_KILL_GRACE_SEC="0.5"),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            dl4 = time.monotonic() + 5.0
            while time.monotonic() < dl4:
                if out_f4.exists() and "ready" in out_f4.read_text(encoding="utf-8", errors="replace"):
                    break
                time.sleep(0.05)
            run_p4.send_signal(signal.SIGTERM)
            rc4 = run_p4.wait(timeout=5)
            self.assertNotEqual(rc4, 0)
            ex4 = json.loads(exit_f4.read_text(encoding="utf-8"))
            self.assertEqual(ex4["outcome"], "CANCELLED")
            self.assertNotEqual(ex4["exit_code"], 0)
            self.assertFalse(loopctl._exit_data_is_clean_completed(ex4))

    def test_r2_explicit_claude_bg_id_isolation_and_watch_selector_conflict(self) -> None:
        """R2 #6: missing explicit Claude bg_id MUST NOT fall back to session B; watch --job-id rejects conflicting --session-id."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            self._init_git_repo(repo)
            fake_home = root / "home"
            fake_home.mkdir()
            orig_proj_root = loopctl.CLAUDE_PROJECTS_ROOT
            loopctl.CLAUDE_PROJECTS_ROOT = fake_home / ".claude" / "projects"
            try:
                proj_dir = loopctl.encode_claude_project_dir(repo)
                proj_dir.mkdir(parents=True, exist_ok=True)
                sess_b = proj_dir / "session-b-other.jsonl"
                sess_b.write_text(
                    json.dumps({"sessionId": "session-b-other", "type": "assistant", "timestamp": "2026-12-09T01:00:00Z", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "B"}]}}) + "\n",
                    encoding="utf-8",
                )
                orig_q = loopctl.query_claude_agents
                loopctl.query_claude_agents = lambda wd: []
                try:
                    sid_out, path_out, _ = loopctl._discover_fresh_log(
                        "claude", repo, "", time.time() - 60.0, bg_id="missing1",
                    )
                    self.assertEqual(sid_out, "")
                    self.assertIsNone(path_out)
                finally:
                    loopctl.query_claude_agents = orig_q

                # watch --job-id + conflicting --session-id MUST raise ValueError
                ns = argparse.Namespace(harness="", workdir="", session_id="other-sid", pid=0, since_epoch=0, settle_seconds=0.1, stall_timeout=10)
                with self.assertRaises(ValueError):
                    loopctl._build_tracker_from_job(
                        repo, {}, {"job_id": "j1", "harness": "codex", "workdir": str(repo), "session_id": "job-sid"}, ns
                    )
                with self.assertRaises(ValueError):
                    loopctl._build_tracker_from_job(
                        repo, {}, {"job_id": "j2", "harness": "codex", "workdir": str(repo), "session_id": ""}, ns
                    )
            finally:
                loopctl.CLAUDE_PROJECTS_ROOT = orig_proj_root

    def test_r2_audit_commits_merge_code_edit_merge_only_report_and_cross_branch_commit(self) -> None:
        """R2 #10: merge conflict code edit invalidates earlier report; merge-only report rejected; unmerged-branch report commit rejected."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = root / "merge-code"
            r.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=r, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=r, check=True)

            def _c(msg: str, ts: int) -> str:
                e = dict(os.environ, GIT_AUTHOR_DATE=f"{ts} +0000", GIT_COMMITTER_DATE=f"{ts} +0000")
                subprocess.run(["git", "add", "."], cwd=r, check=True)
                subprocess.run(["git", "commit", "-q", "-m", msg], cwd=r, env=e, check=True)
                return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r, text=True).strip()

            (r / "README.md").write_text("init\n", encoding="utf-8")
            base = _c("chore: base", 1700000000)

            # Side branch
            subprocess.run(["git", "checkout", "-q", "-b", "side"], cwd=r, check=True)
            (r / "side.txt").write_text("s\n", encoding="utf-8")
            side_sha = _c("chore: side", 1700000050)

            # Back to main: backend(100) + frontend(100) -> reports(200) -> merge modifies frontend(400)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=r, check=True)
            (r / "backend").mkdir()
            (r / "backend" / "svc.py").write_text("x = 1\n", encoding="utf-8")
            (r / "frontend" / "src").mkdir(parents=True)
            (r / "frontend" / "src" / "App.tsx").write_text("export const a = 1;\n", encoding="utf-8")
            _c("feat: initial code", 1700000100)

            (r / "e2e" / "reports").mkdir(parents=True)
            (r / "e2e" / "reports" / "smoke-cli.json").write_text(json.dumps({"passed": 2, "failed": 0}), encoding="utf-8")
            (r / "e2e" / "reports" / "smoke-ui.json").write_text(json.dumps({"passed": 2, "failed": 0}), encoding="utf-8")
            _c("test: reports at t=200", 1700000200)

            e_m = dict(os.environ, GIT_AUTHOR_DATE="1700000400 +0000", GIT_COMMITTER_DATE="1700000400 +0000")
            subprocess.run(["git", "merge", "--no-ff", "--no-commit", "side"], cwd=r, env=e_m, check=True)
            # Simulate conflict resolution modifying frontend code during merge at t=400!
            (r / "frontend" / "src" / "App.tsx").write_text("export const a = 2;\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "merge side resolving frontend"], cwd=r, env=e_m, check=True)

            p1 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r), "--base", base, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 1, p1.stdout)
            rep1 = next(c for c in json.loads(p1.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
            self.assertTrue(rep1["stale_reports"], rep1)

            # 2. Report pointing to an unmerged side branch commit MUST fail!
            subprocess.run(["git", "checkout", "-q", "-b", "other-unmerged", base], cwd=r, check=True)
            (r / "other.txt").write_text("o\n", encoding="utf-8")
            other_sha = _c("feat: unmerged branch", 1700000500)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=r, check=True)
            (r / "e2e" / "reports" / "smoke-ui.json").write_text(
                json.dumps({"passed": 2, "failed": 0, "timestamp": 1700000600, "commit": other_sha}),
                encoding="utf-8",
            )
            _c("test: fake commit pointer", 1700000600)
            p2 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r), "--base", base, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 1, p2.stdout)
            rep2 = next(c for c in json.loads(p2.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
            self.assertTrue(
                any("report_commit_not_on_audited_head" in str(s.get("reason") or "") for s in rep2["stale_reports"]),
                rep2,
            )

            # 3. Report added ONLY in a merge commit (no embedded timestamp/commit) MUST fail!
            r_mo = root / "merge-only-rep"
            r_mo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=r_mo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_mo, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=r_mo, check=True)
            e0 = dict(os.environ, GIT_AUTHOR_DATE="1700000000 +0000", GIT_COMMITTER_DATE="1700000000 +0000")
            (r_mo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r_mo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=r_mo, env=e0, check=True)
            b_mo = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r_mo, text=True).strip()
            subprocess.run(["git", "checkout", "-q", "-b", "b2"], cwd=r_mo, check=True)
            (r_mo / "b2.txt").write_text("1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r_mo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: b2"], cwd=r_mo, env=e0, check=True)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=r_mo, check=True)
            (r_mo / "frontend" / "src").mkdir(parents=True)
            (r_mo / "frontend" / "src" / "App.tsx").write_text("export {};\n", encoding="utf-8")
            e1 = dict(os.environ, GIT_AUTHOR_DATE="1700000100 +0000", GIT_COMMITTER_DATE="1700000100 +0000")
            subprocess.run(["git", "add", "."], cwd=r_mo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: fe"], cwd=r_mo, env=e1, check=True)
            e2 = dict(os.environ, GIT_AUTHOR_DATE="1700000200 +0000", GIT_COMMITTER_DATE="1700000200 +0000")
            subprocess.run(["git", "merge", "--no-ff", "--no-commit", "b2"], cwd=r_mo, env=e2, check=True)
            (r_mo / "e2e" / "reports").mkdir(parents=True)
            (r_mo / "e2e" / "reports" / "smoke-ui.json").write_text(json.dumps({"passed": 1, "failed": 0}), encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r_mo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "merge adding report"], cwd=r_mo, env=e2, check=True)
            p3 = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r_mo), "--base", b_mo, "--stage", "full", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p3.returncode, 1, p3.stdout)

    def test_r2_signoff_generation_binding_unreadable_head_and_diff_fail(self) -> None:
        """R2 #11: same-HEAD re-dispatch/failover invalidates prior PASS & UX; unreadable HEAD & failed git diff fail closed."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            self._init_git_repo(repo)
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "gen-gate", "--json"],
                    text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])
            # Pass + UX on initial generation
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "old pass", "--json"],
                check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "ux_walkthrough", "--summary", "old ux", "--json"],
                check=True, stdout=subprocess.DEVNULL,
            )
            # Simulate failover on the SAME HEAD (even if verdict remained PASS manually): MUST invalidate both PASS and UX!
            loopctl.append_event(repo, run_dir, role="user", event="failover", summary="switched", body="fo")
            ok_g, blockers_g, det_g = loopctl._evaluate_signoff_gate(
                loopctl.load_manifest(run_dir), loopctl.load_events(run_dir), repo=repo, skip_ux=False,
            )
            self.assertFalse(ok_g)
            self.assertFalse(det_g["has_verifier_pass_event"])
            self.assertFalse(det_g["has_ux_walkthrough"])

            # Re-verify PASS + UX after failover, then test unreadable HEAD -> MUST fail closed!
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "new pass", "--json"],
                check=True, stdout=subprocess.DEVNULL,
            )
            orig_head_full = loopctl.git_head_full
            loopctl.git_head_full = lambda r: ""
            try:
                ok_uh, blockers_uh, _ = loopctl._evaluate_signoff_gate(
                    loopctl.load_manifest(run_dir), loopctl.load_events(run_dir), repo=repo, skip_ux=True,
                )
                self.assertFalse(ok_uh)
                self.assertTrue(any("HEAD" in b for b in blockers_uh), blockers_uh)
                aud_uh = loopctl._run_signoff_audit(repo, loopctl.load_manifest(run_dir), "auto")
                self.assertIsNotNone(aud_uh)
                self.assertFalse(aud_uh["ok"])
            finally:
                loopctl.git_head_full = orig_head_full

            # Failed git diff --name-only in --audit-stage auto MUST fail closed (never silently return None)!
            (repo / "c.txt").write_text("x\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: c"], cwd=repo, check=True)
            orig_run_git = loopctl.run_git

            def _fail_diff(r: Path, argv: list[str], **kw):
                if argv and argv[0] in ("diff", "rev-list"):
                    return 128, "", "fatal: corrupt object"
                return orig_run_git(r, argv, **kw)

            loopctl.run_git = _fail_diff
            try:
                aud_diff = loopctl._run_signoff_audit(repo, loopctl.load_manifest(run_dir), "auto")
                self.assertIsNotNone(aud_diff)
                self.assertFalse(aud_diff["ok"])
            finally:
                loopctl.run_git = orig_run_git

    def test_r2_install_sh_rollback_cleans_newly_created_symlink(self) -> None:
        """Suggestion #3: if a second ln -s fails during install.sh, the first newly-created symlink is rolled back."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            counter_file = root / "ln_count.txt"
            real_ln = shutil.which("ln") or "/bin/ln"
            # Wrap `ln` so the 1st symlink succeeds and the 2nd symlink fails!
            ln_wrap = fake_bin / "ln"
            ln_wrap.write_text(
                f"#!/bin/sh\n"
                f"c=0\n"
                f"[ -f \"{counter_file}\" ] && c=$(cat \"{counter_file}\")\n"
                f"c=$((c + 1))\n"
                f"echo $c > \"{counter_file}\"\n"
                f"if [ \"$c\" -eq 2 ]; then\n"
                f"  echo 'injected second ln failure' >&2\n"
                f"  exit 1\n"
                f"fi\n"
                f"exec \"{real_ln}\" \"$@\"\n",
                encoding="utf-8",
            )
            ln_wrap.chmod(0o755)
            install_script = SCRIPTS_DIR.parent / "install.sh"
            env = dict(os.environ, HOME=str(fake_home), PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
            proc = subprocess.run(["bash", str(install_script)], env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            # First target ~/.claude/skills/harness-loop MUST have been rolled back (not left behind)!
            first_link = fake_home / ".claude" / "skills" / "harness-loop"
            self.assertFalse(first_link.exists() or first_link.is_symlink(), f"Leftover symlink after rollback: {first_link}")

    def test_r3_writers_root_claude_backend_uncertain_launch_blob_provenance_and_signoff_gen(self) -> None:
        """R3 #1, #2, #4, #5, #9, #10: non-git writers outside runtime cleanup tree, explicit backend liveness,
        Lease-Before-Exec & uncertain launch cancel, bound-job rollout isolation, blob-bound report provenance
        + pinned SHA check, delivery/UX HEAD signoff invalidation."""
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt_root = root / "runtimes"
            nongit_wd = root / "nongit-work"
            nongit_wd.mkdir()
            repo = root / "repo"
            self._init_git_repo(repo)

            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_root)
            bg_proc: subprocess.Popen[str] | None = None
            try:
                # 1. R3 #1: Non-git writer claim lives OUTSIDE runtime cleanup tree and survives cleanup --all & --run-id writers!
                bg_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                ok_c1, _, tok_c1 = loopctl._acquire_workdir_writer_claim(
                    nongit_wd, nongit_wd, run_id="r-ng", job_id="j-ng-1", harness="codex", backend="wrapper",
                )
                self.assertTrue(ok_c1)
                loopctl._update_workdir_writer_claim(
                    nongit_wd, nongit_wd, job_id="j-ng-1", spawn_token=tok_c1, state="RUNNING", pid=bg_proc.pid, pgid=bg_proc.pid,
                )
                claim_p = loopctl._writer_claim_path(nongit_wd, nongit_wd)
                self.assertFalse(str(claim_p.resolve()).startswith(str(rt_root.resolve()) + os.sep))
                pf.cleanup_run_runtimes_detailed(run_slug="writers", runtime_root=rt_root)
                pf.cleanup_run_runtimes_detailed(clean_all=True, runtime_root=rt_root)
                self.assertTrue(claim_p.exists(), "Writer claim MUST survive providers cleanup --all and --run-id writers!")
                ok_c2, conf_c2, _ = loopctl._acquire_workdir_writer_claim(
                    nongit_wd, nongit_wd, run_id="r-ng2", job_id="j-ng-2", harness="codex", backend="wrapper",
                )
                self.assertFalse(ok_c2)
                self.assertTrue(conf_c2)
                loopctl._release_workdir_writer_claim(nongit_wd, nongit_wd, job_id="j-ng-1", spawn_token=tok_c1)

                # 2. R3 #2: Async Claude STARTING slot (backend="claude_bg", dead launcher, no bg_id, busy agent)
                #    MUST be classified ALIVE (NOT misclassified as wrapper!), and stop/abort MUST NOT blindly release!
                orig_q_chk = loopctl.query_claude_agents_checked
                loopctl.query_claude_agents_checked = lambda wd: (
                    True, [{"id": "cc998877", "sessionId": "sid-cc-alive", "status": "busy", "state": "running"}], ""
                )
                try:
                    slot_cc = {
                        "job_id": "claude-start-1",
                        "harness": "claude",
                        "backend": "claude_bg",
                        "mode": "write",
                        "workdir": str(repo),
                        "status": "STARTING",
                        "launcher_pid": 99999999,
                        "pid": 0,
                        "bg_id": "",
                        "session_id": "",
                        "pid_file": str(root / "predicted.pid.json"),
                        "exit_file": str(root / "predicted.exit.json"),
                    }
                    lv_cc, _ = loopctl._probe_job_liveness(slot_cc, repo=repo)
                    self.assertEqual(lv_cc, "ALIVE")
                finally:
                    loopctl.query_claude_agents_checked = orig_q_chk

                # 3. R3 #4: Delayed `_run-job` hits Lease-Before-Exec gate when cancel_requested=True and exits 143
                #    WITHOUT executing the target CLI!
                init_out = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r3-gate", "--json"],
                        text=True,
                    )
                )
                rd = Path(init_out["run_dir"])
                ok_res, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, rd, job_id="j-lbe-1", harness="codex", workdir=repo, branch="main",
                    spawn_token="tok-lbe-1", from_role="agy", is_rework=False, force=False, backend="wrapper",
                )
                self.assertTrue(ok_res)
                # Mark slot cancelled BEFORE _run-job starts
                ok_unc, _ = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                    repo, rd, repo, job_id="j-lbe-1", spawn_token="tok-lbe-1", harness="codex", backend="wrapper",
                )
                self.assertTrue(ok_unc)
                side_effect_file = root / "must-not-exist.txt"
                exit_lbe = root / "j-lbe.exit.json"
                spec_lbe = root / "j-lbe.spec.json"
                spec_lbe.write_text(
                    json.dumps({
                        "job_id": "j-lbe-1",
                        "harness": "codex",
                        "workdir": str(repo),
                        "run_dir": str(rd),
                        "spawn_token": "tok-lbe-1",
                        "require_active_slot": True,
                        "argv": [sys.executable, "-c", f"from pathlib import Path; Path({str(side_effect_file)!r}).write_text('RAN')"],
                        "exit_file": str(exit_lbe),
                        "quiet_console": True,
                    }),
                    encoding="utf-8",
                )
                p_lbe = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec_lbe)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_lbe.returncode, 143)
                self.assertFalse(side_effect_file.exists(), "Lease-Before-Exec gate MUST block target CLI execution!")
                self.assertEqual(json.loads(exit_lbe.read_text(encoding="utf-8"))["outcome"], "CANCELLED")

                # 4. R3 #5: Bound Codex job with no sid yet MUST NOT steal another rollout from CODEX_SESSIONS_ROOT!
                fake_codex_sess = root / "codex_sessions"
                fake_codex_sess.mkdir()
                other_rollout = fake_codex_sess / "rollout-2026-12-09T01-00-00-other-sid.jsonl"
                other_rollout.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": "other-sid", "cwd": str(repo.resolve())}}) + "\n",
                    encoding="utf-8",
                )
                orig_cs_root = loopctl.CODEX_SESSIONS_ROOT
                loopctl.CODEX_SESSIONS_ROOT = fake_codex_sess
                try:
                    disc_sid, disc_path, _ = loopctl._discover_fresh_log(
                        "codex", repo, "", time.time() - 60.0,
                        latest_job={"job_id": "j-bound-nosid", "harness": "codex", "workdir": str(repo), "stdout_jsonl": str(root / "empty.jsonl")},
                    )
                    self.assertEqual(disc_sid, "")
                    self.assertIsNone(disc_path)
                finally:
                    loopctl.CODEX_SESSIONS_ROOT = orig_cs_root

                # 5. R3 #9: Merge-rewritten report reusing path of older non-merge report MUST fail blob provenance;
                #    AND moving ref `"commit": "HEAD"` / `"main"` MUST be rejected!
                r_prov = root / "repo-prov"
                r_prov.mkdir()
                subprocess.run(["git", "init", "-b", "main", "-q"], cwd=r_prov, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=r_prov, check=True)
                subprocess.run(["git", "config", "user.email", "t@t"], cwd=r_prov, check=True)

                def _cp(msg: str, ts: int) -> str:
                    e = dict(os.environ, GIT_AUTHOR_DATE=f"{ts} +0000", GIT_COMMITTER_DATE=f"{ts} +0000")
                    subprocess.run(["git", "add", "."], cwd=r_prov, check=True)
                    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=r_prov, env=e, check=True)
                    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r_prov, text=True).strip()

                (r_prov / "README.md").write_text("init\n", encoding="utf-8")
                base_p = _cp("chore: base", 1700000000)
                subprocess.run(["git", "checkout", "-q", "-b", "side"], cwd=r_prov, check=True)
                (r_prov / "side.txt").write_text("s\n", encoding="utf-8")
                _cp("chore: side", 1700000050)
                subprocess.run(["git", "checkout", "-q", "main"], cwd=r_prov, check=True)
                (r_prov / "frontend" / "src").mkdir(parents=True)
                (r_prov / "frontend" / "src" / "App.tsx").write_text("export const v = 1;\n", encoding="utf-8")
                _cp("feat: fe", 1700000100)
                (r_prov / "e2e" / "reports").mkdir(parents=True)
                # Non-merge commit writes a FAIL report at t=200
                (r_prov / "e2e" / "reports" / "smoke-ui.json").write_text(json.dumps({"passed": 0, "failed": 1}), encoding="utf-8")
                _cp("test: initial failing report", 1700000200)
                # Merge commit overwrites the SAME path to PASS without changing code!
                e_m3 = dict(os.environ, GIT_AUTHOR_DATE="1700000300 +0000", GIT_COMMITTER_DATE="1700000300 +0000")
                subprocess.run(["git", "merge", "--no-ff", "--no-commit", "side"], cwd=r_prov, env=e_m3, check=True)
                (r_prov / "e2e" / "reports" / "smoke-ui.json").write_text(json.dumps({"passed": 5, "failed": 0}), encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=r_prov, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "merge forging pass report"], cwd=r_prov, env=e_m3, check=True)

                p_blob = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r_prov), "--base", base_p, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_blob.returncode, 1, p_blob.stdout)
                chk_blob = next(c for c in json.loads(p_blob.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(any("report_blob_created_or_rewritten_in_merge_without_provenance" in str(s.get("reason") or "") for s in chk_blob["stale_reports"]), chk_blob)

                # Moving ref `"commit": "HEAD"` MUST be rejected!
                (r_prov / "e2e" / "reports" / "smoke-ui.json").write_text(
                    json.dumps({"passed": 5, "failed": 0, "timestamp": 1700000400, "commit": "HEAD"}),
                    encoding="utf-8",
                )
                _cp("test: non-pinned HEAD ref", 1700000400)
                p_ref = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r_prov), "--base", base_p, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_ref.returncode, 1, p_ref.stdout)
                chk_ref = next(c for c in json.loads(p_ref.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(any("non_pinned_report_commit_ref" in str(s.get("reason") or "") for s in chk_ref["stale_reports"]), chk_ref)

                # 6. R3 #10: Pre-delivery PASS + UX followed by `delivery` invalidates BOTH; AND `ux_walkthrough`
                #    recorded on an earlier HEAD followed by a new commit invalidates UX!
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "p1", "--json"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "ux_walkthrough", "--summary", "u1", "--json"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                loopctl.append_event(repo, rd, role="codex", event="delivery", summary="late delivery", body="done")
                ok_d, _, det_d = loopctl._evaluate_signoff_gate(loopctl.load_manifest(rd), loopctl.load_events(rd), repo=repo, skip_ux=False)
                self.assertFalse(ok_d)
                self.assertFalse(det_d["has_verifier_pass_event"])
                self.assertFalse(det_d["has_ux_walkthrough"])

                # Record PASS + UX on current HEAD, then create a new commit -> UX MUST become stale!
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "p2", "--json"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "ux_walkthrough", "--summary", "u2", "--json"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                (repo / "after_ux.txt").write_text("new commit after ux\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: commit after ux"], cwd=repo, check=True)
                # Re-verify PASS on new HEAD without re-running ux_walkthrough -> UX still tied to old HEAD!
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "p3", "--json"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                ok_uxh, blockers_uxh, det_uxh = loopctl._evaluate_signoff_gate(
                    loopctl.load_manifest(rd), loopctl.load_events(rd), repo=repo, skip_ux=False,
                )
                self.assertFalse(ok_uxh)
                self.assertTrue(det_uxh["has_verifier_pass_event"])
                self.assertFalse(det_uxh["has_ux_walkthrough"], blockers_uxh)
            finally:
                if bg_proc is not None and bg_proc.poll() is None:
                    try:
                        os.killpg(bg_proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    bg_proc.wait(timeout=3)
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt

    def test_r4_dekker_late_wrapper_claim_gate_and_tmux_wrong_worker_isolation(self) -> None:
        """R4 hardening: late wrapper blocked when writer claim lost, post-spawn TOCTOU kills newly spawned child,
        and uncertain-launch cancel NEVER kills an unrelated same-name tmux window."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            self._init_git_repo(repo)
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r4-dekker", "--json"],
                    text=True,
                )
            )
            rd = Path(init_out["run_dir"])

            # 1. Late wrapper whose writer claim was released/taken by another job MUST exit 143 with ZERO exec!
            ok_r1, _, _, _ = loopctl._reserve_dispatch_slot(
                repo, rd, job_id="j-claim-lost", harness="codex", workdir=repo, branch="main",
                spawn_token="tok-lost", from_role="agy", is_rework=False, force=False, backend="wrapper",
            )
            self.assertTrue(ok_r1)
            # Notice: slot is STILL STARTING in manifest, but writer claim is NOT owned by j-claim-lost!
            side_fx = root / "lost-claim-ran.txt"
            exit_cl = root / "j-claim-lost.exit.json"
            spec_cl = root / "j-claim-lost.spec.json"
            spec_cl.write_text(
                json.dumps({
                    "job_id": "j-claim-lost",
                    "harness": "codex",
                    "mode": "write",
                    "repo": str(repo),
                    "workdir": str(repo),
                    "run_dir": str(rd),
                    "spawn_token": "tok-lost",
                    "require_active_slot": True,
                    "argv": [sys.executable, "-c", f"from pathlib import Path; Path({str(side_fx)!r}).write_text('BAD')"],
                    "exit_file": str(exit_cl),
                    "quiet_console": True,
                }),
                encoding="utf-8",
            )
            p_cl = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec_cl)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_cl.returncode, 143, p_cl.stdout + p_cl.stderr)
            self.assertFalse(side_fx.exists(), "Late wrapper without writer claim MUST NOT execute CLI!")
            self.assertEqual(json.loads(exit_cl.read_text(encoding="utf-8"))["outcome"], "CANCELLED")

            # 2. Post-spawn TOCTOU barrier: slot valid before Popen, revoked during on_spawn -> child group killed!
            ok_c2, _, tok_c2 = loopctl._acquire_workdir_writer_claim(
                repo, repo, run_id=rd.name, job_id="j-toctou", harness="codex", backend="wrapper",
            )
            self.assertTrue(ok_c2)
            ok_r2, _, _, _ = loopctl._reserve_dispatch_slot(
                repo, rd, job_id="j-toctou", harness="codex", workdir=repo, branch="main",
                spawn_token=tok_c2, from_role="agy", is_rework=False, force=False, backend="wrapper",
            )
            self.assertTrue(ok_r2)
            exit_t2 = root / "j-toctou.exit.json"
            pid_t2 = root / "j-toctou.pid.json"
            spec_t2 = root / "j-toctou.spec.json"
            spec_t2.write_text(
                json.dumps({
                    "job_id": "j-toctou",
                    "harness": "codex",
                    "mode": "write",
                    "repo": str(repo),
                    "workdir": str(repo),
                    "run_dir": str(rd),
                    "spawn_token": tok_c2,
                    "require_active_slot": True,
                    "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                    "pid_file": str(pid_t2),
                    "exit_file": str(exit_t2),
                    "quiet_console": True,
                }),
                encoding="utf-8",
            )
            orig_is_canc = loopctl._is_dispatch_slot_cancelled
            calls_t2 = [0]

            def _cancel_on_second_check(*a, **kw):
                calls_t2[0] += 1
                if calls_t2[0] == 1:
                    return False  # Passes pre-exec check
                return True  # Revoked right before on_spawn finishes!

            loopctl._is_dispatch_slot_cancelled = _cancel_on_second_check
            try:
                rc_t2 = loopctl.cmd__run_job(argparse.Namespace(spec=str(spec_t2)))
                self.assertNotEqual(rc_t2, 0)
                ex_t2 = json.loads(exit_t2.read_text(encoding="utf-8"))
                self.assertTrue(ex_t2.get("group_stopped"))
                self.assertFalse(loopctl._exit_data_is_clean_completed(ex_t2))
                c_pid = int(ex_t2.get("child_pid") or 0)
                if c_pid > 0:
                    self.assertFalse(loopctl._pid_exists_syscall(c_pid), "TOCTOU child MUST be killed!")
            finally:
                loopctl._is_dispatch_slot_cancelled = orig_is_canc
                loopctl._release_workdir_writer_claim(repo, repo, job_id="j-toctou", spawn_token=tok_c2)

            # 3. Uncertain-launch cancel MUST match tmux windows strictly by unique `{job_id}.spec.json`,
            #    NEVER killing an unrelated live window that merely shares the same `win_name`!
            if loopctl.tmux_bin():
                sock_name = f"hl-r4-iso-{os.getpid()}-{int(time.time() * 1000) % 100000}"
                sess_name = "hl-r4-iso"
                old_sock = os.environ.get(loopctl.TMUX_SOCKET_ENV)
                os.environ[loopctl.TMUX_SOCKET_ENV] = sock_name
                try:
                    legit_pid_f = root / "legit-job.pid.json"
                    legit_exit_f = root / "legit-job.exit.json"
                    legit_spec = root / "legit-job.spec.json"
                    legit_spec.write_text(
                        json.dumps({
                            "job_id": "legit-job",
                            "harness": "codex",
                            "workdir": str(repo),
                            "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                            "pid_file": str(legit_pid_f),
                            "exit_file": str(legit_exit_f),
                            "quiet_console": True,
                        }),
                        encoding="utf-8",
                    )
                    legit_tmux = loopctl._launch_in_tmux(
                        sess_name, repo, spec_path=legit_spec, win_name="same-label", workdir=repo, pid_file=legit_pid_f,
                    )
                    self.assertGreater(legit_tmux["child_pid"], 0)
                    self.assertTrue(loopctl._pid_exists_syscall(legit_tmux["child_pid"]))

                    # Uncertain launch for DIFFERENT job sharing `win_name="same-label"` (window never opened):
                    ok_u1, err_u1 = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, rd, repo,
                        job_id="lost-ack-never-opened",
                        spawn_token="tok-u1",
                        harness="codex",
                        backend="wrapper",
                        tmux_sess=sess_name,
                        win_name="same-label",
                    )
                    self.assertTrue(ok_u1, err_u1)
                    # Legit window & child MUST remain untouched and alive!
                    self.assertTrue(loopctl._pid_exists_syscall(legit_tmux["child_pid"]), "Unrelated same-name window was wrongly killed!")
                    wins_after_u1 = loopctl._tmux_list_windows(sess_name)
                    self.assertTrue(any(w["window_id"] == legit_tmux["tmux_window_id"] for w in wins_after_u1))

                    # Now actually spawn a second same-name window for `lost-ack-opened` and verify ONLY it gets killed!
                    lost_pid_f = root / "lost-ack-opened.pid.json"
                    lost_exit_f = root / "lost-ack-opened.exit.json"
                    lost_spec = root / "lost-ack-opened.spec.json"
                    lost_spec.write_text(
                        json.dumps({
                            "job_id": "lost-ack-opened",
                            "harness": "codex",
                            "workdir": str(repo),
                            "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                            "pid_file": str(lost_pid_f),
                            "exit_file": str(lost_exit_f),
                            "quiet_console": True,
                        }),
                        encoding="utf-8",
                    )
                    lost_tmux = loopctl._launch_in_tmux(
                        sess_name, repo, spec_path=lost_spec, win_name="same-label", workdir=repo, pid_file=lost_pid_f,
                    )
                    self.assertGreater(lost_tmux["child_pid"], 0)
                    ok_u2, err_u2 = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, rd, repo,
                        job_id="lost-ack-opened",
                        spawn_token="tok-u2",
                        harness="codex",
                        backend="wrapper",
                        tmux_sess=sess_name,
                        win_name="same-label",
                        pid_file=lost_pid_f,
                    )
                    self.assertTrue(ok_u2, err_u2)
                    self.assertFalse(loopctl._pid_exists_syscall(lost_tmux["child_pid"]), "Lost-ACK worker MUST be stopped!")
                    self.assertTrue(loopctl._pid_exists_syscall(legit_tmux["child_pid"]), "Legit same-name worker MUST still be alive!")
                finally:
                    loopctl._tmux_run(["kill-server"])
                    if old_sock is None:
                        os.environ.pop(loopctl.TMUX_SOCKET_ENV, None)
                    else:
                        os.environ[loopctl.TMUX_SOCKET_ENV] = old_sock

    def test_r4_all_12_invariants_writers_claim_stop_audit_and_signoff(self) -> None:
        """R4 #1, #3, #4, #6, #7, #8, #9, #10, #11, #12 + install.sh rollback hardening."""
        import stat
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            nongit_wd = root / "shared-nongit"
            nongit_wd.mkdir()
            repo = root / "repo"
            self._init_git_repo(repo)
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r4-all", "--json"],
                    text=True,
                )
            )
            rd = Path(init_out["run_dir"])

            # #1: Same physical non-git workdir with DIFFERENT HARNESS_LOOP_RUNTIME_DIR MUST share ONE writer lock!
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_home = os.environ.get("HOME")
            sleeper_1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            sleeper_w = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            try:
                os.environ["HOME"] = str(fake_home)
                os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(root / "rt-a")
                ok_a, _, tok_a = loopctl._acquire_workdir_writer_claim(
                    nongit_wd, nongit_wd, run_id="rA", job_id="jA", harness="codex", backend="wrapper",
                )
                self.assertTrue(ok_a)
                loopctl._update_workdir_writer_claim(
                    nongit_wd, nongit_wd, job_id="jA", spawn_token=tok_a, state="RUNNING", pid=sleeper_1.pid, pgid=sleeper_1.pid,
                )
                # Switch HARNESS_LOOP_RUNTIME_DIR to rt-b: MUST STILL hit the exact same writer claim and block!
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(root / "rt-b")
                ok_b, conf_b, _ = loopctl._acquire_workdir_writer_claim(
                    nongit_wd, nongit_wd, run_id="rB", job_id="jB", harness="codex", backend="wrapper",
                )
                self.assertFalse(ok_b)
                self.assertTrue(conf_b)
                loopctl._release_workdir_writer_claim(nongit_wd, nongit_wd, job_id="jA", spawn_token=tok_a)

                # #3a: Atomic versioned claim promotion by cmd__run_job defeats paused Run B CAS after launcher dies!
                ok_c3, _, tok_c3 = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id=rd.name, job_id="j-race-a", harness="codex", backend="wrapper",
                )
                self.assertTrue(ok_c3)
                # Simulate launcher exited (dead owner_pid) right after spawning wrapper
                cp3 = loopctl._writer_claim_path(repo, repo)
                c3_data = json.loads(cp3.read_text(encoding="utf-8"))
                c3_data["owner_pid"] = 99999999
                cp3.write_text(json.dumps(c3_data), encoding="utf-8")
                orig_probe3 = loopctl._probe_writer_claim_state
                bumped_once = [False]

                def _wrapper_promotes_while_b_paused(claim, **kw):
                    if not bumped_once[0] and claim.get("job_id") == "j-race-a":
                        bumped_once[0] = True
                        # Wrapper A promotes claim version to RUNNING with live wrapper_pid while B is paused!
                        loopctl._update_workdir_writer_claim(
                            repo, repo, job_id="j-race-a", spawn_token=tok_c3,
                            state="RUNNING", wrapper_pid=sleeper_w.pid,
                        )
                    return orig_probe3(claim, **kw)

                loopctl._probe_writer_claim_state = _wrapper_promotes_while_b_paused
                try:
                    ok_steal3, conf_steal3, _ = loopctl._acquire_workdir_writer_claim(
                        repo, repo, run_id="r-other", job_id="j-race-b", harness="codex", backend="wrapper",
                    )
                    self.assertFalse(ok_steal3)
                    self.assertTrue(conf_steal3)
                finally:
                    loopctl._probe_writer_claim_state = orig_probe3
                    loopctl._release_workdir_writer_claim(repo, repo, job_id="j-race-a", spawn_token=tok_c3)

                # #3b: Early wrapper_pid (with child_pid=0, child_pgid=0) MUST be signalled and stopped by _stop_job_worker_checked!
                early_pf = root / "early-wrap.pid.json"
                early_pf.write_text(json.dumps({"wrapper_pid": sleeper_w.pid, "child_pid": 0, "child_pgid": 0}), encoding="utf-8")
                # #7: Also verify private 0700 raw_reply_file is redacted & wiped by _stop_job_worker_checked even if SIGKILL bypassed finally!
                priv_raw = pf.get_private_reply_path(rd.name, "j-early-wrap", "last.raw.tmp")
                self.assertFalse(str(priv_raw.resolve()).startswith(str(repo.resolve()) + os.sep))
                self.assertEqual(stat.S_IMODE(priv_raw.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(priv_raw.parent.stat().st_mode), 0o700)
                priv_raw.write_text("Leaked key OPENAI_API_KEY=sk-r4-sigkill-secret-9999\n", encoding="utf-8")
                pub_last = root / "early-wrap-last.md"
                stop_w_ok, _, stop_w_err = loopctl._stop_job_worker_checked(
                    {
                        "job_id": "j-early-wrap",
                        "harness": "codex",
                        "backend": "wrapper",
                        "pid": 0,
                        "child_pgid": 0,
                        "pid_file": str(early_pf),
                        "raw_reply_file": str(priv_raw),
                        "last_msg_file": str(pub_last),
                    },
                    "codex",
                    repo,
                    "",
                )
                self.assertTrue(stop_w_ok, stop_w_err)
                self.assertFalse(loopctl.is_pid_alive(sleeper_w.pid), "Early wrapper_pid MUST be stopped!")
                sleeper_w.wait(timeout=2)
                self.assertNotEqual(sleeper_w.returncode, 0)
                self.assertFalse(priv_raw.exists(), "Private raw_reply_file MUST be destroyed on forced stop!")
                self.assertTrue(pub_last.exists())
                self.assertNotIn("sk-r4-sigkill-secret-9999", pub_last.read_text(encoding="utf-8"))
                self.assertIn("<REDACTED>", pub_last.read_text(encoding="utf-8"))

                # #4: Lost claude --bg ACK with an unrelated busy agent in same workdir MUST NOT stop that agent, AND must fail closed!
                stopped_calls: list[list[str]] = []
                orig_q4 = loopctl.query_claude_agents_checked
                orig_stop4 = loopctl._stop_job_worker_checked
                loopctl.query_claude_agents_checked = lambda wd: (
                    True,
                    [{"id": "user9999", "sessionId": "sid-user-other", "name": "user manual session", "cwd": str(repo.resolve()), "status": "busy", "state": "running"}],
                    "",
                )
                loopctl._stop_job_worker_checked = lambda jm, h, wd, s: (stopped_calls.append([jm.get("bg_id", "")]) or (True, False, ""))
                try:
                    ok_amb, err_amb = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, rd, repo,
                        job_id="cc-lost-ack",
                        spawn_token="tok-amb",
                        harness="claude",
                        backend="claude_bg",
                        session_name="our-run: our-label [abcd]",
                        pre_existing_claude_ids=(),
                    )
                    self.assertFalse(ok_amb)
                    self.assertIn("ambiguous_claude_agent_after_lost_ack", err_amb)
                    self.assertEqual(stopped_calls, [], "MUST NOT send claude stop to unrelated user agent!")
                finally:
                    loopctl.query_claude_agents_checked = orig_q4
                    loopctl._stop_job_worker_checked = orig_stop4

                # #6: Late non-force dispatch append_event MUST NOT overwrite ABORT_FAILED or clear terminal_reason!
                m6 = loopctl.load_manifest(rd)
                m6["phase"] = "ABORT_FAILED"
                m6["terminal_reason"] = "abort_failed: j-stuck"
                loopctl.save_manifest(rd, m6)
                loopctl.append_event(
                    repo, rd, role="agy", event="delegate_task", summary="late dispatch", body="x",
                    phase="CODEX_EXECUTING", terminal_reason="", force_phase=False,
                )
                m6_after = loopctl.load_manifest(rd)
                self.assertEqual(m6_after["phase"], "ABORT_FAILED")
                self.assertEqual(m6_after["terminal_reason"], "abort_failed: j-stuck")
                # Restore phase for subsequent tests
                m6_after["phase"] = "CODEX_EXECUTING"
                m6_after["terminal_reason"] = ""
                loopctl.save_manifest(rd, m6_after)

                # #8: audit_commits.py rejects merge-rewritten report EVEN WITH embedded ts+commit, rejects symlink report,
                #     and rejects all-hex branch name `deadbeef`!
                r8 = root / "repo-r8"
                r8.mkdir()
                subprocess.run(["git", "init", "-b", "main", "-q"], cwd=r8, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=r8, check=True)
                subprocess.run(["git", "config", "user.email", "t@t"], cwd=r8, check=True)

                def _c8(msg: str, ts: int) -> str:
                    e = dict(os.environ, GIT_AUTHOR_DATE=f"{ts} +0000", GIT_COMMITTER_DATE=f"{ts} +0000")
                    subprocess.run(["git", "add", "."], cwd=r8, check=True)
                    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=r8, env=e, check=True)
                    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r8, text=True).strip()

                (r8 / "README.md").write_text("init\n", encoding="utf-8")
                base8 = _c8("chore: base", 1700000000)
                subprocess.run(["git", "checkout", "-q", "-b", "side"], cwd=r8, check=True)
                (r8 / "side.txt").write_text("s\n", encoding="utf-8")
                _c8("chore: side", 1700000050)
                subprocess.run(["git", "checkout", "-q", "main"], cwd=r8, check=True)
                (r8 / "frontend" / "src").mkdir(parents=True)
                (r8 / "frontend" / "src" / "App.tsx").write_text("export const x = 1;\n", encoding="utf-8")
                code8 = _c8("feat: fe", 1700000100)
                (r8 / "e2e" / "reports").mkdir(parents=True)
                (r8 / "e2e" / "reports" / "smoke-ui.json").write_text(json.dumps({"passed": 0, "failed": 1}), encoding="utf-8")
                _c8("test: fail report", 1700000200)
                # Merge commit rewrites FAIL -> PASS AND embeds valid ts + code8 SHA -> STILL MUST FAIL!
                e_m8 = dict(os.environ, GIT_AUTHOR_DATE="1700000300 +0000", GIT_COMMITTER_DATE="1700000300 +0000")
                subprocess.run(["git", "merge", "--no-ff", "--no-commit", "side"], cwd=r8, env=e_m8, check=True)
                (r8 / "e2e" / "reports" / "smoke-ui.json").write_text(
                    json.dumps({"passed": 4, "failed": 0, "timestamp": 1700000300, "commit": code8}),
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "."], cwd=r8, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "merge forging pass with embedded ts+sha"], cwd=r8, env=e_m8, check=True)
                p8a = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r8), "--base", base8, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p8a.returncode, 1, p8a.stdout)
                chk8a = next(c for c in json.loads(p8a.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(any("report_blob_created_or_rewritten_in_merge_without_provenance" in str(s.get("reason") or "") for s in chk8a["stale_reports"]), chk8a)

                # All-hex branch name `deadbeef` MUST be rejected as non-pinned ref!
                subprocess.run(["git", "branch", "deadbeef", code8], cwd=r8, check=True)
                (r8 / "e2e" / "reports" / "smoke-ui.json").write_text(
                    json.dumps({"passed": 4, "failed": 0, "timestamp": 1700000400, "commit": "deadbeef"}),
                    encoding="utf-8",
                )
                _c8("test: hex branch name", 1700000400)
                p8b = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r8), "--base", base8, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p8b.returncode, 1, p8b.stdout)
                chk8b = next(c for c in json.loads(p8b.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(any("non_pinned_report_commit_ref" in str(s.get("reason") or "") for s in chk8b["stale_reports"]), chk8b)

                # Symlink report MUST be rejected!
                ext_rep = root / "external-pass.json"
                ext_rep.write_text(json.dumps({"passed": 5, "failed": 0, "timestamp": 1700000500}), encoding="utf-8")
                (r8 / "e2e" / "reports" / "smoke-ui.json").unlink()
                (r8 / "e2e" / "reports" / "smoke-ui.json").symlink_to(ext_rep)
                _c8("test: symlink report", 1700000500)
                p8c = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS_DIR / "audit_commits.py"), "--repo", str(r8), "--base", base8, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p8c.returncode, 1, p8c.stdout)
                chk8c = next(c for c in json.loads(p8c.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(any("symlink" in str(x.get("error") or "") for x in chk8c["invalid_reports"]), chk8c)

                # #9a: Pre-completion PASS + UX MUST be invalidated when write job transitions to COMPLETED even with --no-sync-ledger!
                m9 = loopctl.load_manifest(rd)
                ex9_path = rd / loopctl.JOBS_DIR / "j-nosync.exit.json"
                ex9_path.parent.mkdir(parents=True, exist_ok=True)
                ex9_path.write_text(
                    json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True, "head_commit_full": loopctl.git_head_full(repo)}),
                    encoding="utf-8",
                )
                m9["jobs"] = [{"job_id": "j-nosync", "harness": "codex", "backend": "wrapper", "mode": "write", "workdir": str(repo), "status": "RUNNING", "pid": 0, "exit_file": str(ex9_path)}]
                loopctl.save_manifest(rd, m9)
                subprocess.run([sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "early pass", "--json"], check=True, stdout=subprocess.DEVNULL)
                subprocess.run([sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "ux_walkthrough", "--summary", "early ux", "--json"], check=True, stdout=subprocess.DEVNULL)
                # Job completes WITHOUT calling _sync_watch_delivery (--no-sync-ledger)!
                loopctl._update_job_terminal_state(repo, rd, "j-nosync", reason="COMPLETED", sid="", log_path=None)
                ok_g9, _, det_g9 = loopctl._evaluate_signoff_gate(loopctl.load_manifest(rd), loopctl.load_events(rd), repo=repo, skip_ux=False)
                self.assertFalse(ok_g9)
                self.assertFalse(det_g9["has_verifier_pass_event"])
                self.assertFalse(det_g9["has_ux_walkthrough"])

                # #9b: _sync_watch_delivery MUST NOT persist dedup key when append_event fails (retry succeeds!)
                orig_app9 = loopctl.append_event
                loopctl.append_event = lambda *a, **kw: (_ for _ in ()).throw(OSError("injected event write error"))
                try:
                    with self.assertRaises(OSError):
                        loopctl._sync_watch_delivery(
                            repo, rd, "codex", sid="s9", model="m", log_path=None,
                            last_msg={"timestamp": "2026-12-09T03:00:00Z", "text": "delivered"},
                            commits_since_base=[], workdir=repo, job_id="j-nosync",
                        )
                finally:
                    loopctl.append_event = orig_app9
                # Retry MUST succeed (was not skipped by premature dedup key!)
                self.assertTrue(
                    loopctl._sync_watch_delivery(
                        repo, rd, "codex", sid="s9", model="m", log_path=None,
                        last_msg={"timestamp": "2026-12-09T03:00:00Z", "text": "delivered"},
                        commits_since_base=[], workdir=repo, job_id="j-nosync",
                    )
                )

                # #10: Async _update_job_terminal_state MUST use exit_file.head_commit_full (commit A), NOT subsequent commit B!
                head_a = loopctl.git_head_full(repo)
                ex10 = root / "j10.exit.json"
                ex10.write_text(json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True, "head_commit_full": head_a}), encoding="utf-8")
                (repo / "commit_b.txt").write_text("from run B\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: run B commit"], cwd=repo, check=True)
                head_b = loopctl.git_head_full(repo)
                self.assertNotEqual(head_a, head_b)
                m10 = loopctl.load_manifest(rd)
                m10["jobs"].append({"job_id": "j10-a", "harness": "codex", "backend": "wrapper", "mode": "write", "workdir": str(repo), "status": "RUNNING", "pid": 0, "exit_file": str(ex10)})
                loopctl.save_manifest(rd, m10)
                loopctl._update_job_terminal_state(repo, rd, "j10-a", reason="COMPLETED", sid="", log_path=None)
                j10_saved = next(j for j in loopctl.load_manifest(rd)["jobs"] if j["job_id"] == "j10-a")
                self.assertEqual(j10_saved.get("delivery_commit_full"), head_a)

                # #11: Legacy UX event missing delivery_generation or 40-char git_head_full MUST be rejected even at gen=0!
                cur_h11 = loopctl.git_head_full(repo)
                m11 = {"verdict": "PASS", "verdict_event": "verifier_audit", "verdict_head_full": cur_h11, "verdict_generation": 0, "delivery_generation": 0, "jobs": []}
                evs_11 = [
                    {"event": "verifier_audit", "verdict": "PASS", "git_head_full": cur_h11, "delivery_generation": 0},
                    {"event": "ux_walkthrough", "git_head": cur_h11[:7]},  # missing git_head_full AND delivery_generation!
                ]
                ok_11, _, det_11 = loopctl._evaluate_signoff_gate(m11, evs_11, repo=repo, skip_ux=False)
                self.assertFalse(ok_11)
                self.assertFalse(det_11["has_ux_walkthrough"])

                # #12: If HEAD moves between signoff gate check and append_event commit, signoff MUST fail and NOT mark DONE!
                subprocess.run([sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "pass before move", "--json"], check=True, stdout=subprocess.DEVNULL)
                orig_app12 = loopctl.append_event
                moved_once = [False]

                def _move_head_before_commit(rp, rdp, **kw):
                    if kw.get("event") == "signoff" and not moved_once[0]:
                        moved_once[0] = True
                        (rp / "moved_head.txt").write_text("race commit\n", encoding="utf-8")
                        subprocess.run(["git", "add", "."], cwd=rp, check=True)
                        subprocess.run(["git", "commit", "-q", "-m", "chore: race head move"], cwd=rp, check=True)
                    return orig_app12(rp, rdp, **kw)

                loopctl.append_event = _move_head_before_commit
                try:
                    rc_12 = loopctl.cmd_record(
                        argparse.Namespace(
                            repo=str(repo), run_id=rd.name, role="agy", event="signoff", summary="try signoff",
                            body="", body_file=None, phase=None, verdict=None, commits=None,
                            skip_ux=True, allow_dirty=False, allow_squashed=False, audit_stage="none", force=False, json=True,
                        )
                    )
                    self.assertEqual(rc_12, 2)
                    self.assertNotEqual(loopctl.load_manifest(rd).get("phase"), "DONE")
                finally:
                    loopctl.append_event = orig_app12

                # Suggestion #1: install.sh restores dangling symlink backup AND cleans up partial dir on first-install tar failure!
                inst_script = SCRIPTS_DIR.parent / "install.sh"
                # (a) First-install tar failure -> partial ~/.agents/skills/harness-loop MUST be cleaned up!
                fh_tar = root / "home-tar-fail"
                fh_tar.mkdir()
                fbin_tar = root / "bin-tar-fail"
                fbin_tar.mkdir()
                tar_wrap = fbin_tar / "tar"
                tar_wrap.write_text("#!/bin/sh\necho 'injected tar unpack failure' >&2\nexit 1\n", encoding="utf-8")
                tar_wrap.chmod(0o755)
                p_tf = subprocess.run(
                    ["bash", str(inst_script)],
                    env=dict(os.environ, HOME=str(fh_tar), PATH=f"{fbin_tar}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_tf.returncode, 0)
                canon_tf = fh_tar / ".agents" / "skills" / "harness-loop"
                self.assertFalse(canon_tf.exists() or canon_tf.is_symlink(), f"Partial dir leaked after tar failure: {canon_tf}")

                # (b) Existing dangling symlink at canonical path + tar failure -> dangling symlink MUST be restored!
                fh_dang = root / "home-dang"
                (fh_dang / ".agents" / "skills").mkdir(parents=True)
                canon_dang = fh_dang / ".agents" / "skills" / "harness-loop"
                canon_dang.symlink_to("/nonexistent/dangling/target")
                p_dg = subprocess.run(
                    ["bash", str(inst_script)],
                    env=dict(os.environ, HOME=str(fh_dang), PATH=f"{fbin_tar}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_dg.returncode, 0)
                self.assertTrue(canon_dang.is_symlink(), "Dangling symlink backup MUST be restored on rollback!")
                self.assertEqual(os.readlink(canon_dang), "/nonexistent/dangling/target")
            finally:
                for p in (sleeper_1, sleeper_w):
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        p.wait(timeout=3)
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_home is not None:
                    os.environ["HOME"] = old_home

    def test_r5_r6_all_11_invariants_git_init_pgid_claude_escalated_audit_signoff(self) -> None:
        """R5/R6 real-behavior regression tests for #1, #3, #4, #6, #7, #8, #9, #10, #11, #12 + install.sh git rollback."""
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            spawned_procs: list[subprocess.Popen[Any]] = []
            try:
                # ── #1a: Physical workdir keeps the EXACT same writer lock before AND after `git init`! ──
                rt_parent = root / "cache-root"
                wr_inside_rt = rt_parent / "writers"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_inside_rt)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_parent)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(root / "reply-tmp")

                phys_dir = root / "becomes-git"
                phys_dir.mkdir()
                sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                spawned_procs.append(sleeper)
                ok_a, _, tok_a = loopctl._acquire_workdir_writer_claim(
                    phys_dir, phys_dir, run_id="run-a", job_id="job-a", harness="codex", backend="wrapper",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_a)
                loopctl._update_workdir_writer_claim(
                    phys_dir, phys_dir, job_id="job-a", spawn_token=tok_a,
                    state="RUNNING", pid=sleeper.pid, pgid=sleeper.pid,
                )
                claim_path_before = loopctl._writer_claim_path(phys_dir, phys_dir)
                # Now task A runs `git init` inside phys_dir while still writing!
                subprocess.run(["git", "init", "-q"], cwd=phys_dir, check=True)
                claim_path_after = loopctl._writer_claim_path(phys_dir, phys_dir)
                self.assertEqual(claim_path_before, claim_path_after, "Writer lock path MUST NOT split after git init!")
                ok_b, conflicts_b, _ = loopctl._acquire_workdir_writer_claim(
                    phys_dir, phys_dir, run_id="run-b", job_id="job-b", harness="codex", backend="wrapper",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertFalse(ok_b, "Second run MUST still be blocked after git init in same physical directory!")
                self.assertTrue(conflicts_b)

                # ── #1b: Even when runtime_root is an ancestor of writers_root, cleanup --all skips writers_root! ──
                clean_res = pf.cleanup_run_runtimes_detailed(clean_all=True, runtime_root=rt_parent)
                self.assertTrue(claim_path_before.exists(), "cleanup --all MUST NOT delete writers_root when ancestor!")
                self.assertTrue(any("writers" in s for s in clean_res["skipped"]))
                os.killpg(sleeper.pid, signal.SIGKILL)
                sleeper.wait(timeout=3)
                loopctl._release_workdir_writer_claim(phys_dir, phys_dir, job_id="job-a", spawn_token=tok_a)

                # ── #3a: Real macOS subprocess — `_run-job` shared PGID kills wrapper + child via early pid_file! ──
                child_pid_marker = root / "r6-child-pid.txt"
                early_pid_file = root / "r6-early.pid.json"
                spec_3a = root / "r6-3a.spec.json"
                child_code = (
                    "import os, pathlib, time; "
                    f"pathlib.Path({str(child_pid_marker)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
                    "time.sleep(30)"
                )
                spec_3a.write_text(
                    json.dumps(
                        {
                            "job_id": "j-3a",
                            "harness": "codex",
                            "mode": "consult",
                            "workdir": str(root),
                            "argv": [sys.executable, "-c", child_code],
                            "pid_file": str(early_pid_file),
                            "exit_file": str(root / "r6-3a.exit.json"),
                            "quiet_console": True,
                        }
                    ),
                    encoding="utf-8",
                )
                wrap_3a = subprocess.Popen(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec_3a)],
                    cwd=str(root),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                spawned_procs.append(wrap_3a)
                dl_3a = time.monotonic() + 5.0
                while time.monotonic() < dl_3a and not child_pid_marker.exists():
                    time.sleep(0.05)
                self.assertTrue(child_pid_marker.exists(), "Child process did not start")
                real_child_pid = int(child_pid_marker.read_text(encoding="utf-8").strip())
                self.assertEqual(os.getpgid(real_child_pid), wrap_3a.pid, "Child MUST share wrapper PGID!")
                # Stop using ONLY early pid_file shape (child_pid=0, child_pgid=wrapper_pid, wrapper_pid=wrapper_pid)
                st_ok_3a, _, st_err_3a = loopctl._stop_job_worker_checked(
                    {"job_id": "j-3a", "harness": "codex", "backend": "wrapper", "pid": 0, "child_pgid": wrap_3a.pid, "wrapper_pid": wrap_3a.pid},
                    "codex",
                    root,
                    "",
                )
                self.assertTrue(st_ok_3a, st_err_3a)
                wrap_3a.wait(timeout=3)
                self.assertFalse(loopctl.is_pid_alive(real_child_pid), "Child MUST be dead after early shared-PGID kill!")

                # ── #3b: Defense-in-depth — non-shared-PGID external wrapper killed via wrapper_pid STILL kills child! ──
                ext_child_marker = root / "r6-ext-child.txt"
                ext_wrap_code = (
                    "import os, pathlib, subprocess, sys, time; "
                    "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True); "
                    f"pathlib.Path({str(ext_child_marker)!r}).write_text(str(c.pid), encoding='utf-8'); "
                    "time.sleep(30)"
                )
                wrap_3b = subprocess.Popen(
                    [sys.executable, "-c", ext_wrap_code],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                spawned_procs.append(wrap_3b)
                dl_3b = time.monotonic() + 5.0
                while time.monotonic() < dl_3b and not ext_child_marker.exists():
                    time.sleep(0.05)
                self.assertTrue(ext_child_marker.exists())
                ext_child_pid = int(ext_child_marker.read_text(encoding="utf-8").strip())
                st_ok_3b, _, st_err_3b = loopctl._stop_job_worker_checked(
                    {"job_id": "j-3b", "harness": "codex", "backend": "wrapper", "pid": 0, "child_pgid": 0, "wrapper_pid": wrap_3b.pid},
                    "codex",
                    root,
                    "",
                )
                self.assertTrue(st_ok_3b, st_err_3b)
                wrap_3b.wait(timeout=3)
                self.assertFalse(loopctl.is_pid_alive(ext_child_pid), "External non-shared-PGID child MUST also be killed!")

                # Setup git repo + run for #4, #6, #7, #9, #10, #11, #12
                repo = root / "repo"
                repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)
                head_a = loopctl.git_head_full(repo)

                run_dir = repo / ".agent-loop" / "20261209-r6-invariants"
                run_dir.mkdir(parents=True)
                (run_dir / "events.jsonl").write_text("", encoding="utf-8")
                m_init = {
                    "run_id": run_dir.name,
                    "slug": "r6-inv",
                    "base_commit": head_a[:7],
                    "base_commit_full": head_a,
                    "phase": "PLANNING",
                    "verdict": "PENDING",
                    "round": 1,
                    "max_rounds": 1,
                    "delivery_generation": 0,
                    "jobs": [],
                }
                loopctl.save_manifest(run_dir, m_init)

                # ── #4: Claude lost ACK NEVER stops pre-existing same-named idle->busy agent AND persists verified bg_id! ──
                ok_res_4, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, run_dir, job_id="cc-lost-4", harness="claude", workdir=repo, branch="main",
                    spawn_token="tok-4", from_role="agy", is_rework=False, force=False,
                    session_name="shared-name", backend="claude_bg",
                )
                self.assertTrue(ok_res_4)
                stopped_targets: list[str] = []
                orig_q_cc = loopctl.query_claude_agents_checked
                orig_stop_w = loopctl._stop_job_worker_checked
                try:
                    # (a) Pre-existing same-named agent 'old11111' turned busy -> MUST NOT be stopped!
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "old11111", "sessionId": "sid-old", "name": "shared-name", "cwd": str(repo), "status": "busy", "state": "running"}],
                        "",
                    )
                    loopctl._stop_job_worker_checked = lambda jm, h, w, s: (
                        stopped_targets.append(str(jm.get("bg_id") or "")),
                        (True, False, ""),
                    )[1]
                    ok_4a, err_4a = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, run_dir, repo, job_id="cc-lost-4", spawn_token="tok-4",
                        harness="claude", backend="claude_bg", session_name="shared-name",
                        pre_existing_claude_ids={"old11111"},
                        pre_claude_snapshot_ok=True,
                    )
                    self.assertFalse(ok_4a, "Lost ACK without bg_id MUST fail closed!")
                    self.assertIn("uncertain_claude_bg_launch_without_bg_id", err_4a)
                    self.assertEqual(stopped_targets, [], "Pre-existing same-named agent MUST NOT be stopped!")

                    # (b) Confirmed fresh bg_id 'new22222' fails first stop -> bg_id/session_id persisted onto manifest!
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "new22222", "sessionId": "sid-new22222", "name": "shared-name", "cwd": str(repo), "status": "busy", "state": "running"}],
                        "",
                    )
                    loopctl._stop_job_worker_checked = lambda jm, h, w, s: (False, False, "simulated stop failure")
                    ok_4b, err_4b = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, run_dir, repo, job_id="cc-lost-4", spawn_token="tok-4",
                        harness="claude", backend="claude_bg", bg_id="new22222", session_name="shared-name",
                        pre_existing_claude_ids={"old11111"},
                        pre_claude_snapshot_ok=True,
                    )
                    self.assertFalse(ok_4b)
                    self.assertIn("simulated stop failure", err_4b)
                    m_4b = loopctl.load_manifest(run_dir)
                    j_4b = next(j for j in m_4b["jobs"] if j["job_id"] == "cc-lost-4")
                    self.assertEqual(j_4b["bg_id"], "new22222", "Verified bg_id MUST be persisted before stop attempt!")
                    self.assertEqual(j_4b["session_id"], "sid-new22222")
                finally:
                    loopctl.query_claude_agents_checked = orig_q_cc
                    loopctl._stop_job_worker_checked = orig_stop_w
                loopctl._cancel_reserved_dispatch_slot(repo, run_dir, job_id="cc-lost-4", spawn_token="tok-4", final_status="CANCELLED")

                # ── #6: Reserved dispatch slot paused while rival triggers ESCALATED MUST NOT overwrite ESCALATED! ──
                ok_res_6, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, run_dir, job_id="cx-res-6", harness="codex", workdir=repo, branch="main",
                    spawn_token="tok-6", from_role="agy", is_rework=False, force=False, backend="wrapper",
                )
                self.assertTrue(ok_res_6)
                loopctl.append_event(
                    repo, run_dir, role="agy", event="escalate", summary="rework cap hit", body="",
                    phase="ESCALATED", terminal_reason="auto_rework_cap (1/1)",
                )
                self.assertTrue(
                    loopctl._is_dispatch_slot_cancelled(run_dir, job_id="cx-res-6", spawn_token="tok-6", force=False),
                    "ESCALATED MUST cancel in-flight reserved slot!",
                )
                comm_6, _ = loopctl._commit_started_job(
                    repo, run_dir,
                    {"job_id": "cx-res-6", "harness": "codex", "mode": "write", "workdir": str(repo), "status": "RUNNING", "spawn_token": "tok-6"},
                    harness="codex", spawn_token="tok-6", force=False,
                )
                self.assertFalse(comm_6, "_commit_started_job MUST refuse to promote slot after ESCALATED!")
                loopctl.append_event(
                    repo, run_dir, role="agy", event="delegate_task", summary="late event", body="",
                    phase="CODEX_EXECUTING", terminal_reason="",
                )
                m_6 = loopctl.load_manifest(run_dir)
                self.assertEqual(m_6["phase"], "ESCALATED", "Late non-force append_event MUST preserve ESCALATED!")
                self.assertEqual(m_6["terminal_reason"], "auto_rework_cap (1/1)")
                # Reset phase to PLANNING for remaining checks
                m_6["phase"] = "PLANNING"
                m_6["jobs"] = []
                loopctl.save_manifest(run_dir, m_6)

                # ── #7: STARTING Codex slot persists raw_reply_file; stop during STARTING redacts & wipes it! ──
                priv_raw_7 = pf.get_private_reply_path(run_dir.name, "cx-start-7", "last.raw.tmp")
                priv_raw_7.write_text("reply containing sk-fake-codex-secret-999999999\n", encoding="utf-8")
                pub_last_7 = run_dir / "jobs" / "cx-start-7-last.md"
                ok_res_7, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, run_dir, job_id="cx-start-7", harness="codex", workdir=repo, branch="main",
                    spawn_token="tok-7", from_role="agy", is_rework=False, force=False, backend="wrapper",
                    raw_reply_file=str(priv_raw_7), last_msg_file=str(pub_last_7),
                )
                self.assertTrue(ok_res_7)
                m_7 = loopctl.load_manifest(run_dir)
                j_7 = next(j for j in m_7["jobs"] if j["job_id"] == "cx-start-7")
                self.assertEqual(j_7["raw_reply_file"], str(priv_raw_7))
                st_ok_7, _, _ = loopctl._stop_job_worker_checked(j_7, "codex", repo, "")
                self.assertTrue(st_ok_7)
                self.assertFalse(priv_raw_7.exists(), "Private raw reply MUST be wiped when stopped during STARTING!")
                self.assertTrue(pub_last_7.exists())
                self.assertNotIn("sk-fake-codex-secret-999999999", pub_last_7.read_text(encoding="utf-8"))
                m_7["jobs"] = []
                loopctl.save_manifest(run_dir, m_7)

                # ── #9a & #11: Unreconciled exit_file cannot bypass delivery_generation, and float gen 3.9 is rejected! ──
                gen_before = int(loopctl.load_manifest(run_dir).get("delivery_generation") or 0)
                ex_file_9 = run_dir / "jobs" / "cx-unrec-9.exit.json"
                ex_file_9.parent.mkdir(parents=True, exist_ok=True)
                ex_file_9.write_text(json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True}), encoding="utf-8")
                m_9 = loopctl.load_manifest(run_dir)
                m_9["jobs"] = [
                    {
                        "job_id": "cx-unrec-9", "harness": "codex", "backend": "wrapper", "mode": "write",
                        "workdir": str(repo), "status": "RUNNING", "exit_file": str(ex_file_9),
                    }
                ]
                loopctl.save_manifest(run_dir, m_9)
                loopctl.append_event(
                    repo, run_dir, role="codex", event="verifier_audit", summary="PASS", body="", verdict="PASS",
                    pinned_head_full=head_a,
                )
                ok_g9, blockers_9, _ = loopctl._evaluate_signoff_gate(
                    loopctl.load_manifest(run_dir), loopctl.load_events(run_dir),
                    repo=repo, skip_ux=True, pinned_head_full=head_a,
                )
                self.assertFalse(ok_g9, "Unreconciled exit_file on RUNNING write job MUST NOT pass signoff gate!")
                self.assertTrue(any("unreconciled_exit" in b for b in blockers_9), blockers_9)

                # Float delivery_generation 3.9 MUST NOT match cur_gen == 3!
                m_flt = loopctl.load_manifest(run_dir)
                m_flt["jobs"] = []
                m_flt["delivery_generation"] = 3
                m_flt["verdict"] = "PASS"
                m_flt["verdict_event"] = "verifier_audit"
                m_flt["verdict_generation"] = 3
                m_flt["verdict_head_full"] = head_a
                ev_flt = [
                    {"event": "verifier_audit", "verdict": "PASS", "git_head_full": head_a, "delivery_generation": 3.9}
                ]
                ok_flt, _, _ = loopctl._evaluate_signoff_gate(m_flt, ev_flt, repo=repo, skip_ux=True, pinned_head_full=head_a)
                self.assertFalse(ok_flt, "Float delivery_generation=3.9 MUST be rejected by strict int check!")
                m_flt["verdict_generation"] = 3.9
                ev_flt_int = [
                    {"event": "verifier_audit", "verdict": "PASS", "git_head_full": head_a, "delivery_generation": 3}
                ]
                ok_flt2, _, _ = loopctl._evaluate_signoff_gate(m_flt, ev_flt_int, repo=repo, skip_ux=True, pinned_head_full=head_a)
                self.assertFalse(ok_flt2, "Float manifest.verdict_generation=3.9 MUST be rejected!")

                # ── #9b: `inspect-codex --sync-ledger` MUST NOT persist dedup key when append_event fails! ──
                m_ic = loopctl.load_manifest(run_dir)
                m_ic["jobs"] = []
                m_ic["synced_codex_ts"] = []
                loopctl.save_manifest(run_dir, m_ic)
                fake_rollout = root / "fake-rollout.jsonl"
                fake_rollout.write_text(
                    json.dumps({"timestamp": "2026-12-09T03:00:00Z", "type": "event_msg", "payload": {"type": "task_complete"}}) + "\n"
                    + json.dumps({"timestamp": "2026-12-09T03:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Codex done"}]}}) + "\n",
                    encoding="utf-8",
                )
                orig_find_r = loopctl.find_codex_rollout
                orig_append = loopctl.append_event
                try:
                    loopctl.find_codex_rollout = lambda wd, sid=None: fake_rollout
                    def _boom_append(*a: Any, **kw: Any) -> Any:
                        raise RuntimeError("simulated disk full")
                    loopctl.append_event = _boom_append
                    with self.assertRaises(RuntimeError):
                        loopctl.cmd_inspect_codex(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=run_dir.name, workdir="", session_id="sid-ic-9",
                                job_id="", tail_turns=5, sync_ledger=True,
                            )
                        )
                    self.assertEqual(
                        loopctl.load_manifest(run_dir).get("synced_codex_ts", []),
                        [],
                        "Dedup key MUST NOT be saved when append_event fails!",
                    )
                    # Retry succeeds once append_event recovers
                    loopctl.append_event = orig_append
                    rc_ic = loopctl.cmd_inspect_codex(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=run_dir.name, workdir="", session_id="sid-ic-9",
                            job_id="", tail_turns=5, sync_ledger=True,
                        )
                    )
                    self.assertEqual(rc_ic, 0)
                    self.assertTrue(loopctl.load_manifest(run_dir).get("synced_codex_ts"))
                finally:
                    loopctl.find_codex_rollout = orig_find_r
                    loopctl.append_event = orig_append

                # ── #10: `_read_head_if_claim_owned` atomically reads HEAD under `_writers_lock` only while claim matches! ──
                ok_c10, _, tok_10 = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id=run_dir.name, job_id="job-10-a", harness="claude", backend="claude_bg",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_c10)
                self.assertEqual(
                    loopctl._read_head_if_claim_owned(repo, repo, job_id="job-10-a", spawn_token=tok_10),
                    head_a,
                )
                # Rival claims workdir & commits B -> job-10-a MUST NOT read HEAD B!
                loopctl._release_workdir_writer_claim(repo, repo, job_id="job-10-a", spawn_token=tok_10)
                ok_c10b, _, tok_10b = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="rival", job_id="job-10-b", harness="claude", backend="claude_bg",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_c10b)
                self.assertEqual(
                    loopctl._read_head_if_claim_owned(repo, repo, job_id="job-10-a", spawn_token=tok_10),
                    "",
                    "Once claim moved to job-10-b, job-10-a MUST get empty HEAD!",
                )
                loopctl._release_workdir_writer_claim(repo, repo, job_id="job-10-b", spawn_token=tok_10b)

                # ── #12: Inject HEAD move DURING signoff write window (after save_manifest) -> atomic rollback, NOT DONE! ──
                m_12 = loopctl.load_manifest(run_dir)
                m_12["phase"] = "POST_VERIFIER"
                m_12["jobs"] = []
                m_12["delivery_generation"] = gen_before
                loopctl.save_manifest(run_dir, m_12)
                loopctl.append_event(
                    repo, run_dir, role="codex", event="verifier_audit", summary="PASS on A", body="",
                    verdict="PASS", pinned_head_full=head_a,
                )
                orig_save_m = loopctl.save_manifest
                moved_once = [False]

                def _move_head_on_done_save(rd: Path, m_obj: dict[str, Any]) -> None:
                    orig_save_m(rd, m_obj)
                    if not moved_once[0] and m_obj.get("phase") == "SIGNING_OFF":
                        moved_once[0] = True
                        (repo / "app.py").write_text("v = 2\n", encoding="utf-8")
                        subprocess.run(["git", "commit", "-q", "-am", "feat: sneaky commit during signoff"], cwd=repo, check=True)

                try:
                    loopctl.save_manifest = _move_head_on_done_save
                    rc_12 = loopctl.cmd_record(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=run_dir.name, role="agy", event="signoff",
                            summary="signoff A", body="", body_file=None, phase=None, verdict=None,
                            commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                            audit_stage="none", force=False, no_stop_workers=False, json=True,
                        )
                    )
                finally:
                    loopctl.save_manifest = orig_save_m
                self.assertEqual(rc_12, 2, "HEAD move during signoff commit boundary MUST fail with exit code 2!")
                self.assertTrue(moved_once[0])
                m_after_12 = loopctl.load_manifest(run_dir)
                self.assertNotEqual(m_after_12["phase"], "DONE", "Manifest phase MUST be rolled back from DONE!")
                ev_after_12 = loopctl.load_events(run_dir)
                self.assertTrue(any(e.get("event") == "signoff_reverted" for e in ev_after_12))

                # ── #8a: Sparse-checkout hiding e2e/reports/ on disk STILL detects committed failing report from pinned HEAD! ──
                audit_script = Path(__file__).resolve().parent / "audit_commits.py"
                repo8 = root / "repo-audit-8"
                repo8.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo8, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo8, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo8, check=True)
                (repo8 / "README.md").write_text("base\n", encoding="utf-8")
                subprocess.run(["git", "add", "README.md"], cwd=repo8, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=repo8, check=True)
                base8 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo8, text=True).strip()

                (repo8 / "backend").mkdir()
                (repo8 / "backend" / "api.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "backend/api.py"], cwd=repo8, check=True)
                fixed_ts = "2026-12-08T10:00:00+00:00"
                env_ts = dict(os.environ, GIT_AUTHOR_DATE=fixed_ts, GIT_COMMITTER_DATE=fixed_ts)
                subprocess.run(["git", "commit", "-q", "-m", "feat: api v1"], cwd=repo8, env=env_ts, check=True)
                c1_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo8, text=True).strip()

                # #8b: Second backend commit in the EXACT SAME SECOND!
                (repo8 / "backend" / "api.py").write_text("x = 2\n", encoding="utf-8")
                subprocess.run(["git", "add", "backend/api.py"], cwd=repo8, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: api v2 same second"], cwd=repo8, env=env_ts, check=True)
                c2_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo8, text=True).strip()

                # Report pinned to earlier same-second commit C1 -> MUST FAIL report_commit_mismatch!
                (repo8 / "e2e" / "reports").mkdir(parents=True)
                (repo8 / "e2e" / "reports" / "cui-cli-report.json").write_text(
                    json.dumps({"passed": 5, "failed": 0, "timestamp": "2026-12-08T10:05:00Z", "commit": c1_sha}),
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "e2e/reports/cui-cli-report.json"], cwd=repo8, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "test: report for earlier same-second c1"], cwd=repo8, check=True)
                p_same_sec = subprocess.run(
                    [sys.executable, "-B", str(audit_script), "--repo", str(repo8), "--base", base8, "--stage", "cui", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_same_sec.returncode, 0, "Report pinned to earlier same-second commit MUST fail!")
                self.assertIn("report_commit_mismatch", p_same_sec.stdout)

                # Now commit a failing report pinned to C2, then hide e2e/ via sparse-checkout!
                (repo8 / "e2e" / "reports" / "cui-cli-report.json").write_text(
                    json.dumps({"passed": 4, "failed": 1, "timestamp": "2026-12-08T10:10:00Z", "commit": c2_sha}),
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "e2e/reports/cui-cli-report.json"], cwd=repo8, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "test: failing report"], cwd=repo8, check=True)
                subprocess.run(["git", "sparse-checkout", "set", "--no-cone", "/README.md", "/backend/"], cwd=repo8, check=True)
                self.assertFalse((repo8 / "e2e" / "reports").exists(), "Sparse checkout should hide e2e/reports on disk")
                p_sparse = subprocess.run(
                    [sys.executable, "-B", str(audit_script), "--repo", str(repo8), "--base", base8, "--stage", "cui", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_sparse.returncode, 0, "Sparse-checkout hidden failing report MUST still be caught from Git tree!")
                sparse_out = json.loads(p_sparse.stdout)
                self.assertFalse(sparse_out["ok"])
                rep_chk = next(c for c in sparse_out["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertGreaterEqual(rep_chk["checked_count"], 1)
                self.assertGreaterEqual(len(rep_chk["failed_reports"]), 1)

                # ── Suggestion: install.sh remote `git pull --ff-only` rolls back checkout when mount fails! ──
                inst_script = Path(__file__).resolve().parent.parent / "install.sh"
                remote_repo = root / "remote-skill.git"
                subprocess.run(["git", "init", "--bare", "-q", str(remote_repo)], check=True)
                seed_repo = root / "seed-skill"
                subprocess.run(["git", "clone", "-q", str(remote_repo), str(seed_repo)], check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=seed_repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=seed_repo, check=True)
                (seed_repo / "SKILL.md").write_text("v1\n", encoding="utf-8")
                subprocess.run(["git", "add", "SKILL.md"], cwd=seed_repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=seed_repo, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed_repo, check=True)
                v1_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed_repo, text=True).strip()

                fh_pull = root / "home-pull"
                canon_pull = fh_pull / ".agents" / "skills" / "harness-loop"
                canon_pull.parent.mkdir(parents=True)
                subprocess.run(["git", "clone", "-q", str(remote_repo), str(canon_pull)], check=True)

                # Push v2 to remote
                (seed_repo / "SKILL.md").write_text("v2\n", encoding="utf-8")
                subprocess.run(["git", "commit", "-q", "-am", "v2"], cwd=seed_repo, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed_repo, check=True)

                # Fake `ln` fails on mount -> install.sh must fail AND roll back canonical checkout to v1_sha!
                fbin_pull = root / "fake-bin-pull"
                fbin_pull.mkdir()
                fake_ln = fbin_pull / "ln"
                fake_ln.write_text("#!/usr/bin/env bash\necho 'simulated ln fail' >&2\nexit 1\n", encoding="utf-8")
                fake_ln.chmod(0o755)
                # Copy install.sh outside a repo containing SKILL.md so remote git pull branch runs
                detached_inst = root / "detached-install.sh"
                detached_inst.write_text(inst_script.read_text(encoding="utf-8"), encoding="utf-8")
                p_pull_rb = subprocess.run(
                    ["bash", str(detached_inst)],
                    env=dict(os.environ, HOME=str(fh_pull), PATH=f"{fbin_pull}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_pull_rb.returncode, 0)
                cur_canon_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=canon_pull, text=True).strip()
                self.assertEqual(cur_canon_sha, v1_sha, "Canonical checkout MUST roll back to PREV_GIT_HEAD after mount failure!")
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv

    def test_r6_r7_all_8_invariants_case_alias_cleanup_sync_claude_late_audit_signoff_install(self) -> None:
        """R6/R7 real-behavior regression tests for all 8 BLOCKING findings + watch --all-active suggestion."""
        import provider_failover as pf
        import threading

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            spawned_procs: list[subprocess.Popen[Any]] = []
            try:
                cache_root = root / "cache-root"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)

                # ── #1: Case-insensitive & symlink aliases of same physical dir share ONE writer claim! ──
                lower_dir = root / "case-alias-dir"
                lower_dir.mkdir()
                upper_dir = root / "CASE-ALIAS-DIR"
                sym_dir = root / "sym-alias-dir"
                sym_dir.symlink_to(lower_dir)

                sleeper_1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                spawned_procs.append(sleeper_1)
                ok_1a, _, tok_1a = loopctl._acquire_workdir_writer_claim(
                    lower_dir, lower_dir, run_id="run-1a", job_id="job-1a", harness="codex", backend="wrapper",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_1a)
                loopctl._update_workdir_writer_claim(
                    lower_dir, lower_dir, job_id="job-1a", spawn_token=tok_1a,
                    state="RUNNING", pid=sleeper_1.pid, pgid=sleeper_1.pid,
                )
                self.assertEqual(loopctl._writer_claim_path(lower_dir, lower_dir), loopctl._writer_claim_path(sym_dir, sym_dir))
                ok_1sym, _, _ = loopctl._acquire_workdir_writer_claim(
                    sym_dir, sym_dir, run_id="run-sym", job_id="job-sym", harness="codex", backend="wrapper",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertFalse(ok_1sym, "Symlink alias of same physical directory MUST be blocked!")
                if upper_dir.exists() and os.path.samefile(lower_dir, upper_dir):
                    self.assertEqual(
                        loopctl._writer_claim_path(lower_dir, lower_dir),
                        loopctl._writer_claim_path(upper_dir, upper_dir),
                        "Case-insensitive alias MUST map to the exact same claim path!",
                    )
                    ok_1up, _, _ = loopctl._acquire_workdir_writer_claim(
                        upper_dir, upper_dir, run_id="run-up", job_id="job-up", harness="codex", backend="wrapper",
                        claude_agents_checked=(True, [], ""),
                    )
                    self.assertFalse(ok_1up, "Case-insensitive alias MUST NOT allow dual write!")
                os.killpg(sleeper_1.pid, signal.SIGKILL)
                sleeper_1.wait(timeout=3)
                loopctl._release_workdir_writer_claim(lower_dir, lower_dir, job_id="job-1a", spawn_token=tok_1a)

                # ── #2/#7: Cleanup with runtime_root misconfigured as parent (~/.cache/harness-loop) preserves
                #          nested active runtime lease, reply-tmp plaintext, and embedded custom .writers.lock! ──
                nested_job_dir = rt_dir / "run-active" / "job-live-2"
                nested_job_dir.mkdir(parents=True)
                (nested_job_dir / "auth.json").write_text('{"secret":"live"}', encoding="utf-8")
                sleeper_2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                spawned_procs.append(sleeper_2)
                (nested_job_dir / pf.RUNTIME_LEASE_FILE).write_text(
                    json.dumps({
                        "job_id": "job-live-2", "harness": "codex", "backend": "wrapper",
                        "state": "RUNNING", "worker_pid": sleeper_2.pid, "worker_pgid": sleeper_2.pid,
                        "lease_token": "lt-2", "lease_version": 1,
                    }),
                    encoding="utf-8",
                )
                reply_file_2 = pf.get_private_reply_path("run-active", "job-live-2", "last.raw.tmp")
                reply_file_2.write_text("in-flight raw reply", encoding="utf-8")
                custom_wr = cache_root / "custom-nested" / "sub-writers"
                custom_wr.mkdir(parents=True)
                (custom_wr / ".writers.lock").write_text("", encoding="utf-8")
                (custom_wr / "claim.json").write_text('{"job_id":"active"}', encoding="utf-8")

                # Run cleanup_all pointing at ancestor `cache_root` (even without env pointing to custom_wr!)
                clean_parent = pf.cleanup_run_runtimes_detailed(clean_all=True, runtime_root=cache_root)
                self.assertEqual(clean_parent["removed"], [], f"Ancestor cleanup MUST NOT delete unowned/nested subtrees: {clean_parent}")
                self.assertTrue((nested_job_dir / "auth.json").exists(), "Nested active runtime lease MUST survive ancestor cleanup!")
                self.assertTrue(reply_file_2.exists(), "Active reply-tmp file MUST survive ancestor cleanup!")
                self.assertTrue((custom_wr / "claim.json").exists(), "Embedded custom .writers.lock dir MUST survive cleanup!")
                with self.assertRaises(ValueError):
                    pf.cleanup_runtime_dir(rt_dir / "run-active", runtime_root=cache_root, force=True)
                os.killpg(sleeper_2.pid, signal.SIGKILL)
                sleeper_2.wait(timeout=3)
                pf.cleanup_private_reply_path(reply_file_2)

                # ── #3: `delegate --sync --no-tmux` killed mid-run -> `record --event abort` kills worker + frees claim! ──
                repo3 = root / "repo-sync-3"
                repo3.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo3, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo3, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo3, check=True)
                (repo3 / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo3 / "main.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "main.py"], cwd=repo3, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo3, check=True)

                fbin3 = root / "bin-sync-3"
                fbin3.mkdir()
                sync_worker_pid_file = root / "sync-worker.pid"
                fake_codex_3 = fbin3 / "codex"
                fake_codex_3.write_text(
                    f"#!/usr/bin/env python3\n"
                    f"import os, pathlib, time\n"
                    f"pathlib.Path({str(sync_worker_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                    f"time.sleep(30)\n",
                    encoding="utf-8",
                )
                fake_codex_3.chmod(0o755)
                env3 = dict(
                    os.environ,
                    PATH=f"{fbin3}:{os.environ.get('PATH', '')}",
                    HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )
                init3 = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo3), "--slug", "sync-abort", "--json"],
                        env=env3, text=True,
                    )
                )
                run_dir3 = Path(init3["run_dir"])
                del_sync_proc = subprocess.Popen(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo3), "--run-id", run_dir3.name,
                        "--from", "agy", "--to", "codex", "--sync", "--no-tmux",
                        "--prompt", "sleep task", "--timeout", "30", "--json",
                    ],
                    env=env3,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                spawned_procs.append(del_sync_proc)
                dl_3 = time.monotonic() + 8.0
                while time.monotonic() < dl_3 and not sync_worker_pid_file.exists():
                    time.sleep(0.05)
                self.assertTrue(sync_worker_pid_file.exists(), "sync --no-tmux worker did not start")
                worker_pid_3 = int(sync_worker_pid_file.read_text(encoding="utf-8").strip())
                # Hard-kill ONLY the `delegate --sync --no-tmux` launcher!
                os.kill(del_sync_proc.pid, signal.SIGKILL)
                del_sync_proc.wait(timeout=3)
                # Now run `record --event abort` -> MUST kill the surviving worker via shared-PGID wrapper!
                ab3 = subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "record",
                        "--repo", str(repo3), "--run-id", run_dir3.name,
                        "--role", "user", "--event", "abort", "--summary", "abort orphaned sync", "--json",
                    ],
                    env=env3, capture_output=True, text=True, check=False,
                )
                self.assertEqual(ab3.returncode, 0, ab3.stdout + ab3.stderr)
                self.assertFalse(loopctl.is_pid_alive(worker_pid_3), "sync --no-tmux worker MUST be dead after abort!")
                self.assertEqual(loopctl.load_manifest(run_dir3)["phase"], "ABORTED")

                # ── #4: Failed pre-launch Claude agents query MUST NOT treat existing same-named agent as newly created! ──
                repo = root / "repo-main"
                repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)
                head_a = loopctl.git_head_full(repo)

                run_dir = repo / ".agent-loop" / "20261209-r7-inv"
                run_dir.mkdir(parents=True)
                (run_dir / "events.jsonl").write_text("", encoding="utf-8")
                loopctl.save_manifest(
                    run_dir,
                    {
                        "run_id": run_dir.name,
                        "slug": "r7-inv",
                        "base_commit": head_a[:7],
                        "base_commit_full": head_a,
                        "phase": "PLANNING",
                        "verdict": "PENDING",
                        "round": 0,
                        "max_rounds": 2,
                        "delivery_generation": 1,
                        "jobs": [],
                    },
                )
                ok_res_4, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, run_dir, job_id="cc-fail-snap-4", harness="claude", workdir=repo, branch="main",
                    spawn_token="tok-4f", from_role="agy", is_rework=False, force=False,
                    session_name="dup-name", backend="claude_bg",
                )
                self.assertTrue(ok_res_4)
                stopped_4: list[str] = []
                orig_q4 = loopctl.query_claude_agents_checked
                orig_s4 = loopctl._stop_job_worker_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "ext99999", "sessionId": "sid-ext99", "name": "dup-name", "cwd": str(repo), "status": "busy", "state": "running"}],
                        "",
                    )
                    loopctl._stop_job_worker_checked = lambda jm, h, w, s: (
                        stopped_4.append(str(jm.get("bg_id") or "")),
                        (True, False, ""),
                    )[1]
                    ok_4f, err_4f = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, run_dir, repo, job_id="cc-fail-snap-4", spawn_token="tok-4f",
                        harness="claude", backend="claude_bg", session_name="dup-name",
                        pre_existing_claude_ids=set(),
                        pre_claude_snapshot_ok=False,
                    )
                    self.assertFalse(ok_4f, "Failed pre-launch snapshot MUST fail closed instead of stopping by name!")
                    self.assertIn("ambiguous_claude_agent_after_lost_ack", err_4f)
                    self.assertEqual(stopped_4, [], "Existing same-named agent MUST NOT be stopped when pre-launch query failed!")
                    j_4f = next(j for j in loopctl.load_manifest(run_dir)["jobs"] if j["job_id"] == "cc-fail-snap-4")
                    self.assertFalse(j_4f.get("bg_id"), "Ambiguous existing agent MUST NOT be persisted onto new slot!")
                finally:
                    loopctl.query_claude_agents_checked = orig_q4
                    loopctl._stop_job_worker_checked = orig_s4
                loopctl._cancel_reserved_dispatch_slot(repo, run_dir, job_id="cc-fail-snap-4", spawn_token="tok-4f", final_status="CANCELLED")

                # ── #6/#9: Late events after DONE MUST NOT bump delivery_generation or erase PASS / UX! ──
                m_done = loopctl.load_manifest(run_dir)
                m_done["jobs"] = []
                m_done["delivery_generation"] = 2
                m_done["phase"] = "POST_VERIFIER"
                loopctl.save_manifest(run_dir, m_done)
                loopctl.append_event(
                    repo, run_dir, role="codex", event="verifier_audit", summary="PASS", body="",
                    verdict="PASS", pinned_head_full=head_a,
                )
                loopctl.append_event(
                    repo, run_dir, role="agy", event="ux_walkthrough", summary="UX ok", body="",
                    pinned_head_full=head_a,
                )
                rc_done = loopctl.cmd_record(
                    loopctl.argparse.Namespace(
                        repo=str(repo), run_id=run_dir.name, role="agy", event="signoff",
                        summary="done", body="", body_file=None, phase=None, verdict=None,
                        commits=None, skip_ux=False, allow_dirty=False, allow_squashed=False,
                        audit_stage="none", force=False, no_stop_workers=False, json=True,
                    )
                )
                self.assertEqual(rc_done, 0)
                # Late non-force delegate_task / delivery / rework event arrives after DONE!
                loopctl.append_event(
                    repo, run_dir, role="agy", event="delegate_task", summary="late dispatch", body="",
                    phase="CODEX_EXECUTING", verdict="PENDING", terminal_reason="",
                )
                m_after_late = loopctl.load_manifest(run_dir)
                self.assertEqual(m_after_late["phase"], "DONE")
                self.assertEqual(m_after_late["verdict"], "PASS", "Late event after DONE MUST NOT wipe verdict!")
                self.assertEqual(m_after_late["delivery_generation"], 2, "Late event after DONE MUST NOT bump delivery_generation!")
                self.assertEqual(m_after_late["ux_generation"], 2, "Late event after DONE MUST NOT wipe ux_generation!")
                self.assertEqual(m_after_late["signed_off_head_full"], head_a)

                # ── Suggestion 1: `watch --all-active` MUST include write job with unreconciled exit_file! ──
                ex_unrec = run_dir / "jobs" / "cx-unrec-s1.exit.json"
                ex_unrec.parent.mkdir(parents=True, exist_ok=True)
                ex_unrec.write_text(json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True}), encoding="utf-8")
                m_s1 = {
                    "jobs": [
                        {"job_id": "cx-unrec-s1", "harness": "codex", "mode": "write", "status": "RUNNING", "exit_file": str(ex_unrec)},
                        {"job_id": "cx-done-s1", "harness": "codex", "mode": "write", "status": "COMPLETED", "exit_file": str(ex_unrec)},
                    ]
                }
                selected_all = loopctl._select_wave_jobs(
                    m_s1, loopctl.argparse.Namespace(jobs="", wave="", all_active=True)
                )
                self.assertEqual([j["job_id"] for j in selected_all], ["cx-unrec-s1"])

                # ── #8: Default `signoff --audit-stage auto` catches non-ASCII frontend file AND sparse-hidden report! ──
                # (a) Non-ASCII frontend file without GUI report -> auto audit MUST run and block signoff!
                (repo / "frontend" / "src").mkdir(parents=True)
                (repo / "frontend" / "src" / "页面.tsx").write_text("export const P = () => null;\n", encoding="utf-8")
                subprocess.run(["git", "add", "frontend/src/页面.tsx"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: non-ascii frontend page"], cwd=repo, check=True)
                head_fe = loopctl.git_head_full(repo)
                m_fe = loopctl.load_manifest(run_dir)
                m_fe["phase"] = "POST_VERIFIER"
                m_fe["jobs"] = []
                loopctl.save_manifest(run_dir, m_fe)
                loopctl.append_event(
                    repo, run_dir, role="codex", event="verifier_audit", summary="PASS fe", body="",
                    verdict="PASS", pinned_head_full=head_fe,
                )
                rc_fe = loopctl.cmd_record(
                    loopctl.argparse.Namespace(
                        repo=str(repo), run_id=run_dir.name, role="agy", event="signoff",
                        summary="signoff fe", body="", body_file=None, phase=None, verdict=None,
                        commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                        audit_stage="auto", force=False, no_stop_workers=False, json=True,
                    )
                )
                self.assertEqual(rc_fe, 2, "Default auto signoff MUST NOT skip audit on non-ASCII frontend/src/页面.tsx!")
                self.assertNotEqual(loopctl.load_manifest(run_dir)["phase"], "DONE")

                # (b) Sparse-checkout hidden failing CLI report -> auto audit MUST run from pinned Git tree and block!
                repo_sp = root / "repo-sparse-signoff"
                repo_sp.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo_sp, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo_sp, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_sp, check=True)
                (repo_sp / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo_sp / "README.md").write_text("base\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "README.md"], cwd=repo_sp, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=repo_sp, check=True)
                base_sp = loopctl.git_head_full(repo_sp)
                (repo_sp / "backend").mkdir()
                (repo_sp / "backend" / "svc.py").write_text("a = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "backend/svc.py"], cwd=repo_sp, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: backend"], cwd=repo_sp, check=True)
                (repo_sp / "e2e" / "reports").mkdir(parents=True)
                (repo_sp / "e2e" / "reports" / "cli-report.json").write_text(
                    json.dumps({"passed": 2, "failed": 1}), encoding="utf-8"
                )
                subprocess.run(["git", "add", "e2e/reports/cli-report.json"], cwd=repo_sp, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "test: failing cli report"], cwd=repo_sp, check=True)
                subprocess.run(["git", "sparse-checkout", "set", "--no-cone", "/.gitignore", "/README.md", "/backend/"], cwd=repo_sp, check=True)
                self.assertFalse((repo_sp / "e2e" / "reports").exists())
                head_sp = loopctl.git_head_full(repo_sp)
                rd_sp = repo_sp / ".agent-loop" / "20261209-sp"
                rd_sp.mkdir(parents=True)
                (rd_sp / "events.jsonl").write_text("", encoding="utf-8")
                loopctl.save_manifest(
                    rd_sp,
                    {
                        "run_id": rd_sp.name, "slug": "sp", "base_commit": base_sp[:7],
                        "base_commit_full": base_sp, "phase": "POST_VERIFIER", "verdict": "PENDING",
                        "round": 0, "max_rounds": 2, "delivery_generation": 0, "jobs": [],
                    },
                )
                loopctl.append_event(
                    repo_sp, rd_sp, role="codex", event="verifier_audit", summary="PASS", body="",
                    verdict="PASS", pinned_head_full=head_sp,
                )
                rc_sp = loopctl.cmd_record(
                    loopctl.argparse.Namespace(
                        repo=str(repo_sp), run_id=rd_sp.name, role="agy", event="signoff",
                        summary="signoff sp", body="", body_file=None, phase=None, verdict=None,
                        commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                        audit_stage="auto", force=False, no_stop_workers=False, json=True,
                    )
                )
                self.assertEqual(rc_sp, 2, "Default auto signoff MUST detect sparse-hidden failing report in pinned Git tree!")
                self.assertNotEqual(loopctl.load_manifest(rd_sp)["phase"], "DONE")

                # ── #12a: Initial git_head_full timeout MUST abort signoff immediately (no drift to B)! ──
                orig_head_fn = loopctl.git_head_full
                head_calls = [0]
                def _fail_first_head(r: Path) -> str:
                    head_calls[0] += 1
                    if head_calls[0] == 1:
                        return ""
                    return orig_head_fn(r)
                try:
                    loopctl.git_head_full = _fail_first_head
                    rc_12a = loopctl.cmd_record(
                        loopctl.argparse.Namespace(
                            repo=str(repo_sp), run_id=rd_sp.name, role="agy", event="signoff",
                            summary="signoff pin fail", body="", body_file=None, phase=None, verdict=None,
                            commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                            audit_stage="full", force=False, no_stop_workers=False, json=True,
                        )
                    )
                finally:
                    loopctl.git_head_full = orig_head_fn
                self.assertEqual(rc_12a, 2, "Initial HEAD pin failure MUST abort signoff immediately!")
                self.assertEqual(head_calls[0], 1, "Downstream audit/gate MUST NOT re-read HEAD after initial pin failure!")

                # ── #12b: Concurrent `status` subprocess NEVER observes transient unverified DONE before rollback! ──
                (repo / "app.py").write_text("v = 10\n", encoding="utf-8")
                subprocess.run(["git", "commit", "-q", "-am", "feat: prep 12b"], cwd=repo, check=True)
                head_12b = loopctl.git_head_full(repo)
                m_12b = loopctl.load_manifest(run_dir)
                m_12b["phase"] = "POST_VERIFIER"
                m_12b["jobs"] = []
                loopctl.save_manifest(run_dir, m_12b)
                loopctl.append_event(
                    repo, run_dir, role="codex", event="verifier_audit", summary="PASS 12b", body="",
                    verdict="PASS", pinned_head_full=head_12b,
                )
                orig_save_12b = loopctl.save_manifest
                status_observed: list[dict[str, Any]] = []
                status_started = threading.Event()
                injected_12b = [False]

                def _status_reader_subproc() -> None:
                    status_started.set()
                    out_s = subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo), "--run-id", run_dir.name],
                        text=True,
                    )
                    status_observed.append(json.loads(out_s))

                def _slow_save_and_move_head(rd: Path, m_obj: dict[str, Any]) -> None:
                    orig_save_12b(rd, m_obj)
                    if not injected_12b[0] and m_obj.get("phase") == "SIGNING_OFF":
                        injected_12b[0] = True
                        t = threading.Thread(target=_status_reader_subproc)
                        t.start()
                        status_started.wait(timeout=2.0)
                        time.sleep(0.25)
                        (repo / "app.py").write_text("v = 11\n", encoding="utf-8")
                        subprocess.run(["git", "commit", "-q", "-am", "feat: move head during commit window"], cwd=repo, check=True)
                        # Let thread finish after rollback releases lock
                        self._tmp_status_thread = t

                try:
                    loopctl.save_manifest = _slow_save_and_move_head
                    rc_12b = loopctl.cmd_record(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=run_dir.name, role="agy", event="signoff",
                            summary="signoff 12b", body="", body_file=None, phase=None, verdict=None,
                            commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                            audit_stage="none", force=False, no_stop_workers=False, json=True,
                        )
                    )
                finally:
                    loopctl.save_manifest = orig_save_12b
                    if hasattr(self, "_tmp_status_thread"):
                        self._tmp_status_thread.join(timeout=5.0)
                        delattr(self, "_tmp_status_thread")
                self.assertEqual(rc_12b, 2)
                self.assertEqual(len(status_observed), 1)
                self.assertNotEqual(
                    status_observed[0]["phase"],
                    "DONE",
                    "Concurrent `status` MUST wait for `_manifest_lock` and NEVER observe unverified transient DONE!",
                )

                # ── #8 (install.sh): Rollback MUST preserve local tracked edits created after `git pull --ff-only`! ──
                inst_script = Path(__file__).resolve().parent.parent / "install.sh"
                rem8 = root / "rem8.git"
                subprocess.run(["git", "init", "--bare", "-q", str(rem8)], check=True)
                seed8 = root / "seed8"
                subprocess.run(["git", "clone", "-q", str(rem8), str(seed8)], check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=seed8, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=seed8, check=True)
                (seed8 / "SKILL.md").write_text("v1\n", encoding="utf-8")
                subprocess.run(["git", "add", "SKILL.md"], cwd=seed8, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=seed8, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed8, check=True)

                fh8 = root / "home8"
                canon8 = fh8 / ".agents" / "skills" / "harness-loop"
                canon8.parent.mkdir(parents=True)
                subprocess.run(["git", "clone", "-q", str(rem8), str(canon8)], check=True)

                (seed8 / "SKILL.md").write_text("v2\n", encoding="utf-8")
                subprocess.run(["git", "commit", "-q", "-am", "v2"], cwd=seed8, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed8, check=True)

                # Fake `ln` modifies tracked SKILL.md (simulating concurrent local edit after pull!) then fails
                fbin8 = root / "fbin8"
                fbin8.mkdir()
                fake_ln8 = fbin8 / "ln"
                fake_ln8.write_text(
                    f"#!/usr/bin/env bash\n"
                    f"echo 'user local edit' >> '{canon8}/SKILL.md'\n"
                    f"echo 'simulated ln fail' >&2\n"
                    f"exit 1\n",
                    encoding="utf-8",
                )
                fake_ln8.chmod(0o755)
                det8 = root / "det-install-8.sh"
                det8.write_text(inst_script.read_text(encoding="utf-8"), encoding="utf-8")
                p8 = subprocess.run(
                    ["bash", str(det8)],
                    env=dict(os.environ, HOME=str(fh8), PATH=f"{fbin8}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p8.returncode, 0)
                self.assertIn(
                    "user local edit",
                    (canon8 / "SKILL.md").read_text(encoding="utf-8"),
                    "install.sh rollback MUST preserve local tracked edits created after pull!",
                )
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv

    def test_r7_r8_all_8_invariants_cleanup_ctrlc_sendcc_late_nogit_tmux_install(self) -> None:
        """R7/R8 real-behavior regression tests for all 8 BLOCKING findings + live TIMEOUT --all-active."""
        import provider_failover as pf
        import threading

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            spawned_procs: list[subprocess.Popen[Any]] = []
            try:
                cache_root = root / "cache-r8"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)

                # ── #1/#2: Unindexed Claude lease using case alias STILL matches live agent by physical inode! ──
                low_wd = root / "claude-case-wd"
                low_wd.mkdir()
                up_wd = root / "CLAUDE-CASE-WD"
                if up_wd.exists() and os.path.samefile(low_wd, up_wd):
                    lease_case = {
                        "harness": "claude", "backend": "claude_bg", "state": "STARTING",
                        "workdir": str(up_wd), "repo": str(up_wd), "owner_pid": 999999999,
                    }
                    is_act_case = loopctl._is_runtime_lease_active_global(
                        rt_dir / "r" / "j",
                        lease_case,
                        claude_all_checked=(True, [{"id": "cc1", "cwd": str(low_wd), "status": "busy", "state": "running"}], ""),
                    )
                    self.assertTrue(is_act_case, "Case-alias unindexed Claude lease MUST stay protected!")

                # ── #2/#7: `.staging-assets` is NEVER deleted; verified legacy 92f44f0 dirs CAN be cleaned safely! ──
                fake_staging = cache_root / "misc" / ".staging-assets"
                fake_staging.mkdir(parents=True)
                (fake_staging / "keep.txt").write_text("user asset", encoding="utf-8")
                res_anc = pf.cleanup_run_runtimes_detailed(clean_all=True, runtime_root=cache_root)
                self.assertTrue((fake_staging / "keep.txt").exists(), "Non-runtime `.staging-assets` MUST NEVER be deleted!")

                leg_cc = rt_dir / "old-run" / "legacy-cc"
                leg_cc.mkdir(parents=True)
                (leg_cc / "claude-settings.json").write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-old"}}), encoding="utf-8")
                leg_cx = rt_dir / "old-run" / "legacy-cx"
                (leg_cx / "codex_home").mkdir(parents=True)
                (leg_cx / "codex_home" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
                # Without manifest authorization, layout-resembling dirs MUST NEVER be deleted!
                res_leg_unauth = pf.cleanup_run_runtimes_detailed(
                    clean_all=True, runtime_root=rt_dir, is_dir_active_fn=lambda _p, _l: False
                )
                self.assertEqual(res_leg_unauth["removed"], [])
                self.assertTrue(leg_cc.exists() and leg_cx.exists())
                # Protected when manifest-authorized AND callback says active
                res_leg_act = pf.cleanup_run_runtimes_detailed(
                    clean_all=True, runtime_root=rt_dir,
                    authorized_legacy_dirs=[str(leg_cc), str(leg_cx)],
                    is_dir_active_fn=lambda _p, _l: True,
                )
                self.assertEqual(res_leg_act["removed"], [])
                self.assertTrue(leg_cc.exists() and leg_cx.exists())
                # Cleaned when manifest-authorized AND callback confirms stopped
                res_leg_ok = pf.cleanup_run_runtimes_detailed(
                    clean_all=True, runtime_root=rt_dir,
                    authorized_legacy_dirs=[str(leg_cc), str(leg_cx)],
                    is_dir_active_fn=lambda _p, _l: False,
                )
                self.assertFalse(leg_cc.exists(), "Stopped manifest-authorized legacy Claude runtime dir MUST be cleanable!")
                self.assertFalse(leg_cx.exists(), "Stopped manifest-authorized legacy Codex runtime dir MUST be cleanable!")
                # Also verify single cleanup_runtime_dir(..., force=True, authorized_legacy=True) cleans authorized legacy dir
                leg_cc2 = rt_dir / "old-run2" / "legacy-cc2"
                leg_cc2.mkdir(parents=True)
                (leg_cc2 / "claude-settings.json").write_text(json.dumps({"env": {"K": "V"}}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    pf.cleanup_runtime_dir(leg_cc2, runtime_root=rt_dir, force=True)
                self.assertTrue(leg_cc2.exists(), "Unauthorized legacy dir MUST NOT be deleted even with force=True!")
                self.assertTrue(pf.cleanup_runtime_dir(leg_cc2, runtime_root=rt_dir, force=True, authorized_legacy=True))
                self.assertFalse(leg_cc2.exists())

                # ── #3: Ctrl-C (SIGINT) on `delegate --sync --no-tmux` AND `consult --no-tmux` kills real worker! ──
                repo3 = root / "repo-ctrlc"
                repo3.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo3, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo3, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo3, check=True)
                (repo3 / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo3 / "a.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "a.py"], cwd=repo3, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo3, check=True)

                fbin3 = root / "fbin-ctrlc"
                fbin3.mkdir()
                pid_del_marker = root / "del-ctrlc-worker.pid"
                pid_con_marker = root / "con-ctrlc-worker.pid"
                fake_codex = fbin3 / "codex"
                fake_codex.write_text(
                    "#!/usr/bin/env python3\n"
                    "import os, pathlib, sys, time\n"
                    "marker = os.environ.get('TEST_WORKER_PID_MARKER', '')\n"
                    "if marker: pathlib.Path(marker).write_text(str(os.getpid()), encoding='utf-8')\n"
                    "time.sleep(30)\n",
                    encoding="utf-8",
                )
                fake_codex.chmod(0o755)
                base_env3 = dict(
                    os.environ,
                    PATH=f"{fbin3}:{os.environ.get('PATH', '')}",
                    HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )
                init3 = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo3), "--slug", "ctrlc", "--json"],
                        env=base_env3, text=True,
                    )
                )
                rd3 = Path(init3["run_dir"])

                for sub_args, marker_p in (
                    (
                        ["delegate", "--repo", str(repo3), "--run-id", rd3.name, "--from", "agy", "--to", "codex",
                         "--sync", "--no-tmux", "--prompt", "hi", "--timeout", "30", "--json"],
                        pid_del_marker,
                    ),
                    (
                        ["consult", "--repo", str(repo3), "--run-id", rd3.name, "--from", "agy", "--to", "codex",
                         "--no-tmux", "--prompt", "hi", "--timeout", "30", "--json"],
                        pid_con_marker,
                    ),
                ):
                    p_sync = subprocess.Popen(
                        [sys.executable, "-B", str(LOOPCTL_PATH), *sub_args],
                        env=dict(base_env3, TEST_WORKER_PID_MARKER=str(marker_p)),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                    )
                    spawned_procs.append(p_sync)
                    dl = time.monotonic() + 8.0
                    while time.monotonic() < dl and not marker_p.exists():
                        time.sleep(0.05)
                    self.assertTrue(marker_p.exists(), f"Worker did not start for {sub_args[0]}")
                    wpid = int(marker_p.read_text(encoding="utf-8").strip())
                    time.sleep(0.15)
                    os.kill(p_sync.pid, signal.SIGINT)
                    p_sync.wait(timeout=8)
                    self.assertEqual(p_sync.returncode, 130, f"{sub_args[0]} SIGINT should return 130")
                    self.assertFalse(loopctl.is_pid_alive(wpid), f"{sub_args[0]} worker MUST die on Ctrl-C (SIGINT)!")

                # ── #4: `send-cc` lost ACK MUST NOT stop pre-existing agent sharing source session_id! ──
                stopped_4: list[str] = []
                orig_q4 = loopctl.query_claude_agents_checked
                orig_s4 = loopctl._stop_job_worker_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "old11111", "sessionId": "sid-shared-old", "name": "old", "cwd": str(repo3), "status": "busy", "state": "running"}],
                        "",
                    )
                    loopctl._stop_job_worker_checked = lambda jm, h, w, s: (
                        stopped_4.append(str(jm.get("bg_id") or "")), (True, False, "")
                    )[1]
                    ok_4, err_4 = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo3, rd3, repo3, job_id="send-cc-4", spawn_token="tok-s4",
                        harness="claude", backend="claude_bg", sid="sid-shared-old",
                        pre_existing_claude_ids={"old11111"},
                        pre_claude_snapshot_ok=True,
                    )
                    self.assertFalse(ok_4, "Pre-existing agent sharing source sid MUST fail closed as ambiguous!")
                    self.assertIn("ambiguous_claude_agent_after_lost_ack", err_4)
                    self.assertEqual(stopped_4, [], "Pre-existing agent sharing source sid MUST NEVER be stopped!")
                finally:
                    loopctl.query_claude_agents_checked = orig_q4
                    loopctl._stop_job_worker_checked = orig_s4

                # ── #6/#9: Late audit events do NOT split or forge signoff evidence; `_record_job_in_manifest` respects terminal freeze! ──
                head3 = loopctl.git_head_full(repo3)
                m_g = {
                    "phase": "DONE", "verdict": "PASS", "verdict_event": "verifier_audit",
                    "verdict_generation": 2, "verdict_head_full": head3, "delivery_generation": 2,
                    "base_commit": head3[:7], "base_commit_full": head3, "jobs": [],
                }
                evs_with_late_disp = [
                    {"event": "verifier_audit", "verdict": "PASS", "git_head_full": head3, "delivery_generation": 2},
                    {"event": "ux_walkthrough", "git_head_full": head3, "delivery_generation": 2},
                    {"event": "delegate_task", "git_head_full": head3, "delivery_generation": 2, "late_after_terminal": True},
                ]
                ok_lg, blockers_lg, _ = loopctl._evaluate_signoff_gate(
                    m_g, evs_with_late_disp, repo=repo3, skip_ux=False, pinned_head_full=head3
                )
                self.assertTrue(ok_lg, f"Late audit delegate_task MUST NOT invalidate prior PASS/UX: {blockers_lg}")

                evs_with_only_late_ux = [
                    {"event": "verifier_audit", "verdict": "PASS", "git_head_full": head3, "delivery_generation": 2},
                    {"event": "ux_walkthrough", "git_head_full": head3, "delivery_generation": 2, "late_after_terminal": True},
                ]
                ok_lux, _, _ = loopctl._evaluate_signoff_gate(
                    m_g, evs_with_only_late_ux, repo=repo3, skip_ux=False, pinned_head_full=head3
                )
                self.assertFalse(ok_lux, "Audit-only late ux_walkthrough MUST NOT satisfy signoff UX gate!")

                # `_record_job_in_manifest` after ESCALATED MUST NOT bump delivery_generation or clear verdict!
                m_esc = loopctl.load_manifest(rd3)
                m_esc["phase"] = "ESCALATED"
                m_esc["delivery_generation"] = 4
                m_esc["verdict"] = "PASS"
                m_esc["jobs"] = [{"job_id": "j-sync-esc", "harness": "codex", "mode": "write", "workdir": str(repo3), "status": "RUNNING"}]
                loopctl.save_manifest(rd3, m_esc)
                loopctl._record_job_in_manifest(
                    repo3, rd3,
                    {"job_id": "j-sync-esc", "harness": "codex", "mode": "write", "workdir": str(repo3), "status": "COMPLETED"},
                    harness="codex",
                )
                m_esc_after = loopctl.load_manifest(rd3)
                self.assertEqual(m_esc_after["delivery_generation"], 4, "Completed job after ESCALATED MUST NOT bump generation!")
                self.assertEqual(m_esc_after["verdict"], "PASS")

                # ── Suggestion: `watch --all-active` MUST include TIMEOUT write job whose worker is still alive! ──
                live_to = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                spawned_procs.append(live_to)
                m_to = {
                    "jobs": [
                        {"job_id": "cx-to-alive", "harness": "codex", "backend": "wrapper", "mode": "write",
                         "workdir": str(repo3), "status": "TIMEOUT", "pid": live_to.pid, "child_pgid": live_to.pid},
                    ]
                }
                sel_to = loopctl._select_wave_jobs(
                    m_to, loopctl.argparse.Namespace(jobs="", wave="", all_active=True), repo=repo3
                )
                self.assertEqual([j["job_id"] for j in sel_to], ["cx-to-alive"])
                os.killpg(live_to.pid, signal.SIGKILL)
                live_to.wait(timeout=3)

                # ── #8: `init` in non-Git dir (`NO_GIT`) -> later `git init` + failing report -> auto signoff MUST NOT skip! ──
                ng_dir = root / "nogit-to-git"
                ng_dir.mkdir()
                init_ng = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(ng_dir), "--slug", "ng2g", "--json"],
                        env=base_env3, text=True,
                    )
                )
                rd_ng = Path(init_ng["run_dir"])
                self.assertEqual(loopctl.load_manifest(rd_ng)["base_commit"], "NO_GIT")
                subprocess.run(["git", "init", "-q"], cwd=ng_dir, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=ng_dir, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=ng_dir, check=True)
                (ng_dir / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (ng_dir / "e2e" / "reports").mkdir(parents=True)
                (ng_dir / "e2e" / "reports" / "cli.json").write_text(json.dumps({"passed": 1, "failed": 1}), encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "e2e/reports/cli.json"], cwd=ng_dir, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: commit with failing report"], cwd=ng_dir, check=True)
                head_ng = loopctl.git_head_full(ng_dir)
                loopctl.append_event(
                    ng_dir, rd_ng, role="codex", event="verifier_audit", summary="PASS", body="",
                    verdict="PASS", pinned_head_full=head_ng,
                )
                rc_ng = loopctl.cmd_record(
                    loopctl.argparse.Namespace(
                        repo=str(ng_dir), run_id=rd_ng.name, role="agy", event="signoff",
                        summary="signoff ng", body="", body_file=None, phase=None, verdict=None,
                        commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                        audit_stage="auto", force=False, no_stop_workers=False, json=True,
                    )
                )
                self.assertEqual(rc_ng, 2, "Auto signoff MUST NOT skip audit when repo gained Git HEAD after NO_GIT init!")
                self.assertNotEqual(loopctl.load_manifest(rd_ng)["phase"], "DONE")

                # ── #12: `tmux status --json` NEVER observes transient unverified DONE during signoff commit boundary! ──
                m_ts = loopctl.load_manifest(rd3)
                m_ts["phase"] = "POST_VERIFIER"
                m_ts["jobs"] = []
                loopctl.save_manifest(rd3, m_ts)
                loopctl.append_event(
                    repo3, rd3, role="codex", event="verifier_audit", summary="PASS ts", body="",
                    verdict="PASS", pinned_head_full=head3,
                )
                orig_save_ts = loopctl.save_manifest
                tmux_obs: list[dict[str, Any]] = []
                tmux_started = threading.Event()
                inj_ts = [False]

                def _tmux_status_reader() -> None:
                    tmux_started.set()
                    out_t = subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "tmux", "status", "--repo", str(repo3), "--run-id", rd3.name, "--json"],
                        env=base_env3, text=True,
                    )
                    tmux_obs.append(json.loads(out_t))

                def _slow_save_ts(rd: Path, m_obj: dict[str, Any]) -> None:
                    orig_save_ts(rd, m_obj)
                    if not inj_ts[0] and m_obj.get("phase") == "SIGNING_OFF":
                        inj_ts[0] = True
                        t = threading.Thread(target=_tmux_status_reader)
                        t.start()
                        tmux_started.wait(timeout=2.0)
                        time.sleep(0.25)
                        (repo3 / "a.py").write_text("x = 2\n", encoding="utf-8")
                        subprocess.run(["git", "commit", "-q", "-am", "move head"], cwd=repo3, check=True)
                        self._tmp_ts_t = t

                try:
                    loopctl.save_manifest = _slow_save_ts
                    rc_ts = loopctl.cmd_record(
                        loopctl.argparse.Namespace(
                            repo=str(repo3), run_id=rd3.name, role="agy", event="signoff",
                            summary="signoff ts", body="", body_file=None, phase=None, verdict=None,
                            commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                            audit_stage="none", force=False, no_stop_workers=False, json=True,
                        )
                    )
                finally:
                    loopctl.save_manifest = orig_save_ts
                    if hasattr(self, "_tmp_ts_t"):
                        self._tmp_ts_t.join(timeout=5.0)
                        delattr(self, "_tmp_ts_t")
                self.assertEqual(rc_ts, 2)
                self.assertEqual(len(tmux_obs), 1)
                self.assertNotEqual(tmux_obs[0].get("phase"), "DONE", "`tmux status` MUST NOT observe unverified transient DONE!")

                # ── #8 (install.sh): Switching to a clean `topic` branch at B MUST NOT get reset to A! ──
                inst_script = Path(__file__).resolve().parent.parent / "install.sh"
                rem_br = root / "rem-br.git"
                subprocess.run(["git", "init", "--bare", "-q", str(rem_br)], check=True)
                seed_br = root / "seed-br"
                subprocess.run(["git", "clone", "-q", str(rem_br), str(seed_br)], check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=seed_br, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=seed_br, check=True)
                (seed_br / "SKILL.md").write_text("v1\n", encoding="utf-8")
                subprocess.run(["git", "add", "SKILL.md"], cwd=seed_br, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=seed_br, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed_br, check=True)

                fh_br = root / "home-br"
                canon_br = fh_br / ".agents" / "skills" / "harness-loop"
                canon_br.parent.mkdir(parents=True)
                subprocess.run(["git", "clone", "-q", str(rem_br), str(canon_br)], check=True)

                v1_br_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=canon_br, text=True).strip()
                (seed_br / "SKILL.md").write_text("v2\n", encoding="utf-8")
                subprocess.run(["git", "commit", "-q", "-am", "v2"], cwd=seed_br, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed_br, check=True)

                fbin_br = root / "fbin-br"
                fbin_br.mkdir()
                fake_ln_br = fbin_br / "ln"
                fake_ln_br.write_text(
                    f"#!/usr/bin/env bash\n"
                    f"git -C '{canon_br}' checkout -q -b topic\n"
                    f"echo 'simulated ln fail' >&2\n"
                    f"exit 1\n",
                    encoding="utf-8",
                )
                fake_ln_br.chmod(0o755)
                det_br = root / "det-install-br.sh"
                det_br.write_text(inst_script.read_text(encoding="utf-8"), encoding="utf-8")
                p_br = subprocess.run(
                    ["bash", str(det_br)],
                    env=dict(os.environ, HOME=str(fh_br), PATH=f"{fbin_br}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_br.returncode, 0)
                cur_br_name = subprocess.check_output(["git", "symbolic-ref", "--short", "HEAD"], cwd=canon_br, text=True).strip()
                cur_br_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=canon_br, text=True).strip()
                self.assertEqual(cur_br_name, "topic")
                self.assertEqual(cur_br_sha, v1_br_sha, "install.sh MUST NOT mutate or rewind `topic` when symlink mount fails!")
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv

    def test_r8_r9_all_6_invariants_auth_legacy_startup_sigint_multi_claude_blob_2pc_cas(self) -> None:
        """R8/R9 real-behavior regression tests for all 6 BLOCKING findings + 2 SUGGESTIONS."""
        import provider_failover as pf
        import threading

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            spawned_procs: list[subprocess.Popen[Any]] = []
            readonly_dirs: list[Path] = []
            try:
                cache_root = root / "cache-r9"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)

                # ── #2/#7: Layout-resembling user dirs under ancestor runtime_root are NEVER deleted;
                #           only manifest-recorded stopped legacy runtime_dir is cleaned by `providers cleanup --repo`! ──
                user_cc = cache_root / "my-project" / "claude-demo"
                user_cc.mkdir(parents=True)
                (user_cc / "claude-settings.json").write_text(
                    json.dumps({"env": {"K": "V"}, "permissions": {"allow": ["Read"]}}), encoding="utf-8"
                )
                user_cx = cache_root / "my-project" / "codex-demo"
                (user_cx / "codex_home").mkdir(parents=True)
                (user_cx / "codex_home" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
                (user_cx / "codex_home" / "notes.txt").write_text("user notes", encoding="utf-8")

                repo9 = root / "repo-r9"
                repo9.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo9, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo9, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo9, check=True)
                (repo9 / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo9 / "e2e" / "reports").mkdir(parents=True)
                (repo9 / "e2e" / "reports" / "cli.json").write_text(
                    json.dumps({"passed": 1, "failed": 1}), encoding="utf-8"
                )
                subprocess.run(["git", "add", ".gitignore", "e2e/reports/cli.json"], cwd=repo9, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init with failing report"], cwd=repo9, check=True)

                base_env9 = dict(
                    os.environ,
                    HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )
                init9 = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo9), "--slug", "r9", "--json"],
                        env=base_env9, text=True,
                    )
                )
                rd9 = Path(init9["run_dir"])
                # Register one stopped pre-lease legacy runtime_dir in manifest
                auth_legacy = rt_dir / rd9.name / "legacy-recorded-job"
                auth_legacy.mkdir(parents=True)
                (auth_legacy / "claude-settings.json").write_text(json.dumps({"env": {"K": "V"}}), encoding="utf-8")
                m9 = loopctl.load_manifest(rd9)
                m9["jobs"] = [{
                    "job_id": "legacy-recorded-job", "harness": "claude", "backend": "wrapper",
                    "status": "COMPLETED", "workdir": str(repo9), "runtime_dir": str(auth_legacy),
                }]
                loopctl.save_manifest(rd9, m9)

                # Run `providers cleanup --all` with ancestor runtime_root=cache_root -> user dirs MUST survive!
                p_anc = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "cleanup", "--all", "--json"],
                    env=dict(base_env9, HARNESS_LOOP_RUNTIME_DIR=str(cache_root)),
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_anc.returncode, 0, p_anc.stderr)
                self.assertTrue((user_cc / "claude-settings.json").exists(), "User dir with claude-settings.json MUST NEVER be deleted!")
                self.assertTrue((user_cx / "codex_home" / "notes.txt").exists(), "User dir with codex_home/config.toml MUST NEVER be deleted!")

                # Run `providers cleanup --repo repo9 --all` -> manifest-authorized stopped legacy dir IS cleaned!
                p_leg = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "cleanup", "--repo", str(repo9), "--all", "--json"],
                    env=base_env9, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_leg.returncode, 0, p_leg.stderr)
                self.assertFalse(auth_legacy.exists(), "Manifest-recorded stopped legacy runtime_dir MUST be cleaned!")

                # ── #8(a): `base == HEAD` with failing report in HEAD -> `signoff --audit-stage auto` MUST NOT skip! ──
                head9 = loopctl.git_head_full(repo9)
                m9b = loopctl.load_manifest(rd9)
                m9b["jobs"] = []
                loopctl.save_manifest(rd9, m9b)
                loopctl.append_event(
                    repo9, rd9, role="codex", event="verifier_audit", summary="PASS", body="",
                    verdict="PASS", pinned_head_full=head9,
                )
                rc_base_eq = loopctl.cmd_record(
                    loopctl.argparse.Namespace(
                        repo=str(repo9), run_id=rd9.name, role="agy", event="signoff",
                        summary="signoff base==HEAD", body="", body_file=None, phase=None, verdict=None,
                        commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                        audit_stage="auto", force=False, no_stop_workers=False, json=True,
                    )
                )
                self.assertEqual(rc_base_eq, 2, "Auto signoff on base==HEAD with committed failing report MUST FAIL!")
                self.assertNotEqual(loopctl.load_manifest(rd9)["phase"], "DONE")

                # ── #8(b): Disk tampering (`failed=1 -> failed=0` on working tree) MUST NOT fool `audit_commits.py`! ──
                (repo9 / "e2e" / "reports" / "cli.json").write_text(
                    json.dumps({"passed": 1, "failed": 0}), encoding="utf-8"
                )
                audit_script = Path(__file__).resolve().parent / "audit_commits.py"
                p_tamp = subprocess.run(
                    [sys.executable, "-B", str(audit_script), "--repo", str(repo9), "--base", head9,
                     "--head", head9, "--allow-empty-range", "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_tamp.returncode, 0, "Tampered disk report MUST NOT override committed pinned_head blob!")
                tamp_data = json.loads(p_tamp.stdout)
                self.assertFalse(tamp_data["ok"])
                rep_chk = next(c for c in tamp_data["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertFalse(rep_chk["passed"])
                self.assertEqual(rep_chk["failed_reports"][0]["failed"], 1)
                # Restore clean working tree
                subprocess.run(["git", "checkout", "--", "e2e/reports/cli.json"], cwd=repo9, check=True)

                # ── #3: Startup-phase SIGINT during pid_file polling kills worker cleanly (0 orphans, exit 130)! ──
                fbin9 = root / "fbin-r9"
                fbin9.mkdir()
                startup_pid_marker = root / "startup-sigint-worker.pid"
                fake_codex9 = fbin9 / "codex"
                fake_codex9.write_text(
                    "#!/usr/bin/env python3\n"
                    "import os, pathlib, time\n"
                    "m = os.environ.get('TEST_STARTUP_MARKER', '')\n"
                    "if m: pathlib.Path(m).write_text(str(os.getpid()), encoding='utf-8')\n"
                    "time.sleep(30)\n",
                    encoding="utf-8",
                )
                fake_codex9.chmod(0o755)
                p_st = subprocess.Popen(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo9), "--run-id", rd9.name, "--from", "agy", "--to", "codex",
                        "--sync", "--no-tmux", "--prompt", "hi", "--timeout", "30", "--json",
                    ],
                    env=dict(base_env9, PATH=f"{fbin9}:{os.environ.get('PATH', '')}", TEST_STARTUP_MARKER=str(startup_pid_marker)),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                )
                spawned_procs.append(p_st)
                dl9 = time.monotonic() + 8.0
                while time.monotonic() < dl9 and not startup_pid_marker.exists():
                    time.sleep(0.02)
                self.assertTrue(startup_pid_marker.exists())
                wpid9 = int(startup_pid_marker.read_text(encoding="utf-8").strip())
                # Send SIGINT immediately upon worker spawn (during early startup/wait handoff)
                os.kill(p_st.pid, signal.SIGINT)
                p_st.wait(timeout=8)
                self.assertEqual(p_st.returncode, 130)
                self.assertFalse(loopctl.is_pid_alive(wpid9), "Startup-phase SIGINT MUST terminate worker cleanly!")

                # ── #4: Two brand-new busy same-named Claude agents after lost ACK -> stop NEITHER, fail closed! ──
                stopped_mc: list[str] = []
                orig_qmc = loopctl.query_claude_agents_checked
                orig_smc = loopctl._stop_job_worker_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [
                            {"id": "new11111", "name": "dup-worker", "cwd": str(repo9), "status": "busy", "state": "running"},
                            {"id": "new22222", "name": "dup-worker", "cwd": str(repo9), "status": "busy", "state": "running"},
                        ],
                        "",
                    )
                    loopctl._stop_job_worker_checked = lambda jm, h, w, s: (
                        stopped_mc.append(str(jm.get("bg_id") or "")), (True, False, "")
                    )[1]
                    ok_mc, err_mc = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo9, rd9, repo9, job_id="mc-job", spawn_token="tok-mc",
                        harness="claude", backend="claude_bg", session_name="dup-worker",
                        pre_existing_claude_ids=set(), pre_claude_snapshot_ok=True,
                    )
                    self.assertFalse(ok_mc, "Multiple new matching Claude agents MUST fail closed as ambiguous!")
                    self.assertIn("ambiguous_claude_agent_after_lost_ack", err_mc)
                    self.assertEqual(stopped_mc, [], "Ambiguous multi-candidate Claude agents MUST NEVER be stopped!")
                finally:
                    loopctl.query_claude_agents_checked = orig_qmc
                    loopctl._stop_job_worker_checked = orig_smc

                # ── #12: True 2PC — crash after Prepare leaves SIGNING_OFF (NEVER DONE!); HEAD move rolls back! ──
                m_2pc = loopctl.load_manifest(rd9)
                m_2pc["phase"] = "POST_VERIFIER"
                m_2pc["jobs"] = []
                loopctl.save_manifest(rd9, m_2pc)
                loopctl.append_event(
                    repo9, rd9, role="codex", event="verifier_audit", summary="PASS 2pc", body="",
                    verdict="PASS", pinned_head_full=head9,
                )
                orig_ghf = loopctl.git_head_full
                calls_ghf = [0]

                def _crash_on_verify(r: Path) -> str:
                    calls_ghf[0] += 1
                    # Simulate SIGKILL/crash right after Prepare wrote SIGNING_OFF, before Final Verify finishes
                    if calls_ghf[0] == 3:
                        raise RuntimeError("simulated_crash_during_2pc_verify")
                    return orig_ghf(r)

                try:
                    loopctl.git_head_full = _crash_on_verify
                    with self.assertRaisesRegex(RuntimeError, "simulated_crash_during_2pc_verify"):
                        loopctl.append_event(
                            repo9, rd9, role="agy", event="signoff", summary="2pc crash", body="",
                            phase="DONE", pinned_head_full=head9, expected_live_head_full=head9,
                        )
                finally:
                    loopctl.git_head_full = orig_ghf
                m_after_crash = loopctl.load_manifest(rd9)
                self.assertEqual(m_after_crash["phase"], "SIGNING_OFF", "Crash before Final Verify MUST leave SIGNING_OFF, NEVER DONE!")
                self.assertFalse(m_after_crash.get("signoff_verified"))
                self.assertNotIn("signed_off_head_full", m_after_crash)
                self.assertFalse(
                    any(e.get("event") == "signoff" for e in loopctl.load_events(rd9)),
                    "Interrupted 2PC Prepare MUST NOT leave a `signoff` row in events.jsonl!",
                )

                # And HEAD move right after Prepare rolls back cleanly to pre-signoff phase + truncates event!
                m_2pc["phase"] = "POST_VERIFIER"
                loopctl.save_manifest(rd9, m_2pc)
                orig_save_2pc = loopctl.save_manifest
                moved_2pc = [False]

                def _move_on_prepare(rd: Path, m_obj: dict[str, Any]) -> None:
                    orig_save_2pc(rd, m_obj)
                    if not moved_2pc[0] and m_obj.get("phase") == "SIGNING_OFF":
                        moved_2pc[0] = True
                        (repo9 / "extra.txt").write_text("drift\n", encoding="utf-8")
                        subprocess.run(["git", "add", "extra.txt"], cwd=repo9, check=True)
                        subprocess.run(["git", "commit", "-q", "-m", "drift during prepare"], cwd=repo9, check=True)

                try:
                    loopctl.save_manifest = _move_on_prepare
                    with self.assertRaisesRegex(RuntimeError, "rolled back"):
                        loopctl.append_event(
                            repo9, rd9, role="agy", event="signoff", summary="2pc drift", body="",
                            phase="DONE", pinned_head_full=head9, expected_live_head_full=head9,
                        )
                finally:
                    loopctl.save_manifest = orig_save_2pc
                self.assertTrue(moved_2pc[0])
                m_rolled = loopctl.load_manifest(rd9)
                self.assertEqual(m_rolled["phase"], "POST_VERIFIER", "HEAD move during 2PC Prepare MUST roll back manifest!")
                evs_rolled = loopctl.load_events(rd9)
                self.assertEqual(evs_rolled[-1]["event"], "signoff_reverted")

                # ── #8 (`install.sh` CAS rollback): concurrent commit v3 after merge MUST NOT be wiped! ──
                inst_script = Path(__file__).resolve().parent.parent / "install.sh"
                rem_cas = root / "rem-cas.git"
                subprocess.run(["git", "init", "--bare", "-q", str(rem_cas)], check=True)
                seed_cas = root / "seed-cas"
                subprocess.run(["git", "clone", "-q", str(rem_cas), str(seed_cas)], check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=seed_cas, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=seed_cas, check=True)
                (seed_cas / "SKILL.md").write_text("v1\n", encoding="utf-8")
                subprocess.run(["git", "add", "SKILL.md"], cwd=seed_cas, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=seed_cas, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed_cas, check=True)

                fh_cas = root / "home-cas"
                canon_cas = fh_cas / ".agents" / "skills" / "harness-loop"
                canon_cas.parent.mkdir(parents=True)
                subprocess.run(["git", "clone", "-q", str(rem_cas), str(canon_cas)], check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=canon_cas, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=canon_cas, check=True)

                (seed_cas / "SKILL.md").write_text("v2\n", encoding="utf-8")
                subprocess.run(["git", "commit", "-q", "-am", "v2"], cwd=seed_cas, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed_cas, check=True)

                fbin_cas = root / "fbin-cas"
                fbin_cas.mkdir()
                fake_ln_cas = fbin_cas / "ln"
                fake_ln_cas.write_text(
                    f"#!/usr/bin/env bash\n"
                    f"echo 'user-v3' > '{canon_cas}/user-v3.txt'\n"
                    f"git -C '{canon_cas}' add user-v3.txt\n"
                    f"git -C '{canon_cas}' commit -q -m 'concurrent user v3'\n"
                    f"echo 'simulated ln fail' >&2\n"
                    f"exit 1\n",
                    encoding="utf-8",
                )
                fake_ln_cas.chmod(0o755)
                det_cas = root / "det-install-cas.sh"
                det_cas.write_text(inst_script.read_text(encoding="utf-8"), encoding="utf-8")
                p_cas = subprocess.run(
                    ["bash", str(det_cas)],
                    env=dict(os.environ, HOME=str(fh_cas), PATH=f"{fbin_cas}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_cas.returncode, 0)
                self.assertTrue((canon_cas / "user-v3.txt").exists(), "install.sh CAS rollback MUST preserve concurrent commit v3!")
                last_msg = subprocess.check_output(["git", "log", "-1", "--format=%s"], cwd=canon_cas, text=True).strip()
                self.assertEqual(last_msg, "concurrent user v3")

                # ── Suggestion 1: Read-only run_dir (0o555) works cleanly for load_manifest, load_events, status, tmux status! ──
                lock_f = rd9 / ".manifest.lock"
                if lock_f.exists():
                    lock_f.chmod(0o444)
                rd9.chmod(0o555)
                readonly_dirs.append(rd9)
                m_ro = loopctl.load_manifest(rd9)
                self.assertEqual(m_ro["run_id"], rd9.name)
                evs_ro = loopctl.load_events(rd9)
                self.assertTrue(len(evs_ro) > 0)
                p_ro_st = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "tmux", "status", "--repo", str(repo9), "--run-id", rd9.name, "--json"],
                    env=base_env9, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_ro_st.returncode, 0, p_ro_st.stderr)

                # ── Suggestion 2: Serialized scope_dir creation avoids FileNotFoundError against empty-scope rmdir! ──
                import sqlite3
                db9 = root / "cc-switch-r9.db"
                conn9 = sqlite3.connect(str(db9))
                conn9.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, "
                    "website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, "
                    "meta TEXT DEFAULT '{}', is_current BOOLEAN DEFAULT 0, in_failover_queue BOOLEAN DEFAULT 0, "
                    "cost_multiplier TEXT DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT)"
                )
                conn9.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cc", "claude", "CC", json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-test-r9"}})),
                )
                conn9.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cx", "codex", "CX", json.dumps({"auth": {"OPENAI_API_KEY": "sk-test-cx9"}, "config": 'model = "gpt-6.2-sol"\n'})),
                )
                conn9.commit()
                conn9.close()

                conc_errors: list[Exception] = []
                def _hammer_cleanup() -> None:
                    for _ in range(25):
                        try:
                            pf.cleanup_run_runtimes_detailed(run_slug="race-scope", runtime_root=rt_dir)
                        except Exception as exc:
                            conc_errors.append(exc)
                t_c = threading.Thread(target=_hammer_cleanup)
                t_c.start()
                for idx in range(6):
                    r_cc = pf.materialize_claude_runtime(
                        "p-cc", run_slug="race-scope", job_id=f"jcc-{idx}", db_path=db9, runtime_root=rt_dir,
                    )
                    pf.release_runtime_lease(r_cc["runtime_dir"], job_id=f"jcc-{idx}")
                    r_cx = pf.materialize_codex_runtime(
                        "p-cx", workdir=repo9, run_slug="race-scope", job_id=f"jcx-{idx}", db_path=db9, runtime_root=rt_dir,
                    )
                    pf.release_runtime_lease(r_cx["runtime_dir"], job_id=f"jcx-{idx}")
                t_c.join(timeout=10.0)
                self.assertEqual(conc_errors, [], f"Concurrent scope creation vs empty-scope cleanup raised: {conc_errors}")
            finally:
                for rd_ro in readonly_dirs:
                    try:
                        rd_ro.chmod(0o755)
                        lf = rd_ro / ".manifest.lock"
                        if lf.exists():
                            lf.chmod(0o644)
                    except OSError:
                        pass
                for p in spawned_procs:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv


    def test_r9_r10_all_14_invariants_install_symlink_legacy_pgid_sync_cc_failover_watch_tmux_audit_2pc_ro_reply_snippet(self) -> None:
        """R9/R10 real-behavior regression tests covering all 14 BLOCKING findings + Suggestions 1, 2, 4."""
        import provider_failover as pf
        import sqlite3
        import threading

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            spawned_procs: list[subprocess.Popen[Any]] = []
            ro_dirs: list[Path] = []
            try:
                cache_root = root / "cache-r10"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)

                # ── #1/#2 + Suggestion 4: install.sh concurrency lock, private staging, and explicit upstream ──
                inst_script = Path(__file__).resolve().parent.parent / "install.sh"
                rem10 = root / "rem10.git"
                subprocess.run(["git", "init", "--bare", "-q", str(rem10)], check=True)
                seed10 = root / "seed10"
                subprocess.run(["git", "clone", "-q", str(rem10), str(seed10)], check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=seed10, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=seed10, check=True)
                (seed10 / "SKILL.md").write_text("v1\n", encoding="utf-8")
                (seed10 / "scripts").mkdir()
                (seed10 / "scripts" / "loopctl.py").write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")
                subprocess.run(["git", "add", "SKILL.md", "scripts/loopctl.py"], cwd=seed10, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=seed10, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed10, check=True)
                # (a) Concurrent first-time installers: second MUST NOT delete completed install!
                fh_conc = root / "home-conc"
                det_conc = root / "det-install-conc.sh"
                det_conc.write_text(inst_script.read_text(encoding="utf-8"), encoding="utf-8")
                env_conc = dict(os.environ, HOME=str(fh_conc), HARNESS_LOOP_REPO_URL=str(rem10))
                p_i1 = subprocess.Popen(["bash", str(det_conc)], env=env_conc, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                p_i2 = subprocess.Popen(["bash", str(det_conc)], env=env_conc, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                spawned_procs.extend([p_i1, p_i2])
                p_i1.wait(timeout=20)
                p_i2.wait(timeout=20)
                canon_conc = fh_conc / ".agents" / "skills" / "harness-loop"
                self.assertTrue((canon_conc / "SKILL.md").exists(), "Concurrent first-time installers MUST NOT delete canonical install!")
                # (b) No upstream tracking branch: installer MUST skip auto-update instead of merging FETCH_HEAD!
                subprocess.run(["git", "branch", "--unset-upstream"], cwd=canon_conc, check=True)
                v1_conc = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=canon_conc, text=True).strip()
                (seed10 / "SKILL.md").write_text("v2\n", encoding="utf-8")
                subprocess.run(["git", "commit", "-q", "-am", "v2"], cwd=seed10, check=True)
                subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=seed10, check=True)
                p_nou = subprocess.run(["bash", str(det_conc)], env=env_conc, capture_output=True, text=True, check=False)
                self.assertEqual(p_nou.returncode, 0, p_nou.stderr)
                self.assertEqual(
                    subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=canon_conc, text=True).strip(),
                    v1_conc,
                    "Branch without upstream MUST NOT merge arbitrary FETCH_HEAD!",
                )

                # ── #3 + Suggestion 2: Symlink legacy runtime dir NEVER transfers authorization to sibling folder! ──
                repo10 = root / "repo-r10"
                repo10.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo10, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo10, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo10, check=True)
                (repo10 / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo10 / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo10, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo10, check=True)
                base_env10 = dict(
                    os.environ,
                    HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )
                init10 = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo10), "--slug", "r10", "--json"],
                        env=base_env10, text=True,
                    )
                )
                rd10 = Path(init10["run_dir"])
                sibling_real = rt_dir / rd10.name / "ordinary-sibling"
                sibling_real.mkdir(parents=True)
                (sibling_real / "precious.txt").write_text("do not delete", encoding="utf-8")
                symlink_legacy = rt_dir / rd10.name / "legacy-symlink-job"
                os.symlink(str(sibling_real), str(symlink_legacy))
                m10 = loopctl.load_manifest(rd10)
                m10["jobs"] = [{
                    "job_id": "legacy-symlink-job", "harness": "codex", "backend": "",
                    "status": "COMPLETED", "workdir": str(repo10), "runtime_dir": str(symlink_legacy),
                }]
                loopctl.save_manifest(rd10, m10)
                auth_map = loopctl._collect_authorized_legacy_runtime_jobs(repo10)
                self.assertEqual(auth_map, {}, "Symlink legacy runtime_dir MUST NOT be authorized!")
                pf.cleanup_run_runtimes_detailed(
                    clean_all=True, runtime_root=rt_dir,
                    authorized_legacy_dirs=[str(symlink_legacy)],
                    is_dir_active_fn=lambda _p, _l: False,
                )
                self.assertTrue((sibling_real / "precious.txt").exists(), "Symlink destination sibling folder MUST survive cleanup!")
                with self.assertRaises(ValueError):
                    pf.cleanup_runtime_dir(symlink_legacy, runtime_root=rt_dir, force=True, authorized_legacy=True)
                self.assertTrue((sibling_real / "precious.txt").exists())

                # Suggestion 2: Materializer refuses to wipe occupied unowned directory!
                db10 = root / "cc-switch-r10.db"
                conn10 = sqlite3.connect(str(db10))
                conn10.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, "
                    "website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, "
                    "meta TEXT DEFAULT '{}', is_current BOOLEAN DEFAULT 0, in_failover_queue BOOLEAN DEFAULT 0, "
                    "cost_multiplier TEXT DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT)"
                )
                conn10.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cc10", "claude", "CC10", json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-test-r10"}})),
                )
                conn10.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cx10", "codex", "CX10", json.dumps({"auth": {"OPENAI_API_KEY": "sk-test-cx10"}, "config": 'model = "gpt-6.2-sol"\n'})),
                )
                conn10.commit()
                conn10.close()
                occ_dir = rt_dir / "occ-run" / "occ-job"
                occ_dir.mkdir(parents=True)
                (occ_dir / "keep.txt").write_text("user data", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "occupied/protected"):
                    pf.materialize_claude_runtime("p-cc10", run_slug="occ-run", job_id="occ-job", db_path=db10, runtime_root=rt_dir)
                self.assertTrue((occ_dir / "keep.txt").exists())

                # ── #4: Legacy PID-only `--no-tmux` job where leader exited but same-group child lives! ──
                leg_rt4 = rt_dir / rd10.name / "legacy-codex-orphan"
                leg_rt4.mkdir(parents=True)
                (leg_rt4 / "config.toml").write_text("model='gpt'\n", encoding="utf-8")
                child_pid_f = root / "legacy-child.pid"
                leader_proc = subprocess.Popen(
                    [
                        sys.executable, "-c",
                        f"import os, pathlib, subprocess, sys; "
                        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                        f"pathlib.Path({str(child_pid_f)!r}).write_text(str(p.pid))",
                    ],
                    env=dict(os.environ, CODEX_HOME=str(leg_rt4)),
                    start_new_session=True,
                )
                leader_pid = leader_proc.pid
                leader_proc.wait(timeout=5)
                dl_c = time.monotonic() + 3.0
                while time.monotonic() < dl_c and not child_pid_f.exists():
                    time.sleep(0.05)
                self.assertTrue(child_pid_f.exists())
                surv_child_pid = int(child_pid_f.read_text(encoding="utf-8").strip())
                try:
                    self.assertTrue(loopctl.is_pid_alive(surv_child_pid))
                    leg_job4 = {
                        "job_id": "legacy-codex-orphan", "harness": "codex", "backend": "",
                        "status": "STALLED", "pid": leader_pid, "workdir": str(repo10), "runtime_dir": str(leg_rt4),
                    }
                    lv4, _ = loopctl._probe_job_liveness(leg_job4, repo=repo10)
                    self.assertEqual(lv4, "ALIVE", "Legacy PID-only job with surviving same-group child MUST probe ALIVE!")
                    self.assertTrue(loopctl._is_legacy_job_active_checked(leg_rt4, leg_job4, repo=repo10))
                    stop4_ok, _, stop4_err = loopctl._stop_job_worker_checked(leg_job4, "codex", repo10, "")
                    self.assertTrue(stop4_ok, f"Legacy PID-only stop MUST kill same-group child: {stop4_err}")
                    self.assertFalse(loopctl.is_pid_alive(surv_child_pid))
                finally:
                    try:
                        os.killpg(leader_pid, signal.SIGKILL)
                    except OSError:
                        pass

                # ── #5: Exception during post-launch manifest/claim write stops live worker cleanly! ──
                fbin10 = root / "fbin-r10"
                fbin10.mkdir()
                m5_pid = root / "sync-err-worker.pid"
                (fbin10 / "codex").write_text(
                    "#!/usr/bin/env python3\n"
                    "import os, pathlib, time\n"
                    "m = os.environ.get('TEST_M5_PID', '')\n"
                    "if m: pathlib.Path(m).write_text(str(os.getpid()), encoding='utf-8')\n"
                    "time.sleep(30)\n",
                    encoding="utf-8",
                )
                (fbin10 / "codex").chmod(0o755)
                old_path = os.environ.get("PATH", "")
                os.environ["PATH"] = f"{fbin10}:{old_path}"
                os.environ["TEST_M5_PID"] = str(m5_pid)
                orig_rec_m = loopctl._record_job_in_manifest
                rec_calls = [0]
                def _fail_second_record(*a: Any, **kw: Any) -> Any:
                    rec_calls[0] += 1
                    if rec_calls[0] == 2:
                        raise OSError("simulated_manifest_write_failure")
                    return orig_rec_m(*a, **kw)
                try:
                    loopctl._record_job_in_manifest = _fail_second_record
                    with self.assertRaisesRegex(OSError, "simulated_manifest_write_failure"):
                        loopctl.cmd_consult(
                            loopctl.argparse.Namespace(
                                repo=str(repo10), run_id=rd10.name, from_role="agy", to="codex",
                                prompt="hi", prompt_file=None, summary="", label="", workdir="",
                                model="", reasoning_effort="", provider="", session_id="",
                                timeout=20, tmux=False, tmux_session="", dry_run=False, json=True, allow_nested=False,
                            )
                        )
                finally:
                    loopctl._record_job_in_manifest = orig_rec_m
                    os.environ["PATH"] = old_path
                    os.environ.pop("TEST_M5_PID", None)
                if m5_pid.exists():
                    w5_pid = int(m5_pid.read_text(encoding="utf-8").strip())
                    self.assertFalse(loopctl.is_pid_alive(w5_pid), "Post-launch manifest exception in consult MUST stop worker!")

                # ── #6: Claude lost ACK NEVER stops sole same-named new agent AND fails closed on empty lookup! ──
                stopped6: list[str] = []
                orig_q6 = loopctl.query_claude_agents_checked
                orig_s6 = loopctl._stop_job_worker_checked
                try:
                    loopctl._stop_job_worker_checked = lambda jm, h, w, s: (stopped6.append(str(jm.get("bg_id") or "")), (True, False, ""))[1]
                    # (a) Sole new agent named "Review" -> MUST NOT be stopped or persisted!
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True, [{"id": "ind99999", "sessionId": "sid-ind", "name": "Review", "cwd": str(repo10), "status": "busy", "state": "running"}], ""
                    )
                    ok6a, err6a = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo10, rd10, repo10, job_id="cc-rev-6", spawn_token="tok-6a",
                        harness="claude", backend="claude_bg", session_name="Review",
                        pre_existing_claude_ids=set(), pre_claude_snapshot_ok=True,
                    )
                    self.assertFalse(ok6a)
                    self.assertIn("ambiguous_claude_agent_after_lost_ack", err6a)
                    self.assertEqual(stopped6, [], "Sole independent same-named Claude agent MUST NOT be stopped on lost ACK!")
                    # (b) Empty lookup on lost ACK -> MUST still fail closed!
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [], "")
                    ok6b, err6b = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo10, rd10, repo10, job_id="cc-rev-6b", spawn_token="tok-6b",
                        harness="claude", backend="claude_bg", session_name="Review",
                        pre_existing_claude_ids=set(), pre_claude_snapshot_ok=True,
                    )
                    self.assertFalse(ok6b, "Empty agents lookup on lost ACK MUST fail closed!")
                    self.assertIn("uncertain_claude_bg_launch_without_bg_id", err6b)
                finally:
                    loopctl.query_claude_agents_checked = orig_q6
                    loopctl._stop_job_worker_checked = orig_s6

                # ── #7: Failover Ctrl-C during Tier-1 probe rolls back IN_PROGRESS & STARTING rejection does not arm cancel! ──
                m7 = loopctl.load_manifest(rd10)
                live_l = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                spawned_procs.append(live_l)
                m7["jobs"] = [
                    {"job_id": "src-starting-7", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo10), "status": "STARTING", "launcher_pid": live_l.pid},
                    {"job_id": "src-stalled-7", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo10), "status": "STALLED", "pid": 0, "session_id": "sid-fo-7"},
                ]
                loopctl.save_manifest(rd10, m7)
                old_db_env = os.environ.get(pf.CC_SWITCH_DB_ENV)
                os.environ[pf.CC_SWITCH_DB_ENV] = str(db10)
                try:
                    fo_start = loopctl._execute_failover(
                        repo=repo10, run_dir=rd10, manifest=m7, old_job=m7["jobs"][0],
                        harness="codex", workdir=repo10, session_id="", to_provider_spec="CX10",
                        reason="test starting",
                    )
                    self.assertFalse(fo_start["ok"])
                    self.assertEqual(fo_start["reason"], "source_job_still_starting")
                    j_st_after = next(j for j in loopctl.load_manifest(rd10)["jobs"] if j["job_id"] == "src-starting-7")
                    self.assertFalse(j_st_after.get("cancel_requested"), "Rejected STARTING failover MUST NOT leave cancel_requested armed!")

                    # KeyboardInterrupt during Tier-1 probe rolls back failover_state (NOT wedged IN_PROGRESS!)
                    orig_spawn7 = loopctl._spawn_worker_job
                    orig_probe7 = loopctl._probe_tier1_resume
                    orig_stop7 = loopctl._stop_job_worker_checked
                    stopped7: list[str] = []
                    try:
                        loopctl._spawn_worker_job = lambda **kw: {
                            "ok": True,
                            "job_meta": {
                                "job_id": kw["job_id"], "harness": "codex", "backend": "wrapper", "mode": "write",
                                "workdir": str(repo10), "status": "RUNNING", "session_id": "sid-fo-7",
                            },
                            "tmux_info": {},
                        }
                        def _kb_probe(*_a: Any, **_kw: Any) -> tuple[str, dict[str, Any]]:
                            raise KeyboardInterrupt("simulated Ctrl-C during Tier-1 probe")
                        loopctl._probe_tier1_resume = _kb_probe
                        loopctl._stop_job_worker_checked = lambda jm, h, w, s, **_kw: (stopped7.append(str(jm.get("job_id") or "")), (True, False, ""))[1]
                        with self.assertRaises(KeyboardInterrupt):
                            loopctl._execute_failover(
                                repo=repo10, run_dir=rd10, manifest=loopctl.load_manifest(rd10),
                                old_job=m7["jobs"][1], harness="codex", workdir=repo10,
                                session_id="sid-fo-7", to_provider_spec="CX10",
                                reason="test ctrl-c", resume_probe_seconds=2.0,
                            )
                    finally:
                        loopctl._spawn_worker_job = orig_spawn7
                        loopctl._probe_tier1_resume = orig_probe7
                        loopctl._stop_job_worker_checked = orig_stop7
                    j_fo_after = next(j for j in loopctl.load_manifest(rd10)["jobs"] if j["job_id"] == "src-stalled-7")
                    self.assertEqual(j_fo_after.get("failover_state", ""), "", "KeyboardInterrupt MUST clear failover_state=IN_PROGRESS!")
                    self.assertTrue(len(stopped7) >= 1, "KeyboardInterrupt MUST stop launched replacement worker!")
                finally:
                    if old_db_env is None:
                        os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                    else:
                        os.environ[pf.CC_SWITCH_DB_ENV] = old_db_env
                    if live_l.poll() is None:
                        os.killpg(live_l.pid, signal.SIGKILL)
                        live_l.wait(timeout=3)

                # ── #8: `_sync_watch_delivery` on completed Claude consult MUST NOT overwrite write session or emit delivery! ──
                m8 = loopctl.load_manifest(rd10)
                m8["phase"] = "POST_VERIFIER"
                m8["verdict"] = "PASS"
                m8["delivery_generation"] = 5
                m8["sessions"]["claude"]["session_id"] = "sid-write-cc-original"
                m8["cc_session_id"] = "sid-write-cc-original"
                m8["jobs"] = [{
                    "job_id": "consult-claude-8", "harness": "claude", "mode": "consult",
                    "workdir": str(repo10), "session_id": "sid-consult-cc-8", "status": "COMPLETED",
                }]
                loopctl.save_manifest(rd10, m8)
                synced8 = loopctl._sync_watch_delivery(
                    repo10, rd10, "claude",
                    sid="sid-consult-cc-8", model="", log_path=None,
                    last_msg={"text": "Advisory reply only", "timestamp": "2026-12-09T00:00:00Z"},
                    commits_since_base=[], workdir=repo10, job_id="consult-claude-8",
                )
                self.assertFalse(synced8, "Watch delivery sync MUST skip read-only consult jobs!")
                m8_after = loopctl.load_manifest(rd10)
                self.assertEqual(m8_after["sessions"]["claude"]["session_id"], "sid-write-cc-original")
                self.assertEqual(m8_after["delivery_generation"], 5)
                self.assertEqual(m8_after["verdict"], "PASS")

                # ── #9: Reused tmux window ID owned by another job/user shell MUST NOT be killed! ──
                tmux_calls9: list[list[str]] = []
                orig_tmux_bin = loopctl.tmux_bin
                orig_tmux_run = loopctl._tmux_run
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    def _fake_tmux_run(argv: list[str], **_kw: Any) -> tuple[int, str, str]:
                        tmux_calls9.append(list(argv))
                        if argv and argv[0] == "list-panes":
                            # Live window @1 now belongs to a different job / user shell!
                            return 0, "%1|@1|w1|new-run|new-other-job|tok-other|zsh", ""
                        return 0, "", ""
                    loopctl._tmux_run = _fake_tmux_run
                    loopctl._stop_job_worker_checked(
                        {"job_id": "old-job-9", "spawn_token": "tok-old", "harness": "codex", "backend": "wrapper", "tmux_window_id": "@1"},
                        "codex", repo10, "",
                    )
                finally:
                    loopctl.tmux_bin = orig_tmux_bin
                    loopctl._tmux_run = orig_tmux_run
                self.assertFalse(
                    any(c and c[0] == "kill-window" for c in tmux_calls9),
                    f"Reused tmux window @1 owned by another job MUST NOT be killed! calls={tmux_calls9}",
                )

                # ── #10: Auto signoff on repo with forbidden path commit (and NO reports/frontend) MUST FAIL! ──
                (repo10 / "backend" / "data").mkdir(parents=True)
                (repo10 / "backend" / "data" / "secret.db").write_text("forbidden\n", encoding="utf-8")
                subprocess.run(["git", "add", "backend/data/secret.db"], cwd=repo10, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: touch forbidden path"], cwd=repo10, check=True)
                head10 = loopctl.git_head_full(repo10)
                m10f = loopctl.load_manifest(rd10)
                m10f["jobs"] = []
                loopctl.save_manifest(rd10, m10f)
                loopctl.append_event(
                    repo10, rd10, role="codex", event="verifier_audit", summary="PASS 10", body="",
                    verdict="PASS", pinned_head_full=head10,
                )
                rc_forb = loopctl.cmd_record(
                    loopctl.argparse.Namespace(
                        repo=str(repo10), run_id=rd10.name, role="agy", event="signoff",
                        summary="signoff forb", body="", body_file=None, phase=None, verdict=None,
                        commits=None, skip_ux=True, allow_dirty=False, allow_squashed=False,
                        audit_stage="auto", force=False, no_stop_workers=False, json=True,
                    )
                )
                self.assertEqual(rc_forb, 2, "Default auto signoff MUST catch forbidden_paths_untouched even without e2e/reports!")

                # ── #12: `cmd_status` and `cmd_view` work cleanly on 0o555 run dir (with AND without .manifest.lock)! ──
                lock_p10 = rd10 / loopctl.MANIFEST_LOCK_FILE
                if lock_p10.exists():
                    lock_p10.unlink()
                rd10.chmod(0o555)
                ro_dirs.append(rd10)
                self.assertEqual(
                    loopctl.cmd_status(loopctl.argparse.Namespace(repo=str(repo10), run_id=rd10.name)),
                    0,
                    "cmd_status MUST succeed on 0o555 run dir without .manifest.lock!",
                )
                self.assertEqual(
                    loopctl.cmd_view(
                        loopctl.argparse.Namespace(
                            repo=str(repo10), run_id=rd10.name, target="dialogue", last=5,
                            full=False, claude_id="", codex_id="", agy_id="", job_id="",
                        )
                    ),
                    0,
                    "cmd_view MUST succeed on 0o555 run dir without .manifest.lock!",
                )
                rd10.chmod(0o755)
                ro_dirs.remove(rd10)

                # ── #13: Reply publish failure preserves raw_reply_file AND fails supervised exit (NOT COMPLETED/0)! ──
                raw_r13 = pf.get_private_reply_path("r10-pub", "j13", "last.raw.tmp")
                raw_r13.parent.mkdir(parents=True, exist_ok=True)
                raw_r13.write_text("Completed Codex analysis with token sk-secret12345678901234567890\n", encoding="utf-8")
                ro_pub_dir = root / "ro-pub-dir"
                ro_pub_dir.mkdir()
                ro_pub_dir.chmod(0o555)
                ro_dirs.append(ro_pub_dir)
                pub_target13 = ro_pub_dir / "sub" / "reply.md"
                pub_ok13, pub_err13 = loopctl._publish_redacted_reply_file(raw_r13, pub_target13)
                self.assertFalse(pub_ok13)
                self.assertTrue(pub_err13)
                self.assertTrue(raw_r13.exists(), "Failed publish MUST preserve raw_reply_file instead of wiping it!")
                self.assertNotIn("sk-secret12345678901234567890", raw_r13.read_text(encoding="utf-8"))
                # Supervised process with unwritable public_reply_file MUST NOT report COMPLETED/exit_code=0!
                exit13 = root / "j13.exit.json"
                sup13 = loopctl._run_supervised_process(
                    [sys.executable, "-c", "pass"],
                    workdir=repo10, env=dict(os.environ), harness="codex",
                    raw_reply_file=raw_r13, public_reply_file=pub_target13, exit_file=exit13, quiet_console=True,
                )
                self.assertNotEqual(sup13["exit_code"], 0, "Failed reply publish MUST fail supervised exit_code!")
                ex13_data = json.loads(exit13.read_text(encoding="utf-8"))
                self.assertEqual(ex13_data["outcome"], "FAILED")
                self.assertTrue(raw_r13.exists())
                ro_pub_dir.chmod(0o755)
                ro_dirs.remove(ro_pub_dir)
                pf.cleanup_private_reply_path(raw_r13)

                # ── #14: `snippet --update` preserves user subsections, Setext headings, custom bullets & fenced examples! ──
                agents_md = root / "AGENTS-r10.md"
                agents_md.write_text(
                    "# Project Guide\n\n"
                    "```markdown\n"
                    "## 多 Harness 协作角色（示例，不可改动）\n"
                    "- **Example**: keep inside fence\n"
                    "```\n\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。\n"
                    "- **Custom Team Rule**：MUST SURVIVE\n\n"
                    "### Project Custom Subsection\n"
                    "Keep this subsection!\n\n"
                    "Deploy Rules\n"
                    "------------\n"
                    "Keep Setext heading!\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(agents_md), update=True, json=True)),
                    0,
                )
                updated_md = agents_md.read_text(encoding="utf-8")
                self.assertIn("示例，不可改动", updated_md, "Fenced code block example MUST NOT be mutated!")
                self.assertIn("Custom Team Rule", updated_md, "User custom bullet MUST survive update!")
                self.assertIn("### Project Custom Subsection", updated_md, "User ### subsection MUST survive update!")
                self.assertIn("Keep Setext heading!", updated_md, "User Setext heading MUST survive update!")
                self.assertIn(loopctl.AGENTS_SNIPPET_START, updated_md)
                self.assertIn(loopctl.AGENTS_SNIPPET_END, updated_md)
            finally:
                for rd_ro in ro_dirs:
                    try:
                        rd_ro.chmod(0o755)
                    except OSError:
                        pass
                for p in spawned_procs:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv


    def test_r10_r11_all_9_invariants_backup_scope_cancel_cc_succ_inspect_tmux_torn_snippet(self) -> None:
        """R10/R11 real-behavior regression tests covering all 9 BLOCKING findings + Suggestions 1, 2, 3."""
        import provider_failover as pf
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            try:
                cache_root = root / "cache-r11"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)

                # ── #1 (install.sh) + Suggestion 3: Pin `date` so both installs run in the EXACT same second! ──
                inst_script = Path(__file__).resolve().parent.parent / "install.sh"
                fh11 = root / "home-r11"
                canon11 = fh11 / ".agents" / "skills" / "harness-loop"
                canon11.parent.mkdir(parents=True)
                os.symlink(str(root / "nonexistent-target"), str(canon11))
                fbin_date = root / "fbin-date11"
                fbin_date.mkdir()
                (fbin_date / "date").write_text("#!/usr/bin/env bash\necho '20261209050000'\n", encoding="utf-8")
                (fbin_date / "date").chmod(0o755)
                # First local install succeeds and moves dangling symlink to unique PID+rand backup
                p_loc1 = subprocess.run(
                    ["bash", str(inst_script)],
                    env=dict(os.environ, HOME=str(fh11), PATH=f"{fbin_date}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_loc1.returncode, 0, p_loc1.stderr)
                self.assertTrue((canon11 / "SKILL.md").exists())
                # Second local install in the EXACT same pinned second with failing `ln`: remove one mount so `ln` runs and fails,
                # verifying rollback restores working install from #2's unique backup, NOT #1's dangling symlink!
                (fh11 / ".claude" / "skills" / "harness-loop").unlink()
                fbin11 = root / "fbin-r11"
                fbin11.mkdir()
                (fbin11 / "ln").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
                (fbin11 / "ln").chmod(0o755)
                p_loc2 = subprocess.run(
                    ["bash", str(inst_script)],
                    env=dict(os.environ, HOME=str(fh11), PATH=f"{fbin11}:{fbin_date}:{os.environ.get('PATH', '')}"),
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_loc2.returncode, 0)
                self.assertFalse(canon11.is_symlink(), "Second failed install MUST NOT restore first install's dangling symlink!")
                self.assertTrue((canon11 / "SKILL.md").exists())

                # ── #2 + Suggestion 3: Symlink scope_dir NEVER deleted/followed in scoped cleanup or materializers;
                #                      malformed .runtime-owner.json is protected! ──
                other_run = rt_dir / "other-run"
                other_job = other_run / "stopped-job"
                other_job.mkdir(parents=True)
                pf.write_runtime_lease(other_job, job_id="stopped-job", harness="codex", state="RELEASED", owner_pid=99999999)
                (other_job / "keep.txt").write_text("other run", encoding="utf-8")
                alias_scope = rt_dir / "alias-run"
                os.symlink(str(other_run), str(alias_scope))
                res_sc = pf.cleanup_run_runtimes_detailed(run_slug="alias-run", runtime_root=rt_dir)
                self.assertEqual(res_sc["removed"], [], "Scoped cleanup MUST NOT follow symlink scope_dir!")
                self.assertTrue((other_job / "keep.txt").exists())
                # Unrelated empty dir under run_slug without owned leaves MUST NOT be removed!
                empty_unrel = rt_dir / "empty-unrelated"
                empty_unrel.mkdir()
                pf.cleanup_run_runtimes_detailed(run_slug="empty-unrelated", runtime_root=rt_dir)
                self.assertTrue(empty_unrel.exists(), "Unrelated empty dir MUST NOT be removed when no owned leases existed!")
                # Malformed lease file MUST be protected (indeterminate)
                mal_dir = rt_dir / "mal-run" / "mal-job"
                mal_dir.mkdir(parents=True)
                (mal_dir / pf.RUNTIME_LEASE_FILE).write_text("{corrupt-json", encoding="utf-8")
                res_mal = pf.cleanup_run_runtimes_detailed(run_slug="mal-run", runtime_root=rt_dir)
                self.assertEqual(res_mal["removed"], [])
                self.assertTrue(mal_dir.exists(), "Malformed runtime lease MUST stay protected!")
                # Materializer refuses symlink scope_dir
                db11 = root / "cc-switch-r11.db"
                conn11 = sqlite3.connect(str(db11))
                conn11.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, "
                    "website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, "
                    "meta TEXT DEFAULT '{}', is_current BOOLEAN DEFAULT 0, in_failover_queue BOOLEAN DEFAULT 0, "
                    "cost_multiplier TEXT DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT)"
                )
                conn11.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cc11", "claude", "CC11", json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-test-r11"}})),
                )
                conn11.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cx11", "codex", "CX11", json.dumps({"auth": {"OPENAI_API_KEY": "sk-test-cx11"}, "config": 'model = "gpt-6.2-sol"\n'})),
                )
                conn11.commit()
                conn11.close()
                with self.assertRaisesRegex(RuntimeError, "symlink scope"):
                    pf.materialize_claude_runtime("p-cc11", run_slug="alias-run", job_id="j11", db_path=db11, runtime_root=rt_dir)
                with self.assertRaisesRegex(RuntimeError, "symlink scope"):
                    pf.materialize_codex_runtime("p-cx11", workdir=root, run_slug="alias-run", job_id="j11c", db_path=db11, runtime_root=rt_dir)

                # Init test repo for loopctl invariants #3-#9
                repo11 = root / "repo-r11"
                repo11.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo11, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo11, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo11, check=True)
                (repo11 / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo11 / "x.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "x.py"], cwd=repo11, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo11, check=True)
                base_env11 = dict(
                    os.environ, HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )
                init11 = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo11), "--slug", "r11", "--json"],
                        env=base_env11, text=True,
                    )
                )
                rd11 = Path(init11["run_dir"])

                # ── #3: `_cancel_reserved_dispatch_slot` transitions promoted RUNNING job to STOPPED! ──
                m11 = loopctl.load_manifest(rd11)
                m11["jobs"] = [{
                    "job_id": "j-run-cancel", "spawn_token": "tok-rc", "harness": "codex",
                    "mode": "write", "workdir": str(repo11), "status": "RUNNING",
                }]
                loopctl.save_manifest(rd11, m11)
                loopctl._cancel_reserved_dispatch_slot(
                    repo11, rd11, job_id="j-run-cancel", spawn_token="tok-rc", final_status="STOPPED"
                )
                self.assertEqual(loopctl.load_manifest(rd11)["jobs"][0]["status"], "STOPPED")

                # ── #4: Unresolved Claude launch stays fail-closed across retry stop AND writer claim acquisition! ──
                orig_q11 = loopctl.query_claude_agents_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [], "")
                    unres_job = {
                        "job_id": "cc-unres-11", "harness": "claude", "backend": "claude_bg",
                        "mode": "write", "workdir": str(repo11), "status": "STOP_FAILED",
                        "bg_id": "", "session_id": "", "launch_identity_unverified": True,
                    }
                    ok_st11, _, err_st11 = loopctl._stop_job_worker_checked(unres_job, "claude", repo11, "")
                    self.assertFalse(ok_st11, "Retry stop on unresolved claude_bg MUST NOT confirm stopped on empty agents list!")
                    self.assertIn("empty agents list", err_st11)
                    st_cl11, _ = loopctl._probe_writer_claim_state(
                        {"harness": "claude", "backend": "claude_bg", "state": "STARTING", "owner_pid": 99999999,
                         "workdir": str(repo11), "bg_id": "", "session_id": ""},
                        claude_agents_checked=(True, [], ""),
                    )
                    self.assertEqual(st_cl11, "UNKNOWN", "Unresolved claude_bg claim MUST NOT be reclaimed on empty agents list!")
                finally:
                    loopctl.query_claude_agents_checked = orig_q11

                # ── #5: Dead failover coordinator with COMPLETED successor reconciles cleanly without duplicate spawn! ──
                m5 = loopctl.load_manifest(rd11)
                m5["jobs"] = [
                    {"job_id": "fo-src-11", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo11), "status": "STALLED", "failover_state": "IN_PROGRESS", "failover_pid": 99999999},
                    {"job_id": "fo-succ-11", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo11), "status": "COMPLETED", "failover_from": "fo-src-11"},
                ]
                loopctl.save_manifest(rd11, m5)
                old_db11 = os.environ.get(pf.CC_SWITCH_DB_ENV)
                os.environ[pf.CC_SWITCH_DB_ENV] = str(db11)
                try:
                    fo_rec = loopctl._execute_failover(
                        repo=repo11, run_dir=rd11, manifest=m5, old_job=m5["jobs"][0],
                        harness="codex", workdir=repo11, session_id="", to_provider_spec="CX11",
                        reason="retry after crash",
                    )
                    self.assertFalse(fo_rec["ok"])
                    self.assertEqual(fo_rec["reason"], "failover_already_completed_by_successor")
                    self.assertEqual(fo_rec["replaced_by_job_id"], "fo-succ-11")
                    src_after = next(j for j in loopctl.load_manifest(rd11)["jobs"] if j["job_id"] == "fo-src-11")
                    self.assertEqual(src_after["status"], "FAILOVER_SWITCHED")
                    self.assertEqual(src_after["replaced_by_job_id"], "fo-succ-11")
                finally:
                    if old_db11 is None:
                        os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                    else:
                        os.environ[pf.CC_SWITCH_DB_ENV] = old_db11

                # ── #6: `inspect --harness claude|codex --job-id <consult-id> --sync-ledger` skips consult jobs! ──
                m6 = loopctl.load_manifest(rd11)
                m6["verdict"] = "PASS"
                m6["delivery_generation"] = 9
                m6["sessions"]["claude"]["session_id"] = "sid-cc-write-keep"
                m6["cc_session_id"] = "sid-cc-write-keep"
                m6["sessions"]["codex"]["session_id"] = "sid-cx-write-keep"
                cx_reply_f = root / "cx-consult-reply.md"
                cx_reply_f.write_text("Codex advisory text\n", encoding="utf-8")
                m6["jobs"] = [
                    {"job_id": "consult-codex-11", "harness": "codex", "mode": "consult",
                     "workdir": str(repo11), "session_id": "sid-cx-consult-11", "last_msg_file": str(cx_reply_f), "status": "COMPLETED"},
                ]
                loopctl.save_manifest(rd11, m6)
                self.assertEqual(
                    loopctl.cmd_inspect_codex(
                        loopctl.argparse.Namespace(
                            repo=str(repo11), run_id=rd11.name, job_id="consult-codex-11",
                            session_id="", workdir="", tail_turns=2, sync_ledger=True,
                        )
                    ),
                    0,
                )
                m6_after = loopctl.load_manifest(rd11)
                self.assertEqual(m6_after["sessions"]["codex"]["session_id"], "sid-cx-write-keep")
                self.assertEqual(m6_after["delivery_generation"], 9)
                self.assertEqual(m6_after["verdict"], "PASS")

                # ── #7: Tmux teardown ownership rejects respawned user shell AND untagged `tail -f <run_id>`! ──
                orig_tb = loopctl.tmux_bin
                orig_tr = loopctl._tmux_run
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    # Respawned pane keeps @hl_job_id tag, but pane_start_command is now `zsh` -> MUST return False!
                    loopctl._tmux_run = lambda argv, **_kw: (0, f"%2|@2|w2|{rd11.name}|j-done-7|tok-7|zsh", "")
                    self.assertFalse(
                        loopctl._tmux_window_belongs_to_job("@2", {"job_id": "j-done-7", "spawn_token": "tok-7"}),
                        "Respawned user shell pane retaining old @hl_job_id MUST NOT be killed!",
                    )
                    # Untagged window running `tail -f .../<run_id>/DIALOGUE.md` -> MUST return False!
                    loopctl._tmux_run = lambda argv, **_kw: (0, f"%3|@3|logs||||tail -f {rd11}/DIALOGUE.md", "")
                    self.assertFalse(
                        loopctl._tmux_window_belongs_to_run(
                            {"window_id": "@3", "window_name": "logs", "hl_run_id": "", "hl_job_id": "", "pane_start_command": f"tail -f {rd11}/DIALOGUE.md"},
                            run_id=rd11.name, run_job_ids={"j-done-7"}, repo=repo11,
                        ),
                        "Untagged user `tail -f` window mentioning run_id MUST NOT be killed!",
                    )
                finally:
                    loopctl.tmux_bin = orig_tb
                    loopctl._tmux_run = orig_tr

                # ── #8: Torn JSONL line without trailing newline MUST NOT swallow next appended event! ──
                ev_p11 = rd11 / loopctl.EVENTS_FILE
                with ev_p11.open("ab") as efh:
                    efh.write(b'{"event": "torn_partial_line_no_nl"')
                loopctl.append_event(repo11, rd11, role="agy", event="note", summary="after torn line", body="ok")
                evs11 = loopctl.load_events(rd11)
                self.assertEqual(evs11[-1]["summary"], "after torn line", "Next event after torn JSONL line MUST survive!")

                # ── #9: Legacy unmarked `snippet --update` preserves user bullet mentioning `loopctl.py`! ──
                ag11 = root / "AGENTS-r11.md"
                ag11.write_text(
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。\n"
                    "- **Production policy**: Never run loopctl.py delegate here.\n",
                    encoding="utf-8",
                )
                loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag11), update=True, json=True))
                txt11 = ag11.read_text(encoding="utf-8")
                self.assertIn("Production policy", txt11, "User bullet mentioning `loopctl.py` MUST NOT be deleted!")

                # ── Suggestion 1: Upgrading shared _manifest_lock to exclusive raises immediately (no deadlock!) ──
                with loopctl._manifest_lock(rd11, readonly=True):
                    with self.assertRaisesRegex(RuntimeError, "Cannot upgrade"):
                        with loopctl._manifest_lock(rd11, readonly=False):
                            pass
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv


    def test_r11_r12_all_7_invariants_repo_scope_enospc_e2big_live_coord_legacy_ev_split_pane_4th_bullet(self) -> None:
        """R11/R12 real-behavior regression tests covering all 7 fixable BLOCKING defects + Suggestions 1, 2."""
        import errno
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            try:
                cache_root = root / "cache-r12"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
                base_env12 = dict(
                    os.environ, HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )

                # ── #1 + Suggestion 2: Repo B scoped cleanup with shared run_id `review` MUST NOT delete Repo A's runtime! ──
                repo_a = root / "repo-a"
                repo_b = root / "repo-b"
                for rp, slug in ((repo_a, "slug-a"), (repo_b, "slug-b")):
                    rp.mkdir()
                    subprocess.run(["git", "init", "-q"], cwd=rp, check=True)
                    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=rp, check=True)
                    subprocess.run(["git", "config", "user.name", "Tester"], cwd=rp, check=True)
                    (rp / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                    (rp / "f.py").write_text("x = 1\n", encoding="utf-8")
                    subprocess.run(["git", "add", ".gitignore", "f.py"], cwd=rp, check=True)
                    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=rp, check=True)
                    subprocess.run(
                        [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(rp), "--run-id", "review", "--slug", slug, "--json"],
                        env=base_env12, check=True, stdout=subprocess.DEVNULL,
                    )
                rt_a = rt_dir / "review" / "job-a"
                rt_a.mkdir(parents=True)
                pf.write_runtime_lease(rt_a, repo=str(repo_a), workdir=str(repo_a), run_id="review", job_id="job-a", harness="codex", state="RELEASED", owner_pid=99999999)
                rt_b = rt_dir / "review" / "job-b"
                rt_b.mkdir(parents=True)
                pf.write_runtime_lease(rt_b, repo=str(repo_b), workdir=str(repo_b), run_id="review", job_id="job-b", harness="codex", state="RELEASED", owner_pid=99999999)
                # Suggestion 2: empty JSON `{}` lease MUST fail validation and stay protected!
                rt_empty_lease = rt_dir / "review" / "job-empty-lease"
                rt_empty_lease.mkdir(parents=True)
                (rt_empty_lease / pf.RUNTIME_LEASE_FILE).write_text("{}\n", encoding="utf-8")
                self.assertIsNone(pf.read_runtime_lease(rt_empty_lease), "Empty `{}` lease MUST fail schema validation!")
                p_clb = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "cleanup", "--repo", str(repo_b), "--run-id", "review", "--json"],
                    env=base_env12, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_clb.returncode, 0, p_clb.stderr)
                self.assertTrue(rt_a.exists(), "Scoped cleanup on Repo B MUST NOT wipe Repo A's runtime!")
                self.assertFalse(rt_b.exists(), "Scoped cleanup on Repo B SHOULD clean Repo B's stopped runtime!")
                self.assertTrue(rt_empty_lease.exists(), "Empty `{}` lease MUST stay protected!")

                # ── #2: ENOSPC writing DELEGATE-*.md rolls back rework round, STARTING slot, claim, and runtime! ──
                rd_a = repo_a / ".agent-loop" / "review"
                orig_aw = loopctl._atomic_write_text
                def _enospc_on_delegate(path: Path, text: str, *a: Any, **kw: Any) -> None:
                    if path.name.startswith("DELEGATE-"):
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return orig_aw(path, text, *a, **kw)
                try:
                    loopctl._atomic_write_text = _enospc_on_delegate
                    with self.assertRaises(OSError):
                        loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo_a), run_id="review", from_role="agy", to="codex",
                                prompt="fix bug", prompt_file=None, summary="", label="rw1",
                                workdir="", wave="", track="", role_name="executor",
                                model="", reasoning_effort="", provider="", fallback_providers="",
                                recovery_mode="auto", session_id="", sandbox="workspace-write",
                                timeout=30, tmux=False, tmux_session="", sync=False, name="",
                                rework=True, ultracode=False, no_ultracode=True, force=False, dry_run=False,
                                allow_nested=False, json=True,
                            )
                        )
                finally:
                    loopctl._atomic_write_text = orig_aw
                m_a2 = loopctl.load_manifest(rd_a)
                self.assertEqual(m_a2["round"], 0, "ENOSPC writing DELEGATE-*.md MUST roll back rework round!")
                self.assertTrue(all(j.get("status") != "STARTING" for j in m_a2.get("jobs") or []), "No phantom STARTING job may survive ENOSPC!")
                self.assertIsNone(loopctl._read_writer_claim_snapshot(repo_a, repo_a), "Writer claim MUST be released on ENOSPC!")

                # ── #3: Pre-exec OSError (E2BIG) on Claude launch rolls back cleanly as CANCELLED (NOT STOP_FAILED!),
                #        while unindexed non-wrapper Claude lease stays protected globally even on empty agents! ──
                unidx_cc_lease = {"harness": "claude", "backend": "claude_bg", "state": "STARTING", "owner_pid": 99999999, "bg_id": "", "session_id": "", "repo": str(repo_a)}
                self.assertTrue(
                    loopctl._is_runtime_lease_active_global(rt_dir / "review" / "unidx", unidx_cc_lease, claude_all_checked=(True, [], "")),
                    "Unindexed non-wrapper Claude lease MUST remain protected globally even on empty agents list!",
                )
                orig_sub_run = loopctl.subprocess.run
                orig_cc_bin = loopctl.claude_bin
                orig_q12 = loopctl.query_claude_agents_checked
                def _e2big_claude(argv: Any, *a: Any, **kw: Any) -> Any:
                    if isinstance(argv, list) and argv and "claude" in str(argv[0]) and "--bg" in argv:
                        raise OSError(errno.E2BIG, "Argument list too long")
                    return orig_sub_run(argv, *a, **kw)
                try:
                    loopctl.claude_bin = lambda: "/usr/bin/claude"
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [], "")
                    loopctl.subprocess.run = _e2big_claude
                    with self.assertRaises(OSError):
                        loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo_a), run_id="review", from_role="agy", to="claude",
                                prompt="huge prompt", prompt_file=None, summary="", label="cc-e2big",
                                workdir="", wave="", track="", role_name="executor",
                                model="", reasoning_effort="", provider="", fallback_providers="",
                                recovery_mode="auto", session_id="", sandbox="workspace-write",
                                timeout=30, tmux=False, tmux_session="", sync=False, name="",
                                rework=True, ultracode=False, no_ultracode=True, force=False, dry_run=False,
                                allow_nested=False, json=True,
                            )
                        )
                finally:
                    loopctl.subprocess.run = orig_sub_run
                    loopctl.claude_bin = orig_cc_bin
                    loopctl.query_claude_agents_checked = orig_q12
                m_a3 = loopctl.load_manifest(rd_a)
                self.assertEqual(m_a3["round"], 0, "Pre-exec E2BIG MUST roll back rework round!")
                self.assertEqual(m_a3["jobs"][-1]["status"], "CANCELLED", "Pre-exec E2BIG MUST end CANCELLED, NOT STOP_FAILED!")
                self.assertIsNone(loopctl._read_writer_claim_snapshot(repo_a, repo_a))

                # ── #4: Watch completing replacement MUST NOT revoke a LIVE failover coordinator's IN_PROGRESS token! ──
                m4 = loopctl.load_manifest(rd_a)
                m4["jobs"] = [
                    {"job_id": "src-live-fo", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo_a), "status": "STALLED", "failover_state": "IN_PROGRESS",
                     "failover_token": "live-tok-123", "failover_pid": os.getpid()},
                    {"job_id": "rep-live-fo", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo_a), "status": "RUNNING", "failover_from": "src-live-fo"},
                ]
                loopctl.save_manifest(rd_a, m4)
                loopctl._update_job_terminal_state(
                    repo_a, rd_a, "rep-live-fo", reason="COMPLETED", sid="sid-rep", log_path=None
                )
                m4_after = loopctl.load_manifest(rd_a)
                src4 = next(j for j in m4_after["jobs"] if j["job_id"] == "src-live-fo")
                self.assertEqual(src4["failover_state"], "IN_PROGRESS", "Watch MUST NOT revoke live coordinator's IN_PROGRESS!")
                self.assertEqual(src4["failover_token"], "live-tok-123", "Watch MUST NOT clear live coordinator's CAS token!")

                # ── #5: Legacy top-level `cross_feedback.session_id` (no job row) IS detected as consult session! ──
                loopctl.append_event(
                    repo_a, rd_a, role="claude", event="cross_feedback", summary="legacy consult",
                    body="advisory", extra={"session_id": "sid-legacy-consult-ev"},
                )
                self.assertTrue(
                    loopctl._is_consult_session_id(rd_a, loopctl.load_manifest(rd_a), "sid-legacy-consult-ev"),
                    "Legacy top-level `cross_feedback.session_id` MUST be recognized as a consult session!",
                )

                # ── #6: Split managed tmux window kills ONLY managed pane (`kill-pane`), NEVER `kill-window`;
                #        and `tail -f <job_id>.spec.json` is rejected! ──
                tmux_calls12: list[list[str]] = []
                orig_tb12 = loopctl.tmux_bin
                orig_tr12 = loopctl._tmux_run
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    def _fake_split_tmux(argv: list[str], **_kw: Any) -> tuple[int, str, str]:
                        tmux_calls12.append(list(argv))
                        if argv and argv[0] == "list-panes":
                            return 0, (
                                f"%10|@5|cx|review|j-split-1|tok-sp|python3 loopctl.py _run-job --spec /tmp/j-split-1.spec.json\n"
                                f"%11|@5|cx|review|j-split-1|tok-sp|zsh"
                            ), ""
                        return 0, "", ""
                    loopctl._tmux_run = _fake_split_tmux
                    loopctl._stop_job_worker_checked(
                        {"job_id": "j-split-1", "spawn_token": "tok-sp", "harness": "codex", "backend": "wrapper", "tmux_window_id": "@5"},
                        "codex", repo_a, "",
                    )
                    self.assertFalse(any(c and c[0] == "kill-window" for c in tmux_calls12), "Split window MUST NOT issue kill-window!")
                    self.assertTrue(any(c == ["kill-pane", "-t", "%10"] for c in tmux_calls12), f"Managed pane %10 MUST be killed via kill-pane! calls={tmux_calls12}")
                    # `tail -f <job_id>.spec.json` MUST NOT match as worker!
                    self.assertFalse(
                        loopctl._tmux_pane_matches_job(
                            {"hl_job_id": "", "hl_spawn_token": "", "pane_start_command": "tail -f /tmp/j-split-1.spec.json"},
                            {"job_id": "j-split-1", "spawn_token": "tok-sp"},
                        ),
                        "`tail -f <job_id>.spec.json` MUST NOT match as managed worker!",
                    )
                finally:
                    loopctl.tmux_bin = orig_tb12
                    loopctl._tmux_run = orig_tr12

                # ── #8: Legacy snippet migration preserves 4th user bullet even when starting with Codex header! ──
                ag12 = root / "AGENTS-r12.md"
                ag12.write_text(
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`）**：Never run destructive migrations on prod DB.\n",
                    encoding="utf-8",
                )
                loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag12), update=True, json=True))
                txt12 = ag12.read_text(encoding="utf-8")
                self.assertIn("Never run destructive migrations on prod DB", txt12, "4th user bullet with Codex header MUST survive migration!")
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv


    def test_r12_r13_all_7_invariants_exact_run_spec_enospc_cmux_e2big_exitfile_succ_consult_send_panefail_stock_snippet(self) -> None:
        """R12/R13 real-behavior regression tests covering all 7 remaining BLOCKING defects."""
        import errno
        import io
        import sqlite3
        from contextlib import redirect_stdout
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            try:
                cache_root = root / "cache-r13"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
                base_env13 = dict(
                    os.environ, HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )

                # Setup repo with TWO sibling runs sanitizing to the exact same scope dir `review-a` (`review-a` vs `review a`)
                repo = root / "repo-r13"
                repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "review-a", "--slug", "same-slug", "--json"],
                    env=base_env13, check=True, stdout=subprocess.DEVNULL,
                )
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "review a", "--slug", "same-slug", "--json"],
                    env=base_env13, check=True, stdout=subprocess.DEVNULL,
                )
                rd_dash = repo / ".agent-loop" / "review-a"
                rd_space = repo / ".agent-loop" / "review a"

                # ── #1: Scoped `providers cleanup --run-id review-a` MUST NOT delete sibling run `review a`'s leased OR legacy runtimes! ──
                rt_dash_leased = rt_dir / "review-a" / "job-dash-leased"
                rt_dash_leased.mkdir(parents=True)
                pf.write_runtime_lease(rt_dash_leased, repo=str(repo), workdir=str(repo), run_id="review-a", job_id="job-dash-leased", harness="codex", state="RELEASED", owner_pid=99999999)
                rt_space_leased = rt_dir / "review-a" / "job-space-leased"
                rt_space_leased.mkdir(parents=True)
                pf.write_runtime_lease(rt_space_leased, repo=str(repo), workdir=str(repo), run_id="review a", job_id="job-space-leased", harness="codex", state="RELEASED", owner_pid=99999999)
                rt_dash_legacy = rt_dir / "review-a" / "job-dash-legacy"
                rt_dash_legacy.mkdir(parents=True)
                (rt_dash_legacy / "auth.json").write_text("{}", encoding="utf-8")
                rt_space_legacy = rt_dir / "review-a" / "job-space-legacy"
                rt_space_legacy.mkdir(parents=True)
                (rt_space_legacy / "auth.json").write_text("{}", encoding="utf-8")
                m_dash = loopctl.load_manifest(rd_dash)
                m_dash["jobs"] = [{"job_id": "job-dash-legacy", "harness": "codex", "backend": "wrapper", "status": "COMPLETED", "pid": 99999999, "runtime_dir": str(rt_dash_legacy)}]
                loopctl.save_manifest(rd_dash, m_dash)
                m_space = loopctl.load_manifest(rd_space)
                m_space["jobs"] = [{"job_id": "job-space-legacy", "harness": "codex", "backend": "wrapper", "status": "COMPLETED", "pid": 99999999, "runtime_dir": str(rt_space_legacy)}]
                loopctl.save_manifest(rd_space, m_space)

                p_cl = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "cleanup", "--repo", str(repo), "--run-id", "review-a", "--json"],
                    env=base_env13, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_cl.returncode, 0, p_cl.stderr)
                self.assertFalse(rt_dash_leased.exists(), "Target run `review-a` leased runtime should be cleaned")
                self.assertFalse(rt_dash_legacy.exists(), "Target run `review-a` legacy runtime should be cleaned")
                self.assertTrue(rt_space_leased.exists(), "Sibling run `review a` leased runtime MUST survive!")
                self.assertTrue(rt_space_legacy.exists(), "Sibling run `review a` legacy runtime MUST survive!")

                # ── #2: Pre-launch ENOSPC writing `.spec.json` rolls back STARTING slot & rework round in BOTH `delegate --sync` AND `consult`! ──
                fake_bin = root / "fbin-r13"
                fake_bin.mkdir()
                (fake_bin / "codex").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
                (fake_bin / "codex").chmod(0o755)
                old_path = os.environ.get("PATH", "")
                orig_aw = loopctl._atomic_write_text

                def _enospc_on_spec(path: Path, text: str, *a: Any, **kw: Any) -> None:
                    if path.name.endswith(".spec.json"):
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return orig_aw(path, text, *a, **kw)

                def _enospc_on_consult_prompt(path: Path, text: str, *a: Any, **kw: Any) -> None:
                    if path.name.startswith("CONSULT-"):
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return orig_aw(path, text, *a, **kw)

                try:
                    os.environ["PATH"] = f"{fake_bin}:{old_path}"
                    loopctl._atomic_write_text = _enospc_on_spec
                    with self.assertRaises(OSError):
                        loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="review-a", from_role="agy", to="codex",
                                role_name="executor", track="", workdir=str(repo), wave="", label="sync-spec-fail",
                                prompt="do sync work", prompt_file="", model="", reasoning_effort="",
                                session_id="", name="", sandbox="workspace-write", ultracode=None,
                                rework=True, force=False, dry_run=False, sync=True, timeout=10,
                                tmux=False, tmux_session="", provider="", fallback="", recovery_mode="",
                                summary="", allow_nested=False,
                            )
                        )
                    m_after_ds = loopctl.load_manifest(rd_dash)
                    self.assertEqual(m_after_ds["round"], 0, "delegate --sync spec.json ENOSPC MUST roll back rework round!")
                    self.assertFalse(any(j.get("status") == "STARTING" for j in m_after_ds["jobs"]), "delegate --sync spec.json ENOSPC MUST NOT leave STARTING job!")
                    self.assertEqual(loopctl.find_active_write_conflicts(repo, m_after_ds, target_workdir=repo), [])

                    with self.assertRaises(OSError):
                        loopctl.cmd_consult(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="review-a", from_role="agy", to="codex",
                                workdir=str(repo), label="consult-spec-fail", prompt="review this",
                                prompt_file="", model="", reasoning_effort="", session_id="",
                                timeout=10, tmux=False, tmux_session="", provider="", summary="",
                                dry_run=False, allow_nested=False,
                            )
                        )
                    m_after_cs = loopctl.load_manifest(rd_dash)
                    self.assertFalse(any(j.get("status") == "STARTING" for j in m_after_cs["jobs"]), "consult spec.json ENOSPC MUST NOT leave STARTING job!")

                    # Also verify ENOSPC on CONSULT-*.md raises OSError cleanly (not NameError on undefined vars!)
                    loopctl._atomic_write_text = _enospc_on_consult_prompt
                    with self.assertRaises(OSError):
                        loopctl.cmd_consult(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="review-a", from_role="agy", to="codex",
                                workdir=str(repo), label="consult-prompt-fail", prompt="review this",
                                prompt_file="", model="", reasoning_effort="", session_id="",
                                timeout=10, tmux=False, tmux_session="", provider="", summary="",
                                dry_run=False, allow_nested=False,
                            )
                        )
                finally:
                    loopctl._atomic_write_text = orig_aw
                    os.environ["PATH"] = old_path

                # ── #3: `send-cc --cmux-target` pre-exec E2BIG rolls back rework round, STARTING slot, and writer claim! ──
                orig_qcc = loopctl.query_claude_agents_checked
                orig_srun = loopctl.subprocess.run
                try:
                    os.environ["CMUX_SURFACE_ID"] = "surf-13"
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [{"id": "bg-i", "sessionId": "sid-interactive-13", "kind": "interactive", "status": "idle"}], "")
                    def _e2big_cmux(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, list) and cmd and str(cmd[0]).endswith("/cmux"):
                            raise OSError(errno.E2BIG, "Argument list too long")
                        return orig_srun(cmd, *a, **kw)
                    loopctl.subprocess.run = _e2big_cmux
                    with self.assertRaises(OSError):
                        loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="review-a", event="rework",
                                prompt="huge rework prompt", prompt_file="", session_id="sid-interactive-13",
                                cmux_target="cc-pane-1", summary="", ultracode=False, dry_run=False, force=False,
                            )
                        )
                    m_after_cmux = loopctl.load_manifest(rd_dash)
                    self.assertEqual(m_after_cmux["round"], 0, "send-cc --cmux-target E2BIG MUST roll back rework round!")
                    self.assertFalse(any(j.get("status") == "STARTING" for j in m_after_cmux["jobs"]), "send-cc --cmux-target E2BIG MUST NOT leave STARTING job!")
                    self.assertEqual(loopctl.find_active_write_conflicts(repo, m_after_cmux, target_workdir=repo), [])
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc
                    loopctl.subprocess.run = orig_srun
                    if old_cmux is None:
                        os.environ.pop("CMUX_SURFACE_ID", None)
                    else:
                        os.environ["CMUX_SURFACE_ID"] = old_cmux

                # ── #4: Failover STARTING reservation stores `failover_from`, and retry reconciles completed `exit_file` successor! ──
                ok_r4, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, rd_dash, job_id="fo-start-13", harness="codex", workdir=repo, branch="main",
                    spawn_token="tok-fo13", from_role="user", is_rework=False, force=False,
                    failover_from="fo-src-13",
                )
                self.assertTrue(ok_r4)
                j_fo_start = next(j for j in loopctl.load_manifest(rd_dash)["jobs"] if j["job_id"] == "fo-start-13")
                self.assertEqual(j_fo_start.get("failover_from"), "fo-src-13", "STARTING failover reservation MUST persist failover_from!")

                db13 = root / "cc-switch-r13.db"
                conn13 = sqlite3.connect(str(db13))
                conn13.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, "
                    "website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, "
                    "meta TEXT DEFAULT '{}', is_current BOOLEAN DEFAULT 0, in_failover_queue BOOLEAN DEFAULT 0, "
                    "cost_multiplier TEXT DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT)"
                )
                conn13.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cx13", "codex", "CX13", json.dumps({"auth": {"OPENAI_API_KEY": "sk-test-cx13"}, "config": 'model = "gpt-6.2-sol"\n'})),
                )
                conn13.commit()
                conn13.close()
                succ_exit_f = rd_dash / loopctl.JOBS_DIR / "fo-succ-13.exit.json"
                succ_exit_f.parent.mkdir(parents=True, exist_ok=True)
                succ_exit_f.write_text(json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True, "head_commit_full": loopctl.git_head_full(repo), "finished_at": loopctl.now_iso()}), encoding="utf-8")
                m4 = loopctl.load_manifest(rd_dash)
                m4["jobs"] = [
                    {"job_id": "fo-src-13", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "status": "STALLED", "failover_state": "IN_PROGRESS", "failover_pid": 99999999},
                    {"job_id": "fo-succ-13", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "status": "STARTING", "launcher_pid": 99999999, "pid": 99999999,
                     "failover_from": "fo-src-13", "exit_file": str(succ_exit_f)},
                ]
                loopctl.save_manifest(rd_dash, m4)
                old_db13 = os.environ.get(pf.CC_SWITCH_DB_ENV)
                os.environ[pf.CC_SWITCH_DB_ENV] = str(db13)
                try:
                    fo_res = loopctl._execute_failover(
                        repo=repo, run_dir=rd_dash, manifest=m4, old_job=m4["jobs"][0],
                        harness="codex", workdir=repo, session_id="", to_provider_spec="CX13",
                        reason="retry after coordinator crash",
                    )
                    self.assertFalse(fo_res["ok"])
                    self.assertEqual(fo_res["reason"], "failover_already_completed_by_successor")
                    self.assertEqual(fo_res["replaced_by_job_id"], "fo-succ-13")
                    m4_after = loopctl.load_manifest(rd_dash)
                    self.assertEqual(next(j for j in m4_after["jobs"] if j["job_id"] == "fo-src-13")["status"], "FAILOVER_SWITCHED")
                    self.assertEqual(next(j for j in m4_after["jobs"] if j["job_id"] == "fo-succ-13")["status"], "COMPLETED")
                finally:
                    if old_db13 is None:
                        os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                    else:
                        os.environ[pf.CC_SWITCH_DB_ENV] = old_db13

                # ── #5: Default `send-cc` (legacy `cc_session_id`) AND `delegate --session-id` refuse consultation sessions! ──
                loopctl.append_event(
                    repo, rd_dash, role="claude", event="cross_feedback", summary="legacy consult",
                    body="advisory only", extra={"session_id": "sid-legacy-ro-13"},
                )
                m5 = loopctl.load_manifest(rd_dash)
                m5["cc_session_id"] = "sid-legacy-ro-13"
                loopctl.save_manifest(rd_dash, m5)
                buf_sc = io.StringIO()
                with redirect_stdout(buf_sc):
                    rc_sc = loopctl.cmd_send_cc(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id="review-a", event="handoff_to_cc",
                            prompt="implement feature", prompt_file="", session_id="",
                            cmux_target="", summary="", ultracode=False, dry_run=False, force=False,
                        )
                    )
                self.assertEqual(rc_sc, 2, f"Default send-cc MUST refuse legacy consult cc_session_id! out={buf_sc.getvalue()}")
                self.assertEqual(json.loads(buf_sc.getvalue())["reason"], "consult_session_write_forbidden")

                buf_dl = io.StringIO()
                with redirect_stdout(buf_dl):
                    rc_dl = loopctl.cmd_delegate(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id="review-a", from_role="agy", to="claude",
                            role_name="executor", track="", workdir=str(repo), wave="", label="bad-sid",
                            prompt="implement feature", prompt_file="", model="", reasoning_effort="",
                            session_id="sid-legacy-ro-13", name="", sandbox="workspace-write", ultracode=False,
                            rework=False, force=False, dry_run=False, sync=False, timeout=10,
                            tmux=False, tmux_session="", provider="", fallback="", recovery_mode="",
                            summary="", allow_nested=False,
                        )
                    )
                self.assertEqual(rc_dl, 2, f"delegate MUST refuse consult session_id! out={buf_dl.getvalue()}")
                self.assertEqual(json.loads(buf_dl.getvalue())["reason"], "consult_session_write_forbidden")

                # ── #6: Bulk `tmux stop --all` fails CLOSED when `list-panes` fails (NEVER kills window or session)! ──
                tmux_calls13: list[list[str]] = []
                orig_tb13 = loopctl.tmux_bin
                orig_tr13 = loopctl._tmux_run
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    m6 = loopctl.load_manifest(rd_dash)
                    m6["tmux_session"] = "hl-r13-failclosed"
                    m6["jobs"] = [{"job_id": "j-done-13", "harness": "codex", "backend": "wrapper", "status": "COMPLETED", "pid": 99999999}]
                    loopctl.save_manifest(rd_dash, m6)

                    def _fake_panefail_tmux(argv: list[str], **_kw: Any) -> tuple[int, str, str]:
                        tmux_calls13.append(list(argv))
                        if argv and argv[0] == "has-session":
                            return 0, "", ""
                        if argv and argv[0] == "list-windows":
                            return 0, f"1|@9|cx|%9|1234|0|review-a|j-done-13|tok-9|python3 loopctl.py _run-job --spec /tmp/j-done-13.spec.json", ""
                        if argv and argv[0] == "list-panes":
                            return 1, "", "tmux timeout"
                        return 0, "", ""

                    loopctl._tmux_run = _fake_panefail_tmux
                    buf_tm = io.StringIO()
                    with redirect_stdout(buf_tm):
                        rc_tm = loopctl.cmd_tmux_stop(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="review-a",
                                tmux_session="hl-r13-failclosed", job_id="", all=True, json=True,
                            )
                        )
                    self.assertEqual(rc_tm, 0)
                    self.assertFalse(any(c and c[0] in ("kill-window", "kill-session", "kill-pane") for c in tmux_calls13), f"list-panes failure MUST fail closed! calls={tmux_calls13}")
                    self.assertFalse(
                        loopctl._tmux_window_belongs_to_run(
                            {"window_id": "@9", "window_name": "cx", "hl_run_id": "review-a", "hl_job_id": "j-done-13",
                             "pane_start_command": "python3 loopctl.py _run-job --spec /tmp/j-done-13.spec.json"},
                            run_id="review-a", run_job_ids={"j-done-13"}, repo=repo,
                        ),
                        "_tmux_window_belongs_to_run MUST fail closed when list-panes fails!",
                    )
                finally:
                    loopctl.tmux_bin = orig_tb13
                    loopctl._tmux_run = orig_tr13

                # ── #7: Legacy snippet migration preserves custom Codex bullet inserted BEFORE stock Codex bullet! ──
                ag13 = root / "AGENTS-r13.md"
                ag13.write_text(
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——旧版。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——旧版。\n"
                    "- **Codex（`codex`）**：作为只读审校员，禁止执行生产数据库迁移。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——旧版。\n",
                    encoding="utf-8",
                )
                loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag13), update=True, json=True))
                txt13 = ag13.read_text(encoding="utf-8")
                self.assertIn("作为只读审校员，禁止执行生产数据库迁移", txt13, "Custom Codex bullet inserted before stock Codex bullet MUST survive migration!")
                self.assertIn(loopctl.AGENTS_SNIPPET_START, txt13)
                self.assertIn(loopctl.AGENTS_SNIPPET_END, txt13)
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux


    def test_r13_r14_all_8_invariants_failover_gen_async_kbint_cmux_idle_blocked_cleanup_cross_run_vim_pane_append_bullet_wal_signoff(self) -> None:
        """R13/R14 real-behavior regression tests covering all 8 BLOCKING findings + all 3 suggestions."""
        import errno
        import io
        import shutil
        import sqlite3
        from contextlib import redirect_stdout
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            spawned_procs: list[subprocess.Popen[Any]] = []
            try:
                cache_root = root / "cache-r14"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
                base_env14 = dict(
                    os.environ, HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )

                repo = root / "repo-r14"
                repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
                base_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

                db14 = root / "cc-switch-r14.db"
                conn14 = sqlite3.connect(str(db14))
                conn14.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, "
                    "website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, "
                    "meta TEXT DEFAULT '{}', is_current BOOLEAN DEFAULT 0, in_failover_queue BOOLEAN DEFAULT 0, "
                    "cost_multiplier TEXT DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT)"
                )
                conn14.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cx14", "codex", "CX14", json.dumps({"auth": {"OPENAI_API_KEY": "sk-test-cx14"}, "config": 'model = "gpt-6.2-sol"\n'})),
                )
                conn14.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cc14", "claude", "CC14", json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-test-cc14"}})),
                )
                conn14.commit()
                conn14.close()
                os.environ[pf.CC_SWITCH_DB_ENV] = str(db14)

                # Suggestion 1: init rejects trailing-whitespace run_id
                with self.assertRaisesRegex(ValueError, "whitespace"):
                    loopctl.cmd_init(
                        loopctl.argparse.Namespace(
                            repo=str(repo), slug="s14", run_id="review ", agy_id="", complexity="simple",
                            max_rounds=2, architect="agy", executor="claude", verifier="agy", reviewer="",
                            track=[], tmux_session="", json=True,
                        )
                    )

                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "run-a", "--slug", "r14", "--json"],
                    env=base_env14, check=True, stdout=subprocess.DEVNULL,
                )
                rd_a = repo / ".agent-loop" / "run-a"

                # ── #1: Failover recovery binds `delivery_commit_full` AND advances `delivery_generation`, blocking stale signoff! ──
                wt_dir = root / "wt-r14"
                subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/r14", str(wt_dir)], cwd=repo, check=True)
                (wt_dir / "feat.py").write_text("f = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "feat.py"], cwd=wt_dir, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: unmerged delivery X"], cwd=wt_dir, check=True)
                commit_x = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt_dir, text=True).strip()

                # Record prior PASS + UX at base_head generation 1
                m1 = loopctl.load_manifest(rd_a)
                m1["delivery_generation"] = 1
                m1["verdict"] = "PASS"
                m1["verdict_head_full"] = base_head
                m1["verdict_generation"] = 1
                m1["ux_head_full"] = base_head
                m1["ux_generation"] = 1
                succ_exit_14 = rd_a / loopctl.JOBS_DIR / "fo-succ-14.exit.json"
                succ_exit_14.parent.mkdir(parents=True, exist_ok=True)
                succ_exit_14.write_text(
                    json.dumps({
                        "exit_code": 0, "outcome": "COMPLETED", "group_stopped": True,
                        "head_commit_full": commit_x, "finished_at": loopctl.now_iso(),
                    }),
                    encoding="utf-8",
                )
                m1["jobs"] = [
                    {"job_id": "fo-src-14", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(wt_dir), "status": "STALLED", "failover_state": "IN_PROGRESS", "failover_pid": 99999999},
                    {"job_id": "fo-succ-14", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(wt_dir), "status": "STARTING", "launcher_pid": 99999999, "pid": 99999999,
                     "failover_from": "fo-src-14", "exit_file": str(succ_exit_14)},
                ]
                loopctl.save_manifest(rd_a, m1)
                loopctl.append_event(
                    repo, rd_a, role="agy", event="verifier_audit", summary="prior pass", body="ok",
                    verdict="PASS", extra={"delivery_generation": 1, "git_head_full": base_head},
                )
                fo1 = loopctl._execute_failover(
                    repo=repo, run_dir=rd_a, manifest=loopctl.load_manifest(rd_a), old_job=m1["jobs"][0],
                    harness="codex", workdir=wt_dir, session_id="", to_provider_spec="CX14", reason="retry",
                )
                self.assertEqual(fo1["reason"], "failover_already_completed_by_successor")
                # Reset linked worktree to base WITHOUT merging commit_x!
                subprocess.run(["git", "reset", "--hard", "-q", base_head], cwd=wt_dir, check=True)
                m1_after = loopctl.load_manifest(rd_a)
                succ_rec = next(j for j in m1_after["jobs"] if j["job_id"] == "fo-succ-14")
                self.assertEqual(succ_rec.get("delivery_commit_full"), commit_x, "Failover recovery MUST bind delivery_commit_full!")
                self.assertGreater(int(m1_after.get("delivery_generation") or 0), 1, "Failover recovery MUST advance delivery_generation!")
                self.assertEqual(m1_after.get("verdict"), "PENDING", "Failover recovery MUST invalidate prior PASS verdict!")
                ok_g, blockers, _ = loopctl._evaluate_signoff_gate(
                    m1_after, loopctl.load_events(rd_a), repo=repo, skip_ux=True
                )
                self.assertFalse(ok_g, "Signoff MUST reject unmerged failover delivery!")
                self.assertTrue(
                    any(commit_x[:7] in b and "fo-succ-14" in b for b in blockers),
                    f"Expected unmerged delivery commit blocker: {blockers}",
                )

                # ── #2: Async `delegate` interrupted by KeyboardInterrupt during `_commit_started_job` stops wrapper cleanly! ──
                fake_bin14 = root / "fbin-r14"
                fake_bin14.mkdir()
                (fake_bin14 / "codex").write_text("#!/usr/bin/env bash\nsleep 30\n", encoding="utf-8")
                (fake_bin14 / "codex").chmod(0o755)
                old_path14 = os.environ.get("PATH", "")
                orig_commit = loopctl._commit_started_job
                spawned_job_id_holder: list[str] = []
                def _kbint_commit(*a: Any, **kw: Any) -> Any:
                    if len(a) >= 3 and isinstance(a[2], dict) and a[2].get("job_id"):
                        spawned_job_id_holder.append(str(a[2]["job_id"]))
                    raise KeyboardInterrupt("simulated Ctrl-C during commit")
                try:
                    os.environ["PATH"] = f"{fake_bin14}:{old_path14}"
                    loopctl._commit_started_job = _kbint_commit
                    m_clr = loopctl.load_manifest(rd_a)
                    m_clr["jobs"] = []
                    loopctl.save_manifest(rd_a, m_clr)
                    with self.assertRaises(KeyboardInterrupt):
                        loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="run-a", from_role="agy", to="codex",
                                role_name="executor", track="", workdir=str(repo), wave="", label="kbint-async",
                                prompt="work", prompt_file="", model="", reasoning_effort="",
                                session_id="", name="", sandbox="workspace-write", ultracode=None,
                                rework=False, force=False, dry_run=False, sync=False, timeout=10,
                                tmux=False, tmux_session="", provider="", fallback="", recovery_mode="",
                                summary="", allow_nested=False,
                            )
                        )
                    self.assertTrue(spawned_job_id_holder, "Wrapper should have launched before KeyboardInterrupt")
                    j_kb = next(j for j in loopctl.load_manifest(rd_a)["jobs"] if j["job_id"] == spawned_job_id_holder[0])
                    self.assertEqual(j_kb["status"], "STOPPED", "KeyboardInterrupt after launch MUST stop worker and record STOPPED (not CANCELLED)!")
                    self.assertEqual(loopctl._probe_job_liveness(j_kb, repo=repo)[0], "STOPPED", "Detached worker MUST NOT be orphaned!")
                finally:
                    loopctl._commit_started_job = orig_commit
                    os.environ["PATH"] = old_path14

                # ── #3: `cmux` send timeout while interactive session reports `idle` keeps writer claim held (`STOP_FAILED`)! ──
                orig_qcc3 = loopctl.query_claude_agents_checked
                orig_srun3 = loopctl.subprocess.run
                try:
                    os.environ["CMUX_SURFACE_ID"] = "surf-14"
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True, [{"id": "bg-i14", "sessionId": "sid-int-14", "kind": "interactive", "status": "idle", "state": "idle"}], ""
                    )
                    def _timeout_cmux(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, list) and cmd and str(cmd[0]).endswith("/cmux"):
                            raise subprocess.TimeoutExpired(cmd, 10)
                        return orig_srun3(cmd, *a, **kw)
                    loopctl.subprocess.run = _timeout_cmux
                    with self.assertRaises(subprocess.TimeoutExpired):
                        loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="run-a", event="handoff_to_cc",
                                prompt="queued prompt", prompt_file="", session_id="sid-int-14",
                                cmux_target="cc-pane-14", summary="", ultracode=False, dry_run=False, force=False,
                            )
                        )
                    m3 = loopctl.load_manifest(rd_a)
                    cmux_jobs = [j for j in m3["jobs"] if j.get("backend") == "cmux"]
                    self.assertTrue(cmux_jobs)
                    self.assertEqual(cmux_jobs[-1]["status"], "STOP_FAILED", "Timed-out cmux send with open idle interactive session MUST be STOP_FAILED!")
                    conflicts3 = loopctl.find_active_write_conflicts(repo, m3, target_workdir=repo)
                    self.assertTrue(conflicts3, "Writer claim MUST stay held after timed-out cmux send while interactive session is open!")
                    # Clean up cmux claim for subsequent subtests
                    loopctl._release_workdir_writer_claim(repo, repo, job_id=cmux_jobs[-1]["job_id"], spawn_token=cmux_jobs[-1]["spawn_token"])
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc3
                    loopctl.subprocess.run = orig_srun3
                    if old_cmux is None:
                        os.environ.pop("CMUX_SURFACE_ID", None)
                    else:
                        os.environ["CMUX_SURFACE_ID"] = old_cmux

                # ── #4: Blocked Claude agent runtime retained by watch MUST survive BOTH scoped AND `--all` cleanup! ──
                blk_rt = pf.materialize_claude_runtime(
                    "p-cc14", run_slug="run-a", job_id="cc-blk-14", db_path=db14, runtime_root=rt_dir,
                    lease_meta={"repo": str(repo), "workdir": str(repo), "run_id": "run-a", "backend": "claude_bg"},
                )
                pf.update_runtime_lease(blk_rt["runtime_dir"], expected_job_id="cc-blk-14", state="RUNNING", bg_id="bg-blk-14", session_id="sid-blk-14")
                m4 = loopctl.load_manifest(rd_a)
                m4["jobs"] = [{
                    "job_id": "cc-blk-14", "harness": "claude", "backend": "claude_bg", "mode": "write",
                    "workdir": str(repo), "bg_id": "bg-blk-14", "session_id": "sid-blk-14",
                    "runtime_dir": blk_rt["runtime_dir"], "status": "BLOCKED_OR_FAILED",
                }]
                loopctl.save_manifest(rd_a, m4)
                orig_qcc4 = loopctl.query_claude_agents_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True, [{"id": "bg-blk-14", "sessionId": "sid-blk-14", "state": "blocked", "status": "idle", "cwd": str(repo)}], ""
                    )
                    self.assertEqual(loopctl._probe_job_liveness(m4["jobs"][0], repo=repo)[0], "ALIVE")
                    with redirect_stdout(io.StringIO()):
                        loopctl.cmd_providers(loopctl.argparse.Namespace(providers_cmd="cleanup", repo=str(repo), run_id="run-a", all=False, json=True))
                        loopctl.cmd_providers(loopctl.argparse.Namespace(providers_cmd="cleanup", repo=str(repo), run_id=None, all=True, json=True))
                    self.assertTrue(Path(blk_rt["runtime_dir"]).exists(), "Blocked Claude agent runtime MUST survive scoped AND --all cleanup!")
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc4

                # ── #5: Cross-run consultation session isolation (Run A consult SID rejected in Run B, even if Run A deleted!) ──
                loopctl.append_event(
                    repo, rd_a, role="claude", event="cross_feedback", summary="run-a consult",
                    body="advisory", extra={"session_id": "sid-ro-sibling-only"},
                )
                loopctl._record_consult_session_provenance(rd_a, "sid-ro-provenance-log", harness="claude", job_id="c-14")
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "run-b", "--slug", "r14b", "--json"],
                    env=base_env14, check=True, stdout=subprocess.DEVNULL,
                )
                rd_b = repo / ".agent-loop" / "run-b"
                for ro_sid in ("sid-ro-sibling-only", "sid-ro-provenance-log"):
                    buf_d5 = io.StringIO()
                    with redirect_stdout(buf_d5):
                        rc_d5 = loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="run-b", from_role="agy", to="claude",
                                role_name="executor", track="", workdir=str(repo), wave="", label="xrun-sid",
                                prompt="write code", prompt_file="", model="", reasoning_effort="",
                                session_id=ro_sid, name="", sandbox="workspace-write", ultracode=False,
                                rework=False, force=False, dry_run=True, sync=True, timeout=10,
                                tmux=False, tmux_session="", provider="", fallback="", recovery_mode="",
                                summary="", allow_nested=False,
                            )
                        )
                    self.assertEqual(rc_d5, 2, f"Run B delegate MUST reject Run A consult SID {ro_sid}!")
                    self.assertEqual(json.loads(buf_d5.getvalue())["reason"], "consult_session_write_forbidden")
                    buf_s5 = io.StringIO()
                    with redirect_stdout(buf_s5):
                        rc_s5 = loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="run-b", event="handoff_to_cc",
                                prompt="write code", prompt_file="", session_id=ro_sid,
                                cmux_target="", summary="", ultracode=False, dry_run=True, force=False,
                            )
                        )
                    self.assertEqual(rc_s5, 2, f"Run B send-cc MUST reject Run A consult SID {ro_sid}!")
                    self.assertEqual(json.loads(buf_s5.getvalue())["reason"], "consult_session_write_forbidden")
                # Even if Run A dir is deleted, `.consult-sessions.jsonl` still blocks `sid-ro-provenance-log` in Run B!
                shutil.rmtree(rd_a)
                self.assertTrue(loopctl._is_consult_session_id(rd_b, loopctl.load_manifest(rd_b), "sid-ro-provenance-log"))

                # ── #6: Lost tmux launch ACK NEVER signals a user pane running `vim <job_id>.spec.json`! ──
                vim_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                spawned_procs.append(vim_proc)
                ok_r6, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, rd_b, job_id="j-vim-14", harness="codex", workdir=repo, branch="main",
                    spawn_token="tok-vim14", from_role="agy", is_rework=False, force=False, backend="wrapper",
                )
                self.assertTrue(ok_r6)
                orig_tb6 = loopctl.tmux_bin
                orig_tr6 = loopctl._tmux_run
                orig_kill6 = loopctl.os.kill
                signalled_pids: list[int] = []
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    def _fake_vim_tmux(argv: list[str], **_kw: Any) -> tuple[int, str, str]:
                        if argv and argv[0] == "list-windows":
                            return 0, f"1|@6|editor|%6|{vim_proc.pid}|0||||vim /tmp/j-vim-14.spec.json", ""
                        if argv and argv[0] == "list-panes":
                            return 1, "", "list-panes error"
                        return 0, "", ""
                    loopctl._tmux_run = _fake_vim_tmux
                    def _spy_kill(p: int, sig: int) -> None:
                        if sig != 0:
                            signalled_pids.append(p)
                        return orig_kill6(p, sig)
                    loopctl.os.kill = _spy_kill
                    loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, rd_b, repo, job_id="j-vim-14", spawn_token="tok-vim14",
                        harness="codex", backend="wrapper", tmux_sess="hl-vim", win_name="cx",
                    )
                    self.assertNotIn(vim_proc.pid, signalled_pids, "User pane running vim on spec file MUST NEVER receive OS signal!")
                    self.assertIsNone(vim_proc.poll(), "User editor process MUST remain alive!")
                    j_vim = next(j for j in loopctl.load_manifest(rd_b)["jobs"] if j["job_id"] == "j-vim-14")
                    self.assertEqual(int(j_vim.get("wrapper_pid") or 0), 0, "User vim PID MUST NOT be recorded as wrapper_pid!")
                finally:
                    loopctl.tmux_bin = orig_tb6
                    loopctl._tmux_run = orig_tr6
                    loopctl.os.kill = orig_kill6

                # ── #7: Legacy snippet migration preserves project rule appended directly onto baseline 92f44f0 Codex bullet! ──
                ag14_app = root / "AGENTS-r14-appended.md"
                ag14_app.write_text(
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。本项目生产数据库只读，严禁执行迁移。\n",
                    encoding="utf-8",
                )
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag14_app), update=True, json=True))
                self.assertIn("本项目生产数据库只读，严禁执行迁移", ag14_app.read_text(encoding="utf-8"))

                ag14_stock = root / "AGENTS-r14-stock.md"
                ag14_stock.write_text(
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。\n",
                    encoding="utf-8",
                )
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag14_stock), update=True, json=True))
                stock_txt = ag14_stock.read_text(encoding="utf-8")
                self.assertNotIn("默认最多 2 轮", stock_txt, "Unmodified baseline 92f44f0 snippet SHOULD be upgraded cleanly!")
                self.assertIn(loopctl.AGENTS_SNIPPET_START, stock_txt)

                # ── #8: WAL durable committed signoff survives append failure across BOTH retry AND `abort`! ──
                orig_app_jl = loopctl._append_jsonl_line
                def _fail_once_on_signoff(path: Path, entry: dict[str, Any]) -> None:
                    if entry.get("event") == "signoff":
                        raise OSError(errno.ENOSPC, "disk full on signoff append")
                    return orig_app_jl(path, entry)
                try:
                    loopctl._append_jsonl_line = _fail_once_on_signoff
                    with self.assertRaises(OSError):
                        loopctl.append_event(
                            repo, rd_b, role="agy", event="signoff", summary="first signoff", body="verified",
                            phase="DONE", extra={"signed_off_head_full": base_head}, expected_live_head_full=base_head,
                        )
                finally:
                    loopctl._append_jsonl_line = orig_app_jl
                evs_after_fail = loopctl.load_events(rd_b)
                self.assertTrue(any(e.get("event") == "signoff" and e.get("summary") == "first signoff" for e in evs_after_fail))
                # Even if phase flips to ABORTING directly without appending, WAL event stays visible!
                m8 = loopctl.load_manifest(rd_b)
                m8["phase"] = "ABORTING"
                loopctl.save_manifest(rd_b, m8)
                self.assertTrue(
                    any(e.get("event") == "signoff" and e.get("summary") == "first signoff" for e in loopctl.load_events(rd_b)),
                    "Committed signoff WAL event MUST remain visible even after phase changes to ABORTING!",
                )
                # Retry signoff succeeds -> BOTH first signoff and retry signoff are flushed to events.jsonl!
                loopctl.append_event(
                    repo, rd_b, role="agy", event="signoff", summary="retry signoff", body="verified2",
                    phase="DONE", extra={"signed_off_head_full": base_head}, expected_live_head_full=base_head, force_phase=True,
                )
                # Followed by abort -> first signoff is durably on disk in events.jsonl!
                loopctl.append_event(repo, rd_b, role="user", event="abort", summary="later abort", body="", phase="ABORTED", force_phase=True)
                raw_jl = (rd_b / loopctl.EVENTS_FILE).read_text(encoding="utf-8")
                self.assertIn("first signoff", raw_jl, "First committed signoff MUST be flushed to events.jsonl, NEVER discarded on retry/abort!")
                self.assertIn("retry signoff", raw_jl)
                self.assertIn("later abort", raw_jl)

                # Suggestion 2: invalid --fallback does NOT materialize leaked runtime dir!
                before_rts = set(p.name for p in rt_dir.rglob("*") if p.is_dir()) if rt_dir.exists() else set()
                with self.assertRaises(ValueError):
                    loopctl.cmd_delegate(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id="run-b", from_role="agy", to="codex",
                            role_name="executor", track="", workdir=str(repo), wave="", label="bad-fb",
                            prompt="work", prompt_file="", model="", reasoning_effort="",
                            session_id="", name="", sandbox="workspace-write", ultracode=None,
                            rework=False, force=True, dry_run=False, sync=False, timeout=10,
                            tmux=False, tmux_session="", provider="CX14", fallback="nonexistent-provider-xyz",
                            recovery_mode="", summary="", allow_nested=False,
                        )
                    )
                after_rts = set(p.name for p in rt_dir.rglob("*") if p.is_dir()) if rt_dir.exists() else set()
                self.assertEqual(before_rts, after_rts, "Invalid --fallback MUST NOT leak a materialized runtime dir!")
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db


    def test_r14_r15_all_9_invariants_double_kbint_cmux_claim_ext_blocked_hier_run_failed_consult_vim_argv_heading_wal_dedup(self) -> None:
        """R14/R15 real-behavior regression tests covering all 9 BLOCKING findings + all 3 suggestions."""
        import io
        import sqlite3
        from contextlib import redirect_stdout
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            spawned_procs: list[subprocess.Popen[Any]] = []
            try:
                cache_root = root / "cache-r15"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
                base_env15 = dict(
                    os.environ, HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )

                repo = root / "repo-r15"
                repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
                head1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

                db15 = root / "cc-switch-r15.db"
                conn15 = sqlite3.connect(str(db15))
                conn15.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, "
                    "website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, "
                    "meta TEXT DEFAULT '{}', is_current BOOLEAN DEFAULT 0, in_failover_queue BOOLEAN DEFAULT 0, "
                    "cost_multiplier TEXT DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT)"
                )
                conn15.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cx15", "codex", "CX15", json.dumps({"auth": {"OPENAI_API_KEY": "sk-test-cx15"}, "config": 'model = "gpt-6.2-sol"\n'})),
                )
                conn15.commit()
                conn15.close()
                os.environ[pf.CC_SWITCH_DB_ENV] = str(db15)

                # ── #4 + Suggestion 2: Reject hierarchical --run-id (`release/review`) AND trailing-space --slug! ──
                with self.assertRaisesRegex(ValueError, "path separators"):
                    loopctl.cmd_init(
                        loopctl.argparse.Namespace(
                            repo=str(repo), slug="s15", run_id="release/review", agy_id="", complexity="simple",
                            max_rounds=2, architect="agy", executor="claude", verifier="agy", reviewer="",
                            track=[], tmux_session="", json=True,
                        )
                    )
                with self.assertRaisesRegex(ValueError, "whitespace"):
                    loopctl.cmd_init(
                        loopctl.argparse.Namespace(
                            repo=str(repo), slug="s15 ", run_id="", agy_id="", complexity="simple",
                            max_rounds=2, architect="agy", executor="claude", verifier="agy", reviewer="",
                            track=[], tmux_session="", json=True,
                        )
                    )

                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "fix", "--slug", "fix", "--json"],
                    env=base_env15, check=True, stdout=subprocess.DEVNULL,
                )
                rd_fix = repo / ".agent-loop" / "fix"

                # Legacy pre-existing nested run `.agent-loop/release/review` consultation provenance IS discovered from `fix`!
                rd_hier = repo / ".agent-loop" / "release" / "review"
                rd_hier.mkdir(parents=True)
                (rd_hier / loopctl.MANIFEST_FILE).write_text(
                    json.dumps({
                        "run_id": "release/review",
                        "jobs": [{"job_id": "c-hier", "harness": "claude", "mode": "consult", "session_id": "sid-hier-manifest"}],
                    }),
                    encoding="utf-8",
                )
                loopctl._record_consult_session_provenance(rd_hier, "sid-hier-reg", harness="claude", job_id="c-hier2")
                self.assertTrue((repo / ".agent-loop" / loopctl.CONSULT_PROVENANCE_FILE).exists(), "Provenance MUST write at .agent-loop root!")
                self.assertFalse((rd_hier.parent / loopctl.CONSULT_PROVENANCE_FILE).exists(), "Provenance MUST NOT write under nested subdir!")
                self.assertTrue(loopctl._is_consult_session_id(rd_fix, loopctl.load_manifest(rd_fix), "sid-hier-manifest"))
                self.assertTrue(loopctl._is_consult_session_id(rd_fix, loopctl.load_manifest(rd_fix), "sid-hier-reg"))

                # ── #1: Double KeyboardInterrupt (during _commit_started_job AND during _stop_job_worker_checked) keeps claim & marks STOP_FAILED! ──
                fake_bin15 = root / "fbin-r15"
                fake_bin15.mkdir()
                (fake_bin15 / "codex").write_text("#!/usr/bin/env bash\nsleep 30\n", encoding="utf-8")
                (fake_bin15 / "codex").chmod(0o755)
                old_path15 = os.environ.get("PATH", "")
                orig_commit15 = loopctl._commit_started_job
                orig_stop15 = loopctl._stop_job_worker_checked
                dbl_jid_holder: list[str] = []
                def _kb1(*a: Any, **kw: Any) -> Any:
                    if len(a) >= 3 and isinstance(a[2], dict) and a[2].get("job_id"):
                        dbl_jid_holder.append(str(a[2]["job_id"]))
                    raise KeyboardInterrupt("1st Ctrl-C during commit")
                def _kb2(*a: Any, **kw: Any) -> Any:
                    raise KeyboardInterrupt("2nd Ctrl-C during teardown")
                try:
                    os.environ["PATH"] = f"{fake_bin15}:{old_path15}"
                    loopctl._commit_started_job = _kb1
                    loopctl._stop_job_worker_checked = _kb2
                    with self.assertRaises(KeyboardInterrupt):
                        loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="fix", from_role="agy", to="codex",
                                role_name="executor", track="", workdir=str(repo), wave="", label="dbl-kbint",
                                prompt="work", prompt_file="", model="", reasoning_effort="",
                                session_id="", name="", sandbox="workspace-write", ultracode=None,
                                rework=False, force=False, dry_run=False, sync=False, timeout=10,
                                tmux=False, tmux_session="", provider="", fallback="", recovery_mode="",
                                summary="", allow_nested=False,
                            )
                        )
                finally:
                    loopctl._commit_started_job = orig_commit15
                    loopctl._stop_job_worker_checked = orig_stop15
                    os.environ["PATH"] = old_path15
                self.assertTrue(dbl_jid_holder)
                m1_after = loopctl.load_manifest(rd_fix)
                j_dbl = next(j for j in m1_after["jobs"] if j["job_id"] == dbl_jid_holder[0])
                self.assertEqual(j_dbl["status"], "STOP_FAILED", "Interrupted teardown MUST record STOP_FAILED (NOT CANCELLED)!")
                self.assertTrue(loopctl.find_active_write_conflicts(repo, m1_after, target_workdir=repo), "Interrupted teardown MUST keep writer claim held!")
                # Now stop the live worker cleanly and release claim for subsequent subtests
                ok_cln1, _, _ = loopctl._stop_job_worker_checked(j_dbl, "codex", repo, "")
                self.assertTrue(ok_cln1)
                loopctl._release_workdir_writer_claim(repo, repo, job_id=j_dbl["job_id"], spawn_token=j_dbl["spawn_token"])
                m_reset = loopctl.load_manifest(rd_fix)
                m_reset["jobs"] = []
                loopctl.save_manifest(rd_fix, m_reset)

                # ── #2: Successful `cmux` send while interactive session is `idle` keeps claim & blocks subsequent Codex delegate! ──
                orig_qcc2 = loopctl.query_claude_agents_checked
                orig_srun2 = loopctl.subprocess.run
                try:
                    os.environ["CMUX_SURFACE_ID"] = "surf-15"
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True, [{"id": "bg-i15", "sessionId": "sid-int-15", "kind": "interactive", "status": "idle", "state": "idle"}], ""
                    )
                    def _ok_cmux(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, list) and cmd and str(cmd[0]).endswith("/cmux"):
                            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
                        return orig_srun2(cmd, *a, **kw)
                    loopctl.subprocess.run = _ok_cmux
                    with redirect_stdout(io.StringIO()):
                        rc_cmux = loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="fix", event="handoff_to_cc",
                                prompt="queued work", prompt_file="", session_id="sid-int-15",
                                cmux_target="cc-pane-15", summary="", ultracode=False, dry_run=False, force=False,
                            )
                        )
                    self.assertEqual(rc_cmux, 0)
                    os.environ["PATH"] = f"{fake_bin15}:{old_path15}"
                    buf_cx2 = io.StringIO()
                    with redirect_stdout(buf_cx2):
                        rc_cx2 = loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="fix", from_role="agy", to="codex",
                                role_name="executor", track="", workdir=str(repo), wave="", label="collide-cmux",
                                prompt="conflicting write", prompt_file="", model="", reasoning_effort="",
                                session_id="", name="", sandbox="workspace-write", ultracode=None,
                                rework=False, force=False, dry_run=False, sync=False, timeout=10,
                                tmux=False, tmux_session="", provider="", fallback="", recovery_mode="",
                                summary="", allow_nested=False,
                            )
                        )
                    self.assertEqual(rc_cx2, 2, f"Codex delegate MUST be blocked by open idle cmux session! out={buf_cx2.getvalue()}")
                    self.assertEqual(json.loads(buf_cx2.getvalue())["reason"], "active_writer_conflict")
                    # Clean up cmux claim/job
                    m2c = loopctl.load_manifest(rd_fix)
                    for j_c in m2c["jobs"]:
                        loopctl._release_workdir_writer_claim(repo, repo, job_id=j_c["job_id"], spawn_token=j_c["spawn_token"])
                    m2c["jobs"] = []
                    loopctl.save_manifest(rd_fix, m2c)
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc2
                    loopctl.subprocess.run = orig_srun2
                    os.environ["PATH"] = old_path15
                    if old_cmux is None:
                        os.environ.pop("CMUX_SURFACE_ID", None)
                    else:
                        os.environ["CMUX_SURFACE_ID"] = old_cmux

                # ── #3: External untracked Claude agent reporting `state="blocked", status="idle"` blocks claim, conflicts & send-cc! ──
                ext_blk = (True, [{"id": "ext-blk-15", "sessionId": "sid-ext-blk-15", "state": "blocked", "status": "idle", "cwd": str(repo)}], "")
                ok_cl3, conf3, _ = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="fix", job_id="cx-vs-blk", harness="codex", backend="wrapper",
                    claude_agents_checked=ext_blk, force=False,
                )
                self.assertFalse(ok_cl3, "Blocked external Claude agent MUST block new writer claim!")
                self.assertTrue(conf3)
                self.assertTrue(loopctl.find_active_write_conflicts(repo, loopctl.load_manifest(rd_fix), target_workdir=repo, claude_agents_checked=ext_blk))
                orig_qcc3 = loopctl.query_claude_agents_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: ext_blk
                    buf_s3 = io.StringIO()
                    with redirect_stdout(buf_s3):
                        rc_s3 = loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="fix", event="handoff_to_cc",
                                prompt="do work", prompt_file="", session_id="sid-ext-blk-15",
                                cmux_target="", summary="", ultracode=False, dry_run=False, force=False,
                            )
                        )
                    self.assertEqual(rc_s3, 0)
                    s3_obj = json.loads(buf_s3.getvalue())
                    self.assertFalse(s3_obj["sent"])
                    self.assertEqual(s3_obj["reason"], "session_busy", "send-cc MUST treat blocked session as busy/unavailable!")
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc3

                # ── #5: Failed `consult --session-id <write-sid>` NEVER taints the input write session as read-only! ──
                fail_bin15 = root / "fbin-fail-r15"
                fail_bin15.mkdir()
                (fail_bin15 / "claude").write_text("#!/usr/bin/env bash\necho 'auth error' >&2\nexit 1\n", encoding="utf-8")
                (fail_bin15 / "claude").chmod(0o755)
                try:
                    os.environ["PATH"] = f"{fail_bin15}:{old_path15}"
                    with redirect_stdout(io.StringIO()):
                        rc_fc = loopctl.cmd_consult(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="fix", from_role="agy", to="claude",
                                workdir=str(repo), label="failed-consult-write-sid", prompt="question",
                                prompt_file="", model="", reasoning_effort="", session_id="sid-real-write-15",
                                timeout=10, tmux=False, tmux_session="", provider="", summary="",
                                dry_run=False, allow_nested=False, json=True,
                            )
                        )
                    self.assertEqual(rc_fc, 1)
                finally:
                    os.environ["PATH"] = old_path15
                self.assertFalse(
                    loopctl._is_consult_session_id(rd_fix, loopctl.load_manifest(rd_fix), "sid-real-write-15"),
                    "Failed consult with input --session-id MUST NOT taint write session as read-only!",
                )
                with redirect_stdout(io.StringIO()):
                    rc_del5 = loopctl.cmd_delegate(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id="fix", from_role="agy", to="claude",
                            role_name="executor", track="", workdir=str(repo), wave="", label="ok-write-sid",
                            prompt="continue", prompt_file="", model="", reasoning_effort="",
                            session_id="sid-real-write-15", name="", sandbox="workspace-write", ultracode=False,
                            rework=False, force=False, dry_run=True, sync=True, timeout=10,
                            tmux=False, tmux_session="", provider="", fallback="", recovery_mode="",
                            summary="", allow_nested=False,
                        )
                    )
                self.assertEqual(rc_del5, 0, "Write session after failed consult MUST still be accepted by delegate!")

                # ── #6: Strict argv parser rejects `vim +/_run-job /path/to/loopctl.py /tmp/<job_id>.spec.json` everywhere! ──
                vim_tricky = "vim +/_run-job /path/to/loopctl.py /tmp/j-vim-15.spec.json"
                self.assertFalse(loopctl._is_managed_run_job_cmd(vim_tricky, "j-vim-15"))
                self.assertFalse(
                    loopctl._tmux_pane_belongs_to_run(
                        {"hl_run_id": "", "hl_job_id": "", "window_name": "ed", "pane_start_command": vim_tricky},
                        run_id="fix", run_job_ids={"j-vim-15"}, repo=repo,
                    )
                )
                self.assertTrue(loopctl._is_managed_run_job_cmd("python3 -B /path/to/loopctl.py _run-job --spec /tmp/j-vim-15.spec.json", "j-vim-15"))
                vim_p15 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                spawned_procs.append(vim_p15)
                ok_r6, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, rd_fix, job_id="j-vim-15", harness="codex", workdir=repo, branch="main",
                    spawn_token="tok-vim15", from_role="agy", is_rework=False, force=False, backend="wrapper",
                )
                self.assertTrue(ok_r6)
                orig_tb6 = loopctl.tmux_bin
                orig_tr6 = loopctl._tmux_run
                orig_kill6 = loopctl.os.kill
                sigs6: list[int] = []
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    loopctl._tmux_run = lambda argv, **_kw: (
                        (0, f"1|@15|ed|%15|{vim_p15.pid}|0||||{vim_tricky}", "")
                        if argv and argv[0] == "list-windows"
                        else (1, "", "list-panes error")
                    )
                    def _spy_k6(p: int, sig: int) -> None:
                        if sig != 0:
                            sigs6.append(p)
                        return orig_kill6(p, sig)
                    loopctl.os.kill = _spy_k6
                    loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, rd_fix, repo, job_id="j-vim-15", spawn_token="tok-vim15",
                        harness="codex", backend="wrapper", tmux_sess="hl-v15", win_name="ed",
                    )
                    self.assertNotIn(vim_p15.pid, sigs6, "Tricky vim argv MUST NEVER receive OS signal!")
                    self.assertIsNone(vim_p15.poll())
                finally:
                    loopctl.tmux_bin = orig_tb6
                    loopctl._tmux_run = orig_tr6
                    loopctl.os.kill = orig_kill6

                # ── #7: Custom restriction heading `## 多 Harness 协作角色（仅限本地开发环境）` is NEVER overwritten! ──
                ag15 = root / "AGENTS-r15-custom-heading.md"
                ag15.write_text(
                    "## 多 Harness 协作角色（仅限本地开发环境，严禁操作生产库）\n\n"
                    "- 允许本地执行数据库迁移测试。\n",
                    encoding="utf-8",
                )
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag15), update=True, json=True))
                txt15 = ag15.read_text(encoding="utf-8")
                self.assertIn("仅限本地开发环境，严禁操作生产库", txt15, "Custom restriction in heading MUST NEVER be erased!")
                self.assertIn("允许本地执行数据库迁移测试", txt15)

                # ── #8: Legacy R13 `committed_signoff_event` survives successful signoff retry into events.jsonl! ──
                m8 = loopctl.load_manifest(rd_fix)
                m8["committed_signoff_event"] = {
                    "timestamp": "2026-12-09T06:00:00+08:00",
                    "role": "agy",
                    "event": "signoff",
                    "summary": "r13-legacy-unflushed-signoff",
                    "body": "legacy verified",
                    "body_sha256": loopctl.sha256_prefix("legacy verified"),
                    "git_head_full": head1,
                }
                loopctl.save_manifest(rd_fix, m8)
                loopctl.append_event(
                    repo, rd_fix, role="agy", event="signoff", summary="r15-retry-signoff", body="retry verified",
                    phase="DONE", extra={"signed_off_head_full": head1}, expected_live_head_full=head1, force_phase=True,
                )
                raw_ev8 = (rd_fix / loopctl.EVENTS_FILE).read_text(encoding="utf-8")
                self.assertIn("r13-legacy-unflushed-signoff", raw_ev8, "Legacy R13 committed_signoff_event MUST survive retry!")
                self.assertIn("r15-retry-signoff", raw_ev8)

                # ── #9: Two distinct signoffs in the SAME second with identical summary/body at different commits BOTH survive! ──
                (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
                subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "second commit"], cwd=repo, check=True)
                head2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
                orig_now = loopctl.now_iso
                try:
                    loopctl.now_iso = lambda: "2026-12-09T07:00:00+08:00"
                    loopctl.append_event(
                        repo, rd_fix, role="agy", event="signoff", summary="same-second-signoff", body="ok",
                        phase="DONE", extra={"signed_off_head_full": head2}, expected_live_head_full=head2, force_phase=True,
                    )
                    (repo / "app.py").write_text("x = 3\n", encoding="utf-8")
                    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
                    subprocess.run(["git", "commit", "-q", "-m", "third commit"], cwd=repo, check=True)
                    head3 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
                    loopctl.append_event(
                        repo, rd_fix, role="agy", event="signoff", summary="same-second-signoff", body="ok",
                        phase="DONE", extra={"signed_off_head_full": head3}, expected_live_head_full=head3, force_phase=True,
                    )
                finally:
                    loopctl.now_iso = orig_now
                same_sec_evs = [e for e in loopctl.load_events(rd_fix) if e.get("summary") == "same-second-signoff"]
                self.assertEqual(len(same_sec_evs), 2, f"Two distinct same-second signoffs MUST BOTH survive! got={same_sec_evs}")
                self.assertEqual({e.get("signed_off_head_full") for e in same_sec_evs}, {head2, head3})

                # Suggestion 1: TIMEOUT successor with clean exit_file is reconciled to COMPLETED on failover retry!
                to_exit = rd_fix / loopctl.JOBS_DIR / "fo-to-succ.exit.json"
                to_exit.parent.mkdir(parents=True, exist_ok=True)
                to_exit.write_text(json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True, "head_commit_full": head3, "finished_at": loopctl.now_iso()}), encoding="utf-8")
                m_s1 = loopctl.load_manifest(rd_fix)
                m_s1["phase"] = "CODEX_EXECUTING"
                m_s1["jobs"] = [
                    {"job_id": "fo-src-s1", "harness": "codex", "backend": "wrapper", "mode": "write", "workdir": str(repo), "status": "STALLED", "failover_state": "IN_PROGRESS", "failover_pid": 99999999},
                    {"job_id": "fo-to-succ", "harness": "codex", "backend": "wrapper", "mode": "write", "workdir": str(repo), "status": "TIMEOUT", "pid": 99999999, "failover_from": "fo-src-s1", "exit_file": str(to_exit)},
                ]
                loopctl.save_manifest(rd_fix, m_s1)
                fo_s1 = loopctl._execute_failover(
                    repo=repo, run_dir=rd_fix, manifest=m_s1, old_job=m_s1["jobs"][0],
                    harness="codex", workdir=repo, session_id="", to_provider_spec="CX15", reason="retry-timeout",
                )
                self.assertEqual(fo_s1["reason"], "failover_already_completed_by_successor")
                self.assertEqual(next(j for j in loopctl.load_manifest(rd_fix)["jobs"] if j["job_id"] == "fo-to-succ")["status"], "COMPLETED")

                # Suggestion 3: Invalid --fallback leaves ZERO raw reply temp files in priv_dir!
                before_priv = set(priv_dir.rglob("*")) if priv_dir.exists() else set()
                with self.assertRaises(ValueError):
                    loopctl.cmd_delegate(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id="fix", from_role="agy", to="codex",
                            role_name="executor", track="", workdir=str(repo), wave="", label="bad-fb15",
                            prompt="work", prompt_file="", model="", reasoning_effort="",
                            session_id="", name="", sandbox="workspace-write", ultracode=None,
                            rework=False, force=True, dry_run=False, sync=False, timeout=10,
                            tmux=False, tmux_session="", provider="CX15", fallback="no-such-prov",
                            recovery_mode="", summary="", allow_nested=False,
                        )
                    )
                after_priv = set(priv_dir.rglob("*")) if priv_dir.exists() else set()
                self.assertEqual(before_priv, after_priv, "Invalid --fallback MUST NOT leave private reply artifacts!")
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db


    def test_r15_r16_all_8_invariants_cc_lost_ack_kbint_cmux_complete_claim_old_reply_consult_stream_sh_chain_indent_fsync_u2028(self) -> None:
        """R15/R16 real-behavior regression tests covering all 8 BLOCKING findings + Suggestion 1."""
        import errno
        import io
        import sqlite3
        from contextlib import redirect_stdout
        from datetime import datetime, timezone
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            try:
                cache_root = root / "cache-r16"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
                base_env16 = dict(
                    os.environ, HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )

                repo = root / "repo-r16"
                repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
                head1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

                db16 = root / "cc-switch-r16.db"
                conn16 = sqlite3.connect(str(db16))
                conn16.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, "
                    "website_url TEXT, category TEXT, created_at INTEGER, sort_index INTEGER, notes TEXT, "
                    "meta TEXT DEFAULT '{}', is_current BOOLEAN DEFAULT 0, in_failover_queue BOOLEAN DEFAULT 0, "
                    "cost_multiplier TEXT DEFAULT '1.0', limit_daily_usd TEXT, limit_monthly_usd TEXT, provider_type TEXT)"
                )
                conn16.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cx16", "codex", "CX16", json.dumps({"auth": {"OPENAI_API_KEY": "sk-test-cx16"}, "config": 'model = "gpt-6.2-sol"\n'})),
                )
                conn16.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config, is_current, in_failover_queue) VALUES (?, ?, ?, ?, 1, 1)",
                    ("p-cc16", "claude", "CC16", json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-test-cc16"}})),
                )
                conn16.commit()
                conn16.close()
                os.environ[pf.CC_SWITCH_DB_ENV] = str(db16)

                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r16", "--slug", "r16", "--json"],
                    env=base_env16, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r16"

                # ── #1: Interrupted `claude --bg` lost-ACK recovery MUST mark STOP_FAILED and retain writer claim & runtime! ──
                fake_bin16 = root / "fbin-r16"
                fake_bin16.mkdir()
                (fake_bin16 / "claude").write_text("#!/usr/bin/env bash\nsleep 1\n", encoding="utf-8")
                (fake_bin16 / "claude").chmod(0o755)
                (fake_bin16 / "codex").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
                (fake_bin16 / "codex").chmod(0o755)
                old_path16 = os.environ.get("PATH", "")
                orig_srun1 = loopctl.subprocess.run
                orig_unc1 = loopctl._mark_slot_cancel_and_verify_uncertain_launch
                orig_qcc1 = loopctl.query_claude_agents_checked
                try:
                    os.environ["PATH"] = f"{fake_bin16}:{old_path16}"
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [], "")
                    def _to_claude_bg(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, list) and "--bg" in cmd:
                            raise subprocess.TimeoutExpired(cmd, 30)
                        return orig_srun1(cmd, *a, **kw)
                    def _kbint_unc(*a: Any, **kw: Any) -> Any:
                        raise KeyboardInterrupt("2nd Ctrl-C during claude lost-ACK recovery")
                    loopctl.subprocess.run = _to_claude_bg
                    loopctl._mark_slot_cancel_and_verify_uncertain_launch = _kbint_unc
                    with self.assertRaises(KeyboardInterrupt):
                        loopctl.cmd_delegate(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="r16", from_role="agy", to="claude",
                                role_name="executor", track="", workdir=str(repo), wave="", label="cc-lost-kbint",
                                prompt="work", prompt_file="", model="", reasoning_effort="",
                                session_id="", name="", sandbox="workspace-write", ultracode=False,
                                rework=False, force=False, dry_run=False, sync=False, timeout=10,
                                tmux=False, tmux_session="", provider="CC16", fallback="", recovery_mode="",
                                summary="", allow_nested=False,
                            )
                        )
                    m1 = loopctl.load_manifest(rd)
                    j1 = m1["jobs"][-1]
                    self.assertEqual(j1["status"], "STOP_FAILED", "Interrupted claude lost-ACK recovery MUST record STOP_FAILED (NOT CANCELLED)!")
                    self.assertTrue(Path(j1["runtime_dir"]).exists(), "Runtime MUST stay intact when claude lost-ACK recovery is interrupted!")
                    self.assertTrue(loopctl.find_active_write_conflicts(repo, m1, target_workdir=repo), "Writer claim MUST stay held!")
                    # Cleanup claim/job for next subtests
                    loopctl._release_workdir_writer_claim(repo, repo, job_id=j1["job_id"], spawn_token=j1["spawn_token"])
                    pf.release_runtime_lease(j1["runtime_dir"], job_id=j1["job_id"])
                    pf.cleanup_runtime_dir(j1["runtime_dir"])
                    m1["jobs"] = []
                    loopctl.save_manifest(rd, m1)
                finally:
                    loopctl.subprocess.run = orig_srun1
                    loopctl._mark_slot_cancel_and_verify_uncertain_launch = orig_unc1
                    loopctl.query_claude_agents_checked = orig_qcc1
                    os.environ["PATH"] = old_path16

                # ── #2 & #3: Old cmux reply 100ms before dispatch MUST NOT satisfy watch; fresh reply releases claim in ONE watch! ──
                cc_jsonl = root / "sid-cmux-16.jsonl"
                orig_find_cc = loopctl.find_cc_jsonl
                orig_qcc2 = loopctl.query_claude_agents_checked
                orig_qcc_raw2 = loopctl.query_claude_agents
                orig_srun2 = loopctl.subprocess.run
                try:
                    os.environ["CMUX_SURFACE_ID"] = "surf-16"
                    loopctl.find_cc_jsonl = lambda _wd, _sid: cc_jsonl if _sid == "sid-cmux-16" else None
                    idle_agent = [{"id": "bg-cm16", "sessionId": "sid-cmux-16", "kind": "interactive", "status": "idle", "state": "idle"}]
                    loopctl.query_claude_agents_checked = lambda _wd: (True, idle_agent, "")
                    loopctl.query_claude_agents = lambda _wd: idle_agent
                    def _ok_cmux16(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, list) and cmd and str(cmd[0]).endswith("/cmux"):
                            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
                        return orig_srun2(cmd, *a, **kw)
                    loopctl.subprocess.run = _ok_cmux16

                    # Write an OLD turn reply 100ms BEFORE cmux dispatch
                    old_ts_iso = datetime.fromtimestamp(time.time() - 0.10, tz=timezone.utc).isoformat()
                    cc_jsonl.write_text(
                        json.dumps({
                            "type": "assistant", "timestamp": old_ts_iso,
                            "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "OLD TURN REPLY"}]},
                        }) + "\n",
                        encoding="utf-8",
                    )
                    with redirect_stdout(io.StringIO()):
                        rc_cm1 = loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="r16", event="handoff_to_cc",
                                prompt="turn 1 prompt", prompt_file="", session_id="sid-cmux-16",
                                cmux_target="cc-pane-16", summary="", ultracode=False, dry_run=False, force=False,
                            )
                        )
                    self.assertEqual(rc_cm1, 0)
                    j_cm1 = loopctl.load_manifest(rd)["jobs"][-1]
                    # Watch poll with settle_seconds=0 MUST NOT accept OLD TURN REPLY (100ms before dispatch)!
                    wt_args = loopctl.argparse.Namespace(
                        harness="claude", workdir=str(repo), session_id="", pid=0, since_epoch=0.0,
                        settle_seconds=0.0, stall_timeout=60,
                    )
                    tgt_cm1 = loopctl._build_tracker_from_job(repo, loopctl.load_manifest(rd), j_cm1, wt_args)
                    self.assertIsNone(tgt_cm1.poll_once(), "Old cmux reply 100ms before dispatch MUST NOT satisfy watch!")

                    # Now append a FRESH reply AFTER dispatch_ts and baseline_log_offset
                    fresh_ts_iso = datetime.fromtimestamp(time.time() + 0.05, tz=timezone.utc).isoformat()
                    with cc_jsonl.open("a", encoding="utf-8") as cfh:
                        cfh.write(
                            json.dumps({
                                "type": "assistant", "timestamp": fresh_ts_iso,
                                "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "FRESH TURN REPLY"}]},
                            }) + "\n"
                        )
                    res_cm1 = tgt_cm1.poll_once()
                    self.assertIsNotNone(res_cm1)
                    self.assertEqual(res_cm1["reason"], "COMPLETED")
                    # Finalize ONCE while interactive session remains open & idle -> MUST release claim in ONE shot!
                    loopctl._update_job_terminal_state(
                        repo, rd, j_cm1["job_id"], reason="COMPLETED", sid="sid-cmux-16", log_path=cc_jsonl, exit_code=0
                    )
                    # Immediate next rework send-cc MUST succeed without active_writer_conflict!
                    buf_rw = io.StringIO()
                    with redirect_stdout(buf_rw):
                        rc_rw = loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="r16", event="rework_to_cc",
                                prompt="rework turn 2", prompt_file="", session_id="sid-cmux-16",
                                cmux_target="cc-pane-16", summary="", ultracode=False, dry_run=False, force=False,
                            )
                        )
                    self.assertEqual(rc_rw, 0, f"Next rework after completed cmux delivery MUST succeed! out={buf_rw.getvalue()}")
                    self.assertTrue(json.loads(buf_rw.getvalue())["sent"])
                    # Clean up rework claim/jobs
                    m2c = loopctl.load_manifest(rd)
                    for jc in m2c["jobs"]:
                        loopctl._release_workdir_writer_claim(repo, repo, job_id=jc["job_id"], spawn_token=jc.get("spawn_token", ""))
                    m2c["jobs"] = []
                    loopctl.save_manifest(rd, m2c)
                finally:
                    loopctl.find_cc_jsonl = orig_find_cc
                    loopctl.query_claude_agents_checked = orig_qcc2
                    loopctl.query_claude_agents = orig_qcc_raw2
                    loopctl.subprocess.run = orig_srun2
                    if old_cmux is None:
                        os.environ.pop("CMUX_SURFACE_ID", None)
                    else:
                        os.environ["CMUX_SURFACE_ID"] = old_cmux

                # ── #4: Consult resuming known write SID NEVER revokes write SID (early SIGINT echo AND un-watched async stdout_jsonl)! ──
                async_w_log = rd / loopctl.JOBS_DIR / "cx-async-w16.jsonl"
                async_w_log.parent.mkdir(parents=True, exist_ok=True)
                async_w_log.write_text(json.dumps({"type": "thread.started", "thread_id": "sid-w16-unwatched"}) + "\n", encoding="utf-8")
                m4 = loopctl.load_manifest(rd)
                m4["jobs"] = [
                    {"job_id": "cx-async-w16", "harness": "codex", "mode": "write", "sandbox": "workspace-write",
                     "workdir": str(repo), "session_id": "", "stdout_jsonl": str(async_w_log), "status": "RUNNING"},
                ]
                loopctl.save_manifest(rd, m4)
                self.assertTrue(loopctl._is_known_write_session_id(rd, m4, "sid-w16-unwatched"))
                # Fake codex echoes the resumed write SID and succeeds
                echo_bin16 = root / "fbin-echo16"
                echo_bin16.mkdir()
                (echo_bin16 / "codex").write_text(
                    '#!/usr/bin/env bash\necho \'{"type":"thread.started","thread_id":"sid-w16-unwatched"}\'\n'
                    'echo \'{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\'\n',
                    encoding="utf-8",
                )
                (echo_bin16 / "codex").chmod(0o755)
                try:
                    os.environ["PATH"] = f"{echo_bin16}:{old_path16}"
                    with redirect_stdout(io.StringIO()):
                        rc_c4 = loopctl.cmd_consult(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="r16", from_role="agy", to="codex",
                                workdir=str(repo), label="consult-unwatched-w", prompt="q",
                                prompt_file="", model="", reasoning_effort="", session_id="sid-w16-unwatched",
                                timeout=10, tmux=False, tmux_session="", provider="", summary="",
                                dry_run=False, allow_nested=False, json=True,
                            )
                        )
                    self.assertEqual(rc_c4, 0)
                    self.assertFalse(
                        loopctl._is_consult_session_id(rd, loopctl.load_manifest(rd), "sid-w16-unwatched"),
                        "Successful consult on un-watched async write SID MUST NOT revoke write SID!",
                    )
                finally:
                    os.environ["PATH"] = old_path16
                # Also simulate interrupted consult (STOPPED) with echoed input write SID in stdout_jsonl
                int_c_log = rd / loopctl.JOBS_DIR / "consult-int-16.jsonl"
                int_c_log.write_text(json.dumps({"type": "thread.started", "thread_id": "sid-w16-unwatched"}) + "\n", encoding="utf-8")
                m4b = loopctl.load_manifest(rd)
                m4b["jobs"].append({
                    "job_id": "consult-int-16", "harness": "codex", "mode": "consult", "sandbox": "read-only",
                    "input_session_id": "sid-w16-unwatched", "reused_write_session": True,
                    "stdout_jsonl": str(int_c_log), "status": "STOPPED",
                })
                loopctl.save_manifest(rd, m4b)
                self.assertFalse(
                    loopctl._is_consult_session_id(rd, loopctl.load_manifest(rd), "sid-w16-unwatched"),
                    "Interrupted consult echoing resumed write SID MUST NOT revoke write SID!",
                )

                # ── #5: Chained shell `sh -c '<wrapper> && exec vim …'` NEVER triggers kill-window or kill-pane! ──
                chained_cmd = "sh -c 'python3 -B /path/loopctl.py _run-job --spec /tmp/j-sh16.spec.json && exec vim /etc/hosts'"
                self.assertFalse(loopctl._is_managed_run_job_cmd(chained_cmd, "j-sh16"))
                tmux_calls16: list[list[str]] = []
                orig_tb5 = loopctl.tmux_bin
                orig_tr5 = loopctl._tmux_run
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    def _fake_sh_tmux(argv: list[str], **_kw: Any) -> tuple[int, str, str]:
                        tmux_calls16.append(list(argv))
                        if argv and argv[0] == "list-panes":
                            return 0, f"%16|@16|cx|r16|j-sh16|tok16|{chained_cmd}", ""
                        return 0, "", ""
                    loopctl._tmux_run = _fake_sh_tmux
                    loopctl._stop_job_worker_checked(
                        {"job_id": "j-sh16", "spawn_token": "tok16", "harness": "codex", "backend": "wrapper", "tmux_window_id": "@16"},
                        "codex", repo, "",
                    )
                    self.assertFalse(any(c and c[0] in ("kill-window", "kill-pane") for c in tmux_calls16), f"Chained shell MUST NOT be killed! calls={tmux_calls16}")
                finally:
                    loopctl.tmux_bin = orig_tb5
                    loopctl._tmux_run = orig_tr5

                # ── #6: 4-space-indented code example of shipped snippet is NEVER turned into active instructions! ──
                ag16 = root / "AGENTS-r16-indented.md"
                ag16.write_text(
                    "# Docs\n\n## Examples\n\n"
                    "    ## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "    - **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n",
                    encoding="utf-8",
                )
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag16), update=True, json=True))
                txt16 = ag16.read_text(encoding="utf-8")
                self.assertIn("    ## 多 Harness 协作角色", txt16, "4-space-indented code example MUST remain indented and untouched!")

                # ── #7: `os.fsync` EIO error propagates and keeps `pending_committed_events` durable in manifest.json! ──
                orig_fsync = loopctl.os.fsync
                try:
                    def _eio_fsync(_fd: int) -> None:
                        raise OSError(errno.EIO, "Input/output error")
                    loopctl.os.fsync = _eio_fsync
                    with self.assertRaises(OSError):
                        loopctl.append_event(
                            repo, rd, role="agy", event="signoff", summary="fsync-eio-signoff", body="verified",
                            phase="DONE", extra={"signed_off_head_full": head1}, expected_live_head_full=head1, force_phase=True,
                        )
                finally:
                    loopctl.os.fsync = orig_fsync
                m7 = loopctl.load_manifest(rd)
                self.assertTrue(m7.get("pending_committed_events"), "Pending signoff replay copy MUST stay in manifest when fsync fails with EIO!")
                # Simulate losing unsynced events.jsonl bytes -> load_events STILL recovers committed signoff from manifest WAL!
                (rd / loopctl.EVENTS_FILE).write_text("", encoding="utf-8")
                self.assertTrue(
                    any(e.get("summary") == "fsync-eio-signoff" for e in loopctl.load_events(rd)),
                    "Committed signoff MUST remain replayable after fsync EIO even if unsynced journal bytes are lost!",
                )

                # ── #8: Literal Unicode U+2028 / U+2029 in signoff body stays 100% readable by load_events & WAL! ──
                u2028_body = "line one\u2028line two\u2029line three"
                loopctl.append_event(
                    repo, rd, role="agy", event="signoff", summary="u2028-signoff", body=u2028_body,
                    phase="DONE", extra={"signed_off_head_full": head1}, expected_live_head_full=head1, force_phase=True,
                )
                u_evs = [e for e in loopctl.load_events(rd) if e.get("summary") == "u2028-signoff"]
                self.assertEqual(len(u_evs), 1, f"U+2028 signoff MUST be readable! got={u_evs}")
                self.assertEqual(u_evs[0]["body"], u2028_body)
                # Also verify raw unescaped U+2028 pre-existing in events.jsonl is parsed intact!
                with (rd / loopctl.EVENTS_FILE).open("ab") as efh:
                    efh.write(('{"event":"note","summary":"raw-u2028","body":"a\u2028b"}\n').encode("utf-8"))
                self.assertTrue(any(e.get("summary") == "raw-u2028" and e.get("body") == "a\u2028b" for e in loopctl.load_events(rd)))

                # ── Suggestion 1: `get_private_reply_path` failure cleans up freshly materialized provider runtime! ──
                orig_priv_fn = pf.get_private_reply_path
                before_rt16 = set(p.name for p in rt_dir.rglob("*") if p.is_dir()) if rt_dir.exists() else set()
                try:
                    os.environ["PATH"] = f"{fake_bin16}:{old_path16}"
                    def _fail_priv(*_a: Any, **_kw: Any) -> Path:
                        raise OSError(errno.ENOSPC, "no space for private reply")
                    pf.get_private_reply_path = _fail_priv
                    with self.assertRaises(OSError):
                        loopctl.cmd_consult(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="r16", from_role="agy", to="codex",
                                workdir=str(repo), label="priv-fail", prompt="q",
                                prompt_file="", model="", reasoning_effort="", session_id="",
                                timeout=10, tmux=False, tmux_session="", provider="CX16", summary="",
                                dry_run=False, allow_nested=False, json=True,
                            )
                        )
                    after_rt16 = set(p.name for p in rt_dir.rglob("*") if p.is_dir()) if rt_dir.exists() else set()
                    self.assertEqual(before_rt16, after_rt16, "Failed reply allocation MUST clean up freshly materialized provider runtime!")
                finally:
                    pf.get_private_reply_path = orig_priv_fn
                    os.environ["PATH"] = old_path16
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db


    def test_r16_r17_all_5_invariants_cmux_timeout_baseline_bind_cc_consult_hash_lexer_mixed_indent_fsync_retry(self) -> None:
        """R16/R17 real-behavior regression tests covering all 5 BLOCKING findings + Suggestion 1."""
        import errno
        import errno
        import io
        from contextlib import redirect_stdout
        from datetime import datetime, timezone
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            try:
                cache_root = root / "cache-r17"
                wr_dir = cache_root / "writers"
                rt_dir = cache_root / "runtime"
                priv_dir = cache_root / "reply-tmp"
                os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
                os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
                base_env17 = dict(
                    os.environ, HARNESS_LOOP_NO_TMUX="1",
                    HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                    HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                    HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
                )

                repo = root / "repo-r17"
                repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
                (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
                (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
                head1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r17", "--slug", "r17", "--json"],
                    env=base_env17, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r17"

                # ── #1: Lost cmux ACK (TimeoutExpired -> STOP_FAILED) STILL preserves dispatch_ts & baseline_log_offset! ──
                cc_jsonl17 = root / "sid-cmux-17.jsonl"
                old_ts17 = datetime.fromtimestamp(time.time() - 0.15, tz=timezone.utc).isoformat()
                cc_jsonl17.write_text(
                    json.dumps({
                        "type": "assistant", "timestamp": old_ts17,
                        "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "PRE-DISPATCH REPLY"}]},
                    }) + "\n",
                    encoding="utf-8",
                )
                orig_find_cc17 = loopctl.find_cc_jsonl
                orig_qcc17 = loopctl.query_claude_agents_checked
                orig_qcc_raw17 = loopctl.query_claude_agents
                orig_srun17 = loopctl.subprocess.run
                try:
                    os.environ["CMUX_SURFACE_ID"] = "surf-17"
                    loopctl.find_cc_jsonl = lambda _wd, _sid: cc_jsonl17 if _sid == "sid-cmux-17" else None
                    idle_ag17 = [{"id": "bg-cm17", "sessionId": "sid-cmux-17", "kind": "interactive", "status": "idle", "state": "idle"}]
                    loopctl.query_claude_agents_checked = lambda _wd: (True, idle_ag17, "")
                    loopctl.query_claude_agents = lambda _wd: idle_ag17
                    def _to_cmux17(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, list) and cmd and str(cmd[0]).endswith("/cmux"):
                            raise subprocess.TimeoutExpired(cmd, 10)
                        return orig_srun17(cmd, *a, **kw)
                    loopctl.subprocess.run = _to_cmux17
                    with self.assertRaises(subprocess.TimeoutExpired):
                        loopctl.cmd_send_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="r17", event="handoff_to_cc",
                                prompt="queued after timeout", prompt_file="", session_id="sid-cmux-17",
                                cmux_target="cc-pane-17", summary="", ultracode=False, dry_run=False, force=False,
                            )
                        )
                    j_sf17 = loopctl.load_manifest(rd)["jobs"][-1]
                    self.assertEqual(j_sf17["status"], "STOP_FAILED")
                    self.assertGreater(float(j_sf17.get("dispatch_ts") or 0), 0.0, "STOP_FAILED cmux job MUST preserve dispatch_ts!")
                    self.assertGreater(int(j_sf17.get("baseline_log_offset") or 0), 0, "STOP_FAILED cmux job MUST preserve baseline_log_offset!")
                    wt_args17 = loopctl.argparse.Namespace(
                        harness="claude", workdir=str(repo), session_id="", pid=0, since_epoch=0.0,
                        settle_seconds=0.0, stall_timeout=60,
                    )
                    tgt17 = loopctl._build_tracker_from_job(repo, loopctl.load_manifest(rd), j_sf17, wt_args17)
                    self.assertIsNone(tgt17.poll_once(), "Pre-dispatch reply MUST NOT complete timed-out cmux job!")
                    loopctl._release_workdir_writer_claim(repo, repo, job_id=j_sf17["job_id"], spawn_token=j_sf17["spawn_token"])
                finally:
                    loopctl.find_cc_jsonl = orig_find_cc17
                    loopctl.query_claude_agents_checked = orig_qcc17
                    loopctl.query_claude_agents = orig_qcc_raw17
                    loopctl.subprocess.run = orig_srun17
                    if old_cmux is None:
                        os.environ.pop("CMUX_SURFACE_ID", None)
                    else:
                        os.environ["CMUX_SURFACE_ID"] = old_cmux

                # ── #2: Manually bound `bind-cc` native writer session MUST NOT be revoked by a successful `consult --session-id`! ──
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_bind_cc(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id="r17", session_id="sid-bound-native-17",
                            bg_id="", name="native-writer", kind="interactive", json=True,
                        )
                    )
                fake_bin17 = root / "fbin-r17"
                fake_bin17.mkdir()
                (fake_bin17 / "claude").write_text(
                    '#!/usr/bin/env bash\necho \'{"session_id":"sid-bound-native-17","result":"advisory reply"}\'\n',
                    encoding="utf-8",
                )
                (fake_bin17 / "claude").chmod(0o755)
                old_path17 = os.environ.get("PATH", "")
                try:
                    os.environ["PATH"] = f"{fake_bin17}:{old_path17}"
                    with redirect_stdout(io.StringIO()):
                        rc_c17 = loopctl.cmd_consult(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id="r17", from_role="agy", to="claude",
                                workdir=str(repo), label="consult-bound", prompt="review",
                                prompt_file="", model="", reasoning_effort="", session_id="sid-bound-native-17",
                                timeout=10, tmux=False, tmux_session="", provider="", summary="",
                                dry_run=False, allow_nested=False, json=True,
                            )
                        )
                    self.assertEqual(rc_c17, 0)
                finally:
                    os.environ["PATH"] = old_path17
                buf_sc17 = io.StringIO()
                with redirect_stdout(buf_sc17):
                    rc_sc17 = loopctl.cmd_send_cc(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id="r17", event="handoff_to_cc",
                            prompt="implement", prompt_file="", session_id="",
                            cmux_target="", summary="", ultracode=False, dry_run=True, force=False,
                        )
                    )
                self.assertEqual(rc_sc17, 0, f"Default send-cc after consult on bind-cc session MUST return 0! out={buf_sc17.getvalue()}")

                # ── #3: Mid-token `#` (`sh -c 'python3 ... _run-job --spec /tmp/J.spec.json#backup; exec vim'`) MUST NOT match! ──
                hash_cmd = "sh -c 'python3 -B /path/loopctl.py _run-job --spec /tmp/j-hash17.spec.json#backup; exec vim /etc/hosts'"
                self.assertFalse(loopctl._is_managed_run_job_cmd(hash_cmd, "j-hash17"), "Mid-token # MUST NOT be treated as comment!")
                self.assertFalse(
                    loopctl._tmux_pane_belongs_to_run(
                        {"hl_run_id": "", "hl_job_id": "", "window_name": "ed", "pane_start_command": hash_cmd},
                        run_id="r17", run_job_ids={"j-hash17"}, repo=repo,
                    )
                )

                # ── #4: Mixed indentation (` \t## ...` = 1 space + tab -> column 4) is CommonMark indented code and MUST NOT be rewritten! ──
                ag17 = root / "AGENTS-r17-mixed-indent.md"
                ag17.write_text(
                    "# Docs\n\n## Examples\n\n"
                    " \t## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    " \t- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n",
                    encoding="utf-8",
                )
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag17), update=True, json=True))
                self.assertIn(" \t## 多 Harness 协作角色", ag17.read_text(encoding="utf-8"), "Mixed space+tab col-4 indented example MUST survive!")

                # ── #5: Failed `fsync` (EIO) on retry/rollback MUST NOT clear `pending_committed_events` even if row is in page cache! ──
                orig_fsync17 = loopctl.os.fsync
                orig_head17 = loopctl.git_head_full
                try:
                    def _always_eio(_fd: int) -> None:
                        raise OSError(errno.EIO, "fsync EIO")
                    loopctl.os.fsync = _always_eio
                    with self.assertRaises(OSError):
                        loopctl.append_event(
                            repo, rd, role="agy", event="signoff", summary="eio-cached-signoff", body="verified",
                            phase="DONE", extra={"signed_off_head_full": head1}, expected_live_head_full=head1, force_phase=True,
                        )
                    # Verify row IS in page cache of events.jsonl AND still in manifest pending_committed_events
                    self.assertIn("eio-cached-signoff", (rd / loopctl.EVENTS_FILE).read_text(encoding="utf-8"))
                    self.assertTrue(loopctl.load_manifest(rd).get("pending_committed_events"))
                    # Now retry signoff and simulate HEAD drift during final verify while fsync STILL raises EIO!
                    head_calls = {"n": 0}
                    def _drift_head(_rp: Path) -> str:
                        head_calls["n"] += 1
                        return head1 if head_calls["n"] <= 3 else ("b" * 40)
                    loopctl.git_head_full = _drift_head
                    with self.assertRaises(OSError):
                        loopctl.append_event(
                            repo, rd, role="agy", event="signoff", summary="retry-drift-eio", body="v2",
                            phase="DONE", extra={"signed_off_head_full": head1}, expected_live_head_full=head1, force_phase=True,
                        )
                finally:
                    loopctl.os.fsync = orig_fsync17
                    loopctl.git_head_full = orig_head17
                self.assertTrue(
                    loopctl.load_manifest(rd).get("pending_committed_events"),
                    "Pending signoff MUST NOT be cleared when retry rollback fsync fails with EIO!",
                )
                # Even if unsynced events.jsonl bytes are lost, load_events STILL recovers eio-cached-signoff!
                (rd / loopctl.EVENTS_FILE).write_text("", encoding="utf-8")
                self.assertTrue(any(e.get("summary") == "eio-cached-signoff" for e in loopctl.load_events(rd)))

                # ── Suggestion 1: Partial failure inside `get_private_reply_path` cleans up created empty dirs! ──
                orig_os_open = pf.os.open
                try:
                    def _fail_open(*_a: Any, **_kw: Any) -> int:
                        raise OSError(errno.ENOSPC, "disk full creating file")
                    pf.os.open = _fail_open
                    with self.assertRaises(OSError):
                        pf.get_private_reply_path("partial-run-17", "partial-job-17", "raw.tmp")
                    self.assertFalse((priv_dir / "partial-run-17" / "partial-job-17").exists(), "Empty job_dir MUST be cleaned on open failure!")
                    self.assertFalse((priv_dir / "partial-run-17").exists(), "Empty scope_dir MUST be cleaned on open failure!")
                finally:
                    pf.os.open = orig_os_open
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r17_r18_all_6_invariants_resume_anchors_cmux_timeout_abort_pid_reuse_html_comment_tail_eio_reply_symlink(self) -> None:
        """R17/R18 regression: resumed Claude anchors + zero negative grace, cmux TIMEOUT fails closed on abort,
        PID/PGID reuse protection (lstart + completed unrelated process), multiline HTML comments in snippet --update,
        tail-byte EIO propagation in _append_jsonl_line, and symlink-escape + root rollback in private reply helpers."""
        import errno
        import errno
        import io
        from contextlib import redirect_stdout
        from datetime import datetime, timezone
        from typing import Any
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            head1 = loopctl.git_head_full(repo)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env18 = dict(
                os.environ, HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            unrelated_proc: subprocess.Popen[str] | None = None
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r18-run", "--slug", "r18-run", "--json"],
                    env=base_env18, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r18-run"

                # ── #1(a): Resumed `delegate --to claude --session-id` captures baseline_log_offset & uses ZERO negative grace ──
                sid_r18 = "cc-r18-resume-001"
                cc_dir = root / "cc-projects"
                cc_dir.mkdir()
                cc_jsonl = cc_dir / f"{sid_r18}.jsonl"
                pre_ts = datetime.fromtimestamp(time.time() - 0.1, tz=timezone.utc).isoformat()
                cc_jsonl.write_text(
                    json.dumps(
                        {
                            "type": "assistant",
                            "timestamp": pre_ts,
                            "message": {
                                "role": "assistant",
                                "stop_reason": "end_turn",
                                "content": [{"type": "text", "text": "old pre-dispatch reply"}],
                            },
                        }
                    ) + "\n",
                    encoding="utf-8",
                )
                pre_size = cc_jsonl.stat().st_size

                orig_find_cc = loopctl.find_cc_jsonl
                orig_sub_run = loopctl.subprocess.run
                orig_q_cc = loopctl.query_claude_agents_checked
                orig_cc_bin = loopctl.claude_bin
                orig_sleep = loopctl.time.sleep
                try:
                    loopctl.find_cc_jsonl = lambda _wd, s: cc_jsonl if s == sid_r18 else None
                    loopctl.claude_bin = lambda: "/usr/bin/fake-claude"
                    loopctl.time.sleep = lambda _s: None
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "a1b2c318", "sessionId": sid_r18, "state": "idle", "status": "idle"}],
                        "",
                    )

                    def _fake_run_r18(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("fake-claude"):
                            return subprocess.CompletedProcess(cmd, 0, "Started background agent a1b2c318\n", "")
                        return orig_sub_run(cmd, *a, **kw)

                    loopctl.subprocess.run = _fake_run_r18
                    parser = loopctl.build_parser()
                    out_del = io.StringIO()
                    with redirect_stdout(out_del):
                        rc_del = loopctl.cmd_delegate(
                            parser.parse_args(
                                [
                                    "delegate", "--repo", str(repo), "--run-id", rd.name,
                                    "--from", "agy", "--to", "claude",
                                    "--wave", "w1", "--label", "r18-del",
                                    "--prompt", "follow-up turn",
                                    "--session-id", sid_r18, "--name", "r18-del",
                                    "--no-tmux", "--json",
                                ]
                            )
                        )
                    self.assertEqual(rc_del, 0)
                    del_payload = json.loads(out_del.getvalue())
                    del_jid = del_payload["job_id"]
                    m_after_del = loopctl.load_manifest(rd)
                    j_del = next(j for j in m_after_del["jobs"] if j.get("job_id") == del_jid)
                    self.assertEqual(j_del.get("baseline_log_path"), str(cc_jsonl))
                    self.assertEqual(int(j_del.get("baseline_log_offset") or 0), pre_size)
                    self.assertGreater(float(j_del.get("dispatch_ts") or 0.0), 0.0)
                    w_args = loopctl.argparse.Namespace(
                        harness="claude", workdir="", session_id="", pid=0, since_epoch=0.0,
                        settle_seconds=0.0, stall_timeout=60,
                    )
                    tracker = loopctl._build_tracker_from_job(repo, m_after_del, j_del, w_args, overall_deadline=time.monotonic() + 30.0)
                    self.assertEqual(tracker.effective_since, float(j_del["dispatch_ts"]), "Resumed Claude job MUST have ZERO negative grace!")
                    self.assertIsNone(tracker.poll_once(), "Pre-dispatch reply 100ms before dispatch MUST NOT complete resumed job!")

                    # Mark that job completed cleanly so workdir claim is free for #1(b)
                    loopctl._release_workdir_writer_claim(repo, repo, job_id=del_jid, spawn_token=str(j_del.get("spawn_token") or ""))
                    with loopctl._manifest_lock(rd):
                        m_rel = loopctl.load_manifest(rd)
                        for jj in m_rel["jobs"]:
                            if jj.get("job_id") == del_jid:
                                jj["status"] = "COMPLETED"
                        loopctl.save_manifest(rd, m_rel)

                    # ── #1(b): Non-cmux `send-cc --resume` STOP_FAILED after prompt_file write error preserves anchors ──
                    orig_awt = loopctl._atomic_write_text
                    orig_stop_chk = loopctl._stop_job_worker_checked
                    try:
                        def _fail_prompt_write(path: Path, text: str) -> None:
                            if str(path).lower().endswith("-prompt.md"):
                                raise OSError(errno.EIO, "prompt write failed")
                            return orig_awt(path, text)

                        loopctl._atomic_write_text = _fail_prompt_write
                        loopctl._stop_job_worker_checked = lambda *_a, **_kw: (False, [], "simulated stop fail")
                        with self.assertRaises(OSError):
                            loopctl.cmd_send_cc(
                                parser.parse_args(
                                    [
                                        "send-cc", "--repo", str(repo), "--run-id", rd.name,
                                        "--session-id", sid_r18,
                                        "--prompt", "second turn", "--summary", "r18-send",
                                        "--json",
                                    ]
                                )
                            )
                    finally:
                        loopctl._atomic_write_text = orig_awt
                        loopctl._stop_job_worker_checked = orig_stop_chk
                    m_sf = loopctl.load_manifest(rd)
                    j_sf = next(j for j in reversed(m_sf["jobs"]) if j.get("status") == "STOP_FAILED")
                    self.assertEqual(j_sf.get("status"), "STOP_FAILED")
                    self.assertEqual(j_sf.get("baseline_log_path"), str(cc_jsonl))
                    self.assertEqual(int(j_sf.get("baseline_log_offset") or 0), pre_size)
                    self.assertGreater(float(j_sf.get("dispatch_ts") or 0.0), 0.0)
                    # Clear STOP_FAILED job so abort test below focuses on #2 cmux TIMEOUT
                    loopctl._release_workdir_writer_claim(repo, repo, job_id=str(j_sf["job_id"]), spawn_token=str(j_sf.get("spawn_token") or ""))
                    with loopctl._manifest_lock(rd):
                        m_clr = loopctl.load_manifest(rd)
                        for jj in m_clr["jobs"]:
                            if jj.get("job_id") == j_sf["job_id"]:
                                jj["status"] = "STOPPED"
                        loopctl.save_manifest(rd, m_clr)
                finally:
                    loopctl.find_cc_jsonl = orig_find_cc
                    loopctl.subprocess.run = orig_sub_run
                    loopctl.query_claude_agents_checked = orig_q_cc
                    loopctl.claude_bin = orig_cc_bin
                    loopctl.time.sleep = orig_sleep

                # ── #2: `cmux` job in TIMEOUT while interactive session stays open MUST stay ALIVE and fail closed on abort ──
                cmux_sid_t = "cc-cmux-timeout-r18"
                with loopctl._manifest_lock(rd):
                    m_cm = loopctl.load_manifest(rd)
                    m_cm["jobs"].append(
                        {
                            "job_id": "job-cmux-timeout-r18",
                            "harness": "claude",
                            "backend": "cmux",
                            "mode": "write",
                            "workdir": str(repo.resolve()),
                            "session_id": cmux_sid_t,
                            "status": "TIMEOUT",
                            "started_at": loopctl.now_iso(),
                        }
                    )
                    loopctl.save_manifest(rd, m_cm)

                orig_q_cc2 = loopctl.query_claude_agents_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "int_r18", "sessionId": cmux_sid_t, "kind": "interactive", "state": "idle", "status": "idle"}],
                        "",
                    )
                    j_cmux_to = next(j for j in loopctl.load_manifest(rd)["jobs"] if j.get("job_id") == "job-cmux-timeout-r18")
                    st_cm, _ = loopctl._probe_job_liveness(j_cmux_to, repo=repo)
                    self.assertEqual(st_cm, "ALIVE", "TIMEOUT cmux job with open interactive session MUST report ALIVE!")
                    buf_ab = io.StringIO()
                    with redirect_stdout(buf_ab):
                        rc_ab = loopctl.cmd_record(
                            loopctl.build_parser().parse_args(
                                [
                                    "record", "--repo", str(repo), "--run-id", rd.name,
                                    "--role", "agy", "--event", "abort",
                                    "--summary", "abort with open cmux timeout job",
                                    "--body", "test", "--phase", "ABORTED", "--json",
                                ]
                            )
                        )
                    self.assertNotEqual(rc_ab, 0, "abort MUST fail closed when TIMEOUT cmux session is still open!")
                    self.assertEqual(loopctl.load_manifest(rd).get("phase"), "ABORT_FAILED")
                finally:
                    loopctl.query_claude_agents_checked = orig_q_cc2

                # ── #3: Recycled PID/PGID on COMPLETED job (and lstart mismatch on RUNNING job) MUST NEVER be signaled ──
                unrelated_proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                u_pid = unrelated_proc.pid
                u_pgid = os.getpgid(u_pid)
                past_iso = datetime.fromtimestamp(time.time() - 120.0, tz=timezone.utc).isoformat()
                job_recycled_completed = {
                    "job_id": "job-recycled-completed-r18",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo.resolve()),
                    "pid": u_pid,
                    "child_pgid": u_pgid,
                    "wrapper_pid": u_pid,
                    "status": "COMPLETED",
                    "started_at": datetime.fromtimestamp(time.time() - 180.0, tz=timezone.utc).isoformat(),
                    "finished_at": past_iso,
                }
                st_rec, _ = loopctl._probe_job_liveness(job_recycled_completed, repo=repo)
                self.assertEqual(st_rec, "STOPPED", "Completed job pointing at recycled unrelated PID MUST probe STOPPED!")
                ok_srec, _, _ = loopctl._stop_job_worker_checked(job_recycled_completed, "codex", repo, "")
                self.assertTrue(ok_srec)
                self.assertIsNone(unrelated_proc.poll(), "Unrelated process MUST NOT receive SIGTERM/SIGKILL from completed recycled PID!")

                # Also verify lstart mismatch on a RUNNING job blocks signaling!
                job_recycled_lstart = {
                    "job_id": "job-recycled-lstart-r18",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo.resolve()),
                    "pid": u_pid,
                    "child_pgid": u_pgid,
                    "wrapper_pid": u_pid,
                    "wrapper_lstart": "Mon Jan  1 00:00:01 2001",
                    "child_lstart": "Mon Jan  1 00:00:01 2001",
                    "status": "RUNNING",
                }
                st_lsm, _ = loopctl._probe_job_liveness(job_recycled_lstart, repo=repo)
                self.assertEqual(st_lsm, "STOPPED", "lstart mismatch on RUNNING job MUST report STOPPED (recycled)!")
                ok_slsm, _, _ = loopctl._stop_job_worker_checked(job_recycled_lstart, "codex", repo, "")
                self.assertTrue(ok_slsm)
                self.assertIsNone(unrelated_proc.poll(), "Unrelated process MUST NOT be signaled when OS lstart changed!")

                # ── #4: Multiline HTML comment around verbatim baseline 92f44f0 snippet MUST stay commented and untouched ──
                ag18 = root / "AGENTS-r18.md"
                legacy_commented = (
                    "# Project\n\n"
                    "<!--\n"
                    "Archived legacy snippet:\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "-->\n"
                )
                ag18.write_text(legacy_commented, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag18), update=True, json=True))
                ag18_after = ag18.read_text(encoding="utf-8")
                self.assertIn("<!--\nArchived legacy snippet:\n## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）", ag18_after, "Commented legacy snippet MUST stay inside HTML comment!")
                self.assertIn("-->\n", ag18_after)
                self.assertIn(loopctl.AGENTS_SNIPPET_START, ag18_after, "Fresh active snippet MUST be appended outside the HTML comment!")
                self.assertGreater(ag18_after.index(loopctl.AGENTS_SNIPPET_START), ag18_after.index("-->"))

                # ── #5: Tail-byte read `OSError(EIO)` in `_append_jsonl_line` MUST propagate & keep WAL pending ──
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r18-eio", "--slug", "r18-eio", "--json"],
                    env=base_env18, check=True, stdout=subprocess.DEVNULL,
                )
                rd_eio = repo / ".agent-loop" / "r18-eio"
                ev_path = rd_eio / loopctl.EVENTS_FILE
                ev_path.write_text('{"event":"torn_partial_row"', encoding="utf-8")  # intentionally missing trailing \n
                orig_path_open = Path.open

                class _EioTailReader:
                    def __enter__(self) -> "_EioTailReader":
                        return self

                    def __exit__(self, *_exc: Any) -> bool:
                        return False

                    def seek(self, *_a: Any) -> int:
                        return 0

                    def read(self, *_a: Any) -> bytes:
                        raise OSError(errno.EIO, "simulated tail byte EIO")

                def _patched_path_open(self_p: Path, mode: str = "r", *a: Any, **kw: Any) -> Any:
                    if str(self_p) == str(ev_path) and mode == "rb":
                        return _EioTailReader()
                    return orig_path_open(self_p, mode, *a, **kw)

                try:
                    Path.open = _patched_path_open  # type: ignore[method-assign]
                    with self.assertRaises(OSError):
                        loopctl.append_event(
                            repo, rd_eio, role="agy", event="signoff", summary="eio-tail-signoff", body="verified",
                            phase="DONE", extra={"signed_off_head_full": head1}, expected_live_head_full=head1, force_phase=True,
                        )
                finally:
                    Path.open = orig_path_open  # type: ignore[method-assign]
                self.assertTrue(
                    loopctl.load_manifest(rd_eio).get("pending_committed_events"),
                    "Pending signoff MUST remain in manifest WAL when tail-byte read raises EIO!",
                )
                self.assertEqual(
                    ev_path.read_text(encoding="utf-8"),
                    '{"event":"torn_partial_row"',
                    "Torn line MUST NOT be concatenated with signoff JSON after tail-byte EIO!",
                )

                # ── #6 + Suggestion 1: Private reply symlink-escape prevention & full parent/root rollback ──
                victim_dir = root / "victim-repo"
                victim_dir.mkdir(mode=0o755)
                victim_file = victim_dir / "keep.txt"
                victim_file.write_text("precious", encoding="utf-8")
                priv_dir.mkdir(parents=True, exist_ok=True)
                (priv_dir / "escape-run").symlink_to(victim_dir)
                with self.assertRaises(RuntimeError):
                    pf.get_private_reply_path("escape-run", "job-1", "raw.tmp")
                self.assertFalse((victim_dir / "job-1").exists(), "Symlinked scope MUST NOT create subdir inside victim repo!")
                pf.cleanup_private_reply_path(priv_dir / "escape-run" / "keep.txt")
                self.assertEqual(victim_file.read_text(encoding="utf-8"), "precious", "cleanup MUST NOT truncate/delete through symlinked scope!")

                # Symlinked private root itself must also be rejected!
                sym_priv_root = root / "sym-priv-root"
                sym_priv_root.symlink_to(victim_dir)
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(sym_priv_root)
                with self.assertRaises(RuntimeError):
                    pf.get_private_reply_path("r1", "j1", "raw.tmp")
                self.assertFalse((victim_dir / "r1").exists())

                # Non-existent fresh private root rolls back base + scope + job on open failure!
                fresh_priv = root / "fresh-priv-rollback"
                os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(fresh_priv)
                orig_os_open2 = pf.os.open
                try:
                    def _fail_open2(*_a: Any, **_kw: Any) -> int:
                        raise OSError(errno.ENOSPC, "no space")
                    pf.os.open = _fail_open2
                    with self.assertRaises(OSError):
                        pf.get_private_reply_path("rb-run", "rb-job", "raw.tmp")
                    self.assertFalse(fresh_priv.exists(), "Newly created empty private root MUST roll back on allocation error!")
                finally:
                    pf.os.open = orig_os_open2
            finally:
                if unrelated_proc is not None and unrelated_proc.poll() is None:
                    try:
                        unrelated_proc.terminate()
                        unrelated_proc.wait(timeout=3)
                    except Exception:
                        try:
                            unrelated_proc.kill()
                        except Exception:
                            pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r18_r19_all_6_invariants_lstart_fail_closed_per_entity_pgid_cmux_watch_lock_cmux_signal_list_md_publish_symlink(self) -> None:
        """R18/R19 regression: lstart query failure fails closed (no signal), per-entity recycled child never hides
        live wrapper/pgid, cmux watch completion never drops lock consistency on transient error, cmux -15 signal
        keeps STOP_FAILED + lock + anchors, list-nested CommonMark fence/comment snippets stay untouched, and
        _publish_redacted_reply_file blocks symlink exfiltration & overwrite."""
        import errno
        import errno
        import io
        from contextlib import redirect_stdout
        from datetime import datetime, timezone
        from typing import Any
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
            (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env19 = dict(
                os.environ,
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            procs: list[subprocess.Popen[str]] = []
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r19-run", "--slug", "r19-run", "--json"],
                    env=base_env19, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r19-run"

                # ── #1: `ps lstart` query failure on RUNNING job MUST fail closed (UNKNOWN -> ZERO signal!) ──
                recycled_p1 = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True,
                )
                procs.append(recycled_p1)
                job_unk = {
                    "job_id": "job-r19-lstart-timeout",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "pid": recycled_p1.pid,
                    "child_pgid": os.getpgid(recycled_p1.pid),
                    "wrapper_pid": recycled_p1.pid,
                    "wrapper_lstart": "Mon Jan  1 00:00:01 2001",
                    "child_lstart": "Mon Jan  1 00:00:01 2001",
                    "status": "RUNNING",
                }
                orig_read_lstart = loopctl._read_pid_lstart
                try:
                    loopctl._read_pid_lstart = lambda _p: (False, "")
                    st_u, _ = loopctl._probe_job_liveness(job_unk, repo=repo)
                    self.assertEqual(st_u, "UNKNOWN", "lstart query timeout MUST return UNKNOWN, never MATCH!")
                    ok_su, _, err_su = loopctl._stop_job_worker_checked(job_unk, "codex", repo, "")
                    self.assertFalse(ok_su, "stop MUST fail closed when lstart verification fails!")
                    self.assertIn("lstart", err_su)
                    self.assertIsNone(recycled_p1.poll(), "Unrelated process MUST NOT receive SIGTERM when lstart query fails!")
                finally:
                    loopctl._read_pid_lstart = orig_read_lstart

                # ── #2: Recycled child_pid MUST NOT mask a still-alive original wrapper + process group! ──
                orig_group_proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True,
                )
                procs.append(orig_group_proc)
                ok_wls, real_w_lstart = loopctl._read_pid_lstart(orig_group_proc.pid)
                self.assertTrue(ok_wls and real_w_lstart)
                # recycled_p1 is in its own unrelated pgid (recycled_p1.pid != orig_group_proc.pid) with mismatched lstart
                job_split = {
                    "job_id": "job-r19-per-entity",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "pid": recycled_p1.pid,
                    "child_pgid": os.getpgid(orig_group_proc.pid),
                    "wrapper_pid": orig_group_proc.pid,
                    "wrapper_lstart": real_w_lstart,
                    "child_lstart": "Mon Jan  1 00:00:01 2001",
                    "status": "RUNNING",
                }
                st_sp, _ = loopctl._probe_job_liveness(job_split, repo=repo)
                self.assertEqual(st_sp, "ALIVE", "Recycled child_pid MUST NOT hide still-live original wrapper/pgid!")
                ok_ssp, _, err_ssp = loopctl._stop_job_worker_checked(job_split, "codex", repo, "")
                self.assertTrue(ok_ssp, f"Stopping live original group must succeed: {err_ssp}")
                orig_group_proc.wait(timeout=3)
                self.assertIsNotNone(orig_group_proc.poll(), "Original wrapper/pgid MUST be stopped!")
                self.assertIsNone(recycled_p1.poll(), "Recycled unrelated child_pid MUST remain completely untouched!")

                # ── #3: cmux watch completion transient probe error keeps COMPLETING (never COMPLETED+dangling lock),
                #        `watch --all-active` finds & finalizes it, and crash-leftover completed cmux claim is reaped! ──
                sid_cm19 = "cc-cmux-r19-001"
                cc_jsonl19 = root / f"{sid_cm19}.jsonl"
                disp_ts19 = round(time.time() - 1.0, 3)
                fresh_ts19 = datetime.fromtimestamp(disp_ts19 + 0.5, tz=timezone.utc).isoformat()
                cc_jsonl19.write_text(
                    json.dumps({
                        "type": "assistant", "timestamp": fresh_ts19,
                        "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "cmux turn done"}]},
                    }) + "\n",
                    encoding="utf-8",
                )
                ok_ac19, _, tok_cm19 = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id=rd.name, job_id="job-cmux-r19", harness="claude", backend="cmux",
                )
                self.assertTrue(ok_ac19)
                loopctl._update_workdir_writer_claim(
                    repo, repo, job_id="job-cmux-r19", spawn_token=tok_cm19, state="RUNNING", session_id=sid_cm19,
                )
                with loopctl._manifest_lock(rd):
                    m19 = loopctl.load_manifest(rd)
                    m19["jobs"].append({
                        "job_id": "job-cmux-r19",
                        "harness": "claude",
                        "backend": "cmux",
                        "mode": "write",
                        "workdir": str(repo),
                        "session_id": sid_cm19,
                        "spawn_token": tok_cm19,
                        "dispatch_ts": disp_ts19,
                        "status": "RUNNING",
                        "started_at": loopctl.now_iso(),
                    })
                    loopctl.save_manifest(rd, m19)

                orig_find_cc19 = loopctl.find_cc_jsonl
                orig_qcc_chk19 = loopctl.query_claude_agents_checked
                orig_qcc19 = loopctl.query_claude_agents
                try:
                    loopctl.find_cc_jsonl = lambda _wd, s: cc_jsonl19 if s == sid_cm19 else None
                    loopctl.query_claude_agents = lambda _wd: [{"id": "int19", "sessionId": sid_cm19, "kind": "interactive", "state": "idle", "status": "idle"}]
                    # Inject transient failure in final `_probe_claude_bg_state` (which calls `query_claude_agents_checked`)
                    loopctl.query_claude_agents_checked = lambda _wd: (False, [], "transient agents query error")
                    buf_w19 = io.StringIO()
                    with redirect_stdout(buf_w19):
                        rc_w19 = loopctl.cmd_watch(
                            loopctl.build_parser().parse_args([
                                "watch", "--repo", str(repo), "--run-id", rd.name,
                                "--job-id", "job-cmux-r19", "--timeout", "1",
                                "--interval", "0.2", "--settle-seconds", "0", "--json",
                            ])
                        )
                    self.assertEqual(rc_w19, 124, "watch MUST NOT falsely return COMPLETED when final claim-release probe fails!")
                    j_after_err = next(j for j in loopctl.load_manifest(rd)["jobs"] if j.get("job_id") == "job-cmux-r19")
                    self.assertEqual(j_after_err.get("status"), "COMPLETING", "Job MUST stay non-terminal COMPLETING so watch --all-active finds it!")
                    # Verify `watch --all-active` STILL selects it and now finalizes cleanly once query recovers!
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "int19", "sessionId": sid_cm19, "kind": "interactive", "state": "idle", "status": "idle"}],
                        "",
                    )
                    sel_active = loopctl._select_wave_jobs(
                        loopctl.load_manifest(rd),
                        loopctl.argparse.Namespace(jobs="", wave="", all_active=True),
                        repo=repo,
                    )
                    self.assertTrue(any(j.get("job_id") == "job-cmux-r19" for j in sel_active), "watch --all-active MUST find COMPLETING cmux job!")
                    buf_w19b = io.StringIO()
                    with redirect_stdout(buf_w19b):
                        rc_w19b = loopctl.cmd_watch(
                            loopctl.build_parser().parse_args([
                                "watch", "--repo", str(repo), "--run-id", rd.name,
                                "--all-active", "--timeout", "5", "--interval", "0.1",
                                "--settle-seconds", "0", "--json",
                            ])
                        )
                    self.assertEqual(rc_w19b, 0)
                    j_done19 = next(j for j in loopctl.load_manifest(rd)["jobs"] if j.get("job_id") == "job-cmux-r19")
                    self.assertEqual(j_done19.get("status"), "COMPLETED")
                    self.assertFalse(loopctl._job_holds_writer_claim(repo, j_done19), "Writer claim MUST be released once COMPLETED!")

                    # Crash-recovery test: leftover claim file for an already-COMPLETED cmux job is auto-reaped by next acquire!
                    ok_re_c, _, tok_left = loopctl._acquire_workdir_writer_claim(
                        repo, repo, run_id=rd.name, job_id="job-cmux-r19", harness="claude", backend="cmux",
                    )
                    self.assertTrue(ok_re_c)
                    loopctl._update_workdir_writer_claim(
                        repo, repo, job_id="job-cmux-r19", spawn_token=tok_left, state="RUNNING", session_id=sid_cm19,
                    )
                    ok_next, conf_next, tok_next = loopctl._acquire_workdir_writer_claim(
                        repo, repo, run_id=rd.name, job_id="job-cmux-r19-next", harness="claude", backend="cmux",
                    )
                    self.assertTrue(ok_next, f"Rework after completed cmux job with crash-leftover claim MUST succeed, got {conf_next}")
                    loopctl._release_workdir_writer_claim(repo, repo, job_id="job-cmux-r19-next", spawn_token=tok_next)

                    # ── #4: `cmux` client killed by signal (-15) MUST keep STOP_FAILED + writer lock + log anchors! ──
                    orig_sub19 = loopctl.subprocess.run
                    os.environ["CMUX_SURFACE_ID"] = "surface:1"
                    try:
                        def _fake_cmux_sigterm(cmd: Any, *a: Any, **kw: Any) -> Any:
                            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("/cmux"):
                                return subprocess.CompletedProcess(cmd, -15, "", "terminated")
                            return orig_sub19(cmd, *a, **kw)
                        loopctl.subprocess.run = _fake_cmux_sigterm
                        buf_sig = io.StringIO()
                        with redirect_stdout(buf_sig):
                            rc_sig = loopctl.cmd_send_cc(
                                loopctl.build_parser().parse_args([
                                    "send-cc", "--repo", str(repo), "--run-id", rd.name,
                                    "--session-id", sid_cm19, "--cmux-target", "surface:99",
                                    "--prompt", "rework after signal", "--json",
                                ])
                            )
                        self.assertEqual(rc_sig, 1, "Signal-killed cmux client MUST return non-zero, NOT manual paste!")
                        sig_out = json.loads(buf_sig.getvalue())
                        self.assertEqual(sig_out.get("reason"), "cmux_send_uncertain_signal")
                        j_sig = next(j for j in loopctl.load_manifest(rd)["jobs"] if j.get("job_id") == sig_out["job_id"])
                        self.assertEqual(j_sig.get("status"), "STOP_FAILED", "Open interactive cmux session after -15 MUST stay STOP_FAILED!")
                        self.assertGreater(int(j_sig.get("baseline_log_offset") or 0), 0)
                        self.assertGreater(float(j_sig.get("dispatch_ts") or 0.0), 0.0)
                        self.assertTrue(loopctl._job_holds_writer_claim(repo, j_sig), "Writer claim MUST stay held after -15 uncertain cmux send!")
                        loopctl._release_workdir_writer_claim(repo, repo, job_id=str(j_sig["job_id"]), spawn_token=str(j_sig.get("spawn_token") or ""))
                    finally:
                        os.environ.pop("CMUX_SURFACE_ID", None)
                        loopctl.subprocess.run = orig_sub19
                finally:
                    loopctl.find_cc_jsonl = orig_find_cc19
                    loopctl.query_claude_agents_checked = orig_qcc_chk19
                    loopctl.query_claude_agents = orig_qcc19

                # ── #5: Verbatim baseline 92f44f0 snippet inside list item (4-col fence & 4-col HTML comment, 2-col body) ──
                ag19 = root / "AGENTS-r19.md"
                list_nested_md = (
                    "# Guide\n\n"
                    "- Archived fenced example:\n\n"
                    "    ```markdown\n"
                    "  ## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "  - **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "    ```\n\n"
                    "- Archived HTML comment example:\n\n"
                    "    <!--\n"
                    "  ## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "  - **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "    -->\n"
                )
                ag19.write_text(list_nested_md, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag19), update=True, json=True))
                ag19_after = ag19.read_text(encoding="utf-8")
                self.assertTrue(ag19_after.startswith(list_nested_md), "List-nested fenced & commented snippets MUST remain verbatim untouched!")
                self.assertIn(loopctl.AGENTS_SNIPPET_START, ag19_after)
                self.assertGreater(ag19_after.index(loopctl.AGENTS_SNIPPET_START), len(list_nested_md) - 1)

                # ── #6: `_publish_redacted_reply_file` MUST refuse symlinked raw_reply_file (read exfil & fallback overwrite) ──
                ext_dir = root / "external-secret-dir"
                ext_dir.mkdir()
                ext_secret = ext_dir / "credentials.txt"
                ext_secret.write_text("TOP_SECRET sk-external-exfil-9999999999\n", encoding="utf-8")
                priv_dir.mkdir(parents=True, exist_ok=True)
                sym_scope = priv_dir / "sym-scope-r19"
                sym_scope.symlink_to(ext_dir)
                pub_reply = root / "pub-reply-r19.md"

                # (a) Refuse reading external file through symlinked ancestor into repo public reply
                pub_ok_a, pub_err_a = loopctl._publish_redacted_reply_file(sym_scope / "credentials.txt", pub_reply)
                self.assertFalse(pub_ok_a, "Symlinked ancestor raw_reply_file MUST be rejected!")
                self.assertIn("symlink", pub_err_a.lower())
                self.assertFalse(pub_reply.exists(), "External file content MUST NOT be copied into public reply!")
                self.assertEqual(ext_secret.read_text(encoding="utf-8"), "TOP_SECRET sk-external-exfil-9999999999\n")

                # (b) Even when public write fails, symlink leaf MUST NOT allow fallback redaction to overwrite external file!
                job_real_dir = priv_dir / "real-scope-r19" / "job-19"
                job_real_dir.mkdir(parents=True, exist_ok=True)
                sym_leaf = job_real_dir / "last.raw.tmp"
                sym_leaf.symlink_to(ext_secret)
                bad_pub_dir = root / "not-a-file-dir"
                bad_pub_dir.mkdir()
                pub_ok_b, _ = loopctl._publish_redacted_reply_file(sym_leaf, bad_pub_dir)
                self.assertFalse(pub_ok_b)
                self.assertEqual(
                    ext_secret.read_text(encoding="utf-8"),
                    "TOP_SECRET sk-external-exfil-9999999999\n",
                    "Fallback redaction MUST NOT overwrite external target through symlink!",
                )
            finally:
                for p_clean in procs:
                    if p_clean.poll() is None:
                        try:
                            p_clean.terminate()
                            p_clean.wait(timeout=3)
                        except Exception:
                            try:
                                p_clean.kill()
                            except Exception:
                                pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r19_r20_all_5_invariants_leaderless_pgid_cmux_timeout_sigint_atomic_redact_sync_symlink_pre_html(self) -> None:
        """R19/R20 regression: leaderless PGID requires positive ownership (HARNESS_LOOP_JOB_TOKEN or job command),
        cmux timeout + secondary KeyboardInterrupt persists STOP_FAILED + session_id + anchors before stop probe,
        atomic in-place redaction never truncates raw reply on EIO, sync consult/delegate refuse symlinked public
        reply files (no leak into reply or error_output), and `<pre>` raw HTML archives stay untouched while real
        active legacy snippets update."""
        import errno
        import errno
        import io
        from contextlib import redirect_stdout
        from typing import Any
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
            (repo / "app.py").write_text("z = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env20 = dict(
                os.environ,
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            pgids_to_clean: list[int] = []
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r20-run", "--slug", "r20-run", "--json"],
                    env=base_env20, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r20-run"

                # ── #1: Leaderless surviving PGID MUST prove ownership (token/command) — never kill unrelated recycled PGID! ──
                unrel_lead = subprocess.Popen(
                    ["sh", "-c", "sleep 60 & exit 0"],
                    start_new_session=True,
                    env={k: v for k, v in os.environ.items() if k != "HARNESS_LOOP_JOB_TOKEN"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                unrel_pgid = os.getpgid(unrel_lead.pid)
                pgids_to_clean.append(unrel_pgid)
                unrel_lead.wait(timeout=3)
                self.assertTrue(loopctl._pgid_exists_syscall(unrel_pgid))
                job_unrel_pg = {
                    "job_id": "job-r20-leaderless-unrel",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "spawn_token": "tok-ours-r20-unique",
                    "pid": unrel_lead.pid,
                    "child_pgid": unrel_pgid,
                    "wrapper_pid": 0,
                    "status": "RUNNING",
                    "started_at": loopctl.now_iso(),
                }
                st_unrel, _ = loopctl._probe_job_liveness(job_unrel_pg, repo=repo)
                self.assertEqual(st_unrel, "UNKNOWN", "Unrelated leaderless PGID MUST NOT be treated as MATCH!")
                ok_sunrel, _, err_sunrel = loopctl._stop_job_worker_checked(job_unrel_pg, "codex", repo, "")
                self.assertFalse(ok_sunrel, "Stopping unverified leaderless PGID MUST fail closed!")
                self.assertIn("leaderless pgid=", err_sunrel)
                self.assertTrue(loopctl._pgid_exists_syscall(unrel_pgid), "Unrelated background member MUST NOT receive SIGTERM!")

                # Positive control: leaderless PGID carrying HARNESS_LOOP_JOB_TOKEN (non-SIP worker grandchild) IS matched & stopped!
                ours_lead = subprocess.Popen(
                    ["sh", "-c", f'"{sys.executable}" -c "import time; time.sleep(60)" & exit 0'],
                    start_new_session=True,
                    env=dict(os.environ, HARNESS_LOOP_JOB_TOKEN="tok-ours-r20-unique"),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                ours_pgid = os.getpgid(ours_lead.pid)
                pgids_to_clean.append(ours_pgid)
                ours_lead.wait(timeout=3)
                job_ours_pg = dict(job_unrel_pg, job_id="job-r20-leaderless-ours", pid=ours_lead.pid, child_pgid=ours_pgid)
                st_ours, _ = loopctl._probe_job_liveness(job_ours_pg, repo=repo)
                self.assertEqual(st_ours, "ALIVE", "Leaderless PGID with matching HARNESS_LOOP_JOB_TOKEN MUST probe ALIVE!")
                ok_sours, _, err_sours = loopctl._stop_job_worker_checked(job_ours_pg, "codex", repo, "")
                self.assertTrue(ok_sours, f"Owned leaderless PGID must stop cleanly: {err_sours}")
                self.assertFalse(loopctl._pgid_exists_syscall(ours_pgid))

                # ── #2: cmux timeout + secondary Ctrl-C during stop check STILL persists session_id + anchors + STOP_FAILED! ──
                sid_cm20 = "cc-cmux-r20-sigint"
                cc_jsonl20 = root / f"{sid_cm20}.jsonl"
                cc_jsonl20.write_text('{"type":"assistant","timestamp":"2026-12-08T00:00:00Z","message":{"role":"assistant","stop_reason":"end_turn","content":[{"type":"text","text":"prev"}]}}\n', encoding="utf-8")
                orig_find20 = loopctl.find_cc_jsonl
                orig_qcc20 = loopctl.query_claude_agents_checked
                orig_sub20 = loopctl.subprocess.run
                orig_stop20 = loopctl._stop_job_worker_checked
                os.environ["CMUX_SURFACE_ID"] = "surface:1"
                try:
                    loopctl.find_cc_jsonl = lambda _wd, s: cc_jsonl20 if s == sid_cm20 else None
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "int20", "sessionId": sid_cm20, "kind": "interactive", "state": "idle", "status": "idle"}],
                        "",
                    )
                    def _cmux_timeout_r20(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("/cmux"):
                            raise subprocess.TimeoutExpired(cmd, 10)
                        return orig_sub20(cmd, *a, **kw)
                    loopctl.subprocess.run = _cmux_timeout_r20
                    loopctl._stop_job_worker_checked = lambda *_a, **_kw: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c during stop"))
                    with self.assertRaises(KeyboardInterrupt):
                        loopctl.cmd_send_cc(
                            loopctl.build_parser().parse_args([
                                "send-cc", "--repo", str(repo), "--run-id", rd.name,
                                "--session-id", sid_cm20, "--cmux-target", "surface:99",
                                "--prompt", "rework timeout+sigint", "--json",
                            ])
                        )
                finally:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                    loopctl.subprocess.run = orig_sub20
                    loopctl._stop_job_worker_checked = orig_stop20

                # Verify job AND claim ALREADY have session_id + anchors + STOP_FAILED despite secondary Ctrl-C!
                m20 = loopctl.load_manifest(rd)
                j_cm20 = next(j for j in m20["jobs"] if j.get("backend") == "cmux")
                self.assertEqual(j_cm20.get("status"), "STOP_FAILED")
                self.assertEqual(j_cm20.get("session_id"), sid_cm20)
                self.assertGreater(int(j_cm20.get("baseline_log_offset") or 0), 0)
                self.assertGreater(float(j_cm20.get("dispatch_ts") or 0.0), 0.0)
                cpath20 = loopctl._writer_claim_path(repo, repo)
                self.assertTrue(cpath20.exists())
                cdata20 = json.loads(cpath20.read_text(encoding="utf-8"))
                self.assertEqual(cdata20.get("session_id"), sid_cm20, "Writer claim MUST already hold session_id before cmux RPC!")

                # Once interactive session exits, `tmux stop --job-id` cleanly resolves STOPPED & releases lock!
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [], "")
                    buf_st20 = io.StringIO()
                    with redirect_stdout(buf_st20):
                        rc_st20 = loopctl.cmd_tmux_stop(
                            loopctl.build_parser().parse_args([
                                "tmux", "stop", "--repo", str(repo), "--run-id", rd.name,
                                "--job-id", str(j_cm20["job_id"]), "--json",
                            ])
                        )
                    self.assertEqual(rc_st20, 0, f"Explicit stop after session exit MUST succeed, got: {buf_st20.getvalue()}")
                    self.assertFalse(cpath20.exists(), "Writer claim MUST be released once cmux session exited & stopped!")
                finally:
                    loopctl.find_cc_jsonl = orig_find20
                    loopctl.query_claude_agents_checked = orig_qcc20

                # ── #3: Public write ENOSPC + in-place redaction EIO MUST NOT truncate original raw reply to 0 bytes! ──
                raw_keep = pf.get_private_reply_path("r20-run", "job-redact-eio", "last.raw.tmp")
                orig_raw_body = "Important reply with secret=sk-r20-preserve-me-9876543210\n"
                raw_keep.write_text(orig_raw_body, encoding="utf-8")
                pub_fail_path = root / "pub-enospc.md"
                orig_awt20 = loopctl._atomic_write_text
                orig_os_write20 = pf.os.write
                try:
                    def _fail_enospc(path: Path, text: str) -> None:
                        if str(path) == str(pub_fail_path):
                            raise OSError(errno.ENOSPC, "no space for public reply")
                        return orig_awt20(path, text)
                    def _fail_write_eio(_fd: int, _buf: Any) -> int:
                        raise OSError(errno.EIO, "simulated EIO on atomic redaction temp write")
                    loopctl._atomic_write_text = _fail_enospc
                    pf.os.write = _fail_write_eio
                    pub_ok_3, pub_err_3 = loopctl._publish_redacted_reply_file(raw_keep, pub_fail_path)
                    self.assertFalse(pub_ok_3)
                    self.assertIn("no space", pub_err_3)
                finally:
                    loopctl._atomic_write_text = orig_awt20
                    pf.os.write = orig_os_write20
                self.assertEqual(
                    raw_keep.read_text(encoding="utf-8"),
                    orig_raw_body,
                    "Original raw reply MUST remain intact (never zero-truncated!) when fallback redaction hits EIO!",
                )
                self.assertEqual(
                    [p for p in raw_keep.parent.iterdir() if ".redact." in p.name],
                    [],
                    "Failed atomic redaction temp file MUST be cleaned up!",
                )
                pf.cleanup_private_reply_path(raw_keep)

                # ── #4: Symlinked public reply file MUST be refused by extract_reply_and_session, sync consult, and sync delegate! ──
                ext_pub_secret = root / "external-leak-r20.txt"
                ext_pub_secret.write_text("EXTERNAL_LEAK_MARKER_R20\n", encoding="utf-8")
                sym_direct = root / "sym-direct-reply.md"
                sym_direct.symlink_to(ext_pub_secret)
                rep_dir, _ = loopctl.extract_reply_and_session("codex", "", reply_file=sym_direct)
                self.assertNotIn("EXTERNAL_LEAK_MARKER_R20", rep_dir, "extract_reply_and_session MUST NOT read symlinked reply_file!")

                # Real sync consult & sync delegate where public reply file is a symlink to external secret
                fake_bin20 = root / "bin20"
                fake_bin20.mkdir()
                fake_cx20 = fake_bin20 / "codex"
                fake_cx20.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    "print(json.dumps({'type':'thread.started','thread_id':'sid-cx-r20-sym'}))\n"
                    "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'clean stdout'}}))\n"
                    "sys.exit(0)\n",
                    encoding="utf-8",
                )
                fake_cx20.chmod(0o755)
                jobs_dir20 = rd / loopctl.JOBS_DIR
                jobs_dir20.mkdir(parents=True, exist_ok=True)
                orig_cx_bin20 = loopctl.codex_bin
                orig_dt20 = loopctl.datetime
                orig_hex20 = loopctl.secrets.token_hex
                class _FixedDT(loopctl.datetime):
                    @classmethod
                    def now(cls, tz: Any = None) -> Any:
                        return cls(2026, 12, 9, 8, 0, 0, tzinfo=tz)
                try:
                    loopctl.codex_bin = lambda: str(fake_cx20)
                    loopctl.datetime = _FixedDT  # type: ignore[misc]
                    loopctl.secrets.token_hex = lambda n=2: ("c2" * max(1, n))[: n * 2]
                    # Pre-plant symlinked public reply_file for sync consult
                    pred_c_reply = jobs_dir20 / "consult-codex-20261209-080000-c2c2-reply.md"
                    pred_c_reply.symlink_to(ext_pub_secret)
                    buf_c20 = io.StringIO()
                    with redirect_stdout(buf_c20):
                        rc_c20 = loopctl.cmd_consult(
                            loopctl.build_parser().parse_args([
                                "consult", "--repo", str(repo), "--run-id", rd.name,
                                "--from", "agy", "--to", "codex",
                                "--prompt", "check symlink", "--no-tmux", "--json",
                            ])
                        )
                    self.assertNotEqual(rc_c20, 0, "Sync consult MUST fail closed when public reply_file is a symlink!")
                    self.assertNotIn("EXTERNAL_LEAK_MARKER_R20", buf_c20.getvalue(), "Symlinked external text MUST NOT leak in sync consult output!")

                    # Pre-plant symlinked public last_msg_file for sync delegate
                    loopctl.secrets.token_hex = lambda n=2: ("d2" * max(1, n))[: n * 2]
                    pred_d_last = jobs_dir20 / "codex-symdel-20261209-080000-d2d2-last.md"
                    pred_d_last.symlink_to(ext_pub_secret)
                    buf_d20 = io.StringIO()
                    with redirect_stdout(buf_d20):
                        rc_d20 = loopctl.cmd_delegate(
                            loopctl.build_parser().parse_args([
                                "delegate", "--repo", str(repo), "--run-id", rd.name,
                                "--from", "agy", "--to", "codex", "--label", "symdel",
                                "--prompt", "check symlink", "--sync", "--no-tmux", "--json",
                            ])
                        )
                    self.assertNotEqual(rc_d20, 0, "Sync delegate MUST fail closed when public last_msg_file is a symlink!")
                    self.assertNotIn("EXTERNAL_LEAK_MARKER_R20", buf_d20.getvalue(), "Symlinked external text MUST NOT leak in sync delegate output/error_output!")
                finally:
                    loopctl.codex_bin = orig_cx_bin20
                    loopctl.datetime = orig_dt20  # type: ignore[misc]
                    loopctl.secrets.token_hex = orig_hex20

                # ── #5: Marked archive inside `<pre>` MUST stay untouched while active legacy 92f44f0 snippet updates! ──
                ag20 = root / "AGENTS-r20.md"
                pre_archive = (
                    "<pre>\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **审批例外规则**：生产发布前必须经安全负责人二次签字。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</pre>\n"
                )
                active_legacy = (
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。\n"
                )
                ag20.write_text("# Rules\n\n" + pre_archive + "\n" + active_legacy, encoding="utf-8")
                buf_sn20 = io.StringIO()
                with redirect_stdout(buf_sn20):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag20), update=True, json=True))
                ag20_after = ag20.read_text(encoding="utf-8")
                self.assertIn(pre_archive, ag20_after, "Archived `<pre>` block with custom approval rule MUST stay 100% verbatim!")
                self.assertNotIn("默认最多 2 轮", ag20_after, "Active legacy 92f44f0 snippet after `</pre>` MUST be upgraded!")
                self.assertIn("仍有 BLOCKING 就停下交用户决定", ag20_after, "Updated active snippet MUST appear after `</pre>`!")
                self.assertGreater(ag20_after.rindex(loopctl.AGENTS_SNIPPET_START), ag20_after.index("</pre>"))
            finally:
                for pg_c in pgids_to_clean:
                    try:
                        os.killpg(pg_c, signal.SIGKILL)
                    except OSError:
                        pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r20_r21_all_5_invariants_leaderless_workdir_unverified_resume_claim_fsync_eio_async_symlink_type7_html(self) -> None:
        """R20/R21 regression: leaderless PGID rejects shared-workdir unrelated process, unverified claude_bg resume
        never treats old session_id as new launch handle (blocks retry & stop on old agent), write_private_reply_text
        propagates fsync EIO before os.replace, async last_msg_file fallback/inspect/view reject symlinks, and
        CommonMark Type 7 HTML archive (`<span ...>`) stays untouched while active legacy snippet updates."""
        import errno
        import errno
        import io
        from contextlib import redirect_stdout
        from typing import Any
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
            (repo / "app.py").write_text("w = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env21 = dict(
                os.environ,
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            pgids_to_clean: list[int] = []
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r21-run", "--slug", "r21-run", "--json"],
                    env=base_env21, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r21-run"

                # ── #1: Unrelated leaderless PGID editing a file inside `repo` (cmdline contains `workdir`) MUST NOT be killed! ──
                repo_file_arg = str(repo / "app.py")
                ed_lead = subprocess.Popen(
                    [
                        "sh", "-c",
                        f'"{sys.executable}" -c "import time; time.sleep(60)" "{repo_file_arg}" & exit 0',
                    ],
                    start_new_session=True,
                    env={k: v for k, v in os.environ.items() if k != "HARNESS_LOOP_JOB_TOKEN"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                ed_pgid = os.getpgid(ed_lead.pid)
                pgids_to_clean.append(ed_pgid)
                ed_lead.wait(timeout=3)
                self.assertTrue(loopctl._pgid_exists_syscall(ed_pgid))
                job_shared_wd = {
                    "job_id": "job-r21-unique-999",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "spawn_token": "tok-r21-unique",
                    "pid": ed_lead.pid,
                    "child_pgid": ed_pgid,
                    "wrapper_pid": 0,
                    "status": "RUNNING",
                    "started_at": loopctl.now_iso(),
                }
                st_sw, _ = loopctl._probe_job_liveness(job_shared_wd, repo=repo)
                self.assertEqual(st_sw, "UNKNOWN", "Shared workdir in cmdline MUST NOT prove ownership of leaderless PGID!")
                ok_ssw, _, _ = loopctl._stop_job_worker_checked(job_shared_wd, "codex", repo, "")
                self.assertFalse(ok_ssw)
                self.assertTrue(loopctl._pgid_exists_syscall(ed_pgid), "Unrelated process editing file in same repo MUST NOT receive SIGTERM!")

                # ── #2: `send-cc --resume` lost ACK MUST NOT let old session_id unlock claim or stop old agent! ──
                old_sid21 = "cc-old-sid-r21"
                old_bg21 = "bg_old_agent_r21"
                cc_jsonl21 = root / f"{old_sid21}.jsonl"
                cc_jsonl21.write_text('{"type":"assistant","timestamp":"2026-12-08T00:00:00Z","message":{"role":"assistant","stop_reason":"end_turn","content":[{"type":"text","text":"old"}]}}\n', encoding="utf-8")
                stop_calls_21: list[list[str]] = []
                orig_find21 = loopctl.find_cc_jsonl
                orig_qcc21 = loopctl.query_claude_agents_checked
                orig_sub21 = loopctl.subprocess.run
                orig_ccbin21 = loopctl.claude_bin
                try:
                    loopctl.find_cc_jsonl = lambda _wd, s: cc_jsonl21 if s == old_sid21 else None
                    loopctl.claude_bin = lambda: "/usr/bin/fake-claude-r21"
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": old_bg21, "sessionId": old_sid21, "kind": "background", "state": "idle", "status": "idle"}],
                        "",
                    )
                    def _fake_cc_r21(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("fake-claude-r21"):
                            if len(cmd) >= 2 and cmd[1] == "stop":
                                stop_calls_21.append([str(x) for x in cmd])
                                return subprocess.CompletedProcess(cmd, 0, "", "")
                            raise subprocess.TimeoutExpired(cmd, 30)
                        return orig_sub21(cmd, *a, **kw)
                    loopctl.subprocess.run = _fake_cc_r21
                    with self.assertRaises(subprocess.TimeoutExpired):
                        loopctl.cmd_send_cc(
                            loopctl.build_parser().parse_args([
                                "send-cc", "--repo", str(repo), "--run-id", rd.name,
                                "--session-id", old_sid21, "--prompt", "resume timeout r21", "--json",
                            ])
                        )
                    m21 = loopctl.load_manifest(rd)
                    j_u21 = next(j for j in m21["jobs"] if j.get("backend") == "claude_bg")
                    self.assertEqual(j_u21.get("status"), "STOP_FAILED")
                    self.assertTrue(j_u21.get("launch_identity_unverified"))
                    self.assertEqual(str(j_u21.get("bg_id") or ""), "")
                    # Simulate launcher exited (dead owner_pid) and old_sid still idle or absent
                    cpath21 = loopctl._writer_claim_path(repo, repo)
                    cdata21 = json.loads(cpath21.read_text(encoding="utf-8"))
                    self.assertTrue(cdata21.get("launch_identity_unverified"))
                    self.assertEqual(str(cdata21.get("session_id") or ""), "", "Old resumed session_id MUST NOT be written as verified claim identity!")
                    cdata21["owner_pid"] = 999999
                    cpath21.write_text(json.dumps(cdata21), encoding="utf-8")

                    # Normal retry MUST be blocked even when old_sid is idle or agents list is empty!
                    ok_retry_idle, _, _ = loopctl._acquire_workdir_writer_claim(
                        repo, repo, run_id=rd.name, job_id="retry-21-idle", harness="claude", backend="claude_bg",
                    )
                    self.assertFalse(ok_retry_idle, "Normal retry MUST NOT steal claim while unverified resume launch is unresolved (old_sid idle)!")
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [], "")
                    ok_retry_empty, _, _ = loopctl._acquire_workdir_writer_claim(
                        repo, repo, run_id=rd.name, job_id="retry-21-empty", harness="claude", backend="claude_bg",
                    )
                    self.assertFalse(ok_retry_empty, "Normal retry MUST NOT steal claim on empty agents list!")

                    # Explicit stop MUST fail closed AND MUST NOT invoke `claude stop <old_bg21>`!
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": old_bg21, "sessionId": old_sid21, "kind": "background", "state": "idle", "status": "idle"}],
                        "",
                    )
                    ok_stop_u21, _, err_stop_u21 = loopctl._stop_job_worker_checked(j_u21, "claude", repo, old_sid21)
                    self.assertFalse(ok_stop_u21, "Stopping unverified claude_bg launch without confirmed bg_id MUST fail closed!")
                    self.assertEqual(stop_calls_21, [], "MUST NOT send `claude stop` to pre-existing old session's agent!")
                    self.assertIn("unverified claude_bg", err_stop_u21)
                    loopctl._release_workdir_writer_claim(repo, repo, job_id=str(j_u21["job_id"]), spawn_token=str(j_u21.get("spawn_token") or ""))
                finally:
                    loopctl.find_cc_jsonl = orig_find21
                    loopctl.query_claude_agents_checked = orig_qcc21
                    loopctl.subprocess.run = orig_sub21
                    loopctl.claude_bin = orig_ccbin21

                # ── #3: `write_private_reply_text` MUST propagate `fsync` EIO BEFORE `os.replace` (preserve original!) ──
                raw_fs21 = pf.get_private_reply_path("r21-run", "job-fsync-eio", "last.raw.tmp")
                raw_fs21_body = "Original intact secret=sk-r21-fsync-keep-1111222233\n"
                raw_fs21.write_text(raw_fs21_body, encoding="utf-8")
                pub_fs21 = root / "pub-fs21.md"
                orig_awt21 = loopctl._atomic_write_text
                orig_fsync21 = pf.os.fsync
                replace_called = {"n": 0}
                orig_replace21 = pf.os.replace
                try:
                    def _fail_pub21(path: Path, text: str) -> None:
                        if str(path) == str(pub_fs21):
                            raise OSError(errno.ENOSPC, "no space")
                        return orig_awt21(path, text)
                    def _fail_fsync21(_fd: int) -> None:
                        raise OSError(errno.EIO, "fsync EIO")
                    def _spy_replace21(src: Any, dst: Any) -> None:
                        replace_called["n"] += 1
                        return orig_replace21(src, dst)
                    loopctl._atomic_write_text = _fail_pub21
                    pf.os.fsync = _fail_fsync21
                    pf.os.replace = _spy_replace21
                    ok_p21, _ = loopctl._publish_redacted_reply_file(raw_fs21, pub_fs21)
                    self.assertFalse(ok_p21)
                    self.assertEqual(replace_called["n"], 0, "os.replace MUST NOT run after fsync EIO!")
                finally:
                    loopctl._atomic_write_text = orig_awt21
                    pf.os.fsync = orig_fsync21
                    pf.os.replace = orig_replace21
                self.assertEqual(raw_fs21.read_text(encoding="utf-8"), raw_fs21_body, "Original raw reply MUST remain intact after fsync EIO!")
                self.assertEqual([p for p in raw_fs21.parent.iterdir() if ".redact." in p.name], [])
                pf.cleanup_private_reply_path(raw_fs21)

                # ── #4: Async fallback (`_synthesize_codex_rollout_from_job`), `inspect-codex`, and `view` MUST reject symlink `last_msg_file`! ──
                ext_async = root / "external-async-r21.txt"
                ext_async.write_text("EXTERNAL_ASYNC_SECRET_R21\n", encoding="utf-8")
                sym_lm21 = rd / loopctl.JOBS_DIR / "codex-async-sym-last.md"
                sym_lm21.parent.mkdir(parents=True, exist_ok=True)
                sym_lm21.symlink_to(ext_async)
                job_sym21 = {
                    "job_id": "codex-async-sym",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "session_id": "sid-codex-nonexistent-r21",
                    "last_msg_file": str(sym_lm21),
                    "pid": 0,
                    "status": "RUNNING",
                    "started_at": loopctl.now_iso(),
                }
                self.assertIsNone(
                    loopctl._synthesize_codex_rollout_from_job(job_sym21, "sid-codex-nonexistent-r21", time.time() - 60.0),
                    "_synthesize_codex_rollout_from_job MUST refuse symlinked last_msg_file!",
                )
                with loopctl._manifest_lock(rd):
                    m_sym = loopctl.load_manifest(rd)
                    m_sym["jobs"].append(job_sym21)
                    loopctl.save_manifest(rd, m_sym)
                buf_ic21 = io.StringIO()
                with redirect_stdout(buf_ic21):
                    loopctl.cmd_inspect_codex(
                        loopctl.build_parser().parse_args([
                            "inspect-codex", "--repo", str(repo), "--run-id", rd.name,
                            "--session-id", "sid-codex-nonexistent-r21", "--json",
                        ])
                    )
                self.assertNotIn("EXTERNAL_ASYNC_SECRET_R21", buf_ic21.getvalue(), "inspect-codex MUST NOT read symlinked last_msg_file!")
                buf_vw21 = io.StringIO()
                with redirect_stdout(buf_vw21):
                    loopctl.cmd_view(
                        loopctl.build_parser().parse_args([
                            "view", "--repo", str(repo), "--run-id", rd.name,
                            "--codex-id", "sid-codex-nonexistent-r21", "--full",
                        ])
                    )
                self.assertNotIn("EXTERNAL_ASYNC_SECRET_R21", buf_vw21.getvalue(), "cmd_view MUST NOT print symlinked last_msg_file!")

                # ── #5: CommonMark Type 7 HTML archive (`<span class="archived-example">`) stays untouched while active legacy updates! ──
                ag21 = root / "AGENTS-r21.md"
                type7_archive = (
                    '<span class="archived-example">\n'
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **审批例外规则**：上线前必须经安全负责人复核。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</span>\n"
                )
                active_legacy21 = (
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。\n"
                )
                ag21.write_text("# Policy\n\n" + type7_archive + "\n" + active_legacy21, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag21), update=True, json=True))
                ag21_after = ag21.read_text(encoding="utf-8")
                self.assertIn(type7_archive, ag21_after, "CommonMark Type 7 `<span ...>` archive MUST stay 100% verbatim!")
                self.assertNotIn("默认最多 2 轮", ag21_after, "Active legacy 92f44f0 snippet after `</span>` MUST be upgraded!")
                self.assertIn("仍有 BLOCKING 就停下交用户决定", ag21_after)
                self.assertGreater(ag21_after.rindex(loopctl.AGENTS_SNIPPET_START), ag21_after.index("</span>"))
            finally:
                for pg_c in pgids_to_clean:
                    try:
                        os.killpg(pg_c, signal.SIGKILL)
                    except OSError:
                        pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r21_r22_all_5_invariants_log_viewer_pgid_unverified_claude_spawn_watch_cleanup_stdout_symlink_setext_linkdef_signoff_rewind(self) -> None:
        """R21/R22 regression: log viewer carrying job_id in leaderless PGID & legacy active job without lstart
        never get signaled, unverified claude_bg spawn Ctrl-C / watch / runtime cleanup never trust old session_id,
        symlinked stdout_jsonl is rejected by watch completion / discover / failover sid, Setext heading & link ref
        def immediately before Type 7 HTML preserve archived rules, and signoff + audit_commits reject rewind before
        base or missing main-repo delivery commits."""
        import errno
        import io
        from contextlib import redirect_stdout
        from datetime import datetime, timezone
        from typing import Any
        import provider_failover as pf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / ".gitignore").write_text(".agent-loop/\n", encoding="utf-8")
            (repo / "app.py").write_text("v = 0\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: parent P"], cwd=repo, check=True)
            sha_p = loopctl.git_head_full(repo)

            (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: base A"], cwd=repo, check=True)
            sha_a = loopctl.git_head_full(repo)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env22 = dict(
                os.environ,
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            pgids_to_clean: list[int] = []
            procs_to_clean: list[subprocess.Popen[Any]] = []
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r22-run", "--slug", "r22-run", "--json"],
                    env=base_env22, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r22-run"

                # ── #1(a): Leaderless recycled PGID viewing archived `<job_id>.jsonl` MUST NOT be matched or signaled! ──
                log_arg = str(rd / loopctl.JOBS_DIR / "job-r22-logview.jsonl")
                lv_lead = subprocess.Popen(
                    ["sh", "-c", f'"{sys.executable}" -c "import time; time.sleep(60)" "{log_arg}" & exit 0'],
                    start_new_session=True,
                    env={k: v for k, v in os.environ.items() if k != "HARNESS_LOOP_JOB_TOKEN"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                lv_pgid = os.getpgid(lv_lead.pid)
                pgids_to_clean.append(lv_pgid)
                lv_lead.wait(timeout=3)
                job_lv = {
                    "job_id": "job-r22-logview",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "spawn_token": "tok-r22-logview",
                    "pid": lv_lead.pid,
                    "child_pgid": lv_pgid,
                    "wrapper_pid": 0,
                    "status": "RUNNING",
                    "started_at": loopctl.now_iso(),
                }
                self.assertEqual(loopctl._probe_job_liveness(job_lv, repo=repo)[0], "UNKNOWN")
                ok_slv, _, _ = loopctl._stop_job_worker_checked(job_lv, "codex", repo, "")
                self.assertFalse(ok_slv)
                self.assertTrue(loopctl._pgid_exists_syscall(lv_pgid), "Process viewing archived job_id log MUST NOT receive SIGTERM!")

                # ── #1(b): Legacy active RUNNING job WITHOUT `lstart` MUST NOT blindly signal recycled unrelated PID! ──
                unrel_p22 = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)", log_arg],
                    start_new_session=True,
                    env={k: v for k, v in os.environ.items() if k != "HARNESS_LOOP_JOB_TOKEN"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                procs_to_clean.append(unrel_p22)
                job_legacy_nolstart = {
                    "job_id": "job-r22-logview",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "pid": unrel_p22.pid,
                    "child_pgid": os.getpgid(unrel_p22.pid),
                    "wrapper_pid": 0,
                    "status": "RUNNING",
                    "started_at": loopctl.now_iso(),
                }
                self.assertEqual(loopctl._probe_job_liveness(job_legacy_nolstart, repo=repo)[0], "UNKNOWN")
                ok_snl, _, _ = loopctl._stop_job_worker_checked(job_legacy_nolstart, "codex", repo, "")
                self.assertFalse(ok_snl)
                self.assertIsNone(unrel_p22.poll(), "Recycled PID on legacy active job without lstart MUST NOT be signaled!")

                # ── #2(a): `delegate --to claude --session-id` with SID-only stdout + Ctrl-C in wait keeps lock & fails closed! ──
                old_sid22 = "cc-old-sid-r22"
                cc_jsonl22 = root / f"{old_sid22}.jsonl"
                cc_jsonl22.write_text('{"type":"assistant","timestamp":"2026-12-08T00:00:00Z","message":{"role":"assistant","stop_reason":"end_turn","content":[{"type":"text","text":"old"}]}}\n', encoding="utf-8")
                orig_find22 = loopctl.find_cc_jsonl
                orig_qcc22 = loopctl.query_claude_agents_checked
                orig_qcc_raw22 = loopctl.query_claude_agents
                orig_sub22 = loopctl.subprocess.run
                orig_ccbin22 = loopctl.claude_bin
                orig_sleep22 = loopctl.time.sleep
                try:
                    loopctl.find_cc_jsonl = lambda _wd, s: cc_jsonl22 if s == old_sid22 else None
                    loopctl.claude_bin = lambda: "/usr/bin/fake-claude-r22"
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "old_bg_22", "sessionId": old_sid22, "kind": "background", "state": "idle", "status": "idle"}],
                        "",
                    )
                    loopctl.query_claude_agents = lambda _wd: [{"id": "old_bg_22", "sessionId": old_sid22, "kind": "background", "state": "idle", "status": "idle"}]
                    def _fake_cc_sidonly(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("fake-claude-r22"):
                            return subprocess.CompletedProcess(cmd, 0, f"session_id={old_sid22}\n", "")
                        return orig_sub22(cmd, *a, **kw)
                    loopctl.subprocess.run = _fake_cc_sidonly
                    loopctl.time.sleep = lambda _s: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c during spawn sleep"))
                    with self.assertRaises(KeyboardInterrupt):
                        loopctl.cmd_delegate(
                            loopctl.build_parser().parse_args([
                                "delegate", "--repo", str(repo), "--run-id", rd.name,
                                "--from", "agy", "--to", "claude", "--label", "cc-unv-22",
                                "--session-id", old_sid22, "--prompt", "resume ctrl-c", "--no-tmux", "--json",
                            ])
                        )
                    cpath22 = loopctl._writer_claim_path(repo, repo)
                    self.assertTrue(cpath22.exists(), "Writer claim MUST NOT be released when Ctrl-C hits unverified SID-only claude_bg launch!")
                    m22 = loopctl.load_manifest(rd)
                    j_u22 = next(j for j in m22["jobs"] if j.get("label") == "cc-unv-22")
                    self.assertEqual(j_u22.get("status"), "STOP_FAILED")
                    self.assertTrue(j_u22.get("launch_identity_unverified"))

                    # ── #2(b): Unverified `claude_bg` job MUST NOT complete or write cc_delivery from a fresh reply in old_sid! ──
                    loopctl.time.sleep = orig_sleep22
                    fresh_ts22 = datetime.fromtimestamp(time.time() + 1.0, tz=timezone.utc).isoformat()
                    with cc_jsonl22.open("a", encoding="utf-8") as fh22:
                        fh22.write(json.dumps({
                            "type": "assistant", "timestamp": fresh_ts22,
                            "message": {"role": "assistant", "stop_reason": "end_turn", "content":[{"type": "text", "text": "unrelated reply on shared old_sid"}]},
                        }) + "\n")
                    buf_w22 = io.StringIO()
                    with redirect_stdout(buf_w22):
                        rc_w22 = loopctl.cmd_watch(
                            loopctl.build_parser().parse_args([
                                "watch", "--repo", str(repo), "--run-id", rd.name,
                                "--job-id", str(j_u22["job_id"]), "--timeout", "3",
                                "--settle-seconds", "0", "--sync-ledger", "--json",
                            ])
                        )
                    self.assertNotEqual(rc_w22, 0, "watch MUST refuse to complete unverified claude_bg job from shared old_sid reply!")
                    w22_out = json.loads(buf_w22.getvalue())
                    self.assertEqual(w22_out.get("reason"), "BLOCKED_OR_FAILED")
                    self.assertFalse(any(e.get("event") == "cc_delivery" for e in loopctl.load_events(rd)), "Unverified launch MUST NOT write cc_delivery!")

                    # ── #2(c): Global runtime cleanup MUST protect non-RELEASED claude_bg lease with only old_sid (no bg_id)! ──
                    lease_only_sid = {
                        "harness": "claude", "backend": "claude_bg", "state": "RUNNING",
                        "owner_pid": 999999, "bg_id": "", "session_id": old_sid22,
                    }
                    self.assertTrue(
                        loopctl._is_runtime_lease_active_global(rt_dir / "fake-rt", lease_only_sid, claude_all_checked=(True, [], "")),
                        "claude_bg lease without confirmed bg_id MUST stay protected from global runtime cleanup!",
                    )
                    loopctl._release_workdir_writer_claim(repo, repo, job_id=str(j_u22["job_id"]), spawn_token=str(j_u22.get("spawn_token") or ""))
                finally:
                    loopctl.find_cc_jsonl = orig_find22
                    loopctl.query_claude_agents_checked = orig_qcc22
                    loopctl.query_claude_agents = orig_qcc_raw22
                    loopctl.subprocess.run = orig_sub22
                    loopctl.claude_bin = orig_ccbin22
                    loopctl.time.sleep = orig_sleep22

                # ── #3: Symlinked `stdout_jsonl` MUST be rejected by watch completion, `_discover_fresh_log`, and `_verified_job_session_id`! ──
                ext_stdout22 = root / "external-stdout-r22.jsonl"
                ext_stdout22.write_text(
                    json.dumps({"type": "thread.started", "thread_id": "sid-spoofed-r22"}) + "\n"
                    + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "EXTERNAL_STDOUT_LEAK_R22"}}) + "\n",
                    encoding="utf-8",
                )
                sym_stdout22 = rd / loopctl.JOBS_DIR / "codex-sym-stdout.jsonl"
                sym_stdout22.parent.mkdir(parents=True, exist_ok=True)
                sym_stdout22.symlink_to(ext_stdout22)
                exit_sym22 = rd / loopctl.JOBS_DIR / "codex-sym-stdout.exit.json"
                exit_sym22.write_text(json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True}), encoding="utf-8")
                job_sym_out = {
                    "job_id": "codex-sym-stdout",
                    "harness": "codex",
                    "backend": "wrapper",
                    "mode": "write",
                    "workdir": str(repo),
                    "stdout_jsonl": str(sym_stdout22),
                    "exit_file": str(exit_sym22),
                    "pid": 0,
                    "status": "RUNNING",
                    "started_at": loopctl.now_iso(),
                }
                self.assertEqual(loopctl._verified_job_session_id(job_sym_out, "codex", repo), "", "_verified_job_session_id MUST reject symlinked stdout_jsonl!")
                d_sid22, d_path22, _ = loopctl._discover_fresh_log("codex", repo, "", time.time() - 60.0, latest_job=job_sym_out)
                self.assertEqual(d_sid22, "")
                self.assertIsNone(d_path22)
                tr22 = loopctl._WatchTarget(
                    repo=repo, workdir=repo, harness="codex", sid="", bg_id="", tracked_pid=0,
                    effective_since=time.time() - 60.0, job_meta=job_sym_out, settle_sec=0.0,
                    stall_timeout=60, overall_deadline=time.monotonic() + 10.0,
                )
                c_sid22, _, c_msg22 = tr22._extract_job_completion_msg(None)
                self.assertEqual(c_sid22, "")
                self.assertIsNone(c_msg22, "_extract_job_completion_msg MUST NOT read symlinked stdout_jsonl!")

                # ── #4: Setext heading (`Policy\n======`) & link ref def (`[ref]: https://...`) immediately before `<span>` archive! ──
                ag22 = root / "AGENTS-r22.md"
                span_setext = (
                    "Policy\n"
                    "======\n"
                    '<span class="archived-setext">\n'
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **审批例外规则 A**：Setext 后归档规则必须保留。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</span>\n"
                )
                span_linkdef = (
                    "[ref]: https://example.com/archive\n"
                    '<span class="archived-linkdef">\n'
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **审批例外规则 B**：链接定义后归档规则必须保留。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</span>\n"
                )
                active_legacy22 = (
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。\n"
                    "- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。\n"
                    "- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级、默认最多 2 轮），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。\n"
                )
                ag22.write_text(span_setext + "\n" + span_linkdef + "\n" + active_legacy22, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag22), update=True, json=True))
                ag22_after = ag22.read_text(encoding="utf-8")
                self.assertIn(span_setext, ag22_after, "Type 7 HTML archive after Setext underline MUST stay 100% verbatim!")
                self.assertIn(span_linkdef, ag22_after, "Type 7 HTML archive after link ref def MUST stay 100% verbatim!")
                self.assertNotIn("默认最多 2 轮", ag22_after, "Real active legacy 92f44f0 snippet MUST be upgraded!")
                self.assertIn("仍有 BLOCKING 就停下交用户决定", ag22_after)

                # ── #5: Rewind before base A (to parent P) OR missing main-repo delivery B MUST fail audit_commits & signoff! ──
                rd_sig = repo / ".agent-loop" / "r22-sig"
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r22-sig", "--slug", "r22-sig", "--json"],
                    env=base_env22, check=True, stdout=subprocess.DEVNULL,
                )
                # Commit main-repo delivery B on top of base A
                (repo / "app.py").write_text("v = 2\n", encoding="utf-8")
                subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: main delivery B"], cwd=repo, check=True)
                sha_b = loopctl.git_head_full(repo)
                with loopctl._manifest_lock(rd_sig):
                    ms22 = loopctl.load_manifest(rd_sig)
                    ms22["jobs"].append({
                        "job_id": "main-deliv-b", "harness": "codex", "backend": "wrapper",
                        "mode": "write", "workdir": str(repo), "status": "COMPLETED",
                        "pid": 0, "delivery_commit_full": sha_b, "finished_at": loopctl.now_iso(),
                    })
                    loopctl.save_manifest(rd_sig, ms22)

                # Rewind repo HEAD to parent commit P (BEFORE base A!)
                subprocess.run(["git", "checkout", "-q", sha_p], cwd=repo, check=True)
                # 5(a): audit_commits.py --allow-empty-range MUST reject reverse range A..P!
                audit_script = Path(__file__).resolve().parent / "audit_commits.py"
                aud_p = subprocess.run(
                    [sys.executable, "-B", str(audit_script), "--repo", str(repo), "--base", sha_a, "--head", sha_p, "--stage", "full", "--allow-empty-range", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(aud_p.returncode, 0, "audit_commits.py --allow-empty-range MUST reject HEAD rewound before base!")
                aud_json = json.loads(aud_p.stdout)
                cc_chk = next(c for c in aud_json["checks"] if c["name"] == "commit_chain_present")
                self.assertFalse(cc_chk["passed"])
                self.assertFalse(cc_chk["base_is_ancestor"])

                # 5(b): signoff at P (even after re-recording PASS + UX) MUST fail on rewind AND missing delivery B!
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "r22-sig", "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "pass at P", "--json"],
                    env=base_env22, check=True, stdout=subprocess.DEVNULL,
                )
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "r22-sig", "--role", "agy", "--event", "ux_walkthrough", "--summary", "ux at P", "--json"],
                    env=base_env22, check=True, stdout=subprocess.DEVNULL,
                )
                sig_p = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "r22-sig", "--role", "agy", "--event", "signoff", "--summary", "try signoff at P", "--json"],
                    env=base_env22, capture_output=True, text=True, check=False,
                )
                self.assertEqual(sig_p.returncode, 2, "signoff at rewound commit P MUST be blocked!")
                sig_p_data = json.loads(sig_p.stdout)
                self.assertTrue(any("基线" in b for b in sig_p_data["blockers"]), f"Expected base ancestry blocker: {sig_p_data['blockers']}")
                self.assertTrue(any("main:delivery=" in str(x) for x in sig_p_data["details"]["unmerged_worktrees"]), f"Expected main delivery blocker: {sig_p_data['details']}")

                # 5(c): checkout base A (equal to base, still missing main delivery B!) -> signoff MUST STILL fail!
                subprocess.run(["git", "checkout", "-q", sha_a], cwd=repo, check=True)
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "r22-sig", "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "pass at A", "--json"],
                    env=base_env22, check=True, stdout=subprocess.DEVNULL,
                )
                sig_a = subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "r22-sig", "--role", "agy", "--event", "signoff", "--summary", "try signoff at A", "--json"],
                    env=base_env22, capture_output=True, text=True, check=False,
                )
                self.assertEqual(sig_a.returncode, 2, "signoff at base A missing main delivery B MUST be blocked!")
                self.assertTrue(any("main:delivery=" in str(x) for x in json.loads(sig_a.stdout)["details"]["unmerged_worktrees"]))
            finally:
                for p_cl in procs_to_clean:
                    if p_cl.poll() is None:
                        try:
                            p_cl.terminate()
                            p_cl.wait(timeout=3)
                        except Exception:
                            try:
                                p_cl.kill()
                            except Exception:
                                pass
                for pg_c in pgids_to_clean:
                    try:
                        os.killpg(pg_c, signal.SIGKILL)
                    except OSError:
                        pass
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r22_r23_all_5_invariants_inspect_cc_legacy_attach_symlink_write_multiline_linkdef_missing_sha_sync_claude_lock(self) -> None:
        """R22/R23 regression: inspect-cc offset/unverified guard + legacy attach_bg_id==sid stop,
        unified O_NOFOLLOW write/read boundary on stdout/stderr/view/failover, full CommonMark §4.7 multiline
        link reference definitions before Type 7 <span>, Git write missing delivery_commit_full fail-closed on
        watch & signoff, and sync Claude (backend=wrapper) STARTING crash lock recovery."""
        import errno
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: base A"], cwd=repo, check=True)
            sha_a = loopctl.git_head_full(repo)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env23 = dict(
                os.environ,
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r23-run", "--slug", "r23-run", "--json"],
                    env=base_env23, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r23-run"

                # ── #1(a): `inspect-cc --job-id --sync-ledger` MUST reject unverified resume AND honor cmux baseline_log_offset! ──
                sid_cc23 = "cc-sid-r23-shared"
                cc_log23 = root / f"{sid_cc23}.jsonl"
                pre_ts23 = loopctl.datetime.fromtimestamp(time.time() - 10.0, tz=loopctl.timezone.utc).isoformat()
                cc_log23.write_text(
                    json.dumps({
                        "type": "assistant", "timestamp": pre_ts23, "sessionId": sid_cc23,
                        "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "STALE_PRE_DISPATCH_REPLY_R23"}]},
                    }) + "\n",
                    encoding="utf-8",
                )
                pre_off23 = cc_log23.stat().st_size
                with loopctl._manifest_lock(rd):
                    m23 = loopctl.load_manifest(rd)
                    m23["jobs"].append({
                        "job_id": "cc-unv-inspect-23", "harness": "claude", "backend": "claude_bg",
                        "mode": "write", "workdir": str(repo), "status": "RUNNING",
                        "bg_id": "", "attach_bg_id": "", "session_id": sid_cc23,
                        "launch_identity_unverified": True, "dispatch_ts": time.time(),
                        "baseline_log_path": str(cc_log23), "baseline_log_offset": pre_off23,
                    })
                    m23["jobs"].append({
                        "job_id": "cc-cmux-inspect-23", "harness": "claude", "backend": "cmux",
                        "mode": "write", "workdir": str(repo), "status": "RUNNING",
                        "session_id": sid_cc23, "dispatch_ts": time.time(),
                        "baseline_log_path": str(cc_log23), "baseline_log_offset": pre_off23,
                    })
                    loopctl.save_manifest(rd, m23)

                orig_find23 = loopctl.find_cc_jsonl
                orig_qcc23 = loopctl.query_claude_agents
                orig_qcc_chk23 = loopctl.query_claude_agents_checked
                orig_sub23 = loopctl.subprocess.run
                orig_ccbin23 = loopctl.claude_bin
                try:
                    loopctl.find_cc_jsonl = lambda _wd, s: cc_log23 if s == sid_cc23 else None
                    loopctl.query_claude_agents = lambda _wd: [{"id": "deadbeef", "sessionId": sid_cc23, "kind": "background", "state": "idle", "status": "idle"}]
                    for jid_chk, exp_state in (("cc-unv-inspect-23", "UNVERIFIED_LAUNCH"), ("cc-cmux-inspect-23", "PENDING_REPLY")):
                        buf_ic = io.StringIO()
                        with redirect_stdout(buf_ic):
                            loopctl.cmd_inspect_cc(
                                loopctl.build_parser().parse_args([
                                    "inspect-cc", "--repo", str(repo), "--run-id", rd.name,
                                    "--job-id", jid_chk, "--sync-ledger", "--json",
                                ])
                            )
                        ic_out = json.loads(buf_ic.getvalue())
                        self.assertEqual(ic_out["normalized_state"], exp_state, f"{jid_chk} got {ic_out}")
                        self.assertFalse(ic_out["synced_to_ledger"], f"{jid_chk} MUST NOT sync stale reply!")
                    self.assertFalse(any(e.get("event") == "cc_delivery" for e in loopctl.load_events(rd)))

                    # ── #1(b): Legacy job with `attach_bg_id == session_id` MUST resolve real agent id & NOT return STOPPED! ──
                    stop_calls23: list[list[str]] = []
                    loopctl.claude_bin = lambda: "/usr/bin/fake-claude-r23"
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "deadbeef", "sessionId": sid_cc23, "kind": "background", "state": "running", "status": "busy"}],
                        "",
                    )
                    def _fake_stop23(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("fake-claude-r23"):
                            stop_calls23.append([str(x) for x in cmd])
                            return subprocess.CompletedProcess(cmd, 1, "", "stop refused")
                        return orig_sub23(cmd, *a, **kw)
                    loopctl.subprocess.run = _fake_stop23
                    legacy_job23 = {
                        "job_id": "cc-legacy-attach-23", "harness": "claude", "backend": "claude_bg",
                        "mode": "write", "workdir": str(repo), "status": "RUNNING",
                        "bg_id": "", "attach_bg_id": sid_cc23, "session_id": sid_cc23,
                    }
                    ok_st23, _, _ = loopctl._stop_job_worker_checked(legacy_job23, "claude", repo, sid_cc23)
                    self.assertFalse(ok_st23, "Legacy attach_bg_id==sid MUST NOT falsely report STOPPED while real agent is alive!")
                    self.assertTrue(
                        any(c[-1] == "deadbeef" for c in stop_calls23) and not any(c[-1] == sid_cc23 for c in stop_calls23),
                        f"Stop MUST target resolved real bg_id 'deadbeef', never sid '{sid_cc23}'! calls={stop_calls23}",
                    )
                finally:
                    loopctl.find_cc_jsonl = orig_find23
                    loopctl.query_claude_agents = orig_qcc23
                    loopctl.query_claude_agents_checked = orig_qcc_chk23
                    loopctl.subprocess.run = orig_sub23
                    loopctl.claude_bin = orig_ccbin23

                # ── #2: Unified symlink + O_NOFOLLOW boundary on BOTH writer (`_run_supervised_process`) AND readers! ──
                victim23 = root / "victim-r23.txt"
                victim23.write_text(
                    json.dumps({"type": "assistant", "timestamp": loopctl.now_iso(), "sessionId": "secret-sid", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "VICTIM_SECRET_R23"}]}}) + "\n",
                    encoding="utf-8",
                )
                sym_out23 = rd / loopctl.JOBS_DIR / "sym-write-r23.jsonl"
                sym_err23 = rd / loopctl.JOBS_DIR / "sym-write-r23.stderr.log"
                sym_out23.parent.mkdir(parents=True, exist_ok=True)
                sym_out23.symlink_to(victim23)
                sym_err23.symlink_to(victim23)
                ex_sym_w = rd / loopctl.JOBS_DIR / "sym-write-r23.exit.json"
                sup_res = loopctl._run_supervised_process(
                    argv=[sys.executable, "-c", "print('should-not-run')"],
                    workdir=repo,
                    env=base_env23,
                    harness="codex",
                    stdout_log=sym_out23,
                    stderr_log=sym_err23,
                    exit_file=ex_sym_w,
                    quiet_console=True,
                )
                self.assertNotEqual(sup_res["exit_code"], 0, "_run_supervised_process MUST fail closed on symlinked stdout/stderr log!")
                self.assertIn("VICTIM_SECRET_R23", victim23.read_text(encoding="utf-8"), "Symlink target MUST NOT be truncated by _run_supervised_process!")

                ok_s23, txt_s23, err_s23 = loopctl._safe_read_job_artifact_strict(sym_out23)
                self.assertFalse(ok_s23)
                self.assertEqual(txt_s23, "")
                self.assertIn("symlink", err_s23.lower())
                self.assertEqual(loopctl._read_tail_lines(sym_out23), [])
                self.assertEqual(loopctl.parse_cc_jsonl_tail(sym_out23, 5)["recent_turns"], [])
                buf_vc23 = io.StringIO()
                with redirect_stdout(buf_vc23):
                    loopctl._print_claude_view(
                        repo, loopctl.load_manifest(rd),
                        job={"job_id": "cc-sym-view", "workdir": str(repo), "stdout_jsonl": str(sym_out23)},
                    )
                self.assertNotIn("VICTIM_SECRET_R23", buf_vc23.getvalue(), "view --job-id Claude branch MUST NOT read symlinked stdout_jsonl!")

                # ── #3: CommonMark §4.7 multiline link ref defs (multiline title, multiline label, escaped `\]`) before `<span>`! ──
                ag23 = root / "AGENTS-r23.md"
                ag23.write_text(
                    "# Policy\n\n"
                    "[ref-title-next]: https://example.com/a\n"
                    "\"line 1\n"
                    "line 2\"\n"
                    "<span class=\"arch-1\">\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **保留规则 1**：两行标题链接定义后的归档必须原样保留。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</span>\n\n"
                    "[ref-title-same]: https://example.com/b \"same-line\n"
                    "continued\"\n"
                    "<span class=\"arch-2\">\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **保留规则 2**：同行起多行标题后的无标记归档必须原样保留。\n"
                    "</span>\n\n"
                    "[multi\n"
                    "label]: https://example.com/c\n"
                    "<span class=\"arch-3\">\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "- **保留规则 3**：多行标签后的归档必须原样保留。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</span>\n\n"
                    "[esc\\]label]: https://example.com/d\n"
                    "<span class=\"arch-4\">\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "- **保留规则 4**：含转义右括号标签后的归档必须原样保留。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</span>\n\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 旧版生效片段\n"
                    "OLD_ACTIVE_BODY_R23\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n",
                    encoding="utf-8",
                )
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag23), update=True, json=True))
                ag23_after = ag23.read_text(encoding="utf-8")
                for keep_rule in ("保留规则 1", "保留规则 2", "保留规则 3", "保留规则 4"):
                    self.assertIn(keep_rule, ag23_after, f"{keep_rule} inside Type 7 <span> archive MUST survive snippet --update!")
                self.assertNotIn("OLD_ACTIVE_BODY_R23", ag23_after, "Real top-level active snippet MUST be updated!")

                # ── #4: Lost writer claim before watch MUST refuse COMPLETED, AND signoff MUST block empty delivery_commit_full! ──
                (repo / "b.py").write_text("b = 2\n", encoding="utf-8")
                subprocess.run(["git", "add", "b.py"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: B"], cwd=repo, check=True)
                ok_cl_a, _, tok_a23 = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id=rd.name, job_id="cc-lost-claim-23", harness="claude", backend="claude_bg",
                )
                self.assertTrue(ok_cl_a)
                with loopctl._manifest_lock(rd):
                    m4 = loopctl.load_manifest(rd)
                    m4["jobs"].append({
                        "job_id": "cc-lost-claim-23", "harness": "claude", "backend": "claude_bg",
                        "mode": "write", "workdir": str(repo), "status": "RUNNING",
                        "bg_id": "abcd1234", "session_id": "sid-b-23", "spawn_token": tok_a23,
                    })
                    loopctl.save_manifest(rd, m4)
                # Rival run takes over the workdir writer claim before watch reconciles!
                ok_cl_b, _, tok_b23 = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="rival-run", job_id="rival-job-23", harness="codex", backend="wrapper", force=True,
                )
                self.assertTrue(ok_cl_b)
                orig_probe_l = loopctl._probe_job_liveness
                try:
                    loopctl._probe_job_liveness = lambda *_a, **_kw: ("STOPPED", "")
                    upd23 = loopctl._update_job_terminal_state(
                        repo, rd, "cc-lost-claim-23", reason="COMPLETED", sid="sid-b-23", log_path=None,
                    )
                    self.assertEqual(upd23.get("effective_reason"), "BLOCKED_OR_FAILED")
                    j_lost = next(j for j in loopctl.load_manifest(rd)["jobs"] if j.get("job_id") == "cc-lost-claim-23")
                    self.assertEqual(j_lost.get("status"), "BLOCKED_OR_FAILED")
                    self.assertTrue(j_lost.get("delivery_commit_unverified"))
                finally:
                    loopctl._probe_job_liveness = orig_probe_l
                    loopctl._release_workdir_writer_claim(repo, repo, job_id="rival-job-23", spawn_token=tok_b23)

                # Even if a manifest job is forced to COMPLETED without delivery_commit_full and branch rewinds to base A:
                subprocess.run(["git", "reset", "--hard", "-q", sha_a], cwd=repo, check=True)
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r23-sig", "--slug", "r23-sig", "--json"],
                    env=base_env23, check=True, stdout=subprocess.DEVNULL,
                )
                rd_s23 = repo / ".agent-loop" / "r23-sig"
                with loopctl._manifest_lock(rd_s23):
                    ms23 = loopctl.load_manifest(rd_s23)
                    ms23["base_commit"] = sha_a[:7]
                    ms23["base_commit_full"] = sha_a
                    ms23["jobs"] = [{
                        "job_id": "cc-nosha-23", "harness": "claude", "backend": "claude_bg",
                        "mode": "write", "workdir": str(repo), "status": "COMPLETED",
                        "pid": 0, "delivery_commit_full": "",
                    }]
                    loopctl.save_manifest(rd_s23, ms23)
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "r23-sig", "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "pass on A", "--json"],
                    env=base_env23, check=True, stdout=subprocess.DEVNULL,
                )
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--run-id", "r23-sig", "--role", "agy", "--event", "ux_walkthrough", "--summary", "ux on A", "--json"],
                    env=base_env23, check=True, stdout=subprocess.DEVNULL,
                )
                orig_qcc_s23 = loopctl.query_claude_agents_checked
                try:
                    loopctl.query_claude_agents_checked = lambda _wd: (True, [], "")
                    ok_sg23, blockers_sg23, det_sg23 = loopctl._evaluate_signoff_gate(
                        loopctl.load_manifest(rd_s23), loopctl.load_events(rd_s23), repo=repo, skip_ux=False,
                    )
                    self.assertFalse(ok_sg23, "Signoff MUST block COMPLETED main-repo write job missing delivery_commit_full!")
                    self.assertTrue(
                        any("main:missing_delivery_sha" in str(x) for x in det_sg23.get("unmerged_worktrees") or []),
                        f"Expected main:missing_delivery_sha blocker, got {det_sg23} / {blockers_sg23}",
                    )
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc_s23

                # ── #5: `delegate --sync --to claude` (backend=wrapper) STARTING crash MUST be reclaimable by Claude & Codex! ──
                ok_sync_c, _, tok_sync_c = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="r23-sync", job_id="claude-sync-crash-23",
                    harness="claude", backend="wrapper",
                    pid_file=str(rd / loopctl.JOBS_DIR / "nonexistent-sync.pid.json"),
                    exit_file=str(rd / loopctl.JOBS_DIR / "nonexistent-sync.exit.json"),
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_sync_c)
                cpath_s = loopctl._writer_claim_path(repo, repo)
                cdata_s = json.loads(cpath_s.read_text(encoding="utf-8"))
                cdata_s["owner_pid"] = 999999  # Simulate launcher crashed before reserving manifest slot / spawning wrapper
                cpath_s.write_text(json.dumps(cdata_s), encoding="utf-8")
                self.assertEqual(
                    loopctl._probe_writer_claim_state(cdata_s, claude_agents_checked=(True, [], ""))[0],
                    "STOPPED",
                    "Dead sync-claude (backend=wrapper) STARTING claim MUST resolve to STOPPED, never UNKNOWN!",
                )
                self.assertEqual(
                    loopctl.find_active_write_conflicts(repo, {"jobs": []}, target_workdir=repo, claude_agents_checked=(True, [], "")),
                    [],
                )
                ok_recl_cc, conf_cc, tok_recl_cc = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="r23-sync-2", job_id="claude-next-23", harness="claude", backend="claude_bg",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_recl_cc, f"Next Claude dispatch MUST reclaim dead sync-claude wrapper lock! {conf_cc}")
                loopctl._release_workdir_writer_claim(repo, repo, job_id="claude-next-23", spawn_token=tok_recl_cc)
                # Re-create dead sync-claude claim and verify Codex reclaims it cleanly too
                ok_sync_c2, _, _ = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="r23-sync", job_id="claude-sync-crash-23b",
                    harness="claude", backend="wrapper",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_sync_c2)
                cdata_s2 = json.loads(cpath_s.read_text(encoding="utf-8"))
                cdata_s2["owner_pid"] = 999999
                cpath_s.write_text(json.dumps(cdata_s2), encoding="utf-8")
                ok_recl_cx, conf_cx, tok_recl_cx = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="r23-sync-3", job_id="codex-next-23", harness="codex", backend="wrapper",
                    claude_agents_checked=(True, [], ""),
                )
                self.assertTrue(ok_recl_cx, f"Next Codex dispatch MUST reclaim dead sync-claude wrapper lock! {conf_cx}")
                loopctl._release_workdir_writer_claim(repo, repo, job_id="codex-next-23", spawn_token=tok_recl_cx)
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r23_r24_all_6_invariants_inspect_conflict_multi_sid_stop_raw_reply_live_enospc_log_nbsp_html_watch_stopped(self) -> None:
        """R23/R24 regression: conflicting inspect --job-id/--session-id rejected, multi-agent same-SID stop
        disambiguation, raw_reply_file preserved when group_stopped=False, stdout write ENOSPC fails supervisor,
        U+00A0 NBSP line inside Type 7 <span> preserves archived rules, and watch honors manifest STOPPED over
        stale exit_file COMPLETED in both single & wave modes."""
        import errno
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=repo, check=True)
            head_sha = loopctl.git_head_full(repo)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env24 = dict(
                os.environ,
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r24-run", "--slug", "r24-run", "--json"],
                    env=base_env24, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r24-run"

                # ── #1: Conflicting `--job-id A --session-id B --sync-ledger` MUST raise ValueError on inspect-cc & inspect-codex! ──
                with loopctl._manifest_lock(rd):
                    m24 = loopctl.load_manifest(rd)
                    m24["cc_session_id"] = "sid-cc-A"
                    m24["sessions"]["codex"]["session_id"] = "sid-cx-A"
                    m24["jobs"].extend([
                        {"job_id": "job-cc-A", "harness": "claude", "backend": "claude_bg", "mode": "write", "workdir": str(repo), "session_id": "sid-cc-A", "bg_id": "aaaa1111", "status": "RUNNING"},
                        {"job_id": "job-cx-A", "harness": "codex", "backend": "wrapper", "mode": "write", "workdir": str(repo), "session_id": "sid-cx-A", "status": "RUNNING"},
                    ])
                    loopctl.save_manifest(rd, m24)
                with self.assertRaises(ValueError):
                    loopctl.cmd_inspect_cc(
                        loopctl.build_parser().parse_args([
                            "inspect-cc", "--repo", str(repo), "--run-id", rd.name,
                            "--job-id", "job-cc-A", "--session-id", "sid-cc-B", "--sync-ledger", "--json",
                        ])
                    )
                with self.assertRaises(ValueError):
                    loopctl.cmd_inspect_codex(
                        loopctl.build_parser().parse_args([
                            "inspect-codex", "--repo", str(repo), "--run-id", rd.name,
                            "--job-id", "job-cx-A", "--session-id", "sid-cx-B", "--sync-ledger", "--json",
                        ])
                    )
                m24_after = loopctl.load_manifest(rd)
                self.assertEqual(m24_after.get("cc_session_id"), "sid-cc-A")
                self.assertEqual(m24_after["sessions"]["codex"]["session_id"], "sid-cx-A")
                self.assertEqual(loopctl.load_events(rd), [])

                # ── #2: Multi-agent same-SID (idle first, busy second) MUST report ALIVE & stop the busy agent (or fail closed if ambiguous)! ──
                shared_sid24 = "cc-shared-multi-24"
                multi_agents_one_busy = [
                    {"id": "11111111", "sessionId": shared_sid24, "kind": "background", "state": "idle", "status": "idle"},
                    {"id": "22222222", "sessionId": shared_sid24, "kind": "background", "state": "running", "status": "busy"},
                ]
                self.assertEqual(
                    loopctl._probe_claude_bg_state(repo, session_id=shared_sid24, agents_checked=(True, multi_agents_one_busy, ""))[0],
                    "ALIVE",
                    "_probe_claude_bg_state MUST inspect ALL agents matching session_id, never stop at earlier idle entry!",
                )
                stop_calls24: list[list[str]] = []
                orig_qcc24 = loopctl.query_claude_agents_checked
                orig_sub24 = loopctl.subprocess.run
                orig_ccbin24 = loopctl.claude_bin
                try:
                    loopctl.claude_bin = lambda: "/usr/bin/fake-claude-r24"
                    loopctl.query_claude_agents_checked = lambda _wd: (True, list(multi_agents_one_busy), "")
                    def _fake_stop24(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("fake-claude-r24"):
                            stop_calls24.append([str(x) for x in cmd])
                            return subprocess.CompletedProcess(cmd, 1, "", "stop refused")
                        return orig_sub24(cmd, *a, **kw)
                    loopctl.subprocess.run = _fake_stop24
                    legacy_multi_job = {
                        "job_id": "cc-leg-multi-24", "harness": "claude", "backend": "claude_bg",
                        "mode": "write", "workdir": str(repo), "status": "RUNNING",
                        "bg_id": "", "attach_bg_id": "", "session_id": shared_sid24,
                    }
                    ok_sm24, _, _ = loopctl._stop_job_worker_checked(legacy_multi_job, "claude", repo, shared_sid24)
                    self.assertFalse(ok_sm24, "Legacy SID-only stop MUST NOT succeed while busy agent 22222222 is alive!")
                    self.assertTrue(
                        any(c[-1] == "22222222" for c in stop_calls24) and not any(c[-1] == "11111111" for c in stop_calls24),
                        f"Stop MUST target busy agent 22222222 (never idle 11111111)! calls={stop_calls24}",
                    )
                    # Ambiguous 2 busy agents sharing same SID -> fail closed without sending claude stop!
                    stop_calls24.clear()
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [
                            {"id": "22222222", "sessionId": shared_sid24, "kind": "background", "state": "running", "status": "busy"},
                            {"id": "33333333", "sessionId": shared_sid24, "kind": "background", "state": "running", "status": "busy"},
                        ],
                        "",
                    )
                    ok_amb24, _, err_amb24 = loopctl._stop_job_worker_checked(legacy_multi_job, "claude", repo, shared_sid24)
                    self.assertFalse(ok_amb24)
                    self.assertIn("ambiguous", err_amb24)
                    self.assertEqual(stop_calls24, [], "Ambiguous multi-busy SID stop MUST NOT signal arbitrary agent!")
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc24
                    loopctl.subprocess.run = orig_sub24
                    loopctl.claude_bin = orig_ccbin24

                # ── #3: `_run_supervised_process` MUST preserve private `raw_reply_file` & parent dir when `group_stopped=False`! ──
                raw_rp24 = loopctl.pf.get_private_reply_path("r24-run", "job-live-rp-24", "last.raw.tmp")
                pub_rp24 = rd / loopctl.JOBS_DIR / "job-live-rp-24-last.md"
                ex_rp24 = rd / loopctl.JOBS_DIR / "job-live-rp-24.exit.json"
                orig_probe_pg24 = loopctl._probe_process_group_state
                try:
                    loopctl._probe_process_group_state = lambda *_a, **_kw: ("UNKNOWN", "simulated ps failure")
                    res_rp24 = loopctl._run_supervised_process(
                        argv=[sys.executable, "-c", "print('done')"],
                        workdir=repo,
                        env=base_env24,
                        harness="codex",
                        exit_file=ex_rp24,
                        raw_reply_file=raw_rp24,
                        public_reply_file=pub_rp24,
                        grace_sec=0.1,
                        quiet_console=True,
                    )
                    self.assertFalse(res_rp24["group_stopped"])
                    self.assertTrue(raw_rp24.parent.exists(), "Private reply dir MUST NOT be deleted while worker stop is unconfirmed!")
                finally:
                    loopctl._probe_process_group_state = orig_probe_pg24
                    loopctl.pf.cleanup_private_reply_path(raw_rp24)

                # ── #4: Mid-run ENOSPC during stdout_log write MUST fail `_run_supervised_process` (never rc=0 COMPLETED)! ──
                out_enospc = rd / loopctl.JOBS_DIR / "job-enospc-24.jsonl"
                ex_enospc = rd / loopctl.JOBS_DIR / "job-enospc-24.exit.json"
                orig_open_w24 = loopctl._open_safe_job_log_writer
                class _EnospcWriter:
                    def write(self, _s: str) -> int:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    def flush(self) -> None:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    def close(self) -> None:
                        pass
                try:
                    loopctl._open_safe_job_log_writer = lambda p: _EnospcWriter() if p == out_enospc else orig_open_w24(p)
                    res_en24 = loopctl._run_supervised_process(
                        argv=[sys.executable, "-c", "print('important reply payload')"],
                        workdir=repo,
                        env=base_env24,
                        harness="claude",
                        stdout_log=out_enospc,
                        exit_file=ex_enospc,
                        quiet_console=True,
                    )
                    self.assertEqual(res_en24["outcome"], "FAILED", f"stdout ENOSPC MUST NOT report COMPLETED! got={res_en24}")
                    self.assertNotEqual(res_en24["exit_code"], 0)
                    self.assertIn("No space left on device", res_en24["error"])
                    ex_en_disk = json.loads(ex_enospc.read_text(encoding="utf-8"))
                    self.assertEqual(ex_en_disk["outcome"], "FAILED")
                    self.assertNotEqual(ex_en_disk["exit_code"], 0)
                finally:
                    loopctl._open_safe_job_log_writer = orig_open_w24

                # ── #5: U+00A0 NBSP line (and U+2028) inside Type 7 `<span>` MUST NOT close HTML block during `snippet --update`! ──
                ag24 = root / "AGENTS-r24.md"
                ag24.write_text(
                    "# Policy\n\n"
                    "<span class=\"archived-nbsp\">\n"
                    "\u00a0\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **保留规则 NBSP**：U+00A0 行不能提前关闭 HTML 块。\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    "</span>\n\n"
                    "<span class=\"archived-unmarked-nbsp\">\n"
                    "\u00a0\u2028\n"
                    "## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）\n"
                    "- **保留规则 UNMARKED**：无标记归档也不能被 NBSP 或 U+2028 破坏。\n"
                    "</span>\n\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 旧版生效片段\n"
                    "OLD_ACTIVE_R24\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n",
                    encoding="utf-8",
                )
                with redirect_stdout(io.StringIO()):
                    loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag24), update=True, json=True))
                ag24_after = ag24.read_text(encoding="utf-8")
                self.assertIn("保留规则 NBSP", ag24_after, "Archived marked block after U+00A0 line MUST survive!")
                self.assertIn("保留规则 UNMARKED", ag24_after, "Archived unmarked block after U+00A0/U+2028 MUST survive!")
                self.assertNotIn("OLD_ACTIVE_R24", ag24_after, "Real active snippet MUST be updated!")

                # ── #6: Authoritative `STOPPED` in manifest wins over stale `COMPLETED` exit_file in single & wave `watch`! ──
                ex_st24 = rd / loopctl.JOBS_DIR / "codex-stopped-24.exit.json"
                ex_st24.parent.mkdir(parents=True, exist_ok=True)
                ex_st24.write_text(
                    json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True, "head_commit_full": head_sha}),
                    encoding="utf-8",
                )
                lm_st24 = rd / loopctl.JOBS_DIR / "codex-stopped-24-last.md"
                lm_st24.write_text("stale reply after stop", encoding="utf-8")
                with loopctl._manifest_lock(rd):
                    m6 = loopctl.load_manifest(rd)
                    m6["jobs"].append({
                        "job_id": "codex-stopped-24", "harness": "codex", "backend": "wrapper",
                        "mode": "write", "wave": "w24", "workdir": str(repo), "status": "STOPPED",
                        "pid": 0, "exit_file": str(ex_st24), "last_msg_file": str(lm_st24),
                        "delivery_commit_full": head_sha,
                    })
                    loopctl.save_manifest(rd, m6)
                buf_ws24 = io.StringIO()
                with redirect_stdout(buf_ws24):
                    rc_ws24 = loopctl.cmd_watch(
                        loopctl.build_parser().parse_args([
                            "watch", "--repo", str(repo), "--run-id", rd.name,
                            "--job-id", "codex-stopped-24", "--timeout", "5",
                            "--settle-seconds", "0", "--sync-ledger", "--json",
                        ])
                    )
                self.assertNotEqual(rc_ws24, 0, "Single watch MUST NOT exit 0 for manifest-STOPPED job!")
                ws24_out = json.loads(buf_ws24.getvalue())
                self.assertEqual(ws24_out["reason"], "STOPPED")
                self.assertFalse(ws24_out["synced_to_ledger"])

                buf_ww24 = io.StringIO()
                with redirect_stdout(buf_ww24):
                    rc_ww24 = loopctl.cmd_watch(
                        loopctl.build_parser().parse_args([
                            "watch", "--repo", str(repo), "--run-id", rd.name,
                            "--wave", "w24", "--timeout", "5",
                            "--settle-seconds", "0", "--sync-ledger", "--json",
                        ])
                    )
                self.assertNotEqual(rc_ww24, 0, "Wave watch MUST NOT exit 0 when job is manifest-STOPPED!")
                ww24_out = json.loads(buf_ww24.getvalue())
                self.assertEqual(ww24_out["jobs"][0]["reason"], "STOPPED")
                self.assertFalse(ww24_out["jobs"][0]["synced_to_ledger"])
                self.assertFalse(any(e.get("event") in ("delivery", "cc_delivery") for e in loopctl.load_events(rd)))
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r24_r25_all_5_invariants_codex_unbound_rollout_owned_bg_stop_supervised_exit_watch_monotonic_atomic_snippet(self) -> None:
        """R24/R25 regression: unbound Codex job refuses unrelated workdir rollout, legacy stop refuses to kill
        agent owned by another job, supervised watch/inspect refuse native rollout bypass without clean exit_file,
        monotonic COMPLETED survives watch timeout + wave STOPPED aggregates as WAVE_PARTIAL_FAILED/1 + delivery
        sync re-checks manifest status, and snippet --update preserves AGENTS.md byte-for-byte on partial ENOSPC."""
        import errno
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=repo, check=True)
            head_sha = loopctl.git_head_full(repo)

            rt_dir = root / "rt"
            wr_dir = root / "wr"
            priv_dir = root / "priv"
            old_rt = os.environ.get("HARNESS_LOOP_RUNTIME_DIR")
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            old_priv = os.environ.get("HARNESS_LOOP_PRIVATE_TMP_DIR")
            old_cmux = os.environ.get("CMUX_SURFACE_ID")
            os.environ["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_dir)
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(wr_dir)
            os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = str(priv_dir)
            os.environ.pop("CMUX_SURFACE_ID", None)
            base_env25 = dict(
                os.environ,
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_WRITERS_DIR=str(wr_dir),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_dir),
                HARNESS_LOOP_PRIVATE_TMP_DIR=str(priv_dir),
            )
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r25-run", "--slug", "r25-run", "--json"],
                    env=base_env25, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r25-run"

                # ── #1: Unbound Codex job (--job-id without sid/pid) MUST NOT steal another workdir rollout! ──
                other_roll = root / "rollout-2026-12-09-other-sid-25.jsonl"
                fresh_iso25 = loopctl.datetime.fromtimestamp(time.time() + 1.0, tz=loopctl.timezone.utc).isoformat()
                other_roll.write_text(
                    json.dumps({"type": "session_meta", "timestamp": fresh_iso25, "payload": {"id": "other-codex-sid-25", "cwd": str(repo)}}) + "\n"
                    + json.dumps({"type": "event_msg", "timestamp": fresh_iso25, "payload": {"type": "task_complete", "last_agent_message": "UNRELATED_THREAD_REPLY_25"}}) + "\n",
                    encoding="utf-8",
                )
                with loopctl._manifest_lock(rd):
                    m25 = loopctl.load_manifest(rd)
                    m25["jobs"].append({
                        "job_id": "codex-unbound-25", "harness": "codex", "backend": "wrapper",
                        "mode": "write", "workdir": str(repo), "status": "RUNNING",
                        "session_id": "", "pid": 0, "dispatch_ts": time.time(),
                    })
                    loopctl.save_manifest(rd, m25)
                orig_fcr25 = loopctl.find_codex_rollout
                try:
                    loopctl.find_codex_rollout = lambda _wd, s: other_roll if (s is None or s == "other-codex-sid-25") else None
                    buf_icx25 = io.StringIO()
                    with redirect_stdout(buf_icx25):
                        loopctl.cmd_inspect_codex(
                            loopctl.build_parser().parse_args([
                                "inspect-codex", "--repo", str(repo), "--run-id", rd.name,
                                "--job-id", "codex-unbound-25", "--sync-ledger", "--json",
                            ])
                        )
                    icx25_out = json.loads(buf_icx25.getvalue())
                    self.assertNotEqual(icx25_out["normalized_state"], "IDLE_COMPLETED")
                    self.assertFalse(icx25_out["synced_to_ledger"])
                    self.assertEqual(loopctl.load_manifest(rd)["sessions"]["codex"]["session_id"], "")
                    self.assertEqual(loopctl.load_events(rd), [])

                    # ── #3(a): Supervised Codex watch MUST fail closed if exit_file is missing (even with fresh rollout task_complete)! ──
                    missing_exit25 = rd / loopctl.JOBS_DIR / "codex-missing-exit-25.exit.json"
                    sup_job25 = {
                        "job_id": "codex-missing-exit-25", "harness": "codex", "backend": "wrapper",
                        "mode": "write", "workdir": str(repo), "status": "RUNNING",
                        "session_id": "other-codex-sid-25", "pid": 0, "wrapper_pid": 0,
                        "exit_file": str(missing_exit25), "dispatch_ts": time.time() - 2.0,
                    }
                    tr_sup25 = loopctl._WatchTarget(
                        repo=repo, workdir=repo, harness="codex", sid="other-codex-sid-25",
                        bg_id="", tracked_pid=0, effective_since=time.time() - 2.0,
                        job_meta=sup_job25, settle_sec=0.0, stall_timeout=60,
                        overall_deadline=time.monotonic() + 10.0,
                    )
                    res_sup25 = tr_sup25.poll_once()
                    self.assertIsNotNone(res_sup25)
                    self.assertEqual(res_sup25["reason"], "PROCESS_EXITED_FAILED", f"Supervised job missing exit_file MUST NOT complete via rollout! got={res_sup25}")
                    self.assertEqual((res_sup25.get("diagnostic") or {}).get("reason"), "supervised_wrapper_missing_exit_file")

                    # ── #3(b): `inspect-codex --sync-ledger` MUST NOT emit delivery for PROCESS_EXITED_FAILED job even with fresh rollout! ──
                    with loopctl._manifest_lock(rd):
                        m25b = loopctl.load_manifest(rd)
                        m25b["jobs"].append({
                            "job_id": "codex-failed-25", "harness": "codex", "backend": "wrapper",
                            "mode": "write", "workdir": str(repo), "status": "PROCESS_EXITED_FAILED",
                            "session_id": "other-codex-sid-25", "pid": 0, "exit_file": str(missing_exit25),
                            "dispatch_ts": time.time() - 2.0,
                        })
                        loopctl.save_manifest(rd, m25b)
                    buf_fail25 = io.StringIO()
                    with redirect_stdout(buf_fail25):
                        loopctl.cmd_inspect_codex(
                            loopctl.build_parser().parse_args([
                                "inspect-codex", "--repo", str(repo), "--run-id", rd.name,
                                "--job-id", "codex-failed-25", "--sync-ledger", "--json",
                            ])
                        )
                    fail25_out = json.loads(buf_fail25.getvalue())
                    self.assertEqual(fail25_out["normalized_state"], "PROCESS_EXITED_FAILED")
                    self.assertFalse(fail25_out["synced_to_ledger"])
                    self.assertEqual(loopctl.load_events(rd), [])
                finally:
                    loopctl.find_codex_rollout = orig_fcr25

                # ── #2: Stopping legacy SID-only Claude job MUST NOT stop an active agent explicitly owned by another job! ──
                shared_sid25 = "cc-shared-sid-25"
                with loopctl._manifest_lock(rd):
                    m25_cc = loopctl.load_manifest(rd)
                    m25_cc["jobs"].extend([
                        {"job_id": "cc-old-25", "harness": "claude", "backend": "claude_bg", "mode": "write", "workdir": str(repo), "status": "RUNNING", "bg_id": "", "session_id": shared_sid25},
                        {"job_id": "cc-new-25", "harness": "claude", "backend": "claude_bg", "mode": "write", "workdir": str(repo), "status": "RUNNING", "bg_id": "b2b2b2b2", "session_id": shared_sid25},
                    ])
                    loopctl.save_manifest(rd, m25_cc)
                stop_calls25: list[list[str]] = []
                orig_qcc25 = loopctl.query_claude_agents_checked
                orig_sub25 = loopctl.subprocess.run
                orig_ccbin25 = loopctl.claude_bin
                try:
                    loopctl.claude_bin = lambda: "/usr/bin/fake-claude-r25"
                    loopctl.query_claude_agents_checked = lambda _wd: (
                        True,
                        [{"id": "b2b2b2b2", "sessionId": shared_sid25, "kind": "background", "state": "running", "status": "busy"}],
                        "",
                    )
                    def _fake_stop25(cmd: Any, *a: Any, **kw: Any) -> Any:
                        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("fake-claude-r25"):
                            stop_calls25.append([str(x) for x in cmd])
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                        return orig_sub25(cmd, *a, **kw)
                    loopctl.subprocess.run = _fake_stop25
                    ok_stop_old, err_stop_old = loopctl._request_cancel_and_stop_job(repo, rd, "cc-old-25")
                    self.assertFalse(ok_stop_old, "Stopping old SID-only job MUST refuse to kill agent owned by cc-new-25!")
                    self.assertIn("owned by another job", err_stop_old)
                    self.assertEqual(stop_calls25, [], f"MUST NOT send claude stop to cc-new-25's agent b2b2b2b2! calls={stop_calls25}")
                    m25_cc_after = loopctl.load_manifest(rd)
                    self.assertEqual(next(j for j in m25_cc_after["jobs"] if j["job_id"] == "cc-new-25")["status"], "RUNNING")
                    self.assertEqual(next(j for j in m25_cc_after["jobs"] if j["job_id"] == "cc-old-25")["status"], "RUNNING")
                finally:
                    loopctl.query_claude_agents_checked = orig_qcc25
                    loopctl.subprocess.run = orig_sub25
                    loopctl.claude_bin = orig_ccbin25

                # ── #4: COMPLETED stays monotonic on watch timeout, delivery sync re-checks status, wave STOPPED -> WAVE_PARTIAL_FAILED/1! ──
                with loopctl._manifest_lock(rd):
                    m25_4 = loopctl.load_manifest(rd)
                    m25_4["jobs"].extend([
                        {"job_id": "cmux-done-25", "harness": "claude", "backend": "cmux", "mode": "write", "workdir": str(repo), "status": "COMPLETED", "session_id": "cmux-sid-25", "delivery_commit_full": head_sha},
                        {"job_id": "codex-stop-wave-25", "harness": "codex", "backend": "wrapper", "mode": "write", "wave": "w25", "workdir": str(repo), "status": "STOPPED", "pid": 0, "delivery_commit_full": head_sha},
                    ])
                    loopctl.save_manifest(rd, m25_4)
                # 4(a): timeout update on COMPLETED cmux job preserves COMPLETED!
                upd_cm_to = loopctl._update_job_terminal_state(repo, rd, "cmux-done-25", reason="TIMEOUT", sid="cmux-sid-25", log_path=None, keep_runtime=True)
                self.assertEqual(upd_cm_to["effective_reason"], "COMPLETED")
                self.assertEqual(next(j for j in loopctl.load_manifest(rd)["jobs"] if j["job_id"] == "cmux-done-25")["status"], "COMPLETED")
                # 4(b): _sync_watch_delivery refuses to write delivery when job is STOPPED in manifest!
                synced_st25 = loopctl._sync_watch_delivery(
                    repo, rd, "codex", sid="s25", model="m", log_path=None,
                    last_msg={"timestamp": fresh_iso25, "text": "late delivery after stop"},
                    commits_since_base=[], workdir=repo, job_id="codex-stop-wave-25",
                )
                self.assertFalse(synced_st25, "_sync_watch_delivery MUST refuse to emit delivery for STOPPED job!")
                self.assertFalse(any(e.get("event") in ("delivery", "cc_delivery") for e in loopctl.load_events(rd)))
                # 4(c): wave watch on STOPPED job returns WAVE_PARTIAL_FAILED with rc=1 (NOT TIMEOUT/124)!
                ex_w25 = rd / loopctl.JOBS_DIR / "codex-stop-wave-25.exit.json"
                ex_w25.parent.mkdir(parents=True, exist_ok=True)
                ex_w25.write_text(json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True, "head_commit_full": head_sha}), encoding="utf-8")
                with loopctl._manifest_lock(rd):
                    m25_4b = loopctl.load_manifest(rd)
                    for jj in m25_4b["jobs"]:
                        if jj.get("job_id") == "codex-stop-wave-25":
                            jj["exit_file"] = str(ex_w25)
                    loopctl.save_manifest(rd, m25_4b)
                buf_w25 = io.StringIO()
                with redirect_stdout(buf_w25):
                    rc_w25 = loopctl.cmd_watch(
                        loopctl.build_parser().parse_args([
                            "watch", "--repo", str(repo), "--run-id", rd.name,
                            "--wave", "w25", "--timeout", "3", "--settle-seconds", "0", "--json",
                        ])
                    )
                self.assertEqual(rc_w25, 1, f"Wave watch with STOPPED job MUST return rc=1 (WAVE_PARTIAL_FAILED), NOT 124 (TIMEOUT)!")
                w25_out = json.loads(buf_w25.getvalue())
                self.assertEqual(w25_out["reason"], "WAVE_PARTIAL_FAILED")
                self.assertEqual(w25_out["failed_count"], 1)
                self.assertEqual(w25_out["jobs"][0]["reason"], "STOPPED")

                # ── #5: `snippet --update` writes atomically so partial-write ENOSPC preserves AGENTS.md byte-for-byte! ──
                ag25 = root / "AGENTS-r25.md"
                orig_ag25_text = (
                    "# Production Policy\n\n"
                    "- **核心审批规则**：任何生产变更必须双人复核并保留回滚演练记录。\n"
                    "- **财务边界规则**：严禁绕过对账流水直接修改账本余额。\n\n"
                    f"{loopctl.AGENTS_SNIPPET_START}\n"
                    "## 旧版片段\n"
                    "OLD_SNIPPET_BODY_R25\n"
                    f"{loopctl.AGENTS_SNIPPET_END}\n"
                    + ("# Padding comment line for realistic file size\n" * 12)
                )
                ag25.write_text(orig_ag25_text, encoding="utf-8")
                orig_fdopen = loopctl.os.fdopen
                class _PartialEnospcFile:
                    def __init__(self, inner: Any) -> None:
                        self._inner = inner
                    def __enter__(self) -> Any:
                        self._inner.__enter__()
                        return self
                    def __exit__(self, *a: Any) -> Any:
                        return self._inner.__exit__(*a)
                    def write(self, data: bytes | str) -> int:
                        self._inner.write(data[:30])
                        self._inner.flush()
                        raise OSError(errno.ENOSPC, "No space left on device")
                    def flush(self) -> None:
                        self._inner.flush()
                    def fileno(self) -> int:
                        return self._inner.fileno()
                def _inject_partial_enospc(fd: int, mode: str = "r", *a: Any, **kw: Any) -> Any:
                    if "w" in mode:
                        return _PartialEnospcFile(orig_fdopen(fd, mode, *a, **kw))
                    return orig_fdopen(fd, mode, *a, **kw)
                loopctl.os.fdopen = _inject_partial_enospc  # type: ignore[assignment]
                try:
                    with self.assertRaises(OSError):
                        loopctl.cmd_snippet(loopctl.argparse.Namespace(append=str(ag25), update=True, json=True))
                finally:
                    loopctl.os.fdopen = orig_fdopen  # type: ignore[assignment]
                self.assertEqual(
                    ag25.read_text(encoding="utf-8"),
                    orig_ag25_text,
                    "Original AGENTS.md MUST remain 100% intact after partial-write ENOSPC during snippet --update!",
                )
                self.assertEqual(
                    [p for p in ag25.parent.iterdir() if p.name.startswith(f".{ag25.name}.") and p.name.endswith(".tmp")],
                    [],
                    "Failed temp file MUST be cleaned up on ENOSPC!",
                )
            finally:
                if old_rt is None:
                    os.environ.pop("HARNESS_LOOP_RUNTIME_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_RUNTIME_DIR"] = old_rt
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr
                if old_priv is None:
                    os.environ.pop("HARNESS_LOOP_PRIVATE_TMP_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_PRIVATE_TMP_DIR"] = old_priv
                if old_cmux is None:
                    os.environ.pop("CMUX_SURFACE_ID", None)
                else:
                    os.environ["CMUX_SURFACE_ID"] = old_cmux

    def test_r25_r26_all_8_invariants_and_audit_provenance(self) -> None:
        """R25/R26 regression: default inspect-codex bleed, supervised COMPLETED missing exit_file & sync delegate race,
        completed cmux job upper-bound pinning, cross-run Claude bg_id exclusion + tmux stop --all ordering,
        failover monotonic terminal guards, snippet CAS + O_EXCL + mode-at-create, audit_commits GUI classification & commit-graph ancestry."""
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo-r26"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(root / "writers")
            init_env26 = dict(os.environ, HARNESS_LOOP_NO_TMUX="1", HARNESS_LOOP_WRITERS_DIR=str(root / "writers"))
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r26-a", "--slug", "r26-a", "--json"],
                    env=init_env26, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r26-a"
                m = loopctl.load_manifest(rd)

                # ── #1: Default `inspect-codex` (omitting --job-id) MUST NOT inherit manifest.sessions.codex.session_id into an unbound latest_job ──
                old_roll = root / "old-codex-rollout.jsonl"
                ts_now = loopctl.now_iso()
                old_roll.write_text(
                    json.dumps({"type": "session_meta", "timestamp": ts_now, "payload": {"id": "sid-old-r26", "cwd": str(repo.resolve())}}) + "\n"
                    + json.dumps({"type": "event_msg", "timestamp": ts_now, "payload": {"type": "task_complete", "last_agent_message": "OLD SESSION REPLY"}}) + "\n",
                    encoding="utf-8",
                )
                m["sessions"]["codex"]["session_id"] = "sid-old-r26"
                m["jobs"] = [
                    {
                        "job_id": "codex-new-unbound-r26",
                        "harness": "codex",
                        "backend": "wrapper",
                        "mode": "write",
                        "workdir": str(repo.resolve()),
                        "session_id": "",
                        "pid": 0,
                        "status": "RUNNING",
                        "dispatch_ts": time.time() - 1.0,
                    }
                ]
                loopctl.save_manifest(rd, m)
                orig_find_cx = loopctl.find_codex_rollout
                loopctl.find_codex_rollout = lambda wd, sid=None: old_roll if sid == "sid-old-r26" else None
                buf1 = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf1):
                        rc1 = loopctl.cmd_inspect_codex(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=rd.name, job_id="", session_id="", workdir="",
                                tail_turns=3, sync_ledger=True,
                            )
                        )
                    self.assertEqual(rc1, 0)
                    out1 = json.loads(buf1.getvalue())
                    self.assertEqual(out1["session_id"], "", "Unbound latest_job MUST NOT inherit manifest.sessions.codex.session_id!")
                    self.assertFalse(out1["synced_to_ledger"])
                    self.assertNotEqual(out1["normalized_state"], "IDLE_COMPLETED")
                finally:
                    loopctl.find_codex_rollout = orig_find_cx

                # ── #2: Supervised COMPLETED job with missing exit_file MUST NOT sync via inspect-codex / _sync_watch_delivery / watch ──
                missing_ex = rd / "jobs" / "missing-sup.exit.json"
                sup_roll = root / "sup-codex-rollout.jsonl"
                sup_roll.write_text(
                    json.dumps({"type": "session_meta", "timestamp": ts_now, "payload": {"id": "sid-sup-r26", "cwd": str(repo.resolve())}}) + "\n"
                    + json.dumps({"type": "event_msg", "timestamp": ts_now, "payload": {"type": "task_complete", "last_agent_message": "UNVERIFIED SUPERVISED"}}) + "\n",
                    encoding="utf-8",
                )
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {
                        "job_id": "codex-sup-noexit-r26",
                        "harness": "codex",
                        "backend": "wrapper",
                        "mode": "write",
                        "workdir": str(repo.resolve()),
                        "session_id": "sid-sup-r26",
                        "exit_file": str(missing_ex),
                        "pid": 0,
                        "status": "COMPLETED",
                        "dispatch_ts": time.time() - 5.0,
                    }
                ]
                loopctl.save_manifest(rd, m)
                loopctl.find_codex_rollout = lambda wd, sid=None: sup_roll if sid == "sid-sup-r26" else None
                buf2 = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf2):
                        loopctl.cmd_inspect_codex(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=rd.name, job_id="codex-sup-noexit-r26", session_id="", workdir="",
                                tail_turns=3, sync_ledger=True,
                            )
                        )
                    out2 = json.loads(buf2.getvalue())
                    self.assertEqual(out2["normalized_state"], "BLOCKED_OR_FAILED")
                    self.assertFalse(out2["synced_to_ledger"])
                    synced_w2 = loopctl._sync_watch_delivery(
                        repo, rd, "codex", sid="sid-sup-r26", model="", log_path=sup_roll,
                        last_msg={"role": "codex", "timestamp": ts_now, "text": "UNVERIFIED SUPERVISED"},
                        commits_since_base=[], workdir=repo, job_id="codex-sup-noexit-r26",
                    )
                    self.assertFalse(synced_w2, "_sync_watch_delivery MUST refuse supervised COMPLETED job with missing exit_file!")
                    buf2w = io.StringIO()
                    with contextlib.redirect_stdout(buf2w):
                        rc2w = loopctl.cmd_watch(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=rd.name, job_id="codex-sup-noexit-r26", jobs="", wave="",
                                all_active=False, harness="", workdir="", session_id="", pid=0, since_epoch=0,
                                interval=0.2, settle_seconds=0.0, stall_timeout=10, timeout=5,
                                sync_ledger=True, auto_failover=False, json=True,
                            )
                        )
                    self.assertEqual(rc2w, 1, "watch on supervised COMPLETED job with missing exit_file MUST exit non-zero!")
                    self.assertEqual(json.loads(buf2w.getvalue())["reason"], "BLOCKED_OR_FAILED")
                finally:
                    loopctl.find_codex_rollout = orig_find_cx

                # ── #3: Completed cmux job A pinned upper bound NEVER leaks subsequent job B reply into job A ──
                shared_cc = root / "shared-cmux-r26.jsonl"
                t_a_disp = time.time() - 20.0
                t_a_rep = loopctl.datetime.fromtimestamp(t_a_disp + 2.0, tz=loopctl.timezone.utc).isoformat()
                t_b_disp = t_a_disp + 10.0
                t_b_rep = loopctl.datetime.fromtimestamp(t_b_disp + 2.0, tz=loopctl.timezone.utc).isoformat()
                line_a = json.dumps({
                    "type": "assistant", "timestamp": t_a_rep,
                    "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "JOB_A_OWN_REPLY"}]},
                }) + "\n"
                shared_cc.write_text(line_a, encoding="utf-8")
                offset_after_a = shared_cc.stat().st_size
                line_b = json.dumps({
                    "type": "assistant", "timestamp": t_b_rep,
                    "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "JOB_B_LATER_REPLY"}]},
                }) + "\n"
                shared_cc.write_text(line_a + line_b, encoding="utf-8")
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {
                        "job_id": "cc-cmux-A-r26",
                        "harness": "claude",
                        "backend": "cmux",
                        "mode": "write",
                        "workdir": str(repo.resolve()),
                        "session_id": "sid-cmux-shared-r26",
                        "status": "COMPLETED",
                        "dispatch_ts": t_a_disp,
                        "completed_log_path": str(shared_cc),
                        "completed_log_offset": offset_after_a,
                        "completed_reply_ts": t_a_rep,
                        "delivery_synced": True,
                    },
                    {
                        "job_id": "cc-cmux-B-r26",
                        "harness": "claude",
                        "backend": "cmux",
                        "mode": "write",
                        "workdir": str(repo.resolve()),
                        "session_id": "sid-cmux-shared-r26",
                        "status": "COMPLETED",
                        "dispatch_ts": t_b_disp,
                        "baseline_log_path": str(shared_cc),
                        "baseline_log_offset": offset_after_a,
                    },
                ]
                loopctl.save_manifest(rd, m)
                orig_q_cc = loopctl.query_claude_agents
                orig_f_cc = loopctl.find_cc_jsonl
                loopctl.query_claude_agents = lambda wd=None: [{"sessionId": "sid-cmux-shared-r26", "kind": "interactive", "status": "idle", "state": "idle"}]
                loopctl.find_cc_jsonl = lambda wd, sid=None: shared_cc if sid == "sid-cmux-shared-r26" else None
                buf3_ic = io.StringIO()
                buf3_w = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf3_ic):
                        loopctl.cmd_inspect_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=rd.name, job_id="cc-cmux-A-r26", session_id="", workdir="",
                                tail_turns=3, sync_ledger=True,
                            )
                        )
                    out3_ic = json.loads(buf3_ic.getvalue())
                    self.assertFalse(out3_ic["synced_to_ledger"], "Already-synced completed job A MUST NOT re-sync!")
                    self.assertEqual((out3_ic.get("jsonl") or {}).get("last_assistant_message", {}).get("text"), "JOB_A_OWN_REPLY")
                    with contextlib.redirect_stdout(buf3_w):
                        rc3w = loopctl.cmd_watch(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=rd.name, job_id="cc-cmux-A-r26", jobs="", wave="",
                                all_active=False, harness="", workdir="", session_id="", pid=0, since_epoch=0,
                                interval=0.2, settle_seconds=0.0, stall_timeout=10, timeout=5,
                                sync_ledger=True, auto_failover=False, json=True,
                            )
                        )
                    self.assertEqual(rc3w, 0)
                    out3_w = json.loads(buf3_w.getvalue())
                    self.assertFalse(out3_w["synced_to_ledger"])
                    self.assertEqual((out3_w.get("last_assistant_message") or {}).get("text"), "JOB_A_OWN_REPLY")
                finally:
                    loopctl.query_claude_agents = orig_q_cc
                    loopctl.find_cc_jsonl = orig_f_cc

                # ── #4: Cross-run Claude bg_id exclusion + `tmux stop --all` stops verified bg_id job BEFORE legacy SID-only job ──
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r26-b", "--slug", "r26-b", "--json"],
                    env=init_env26, check=True, stdout=subprocess.DEVNULL,
                )
                rd_b = repo / ".agent-loop" / "r26-b"
                mb = loopctl.load_manifest(rd_b)
                mb["jobs"] = [
                    {
                        "job_id": "cc-runB-owned",
                        "harness": "claude",
                        "backend": "claude_bg",
                        "mode": "write",
                        "workdir": str(repo.resolve()),
                        "session_id": "sid-shared-crossrun",
                        "bg_id": "bg-owned-by-runB",
                        "status": "RUNNING",
                    }
                ]
                loopctl.save_manifest(rd_b, mb)
                other_ids = loopctl._collect_other_job_claude_bg_ids(
                    loopctl.load_manifest(rd), exclude_job_id="cc-runA-legacy", repo=repo, workdir=repo
                )
                self.assertIn("bg-owned-by-runB", other_ids, "Cross-run sibling manifest bg_id MUST be excluded!")

                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "cc-legacy-first", "harness": "claude", "backend": "claude_bg", "mode": "write",
                     "workdir": str(repo.resolve()), "session_id": "sid-ord-r26", "status": "RUNNING"},
                    {"job_id": "cc-verified-second", "harness": "claude", "backend": "claude_bg", "mode": "write",
                     "workdir": str(repo.resolve()), "session_id": "sid-ord-r26", "bg_id": "bg-ver-ord", "status": "RUNNING"},
                ]
                loopctl.save_manifest(rd, m)
                stop_order: list[str] = []
                orig_req_stop = loopctl._request_cancel_and_stop_job
                loopctl._request_cancel_and_stop_job = lambda r, rdir, jid, **kw: (stop_order.append(jid) or True, "")
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        loopctl.cmd_tmux_stop(
                            loopctl.argparse.Namespace(repo=str(repo), run_id=rd.name, job_id="", all=True, json=True)
                        )
                    self.assertEqual(stop_order, ["cc-verified-second", "cc-legacy-first"],
                                     "tmux stop --all MUST stop verified bg_id job BEFORE legacy SID-only job!")
                finally:
                    loopctl._request_cancel_and_stop_job = orig_req_stop

                # ── #5: Monotonic terminal state guards across failover & watch parent reconciliation ──
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "fo-completed-r26", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo.resolve()), "status": "COMPLETED", "failover_state": "IN_PROGRESS", "failover_pid": 99999999},
                    {"job_id": "fo-child-r26", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo.resolve()), "status": "RUNNING", "failover_from": "fo-completed-r26",
                     "delivery_commit_full": loopctl.git_head_full(repo)},
                ]
                loopctl.save_manifest(rd, m)
                fo_term = loopctl._execute_failover(
                    repo=repo, run_dir=rd, manifest=m, old_job=m["jobs"][0],
                    harness="codex", workdir=repo, session_id="", to_provider_spec="", reason="should block",
                )
                self.assertFalse(fo_term["ok"])
                self.assertEqual(fo_term["reason"], "job_already_terminal")
                loopctl._update_job_terminal_state(
                    repo, rd, "fo-child-r26", reason="COMPLETED", sid="", log_path=None, exit_code=0,
                )
                parent_after = loopctl._find_job_in_manifest(loopctl.load_manifest(rd), "fo-completed-r26")
                self.assertEqual(parent_after["status"], "COMPLETED",
                                 "Watch parent reconciliation MUST NEVER overwrite COMPLETED to FAILOVER_SWITCHED!")

                # ── #6 + Suggestion #2: `_atomic_write_text` CAS + O_EXCL + mode-at-create (`0o600`) ──
                sec_file = root / "secret-agents.md"
                sec_file.write_text("# AGENTS.md\n\nOriginal\n", encoding="utf-8")
                os.chmod(sec_file, 0o600)
                st_before = os.stat(str(sec_file))
                bytes_before = sec_file.read_bytes()
                sec_file.write_text("# AGENTS.md\n\nConcurrent User Edit\n", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    loopctl._atomic_write_text(
                        sec_file, "# AGENTS.md\n\nStale Write\n", sync=True,
                        expected_stat=st_before, expected_bytes=bytes_before,
                    )
                self.assertIn("Concurrent User Edit", sec_file.read_text(encoding="utf-8"))
                os.chmod(sec_file, 0o600)
                st_ok = os.stat(str(sec_file))
                bytes_ok = sec_file.read_bytes()
                loopctl._atomic_write_text(
                    sec_file, "# AGENTS.md\n\nClean Update\n", sync=True,
                    expected_stat=st_ok, expected_bytes=bytes_ok,
                )
                self.assertEqual(os.stat(str(sec_file)).st_mode & 0o777, 0o600)
                with self.assertRaises(FileExistsError):
                    loopctl._atomic_write_text(sec_file, "CLOBBER", sync=True, exclusive=True)
                self.assertIn("Clean Update", sec_file.read_text(encoding="utf-8"))

                # ── #7 & #8: `audit_commits.py` rejects `smoke-cli.json` as GUI gate AND rejects same-second pre-code committed report via ancestry ──
                aud_repo = root / "audit-r26"
                aud_repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=aud_repo, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=aud_repo, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=aud_repo, check=True)
                (aud_repo / "README.md").write_text("# demo\n", encoding="utf-8")
                subprocess.run(["git", "add", "README.md"], cwd=aud_repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=aud_repo, check=True)
                base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=aud_repo, text=True).strip()

                fixed_ts = "1733730000 +0000"
                env_ts = dict(os.environ, GIT_AUTHOR_DATE=fixed_ts, GIT_COMMITTER_DATE=fixed_ts)
                (aud_repo / "backend").mkdir()
                (aud_repo / "backend" / "api.py").write_text("v = 1\n", encoding="utf-8")
                (aud_repo / "e2e" / "reports").mkdir(parents=True)
                (aud_repo / "e2e" / "reports" / "smoke-cli.json").write_text(
                    json.dumps({"passed": 5, "failed": 0}), encoding="utf-8"
                )
                subprocess.run(["git", "add", "."], cwd=aud_repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: backend api + cli smoke"], cwd=aud_repo, env=env_ts, check=True)
                (aud_repo / "backend" / "api.py").write_text("v = 2\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud_repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "fix: backend same-second tweak"], cwd=aud_repo, env=env_ts, check=True)
                p_aud8 = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud_repo), "--base", base_sha, "--stage", "cui", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_aud8.returncode, 1, "Same-second later backend commit MUST stale earlier report via ancestry!")
                d_aud8 = json.loads(p_aud8.stdout)
                rep8 = next(c for c in d_aud8["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(
                    any("report_commit_predates_code_commit" in str(s.get("reason") or "") for s in rep8["stale_reports"]),
                    f"Expected ancestry stale reason, got: {rep8}",
                )
                (aud_repo / "e2e" / "reports" / "smoke-cli.json").write_text(
                    json.dumps({"passed": 6, "failed": 0}), encoding="utf-8"
                )
                (aud_repo / "frontend" / "src").mkdir(parents=True)
                (aud_repo / "frontend" / "src" / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud_repo, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: frontend app"], cwd=aud_repo, env=env_ts, check=True)
                p_aud7 = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud_repo), "--base", base_sha, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_aud7.returncode, 1, "smoke-cli.json MUST NOT satisfy frontend GUI acceptance gate!")
                d_aud7 = json.loads(p_aud7.stdout)
                rep7 = next(c for c in d_aud7["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(rep7["missing_frontend_report"])
            finally:
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr

    def test_r26_r27_all_10_invariants(self) -> None:
        """R26/R27 real-behavior regression covering all 10 BLOCKING invariants."""
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo-r27"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(root / "writers")
            init_env = dict(os.environ, HARNESS_LOOP_NO_TMUX="1", HARNESS_LOOP_WRITERS_DIR=str(root / "writers"))
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r27-main", "--slug", "r27-main", "--json"],
                    env=init_env, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r27-main"

                # ── #1: inspect-cc omitting --job-id binds STOPPED supervised job; inspect-codex matches unbound stdout SID & rejects mismatched --workdir ──
                cc_log = root / "cc-stopped-r27.jsonl"
                ts_now = loopctl.now_iso()
                cc_log.write_text(
                    json.dumps({"type": "assistant", "timestamp": ts_now, "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "STOPPED_CC_REPLY"}]}}) + "\n",
                    encoding="utf-8",
                )
                cx_stdout = rd / "jobs" / "cx-unbound-r27.jsonl"
                cx_stdout.parent.mkdir(parents=True, exist_ok=True)
                cx_stdout.write_text(
                    json.dumps({"type": "thread.started", "thread_id": "sid-cx-only-stdout-r27"}) + "\n",
                    encoding="utf-8",
                )
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "cc-sup-stop-r27", "harness": "claude", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "session_id": "sid-cc-stop-r27", "exit_file": str(rd / "jobs" / "missing-cc.exit.json"),
                     "stdout_jsonl": str(cc_log), "status": "STOPPED", "dispatch_ts": time.time() - 5.0},
                    {"job_id": "cx-unbound-stop-r27", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "session_id": "", "stdout_jsonl": str(cx_stdout),
                     "status": "STOPPED", "dispatch_ts": time.time() - 5.0},
                ]
                loopctl.save_manifest(rd, m)
                orig_q_cc = loopctl.query_claude_agents
                orig_f_cc = loopctl.find_cc_jsonl
                loopctl.query_claude_agents = lambda wd=None: []
                loopctl.find_cc_jsonl = lambda wd, sid=None: cc_log
                buf1 = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf1):
                        loopctl.cmd_inspect_cc(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=rd.name, job_id="", session_id="", workdir="",
                                tail_turns=3, sync_ledger=True,
                            )
                        )
                    out1 = json.loads(buf1.getvalue())
                    self.assertEqual(out1["normalized_state"], "STOPPED")
                    self.assertFalse(out1["synced_to_ledger"], "Omitting --job-id MUST NOT bypass STOPPED supervised Claude job!")
                finally:
                    loopctl.query_claude_agents = orig_q_cc
                    loopctl.find_cc_jsonl = orig_f_cc

                matched_unbound = loopctl._find_matching_manifest_job(
                    loopctl.load_manifest(rd), harness="codex", sid="sid-cx-only-stdout-r27"
                )
                self.assertIsNotNone(matched_unbound)
                self.assertEqual(matched_unbound["job_id"], "cx-unbound-stop-r27")

                other_wt = root / "other-wt-r27"
                other_wt.mkdir()
                with self.assertRaises(ValueError):
                    loopctl.cmd_inspect_codex(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=rd.name, job_id="", session_id="", workdir=str(other_wt),
                            tail_turns=3, sync_ledger=False,
                        )
                    )

                # ── #2: `_record_job_in_manifest` preserves existing `delivery_synced` & completion bounds ──
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "sync-dedup-r27", "harness": "codex", "mode": "write", "workdir": str(repo),
                     "status": "RUNNING", "delivery_synced": True, "completed_reply_ts": ts_now, "completed_log_offset": 123}
                ]
                loopctl.save_manifest(rd, m)
                m_merged = loopctl._record_job_in_manifest(
                    repo, rd,
                    {"job_id": "sync-dedup-r27", "harness": "codex", "mode": "write", "workdir": str(repo), "status": "COMPLETED"},
                    harness="codex",
                )
                j_merged = loopctl._find_job_in_manifest(m_merged, "sync-dedup-r27")
                self.assertTrue(j_merged.get("delivery_synced"), "Merge MUST preserve existing delivery_synced!")
                self.assertEqual(j_merged.get("completed_log_offset"), 123)

                # ── #3: whole-second finished_at covers same-second fractional reply + stale watcher re-extracts pinned Job A reply ──
                shared_r27 = root / "shared-r27.jsonl"
                t_base = int(time.time()) - 30
                fin_whole = loopctl.datetime.fromtimestamp(t_base + 5, tz=loopctl.timezone.utc).replace(microsecond=0).isoformat()
                rep_a_frac = loopctl.datetime.fromtimestamp(t_base + 5.85, tz=loopctl.timezone.utc).isoformat()
                rep_b_later = loopctl.datetime.fromtimestamp(t_base + 15.2, tz=loopctl.timezone.utc).isoformat()
                la = json.dumps({"type": "assistant", "timestamp": rep_a_frac, "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "PINNED_A_FRAC"}]}}) + "\n"
                shared_r27.write_text(la, encoding="utf-8")
                off_a = shared_r27.stat().st_size
                lb = json.dumps({"type": "assistant", "timestamp": rep_b_later, "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "STALE_WATCHER_B"}]}}) + "\n"
                shared_r27.write_text(la + lb, encoding="utf-8")
                job_a_whole = {
                    "job_id": "cc-a-r27", "harness": "claude", "backend": "cmux", "mode": "write", "workdir": str(repo),
                    "session_id": "sid-shared-r27", "status": "COMPLETED", "dispatch_ts": float(t_base),
                    "finished_at": fin_whole, "completed_log_path": str(shared_r27), "completed_log_offset": off_a,
                }
                _, u_incl_w, _ = loopctl._job_log_upper_bounds({"jobs": [job_a_whole]}, job_a_whole, shared_r27)
                self.assertGreaterEqual(u_incl_w, loopctl.parse_iso_epoch(rep_a_frac), "Whole-second finished_at MUST NOT truncate same-second .85s reply!")
                res_stale = {"reason": "COMPLETED", "exit_code": 0, "sid": "sid-shared-r27", "log_path": shared_r27,
                             "last_msg": {"role": "claude", "timestamp": rep_b_later, "text": "STALE_WATCHER_B"}, "diagnostic": None}
                res_fixed = loopctl._apply_authoritative_watch_terminal(
                    res_stale, {"finalized": True, "effective_reason": "COMPLETED", "already_terminal_job": job_a_whole},
                    repo=repo, manifest={"jobs": [job_a_whole]},
                )
                self.assertEqual((res_fixed.get("last_msg") or {}).get("text"), "PINNED_A_FRAC",
                                 "Stale watcher MUST converge to authoritative Job A pinned reply, NEVER Job B!")

                # ── #4: Completed AGY stdout job watched with --no-sync-ledger CAN later be synced via --sync-ledger (stable timestamp!) ──
                agy_jl = rd / "jobs" / "agy-r27.jsonl"
                agy_ex = rd / "jobs" / "agy-r27.exit.json"
                agy_jl.write_text(json.dumps({"type": "result", "result": "AGY_STABLE_DELIVERY"}) + "\n", encoding="utf-8")
                agy_ex.write_text(
                    json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True,
                                "head_commit_full": loopctl.git_head_full(repo), "finished_at": fin_whole}),
                    encoding="utf-8",
                )
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "agy-r27", "harness": "agy", "backend": "wrapper", "mode": "write", "workdir": str(repo),
                     "stdout_jsonl": str(agy_jl), "exit_file": str(agy_ex), "pid": 0, "status": "RUNNING", "dispatch_ts": float(t_base)}
                ]
                loopctl.save_manifest(rd, m)
                with contextlib.redirect_stdout(io.StringIO()):
                    rc4a = loopctl.cmd_watch(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=rd.name, job_id="agy-r27", jobs="", wave="", all_active=False,
                            harness="", workdir="", session_id="", pid=0, since_epoch=0, interval=0.2,
                            settle_seconds=0.0, stall_timeout=10, timeout=5, sync_ledger=False, auto_failover=False, json=True,
                        )
                    )
                self.assertEqual(rc4a, 0)
                buf4b = io.StringIO()
                with contextlib.redirect_stdout(buf4b):
                    rc4b = loopctl.cmd_watch(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=rd.name, job_id="agy-r27", jobs="", wave="", all_active=False,
                            harness="", workdir="", session_id="", pid=0, since_epoch=0, interval=0.2,
                            settle_seconds=0.0, stall_timeout=10, timeout=5, sync_ledger=True, auto_failover=False, json=True,
                        )
                    )
                self.assertEqual(rc4b, 0)
                self.assertTrue(json.loads(buf4b.getvalue())["synced_to_ledger"],
                                "Re-watching completed AGY job with --sync-ledger MUST sync delivery using stable timestamp!")

                # ── #5: Nested manifest bg_id exclusion + legacy SID-only stop fails closed when sibling Claude job is STARTING ──
                nested_dir = repo / ".agent-loop" / "nested" / "subrun-r27"
                nested_dir.mkdir(parents=True)
                (nested_dir / "manifest.json").write_text(
                    json.dumps({"run_id": "subrun-r27", "jobs": [
                        {"job_id": "cc-nested-bg", "harness": "claude", "backend": "claude_bg", "workdir": str(repo),
                         "bg_id": "bg-nested-r27", "status": "RUNNING"},
                        {"job_id": "cc-nested-starting", "harness": "claude", "backend": "claude_bg", "workdir": str(repo),
                         "bg_id": "", "status": "STARTING"},
                    ]}),
                    encoding="utf-8",
                )
                bg_set5, unver5 = loopctl._collect_other_claude_ownership_state(
                    loopctl.load_manifest(rd), exclude_job_id="cc-old-legacy", repo=repo, workdir=repo
                )
                self.assertIn("bg-nested-r27", bg_set5, "Nested run manifest bg_id MUST be excluded!")
                self.assertIn("cc-nested-starting", unver5, "Starting sibling Claude job MUST be reported!")
                orig_qc_chk = loopctl.query_claude_agents_checked
                loopctl.query_claude_agents_checked = lambda wd=None: (True, [{"id": "bg-ambig-new", "sessionId": "sid-leg-5", "kind": "background", "status": "busy", "state": "running"}], "")
                try:
                    ok5, _, err5 = loopctl._stop_job_worker_checked(
                        {"job_id": "cc-old-legacy", "harness": "claude", "backend": "claude_bg", "session_id": "sid-leg-5"},
                        "claude", repo, "sid-leg-5",
                        owned_other_bg_ids=bg_set5, other_unverified_claude_jobs=unver5,
                    )
                    self.assertFalse(ok5, "Legacy SID-only stop MUST fail closed while sibling Claude job is STARTING!")
                    self.assertIn("starting/unverified", err5)
                finally:
                    loopctl.query_claude_agents_checked = orig_qc_chk

                # ── #6: `tmux stop --all` NEVER calls `kill-session` or `kill-window`, ONLY `kill-pane` ──
                tmux_cmds6: list[list[str]] = []
                orig_tb6 = loopctl.tmux_bin
                orig_tr6 = loopctl._tmux_run
                orig_se6 = loopctl._tmux_session_exists
                m = loopctl.load_manifest(rd)
                m["jobs"] = [{"job_id": "job-x", "harness": "codex", "backend": "wrapper", "status": "STOPPED", "pid": 0}]
                loopctl.save_manifest(rd, m)
                try:
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    loopctl._tmux_session_exists = lambda s: True
                    w1_cmd = f"python3 -B {LOOPCTL_PATH} _run-job --spec {rd / 'jobs' / 'job-x.spec.json'}"
                    dash_cmd = f"python3 -B {LOOPCTL_PATH} _dashboard --repo {repo} --run-id {rd.name}"
                    def _fake_tr6(argv: list[str], **_kw: Any) -> tuple[int, str, str]:
                        tmux_cmds6.append(list(argv))
                        if argv and argv[0] == "list-windows":
                            return 0, f"0|@10|dashboard|%10|111|0|{rd.name}|||{dash_cmd}\n1|@11|worker-1|%11|222|0|{rd.name}|job-x|tok-x|{w1_cmd}", ""
                        if argv and argv[0] == "list-panes":
                            if "@10" in argv:
                                return 0, f"%10|@10|dashboard|{rd.name}|||{dash_cmd}", ""
                            return 0, f"%11|@11|worker-1|{rd.name}|job-x|tok-x|{w1_cmd}", ""
                        return 0, "", ""
                    loopctl._tmux_run = _fake_tr6
                    with contextlib.redirect_stdout(io.StringIO()):
                        loopctl.cmd_tmux_stop(loopctl.argparse.Namespace(repo=str(repo), run_id=rd.name, job_id="", all=True, json=True))
                finally:
                    loopctl.tmux_bin = orig_tb6
                    loopctl._tmux_run = orig_tr6
                    loopctl._tmux_session_exists = orig_se6
                self.assertFalse(any(c and c[0] in ("kill-session", "kill-window") for c in tmux_cmds6),
                                 f"tmux stop --all MUST NEVER call kill-session or kill-window! calls={tmux_cmds6}")
                self.assertIn(["kill-pane", "-t", "%11"], tmux_cmds6)

                # ── #7: `_reserve_dispatch_slot` blocks replacement spawn when failover parent became STOPPED ──
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "fo-par-r27", "harness": "codex", "mode": "write", "workdir": str(repo),
                     "status": "STOPPED", "failover_token": "tok-par-r27"}
                ]
                loopctl.save_manifest(rd, m)
                ok_res7, _, _, err_res7 = loopctl._reserve_dispatch_slot(
                    repo, rd, job_id="fo-rep-r27", harness="codex", workdir=repo, branch="main",
                    spawn_token="sp7", from_role="agy", is_rework=False, force=False,
                    failover_from="fo-par-r27", failover_parent_token=("fo-par-r27", "tok-par-r27"),
                )
                self.assertFalse(ok_res7)
                self.assertEqual(err_res7.get("reason"), "failover_parent_already_terminal")

                # ── #8: `_atomic_write_text` CAS detects concurrent `chmod 0600` (same inode/size/mtime/bytes!) ──
                f_mode8 = root / "chmod-cas.md"
                f_mode8.write_text("# AGENTS.md\n", encoding="utf-8")
                os.chmod(f_mode8, 0o644)
                st_m8 = os.stat(str(f_mode8))
                b_m8 = f_mode8.read_bytes()
                os.chmod(f_mode8, 0o600)
                with self.assertRaises(RuntimeError):
                    loopctl._atomic_write_text(f_mode8, "# AGENTS.md\n\nAppended\n", sync=True, expected_stat=st_m8, expected_bytes=b_m8)
                self.assertEqual(os.stat(str(f_mode8)).st_mode & 0o777, 0o600, "Concurrent chmod 0600 MUST NOT be reverted to 0644!")

                # ── #9 & #10: `audit_commits.py` CLI-over-GUI precedence AND merge restoring older PASS over later FAIL ──
                aud27 = root / "audit-r27"
                aud27.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=aud27, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=aud27, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=aud27, check=True)
                (aud27 / "README.md").write_text("# r27\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=aud27, check=True)
                base27 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=aud27, text=True).strip()

                (aud27 / "backend").mkdir()
                (aud27 / "backend" / "srv.py").write_text("ok = True\n", encoding="utf-8")
                (aud27 / "frontend" / "src").mkdir(parents=True)
                (aud27 / "frontend" / "src" / "App.tsx").write_text("export const App = () => 1;\n", encoding="utf-8")
                (aud27 / "e2e" / "reports").mkdir(parents=True)
                # #9: smoke-cli.json claiming stage="gui" AND frontend-unit with suite="unit" failed=1
                (aud27 / "e2e" / "reports" / "smoke-cli.json").write_text(
                    json.dumps({"stage": "gui", "passed": 5, "failed": 0}), encoding="utf-8"
                )
                (aud27 / "e2e" / "reports" / "acceptance-report.json").write_text(
                    json.dumps({"stage": "frontend", "suite": "unit", "passed": 3, "failed": 1}), encoding="utf-8"
                )
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: code + deceptive reports"], cwd=aud27, check=True)
                p9_cui = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud27), "--base", base27, "--stage", "cui", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p9_cui.returncode, 1, "unit report with failed=1 MUST NOT be skipped in --stage cui!")
                # Fix unit report and verify smoke-cli.json with stage="gui" still CANNOT satisfy full GUI gate
                (aud27 / "e2e" / "reports" / "acceptance-report.json").write_text(
                    json.dumps({"stage": "frontend", "suite": "unit", "passed": 4, "failed": 0}), encoding="utf-8"
                )
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "fix: unit pass"], cwd=aud27, check=True)
                p9_full = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud27), "--base", base27, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p9_full.returncode, 1)
                rep9 = next(c for c in json.loads(p9_full.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(rep9["missing_frontend_report"], "smoke-cli.json(stage=gui) & suite=unit MUST NOT satisfy GUI gate!")

                # #10: Commit valid GUI PASS, branch off, commit GUI FAIL on main, then merge restoring old PASS blob!
                pass_blob = json.dumps({"stage": "gui", "passed": 10, "failed": 0})
                fail_blob = json.dumps({"stage": "gui", "passed": 9, "failed": 1})
                (aud27 / "e2e" / "reports" / "visual-acceptance.json").write_text(pass_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "test: gui pass"], cwd=aud27, check=True)
                subprocess.run(["git", "checkout", "-q", "-b", "side-pass"], cwd=aud27, check=True)
                (aud27 / "notes.txt").write_text("side\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: side branch"], cwd=aud27, check=True)
                subprocess.run(["git", "checkout", "-q", "-"], cwd=aud27, check=True)
                (aud27 / "e2e" / "reports" / "visual-acceptance.json").write_text(fail_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "test: gui fail on main"], cwd=aud27, check=True)
                subprocess.run(["git", "merge", "--no-ff", "--no-commit", "side-pass"], cwd=aud27, check=True)
                (aud27 / "e2e" / "reports" / "visual-acceptance.json").write_text(pass_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "merge: restore old pass blob"], cwd=aud27, check=True)
                p10 = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud27), "--base", base27, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p10.returncode, 1, "Merge restoring older PASS blob over later FAIL MUST be rejected!")
                rep10 = next(c for c in json.loads(p10.stdout)["checks"] if c["name"] == "reports_zero_failed_and_fresh")
                self.assertTrue(
                    any("merge" in str(s.get("reason") or "") for s in rep10["stale_reports"]),
                    f"Expected merge provenance rejection, got: {rep10}",
                )
                # Mode-only commit (`chmod +x`) on top of merge-restored PASS blob MUST STILL be rejected!
                os.chmod(aud27 / "e2e" / "reports" / "visual-acceptance.json", 0o755)
                subprocess.run(["git", "add", "."], cwd=aud27, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: chmod report mode-only"], cwd=aud27, check=True)
                p10_mode = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud27), "--base", base27, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p10_mode.returncode, 1, "Mode-only commit over merge-restored PASS blob MUST STILL be rejected!")

                # Rescued R27 checks: abbreviated suffix SID binds stopped job, WAL dedup stops crash-retry duplicate,
                # and non-COMPLETED authoritative status clears stale watcher `last_msg`!
                self.assertIsNotNone(
                    loopctl._find_matching_manifest_job(
                        {"jobs": [{"job_id": "cx-abbr", "harness": "codex", "session_id": "01a2-full-uuid-9988"}]},
                        harness="codex", sid="uuid-9988",
                    )
                )
                res_stop_clear = loopctl._apply_authoritative_watch_terminal(
                    {"reason": "COMPLETED", "exit_code": 0, "sid": "s1", "log_path": None,
                     "last_msg": {"role": "codex", "text": "STALE_MSG"}, "diagnostic": None},
                    {"finalized": True, "effective_reason": "STOPPED"},
                )
                self.assertIsNone(res_stop_clear["last_msg"], "Non-COMPLETED terminal MUST clear stale last_msg!")
                # Crash between append_event and manifest delivery_synced: retry MUST NOT duplicate delivery event!
                m_wal = loopctl.load_manifest(rd)
                m_wal["jobs"] = [
                    {"job_id": "wal-idemp-r27", "harness": "codex", "mode": "write", "workdir": str(repo),
                     "status": "COMPLETED", "delivery_synced": False}
                ]
                m_wal["synced_codex_ts"] = []
                loopctl.save_manifest(rd, m_wal)
                loopctl.append_event(
                    repo, rd, role="codex", event="delivery", summary="first", body="FIRST_DELIVERY",
                    phase="POST_VERIFIER", extra={"job_id": "wal-idemp-r27", "session_id": "sid-wal-27"},
                )
                before_cnt = sum(1 for e in loopctl.load_events(rd) if e.get("job_id") == "wal-idemp-r27")
                synced_retry = loopctl._sync_watch_delivery(
                    repo, rd, "codex", sid="sid-wal-27", model="", log_path=None,
                    last_msg={"role": "codex", "timestamp": ts_now, "text": "FIRST_DELIVERY"},
                    commits_since_base=[], workdir=repo, job_id="wal-idemp-r27",
                )
                after_cnt = sum(1 for e in loopctl.load_events(rd) if e.get("job_id") == "wal-idemp-r27")
                self.assertFalse(synced_retry, "Crash-retry after WAL delivery MUST NOT emit duplicate event!")
                self.assertEqual(before_cnt, 1)
                self.assertEqual(before_cnt, after_cnt)
            finally:
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr

    def test_r28_r29_all_7_invariants(self) -> None:
        """R28/R29 real-behavior regression covering all 7 BLOCKING findings."""
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo-r29"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(root / "writers")
            init_env = dict(os.environ, HARNESS_LOOP_NO_TMUX="1", HARNESS_LOOP_WRITERS_DIR=str(root / "writers"))
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r29-main", "--slug", "r29-main", "--json"],
                    env=init_env, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r29-main"
                head_sha = loopctl.git_head_full(repo)

                # ── #1: STARTING Codex job (no sid/stdout_jsonl yet) blocks unmatched `--session-id` delivery sync! ──
                ts_now = loopctl.now_iso()
                roll1 = root / "roll-starting-r29.jsonl"
                roll1.write_text(
                    json.dumps({"type": "session_meta", "timestamp": ts_now, "payload": {"id": "sid-start-r29", "cwd": str(repo)}}) + "\n"
                    + json.dumps({"type": "event_msg", "timestamp": ts_now, "payload": {"type": "task_complete", "last_agent_message": "EARLY_ROLLOUT"}}) + "\n",
                    encoding="utf-8",
                )
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "cx-starting-r29", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "session_id": "", "stdout_jsonl": "", "exit_file": str(rd / "jobs" / "cx-starting-r29.exit.json"),
                     "status": "STARTING"}
                ]
                loopctl.save_manifest(rd, m)
                orig_fcx = loopctl.find_codex_rollout
                loopctl.find_codex_rollout = lambda wd, sid=None: roll1 if sid == "sid-start-r29" else None
                buf1 = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf1):
                        loopctl.cmd_inspect_codex(
                            loopctl.argparse.Namespace(
                                repo=str(repo), run_id=rd.name, job_id="", session_id="sid-start-r29", workdir="",
                                tail_turns=3, sync_ledger=True,
                            )
                        )
                    self.assertFalse(json.loads(buf1.getvalue())["synced_to_ledger"],
                                     "Unbound STARTING job MUST block untracked --session-id delivery sync!")
                finally:
                    loopctl.find_codex_rollout = orig_fcx

                # ── #2: Crash between event append and manifest save heals delivery_generation, PASS/UX, and avoids untracked duplicate ──
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "j-heal-r29", "harness": "codex", "mode": "write", "workdir": str(repo),
                     "status": "COMPLETED", "delivery_synced": False}
                ]
                m["delivery_generation"] = 9
                m["verdict"] = "PASS"
                m["verdict_generation"] = 9
                m["ux_generation"] = 9
                m["phase"] = "POST_VERIFIER"
                m["synced_codex_ts"] = []
                loopctl.save_manifest(rd, m)
                # Simulate WAL already having delivery event at gen=10 while manifest stayed at gen=9 + PASS
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-crash-r29", "timestamp": ts_now, "role": "codex", "event": "delivery",
                     "summary": "crashed", "body": "HEAL_BODY", "delivery_generation": 10,
                     "phase": "POST_VERIFIER", "job_id": "j-heal-r29", "session_id": "sid-heal-29"},
                )
                synced2 = loopctl._sync_watch_delivery(
                    repo, rd, "codex", sid="sid-heal-29", model="", log_path=None,
                    last_msg={"role": "codex", "timestamp": ts_now, "text": "HEAL_BODY"},
                    commits_since_base=[], workdir=repo, job_id="j-heal-r29",
                )
                self.assertFalse(synced2)
                m_healed = loopctl.load_manifest(rd)
                self.assertEqual(m_healed["delivery_generation"], 10, "Crash recovery MUST heal manifest delivery_generation!")
                self.assertEqual(m_healed["verdict"], "PENDING", "Crash recovery MUST invalidate stale PASS!")
                self.assertEqual(m_healed["ux_generation"], -1, "Crash recovery MUST invalidate stale ux_generation!")
                self.assertTrue(loopctl._find_job_in_manifest(m_healed, "j-heal-r29").get("delivery_synced"))

                # ── #3: Same-second fractional dispatch_ts + whole-second finished_at stdout fallback STILL syncs on retry! ──
                base_sec = int(time.time()) - 10
                disp_frac = float(base_sec) + 0.35
                fin_whole = loopctl.datetime.fromtimestamp(base_sec, tz=loopctl.timezone.utc).replace(microsecond=0).isoformat()
                agy_jl3 = rd / "jobs" / "agy-samesec-r29.jsonl"
                agy_ex3 = rd / "jobs" / "agy-samesec-r29.exit.json"
                agy_jl3.parent.mkdir(parents=True, exist_ok=True)
                agy_jl3.write_text(json.dumps({"type": "result", "result": "SAME_SEC_AGY_BODY"}) + "\n", encoding="utf-8")
                agy_ex3.write_text(
                    json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True,
                                "head_commit_full": head_sha, "finished_at": fin_whole}),
                    encoding="utf-8",
                )
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "agy-samesec-r29", "harness": "agy", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "stdout_jsonl": str(agy_jl3), "exit_file": str(agy_ex3),
                     "pid": 0, "status": "RUNNING", "dispatch_ts": disp_frac}
                ]
                loopctl.save_manifest(rd, m)
                with contextlib.redirect_stdout(io.StringIO()):
                    rc3a = loopctl.cmd_watch(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=rd.name, job_id="agy-samesec-r29", jobs="", wave="", all_active=False,
                            harness="", workdir="", session_id="", pid=0, since_epoch=0, interval=0.2,
                            settle_seconds=0.0, stall_timeout=10, timeout=5, sync_ledger=False, auto_failover=False, json=True,
                        )
                    )
                self.assertEqual(rc3a, 0)
                buf3b = io.StringIO()
                with contextlib.redirect_stdout(buf3b):
                    rc3b = loopctl.cmd_watch(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=rd.name, job_id="agy-samesec-r29", jobs="", wave="", all_active=False,
                            harness="", workdir="", session_id="", pid=0, since_epoch=0, interval=0.2,
                            settle_seconds=0.0, stall_timeout=10, timeout=5, sync_ledger=True, auto_failover=False, json=True,
                        )
                    )
                self.assertEqual(rc3b, 0)
                out3b = json.loads(buf3b.getvalue())
                self.assertTrue(out3b["synced_to_ledger"], "Same-second stdout fallback MUST sync on retry!")
                self.assertEqual((out3b.get("last_assistant_message") or {}).get("text"), "SAME_SEC_AGY_BODY")

                # ── #4: `tmux stop --all` MUST NOT kill panes of concurrent newly dispatched jobs in the same run! ──
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "old-stop-r29", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "status": "RUNNING", "pid": 0}
                ]
                loopctl.save_manifest(rd, m)
                tmux_cmds4: list[list[str]] = []
                orig_req4 = loopctl._request_cancel_and_stop_job
                orig_tb4 = loopctl.tmux_bin
                orig_tr4 = loopctl._tmux_run
                orig_se4 = loopctl._tmux_session_exists
                def _stop_and_spawn_concurrent(r: Path, rdir: Path, jid: str, **kw: Any) -> tuple[bool, str]:
                    # Simulate a brand-new job being dispatched concurrently while old-stop-r29 is stopping!
                    mc = loopctl.load_manifest(rdir)
                    mc["jobs"].append({
                        "job_id": "new-concurrent-r29", "harness": "codex", "backend": "wrapper", "mode": "write",
                        "workdir": str(repo), "status": "RUNNING", "pid": os.getpid(),
                    })
                    loopctl.save_manifest(rdir, mc)
                    return True, ""
                try:
                    loopctl._request_cancel_and_stop_job = _stop_and_spawn_concurrent
                    loopctl.tmux_bin = lambda: "/usr/bin/tmux"
                    loopctl._tmux_session_exists = lambda s: True
                    old_cmd = f"python3 -B {LOOPCTL_PATH} _run-job --spec {rd / 'jobs' / 'old-stop-r29.spec.json'}"
                    new_cmd = f"python3 -B {LOOPCTL_PATH} _run-job --spec {rd / 'jobs' / 'new-concurrent-r29.spec.json'}"
                    dash_cmd = f"python3 -B {LOOPCTL_PATH} _dashboard --repo {repo} --run-id {rd.name}"
                    def _fake_tr4(argv: list[str], **_kw: Any) -> tuple[int, str, str]:
                        tmux_cmds4.append(list(argv))
                        if argv and argv[0] == "list-windows":
                            return 0, f"0|@20|dashboard|%20|1|0|{rd.name}|||{dash_cmd}\n1|@21|old|%21|2|0|{rd.name}|old-stop-r29|t1|{old_cmd}\n2|@22|new|%22|3|0|{rd.name}|new-concurrent-r29|t2|{new_cmd}", ""
                        if argv and argv[0] == "list-panes":
                            if "@20" in argv:
                                return 0, f"%20|@20|dashboard|{rd.name}|||{dash_cmd}", ""
                            if "@21" in argv:
                                return 0, f"%21|@21|old|{rd.name}|old-stop-r29|t1|{old_cmd}", ""
                            return 0, f"%22|@22|new|{rd.name}|new-concurrent-r29|t2|{new_cmd}", ""
                        return 0, "", ""
                    loopctl._tmux_run = _fake_tr4
                    with contextlib.redirect_stdout(io.StringIO()):
                        loopctl.cmd_tmux_stop(loopctl.argparse.Namespace(repo=str(repo), run_id=rd.name, job_id="", all=True, json=True))
                finally:
                    loopctl._request_cancel_and_stop_job = orig_req4
                    loopctl.tmux_bin = orig_tb4
                    loopctl._tmux_run = orig_tr4
                    loopctl._tmux_session_exists = orig_se4
                self.assertIn(["kill-pane", "-t", "%21"], tmux_cmds4)
                self.assertNotIn(["kill-pane", "-t", "%22"], tmux_cmds4, "Concurrent newly dispatched job pane MUST NOT be killed!")
                self.assertNotIn(["kill-pane", "-t", "%20"], tmux_cmds4, "Dashboard pane MUST NOT be killed while concurrent new job is active!")

                # ── #6: Concurrent chmod during read_bytes in `_atomic_write_text` MUST be caught before `os.replace`! ──
                f6 = root / "chmod-midread.md"
                f6.write_text("# AGENTS.md\n", encoding="utf-8")
                os.chmod(f6, 0o644)
                st6 = os.stat(str(f6))
                b6 = f6.read_bytes()
                orig_os_read = loopctl.os.read
                chmod_done = False
                def _chmod_during_read(fd: int, n: int) -> bytes:
                    nonlocal chmod_done
                    data = orig_os_read(fd, n)
                    if not chmod_done:
                        chmod_done = True
                        os.chmod(f6, 0o600)
                    return data
                loopctl.os.read = _chmod_during_read  # type: ignore[assignment]
                try:
                    with self.assertRaises(RuntimeError):
                        loopctl._atomic_write_text(f6, "# AGENTS.md\n\nStale\n", sync=True, expected_stat=st6, expected_bytes=b6)
                finally:
                    loopctl.os.read = orig_os_read  # type: ignore[assignment]
                self.assertEqual(os.stat(str(f6)).st_mode & 0o777, 0o600, "Mid-read chmod 0600 MUST NOT be overwritten!")

                # ── #7: Legitimate branch FAIL -> rerun identical-bytes PASS merged via `--no-ff` MUST PASS `audit_commits.py`! ──
                aud29 = root / "audit-r29"
                aud29.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=aud29, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=aud29, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=aud29, check=True)
                (aud29 / "e2e" / "reports").mkdir(parents=True)
                pass_json = json.dumps({"stage": "gui", "passed": 5, "failed": 0})
                fail_json = json.dumps({"stage": "gui", "passed": 4, "failed": 1})
                (aud29 / "e2e" / "reports" / "visual-acceptance.json").write_text(pass_json, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud29, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base with pass"], cwd=aud29, check=True)
                base29 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=aud29, text=True).strip()

                subprocess.run(["git", "checkout", "-q", "-b", "feat-rerun"], cwd=aud29, check=True)
                (aud29 / "frontend" / "src").mkdir(parents=True)
                (aud29 / "frontend" / "src" / "App.tsx").write_text("export const A = 1;\n", encoding="utf-8")
                (aud29 / "e2e" / "reports" / "visual-acceptance.json").write_text(fail_json, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud29, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: frontend fail"], cwd=aud29, check=True)
                (aud29 / "frontend" / "src" / "App.tsx").write_text("export const A = 2;\n", encoding="utf-8")
                (aud29 / "e2e" / "reports" / "visual-acceptance.json").write_text(pass_json, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud29, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "fix: rerun gui pass same bytes"], cwd=aud29, check=True)
                subprocess.run(["git", "checkout", "-q", "-"], cwd=aud29, check=True)
                subprocess.run(["git", "merge", "--no-ff", "-q", "-m", "merge: feat-rerun", "feat-rerun"], cwd=aud29, check=True)
                p7 = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud29), "--base", base29, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p7.returncode, 0, f"Legitimate --no-ff branch rerun with identical PASS bytes MUST pass! out={p7.stdout}")

                # Rescued R30 micro-checks: IEEE-754 nextafter dispatch_ts, WAL same-body distinct turn & terminal/rework phase preservation,
                # STARTING Claude job blocked from delivery sync, and concurrent STARTING job protecting dashboard pane!
                import math
                disp_next = math.nextafter(float(base_sec) + 0.35, math.inf)
                ts_next = loopctl._stable_artifact_reply_ts(
                    {"dispatch_ts": disp_next, "finished_at": fin_whole}
                )
                self.assertGreaterEqual(loopctl.parse_iso_epoch(ts_next), disp_next, "ceil-us promotion MUST stay >= nextafter(dispatch_ts)!")
                m_esc = {"phase": "ESCALATED", "delivery_generation": 9, "verdict": "PASS", "verdict_generation": 9, "ux_generation": 9}
                loopctl._reconcile_manifest_from_recorded_delivery(
                    m_esc, {"delivery_generation": 10, "phase": "POST_VERIFIER"}, is_latest_event=True
                )
                self.assertEqual(m_esc["delivery_generation"], 9, "Terminal ESCALATED run MUST NOT be mutated by replay reconciliation!")
                m_rw = {"phase": "CC_EXECUTING", "delivery_generation": 10, "verdict": "PENDING", "verdict_generation": -1, "ux_generation": -1}
                loopctl._reconcile_manifest_from_recorded_delivery(
                    m_rw, {"delivery_generation": 10, "phase": "POST_VERIFIER"}, is_latest_event=False
                )
                self.assertEqual(m_rw["phase"], "CC_EXECUTING", "Replay of older delivery MUST NOT regress phase past rework!")
                ok_st_start, _ = loopctl._job_allows_delivery_sync({"job_id": "j-st", "status": "STARTING"})
                self.assertFalse(ok_st_start, "STARTING job MUST NEVER be allowed to emit delivery!")
            finally:
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr

    def test_r31_r32_all_4_invariants(self) -> None:
        """R31/R32 real-behavior regression covering all 4 BLOCKING findings."""
        import contextlib
        import io
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo-r32"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(root / "writers")
            init_env = dict(os.environ, HARNESS_LOOP_NO_TMUX="1", HARNESS_LOOP_WRITERS_DIR=str(root / "writers"))
            try:
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--run-id", "r32-main", "--slug", "r32-main", "--json"],
                    env=init_env, check=True, stdout=subprocess.DEVNULL,
                )
                rd = repo / ".agent-loop" / "r32-main"

                # ── #1: `_WatchTarget` attaching while `claude_bg` job is `STARTING` (no sid/bg_id yet)
                #        refreshes from manifest once promoted to `RUNNING` and completes cleanly! ──
                disp_ts = time.time() - 2.0
                cc_log = root / "cc-promoted-r32.jsonl"
                ts_reply = datetime.fromtimestamp(disp_ts + 1.0, tz=timezone.utc).isoformat()
                cc_log.write_text(
                    json.dumps({
                        "type": "assistant", "timestamp": ts_reply, "sessionId": "sid-cc-promoted-32",
                        "message": {"role": "assistant", "stop_reason": "end_turn",
                                    "content": [{"type": "text", "text": "PROMOTED_CC_DONE"}]},
                    }) + "\n",
                    encoding="utf-8",
                )
                m = loopctl.load_manifest(rd)
                m["jobs"] = [
                    {"job_id": "cc-start-r32", "harness": "claude", "backend": "claude_bg", "mode": "write",
                     "workdir": str(repo), "session_id": "", "bg_id": "", "pid": 0,
                     "status": "STARTING", "started_at": loopctl.now_iso()}
                ]
                loopctl.save_manifest(rd, m)
                wt = loopctl._WatchTarget(
                    repo=repo, workdir=repo, harness="claude", sid="", bg_id="", tracked_pid=0,
                    effective_since=disp_ts - 2.0, job_meta=m["jobs"][0], settle_sec=0.0,
                    stall_timeout=30, manifest=m, run_dir=rd,
                )
                orig_qca = loopctl.query_claude_agents
                orig_fcc = loopctl.find_cc_jsonl
                try:
                    loopctl.query_claude_agents = lambda wd=None: []
                    loopctl.find_cc_jsonl = lambda wd, sid=None: cc_log if sid == "sid-cc-promoted-32" else None
                    # Poll 1 while still STARTING -> MUST stay pending (NOT fail or bind wrong session!)
                    self.assertIsNone(wt.poll_once(), "STARTING job MUST wait until promoted out of STARTING!")
                    # Now simulate `_commit_started_job` promoting STARTING -> RUNNING with sid/bg_id/dispatch_ts
                    m2 = loopctl.load_manifest(rd)
                    m2["jobs"][0].update({
                        "status": "RUNNING", "session_id": "sid-cc-promoted-32", "bg_id": "bg-r32-1",
                        "dispatch_ts": disp_ts, "launch_identity_unverified": False,
                    })
                    loopctl.save_manifest(rd, m2)
                    # Poll 2 refreshes handles & completes cleanly!
                    term = wt.poll_once()
                    self.assertIsNotNone(term, "Watch MUST refresh promoted claude_bg job and reach COMPLETED!")
                    self.assertEqual(term["reason"], "COMPLETED")
                    self.assertEqual(term["sid"], "sid-cc-promoted-32")
                    self.assertEqual((term.get("last_msg") or {}).get("text"), "PROMOTED_CC_DONE")
                finally:
                    loopctl.query_claude_agents = orig_qca
                    loopctl.find_cc_jsonl = orig_fcc

                # ── #2: Legacy WAL delivery event lacking `reply_ts` MUST NOT swallow a brand-new later turn
                #        with identical body text `"OK"`, while still matching same-turn crash retries! ──
                t_old = datetime.now(timezone.utc) - timedelta(seconds=60)
                t_new = datetime.now(timezone.utc)
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-legacy-no-rts", "timestamp": t_old.isoformat(), "role": "codex",
                     "event": "delivery", "summary": "old turn", "body": "OK",
                     "delivery_generation": 1, "phase": "POST_VERIFIER", "session_id": "sid-legacy-32"},
                )
                # Same-turn crash retry (msg_ts predates/equals logged event) -> matches WAL
                ev_retry, _ = loopctl._find_recorded_delivery_event(
                    rd, sid="sid-legacy-32", body="OK", msg_ts=(t_old - timedelta(seconds=1)).isoformat()
                )
                self.assertIsNotNone(ev_retry, "Same-turn crash retry against legacy WAL event MUST match!")
                # Brand-new turn 60s later with identical body `"OK"` -> MUST NOT match legacy event!
                ev_new, _ = loopctl._find_recorded_delivery_event(
                    rd, sid="sid-legacy-32", body="OK", msg_ts=t_new.isoformat()
                )
                self.assertIsNone(ev_new, "Newer turn with identical body MUST NOT be swallowed by legacy WAL event lacking reply_ts!")

                # ── #3: `audit_commits.py` MUST reject a merge that manually reverted `p1`'s code change
                #        back to `p2`'s untouched older version while reusing `p1`'s stale PASS report! ──
                aud3 = root / "audit-r32-revert-merge"
                aud3.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=aud3, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=aud3, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=aud3, check=True)
                (aud3 / "src").mkdir()
                (aud3 / "e2e" / "reports").mkdir(parents=True)
                (aud3 / "src" / "core.py").write_text("VAL = 1\n", encoding="utf-8")
                pass_cli = json.dumps({"stage": "cli", "passed": 5, "failed": 0})
                (aud3 / "e2e" / "reports" / "cli-smoke.json").write_text(pass_cli, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud3, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=aud3, check=True)
                base3 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=aud3, text=True).strip()

                subprocess.run(["git", "checkout", "-q", "-b", "docs-side"], cwd=aud3, check=True)
                (aud3 / "notes.md").write_text("side docs\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud3, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: side note"], cwd=aud3, check=True)

                subprocess.run(["git", "checkout", "-q", "-"], cwd=aud3, check=True)
                (aud3 / "src" / "core.py").write_text("VAL = 2\n", encoding="utf-8")
                (aud3 / "e2e" / "reports" / "cli-smoke.json").write_text(
                    json.dumps({"stage": "cli", "passed": 6, "failed": 0}), encoding="utf-8"
                )
                subprocess.run(["git", "add", "."], cwd=aud3, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: core v2 + cli pass"], cwd=aud3, check=True)

                # Merge `docs-side`, but secretly revert `src/core.py` back to `VAL = 1` (p2/base blob!)
                subprocess.run(["git", "merge", "--no-ff", "--no-commit", "docs-side"], cwd=aud3, check=True)
                (aud3 / "src" / "core.py").write_text("VAL = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud3, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "merge: revert core to base"], cwd=aud3, check=True)
                p3 = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud3), "--base", base3, "--stage", "cui", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p3.returncode, 1, f"Merge reverting code to untouched parent MUST require fresh post-merge report! out={p3.stdout}")

                # ── #4: Dual branches each doing `FAIL -> identical-bytes PASS` and cleanly merging MUST PASS
                #        when one branch holds all code commits, while un-rerun FAIL on either branch MUST FAIL! ──
                aud4 = root / "audit-r32-dual-branch"
                aud4.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=aud4, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=aud4, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=aud4, check=True)
                (aud4 / "e2e" / "reports").mkdir(parents=True)
                p_blob = json.dumps({"stage": "gui", "passed": 8, "failed": 0})
                f_blob = json.dumps({"stage": "gui", "passed": 7, "failed": 1})
                (aud4 / "e2e" / "reports" / "visual-acceptance.json").write_text(p_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud4, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=aud4, check=True)
                base4 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=aud4, text=True).strip()

                # Branch B (docs only): FAIL -> rerun identical-bytes PASS
                subprocess.run(["git", "checkout", "-q", "-b", "branch-docs"], cwd=aud4, check=True)
                (aud4 / "docs.md").write_text("v1\n", encoding="utf-8")
                (aud4 / "e2e" / "reports" / "visual-acceptance.json").write_text(f_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud4, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: fail"], cwd=aud4, check=True)
                (aud4 / "e2e" / "reports" / "visual-acceptance.json").write_text(p_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud4, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: rerun pass"], cwd=aud4, check=True)

                # Branch A (main, frontend code): FAIL -> fix + rerun identical-bytes PASS
                subprocess.run(["git", "checkout", "-q", "-"], cwd=aud4, check=True)
                (aud4 / "frontend" / "src").mkdir(parents=True)
                (aud4 / "frontend" / "src" / "App.tsx").write_text("export const X = 1;\n", encoding="utf-8")
                (aud4 / "e2e" / "reports" / "visual-acceptance.json").write_text(f_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud4, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: ui fail"], cwd=aud4, check=True)
                (aud4 / "frontend" / "src" / "App.tsx").write_text("export const X = 2;\n", encoding="utf-8")
                (aud4 / "e2e" / "reports" / "visual-acceptance.json").write_text(p_blob, encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud4, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "fix: ui pass"], cwd=aud4, check=True)

                # Clean `--no-ff` merge of both branches (identical report bytes on both tips!) -> MUST PASS!
                subprocess.run(["git", "merge", "--no-ff", "-q", "-m", "merge: dual rerun pass", "branch-docs"], cwd=aud4, check=True)
                p4 = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud4), "--base", base4, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p4.returncode, 0, f"Clean dual-branch identical-bytes rerun merge MUST pass! out={p4.stdout}")

                # ── R32 #1: Wrapper finishes & writes `exit_file` while manifest stays `STARTING` (launcher killed mid-commit)
                #            -> `watch --sync-ledger` MUST complete and deliver, NEVER stall! ──
                jl_st = rd / "jobs" / "cx-orphan-start-r32.jsonl"
                ex_st = rd / "jobs" / "cx-orphan-start-r32.exit.json"
                lm_st = rd / "jobs" / "cx-orphan-start-r32.last.md"
                jl_st.parent.mkdir(parents=True, exist_ok=True)
                jl_st.write_text(json.dumps({"type": "thread.started", "thread_id": "sid-orphan-32"}) + "\n", encoding="utf-8")
                lm_st.write_text("ORPHAN_WRAPPER_DELIVERY\n", encoding="utf-8")
                head32 = loopctl.git_head_full(repo)
                ex_st.write_text(
                    json.dumps({"exit_code": 0, "outcome": "COMPLETED", "group_stopped": True,
                                "head_commit_full": head32, "finished_at": loopctl.now_iso()}),
                    encoding="utf-8",
                )
                m_st = loopctl.load_manifest(rd)
                m_st["jobs"] = [
                    {"job_id": "cx-orphan-start-r32", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "stdout_jsonl": str(jl_st), "last_msg_file": str(lm_st),
                     "exit_file": str(ex_st), "pid": 0, "status": "STARTING", "dispatch_ts": time.time() - 1.0}
                ]
                loopctl.save_manifest(rd, m_st)
                buf_st = io.StringIO()
                with contextlib.redirect_stdout(buf_st):
                    rc_st = loopctl.cmd_watch(
                        loopctl.argparse.Namespace(
                            repo=str(repo), run_id=rd.name, job_id="cx-orphan-start-r32", jobs="", wave="",
                            all_active=False, harness="", workdir="", session_id="", pid=0, since_epoch=0,
                            interval=0.1, settle_seconds=0.0, stall_timeout=10, timeout=5,
                            sync_ledger=True, auto_failover=False, json=True,
                        )
                    )
                self.assertEqual(rc_st, 0)
                out_st = json.loads(buf_st.getvalue())
                self.assertEqual(out_st["reason"], "COMPLETED")
                self.assertTrue(out_st["synced_to_ledger"], "Completed wrapper while manifest=STARTING MUST deliver!")
                self.assertEqual((out_st.get("last_assistant_message") or {}).get("text"), "ORPHAN_WRAPPER_DELIVERY")

                # ── R32 #2: Committed legacy WAL event (no `reply_ts`) at `12:00:00Z` MUST NOT swallow
                #            a brand-new turn 800ms later (`12:00:00.800Z`) with identical body `"OK"`! ──
                m_same = loopctl.load_manifest(rd)
                m_same["delivery_generation"] = 5
                loopctl.save_manifest(rd, m_same)
                t_sec = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-legacy-samesec", "timestamp": t_sec.isoformat(), "role": "codex",
                     "event": "delivery", "summary": "old committed turn", "body": "SAME_SEC_OK",
                     "delivery_generation": 5, "phase": "POST_VERIFIER", "session_id": "sid-samesec-32"},
                )
                ev_swallow, _ = loopctl._find_recorded_delivery_event(
                    rd, sid="sid-samesec-32", body="SAME_SEC_OK",
                    msg_ts=(t_sec + timedelta(milliseconds=800)).isoformat(), manifest=m_same,
                )
                self.assertIsNone(ev_swallow, "Committed legacy WAL event MUST NOT swallow same-second new turn with identical body!")

                # ── R32 #3: Mode-only merge change (`100755` -> `100644` on CLI entry with identical blob)
                #            MUST invalidate pre-merge PASS report! ──
                aud_mode = root / "audit-r32-mode-merge"
                aud_mode.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=aud_mode, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=aud_mode, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=aud_mode, check=True)
                (aud_mode / "bin").mkdir()
                (aud_mode / "e2e" / "reports").mkdir(parents=True)
                cli_sh = aud_mode / "bin" / "run.sh"
                cli_sh.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
                os.chmod(cli_sh, 0o755)
                (aud_mode / "e2e" / "reports" / "cli-smoke.json").write_text(
                    json.dumps({"stage": "cli", "passed": 3, "failed": 0}), encoding="utf-8"
                )
                subprocess.run(["git", "add", "."], cwd=aud_mode, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base executable cli"], cwd=aud_mode, check=True)
                base_m = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=aud_mode, text=True).strip()

                subprocess.run(["git", "checkout", "-q", "-b", "side-m"], cwd=aud_mode, check=True)
                (aud_mode / "README.md").write_text("hi\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud_mode, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: readme"], cwd=aud_mode, check=True)
                subprocess.run(["git", "checkout", "-q", "-"], cwd=aud_mode, check=True)
                (aud_mode / "NOTES.md").write_text("main\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud_mode, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: notes"], cwd=aud_mode, check=True)

                subprocess.run(["git", "merge", "--no-ff", "--no-commit", "side-m"], cwd=aud_mode, check=True)
                os.chmod(cli_sh, 0o644)
                subprocess.run(["git", "add", "."], cwd=aud_mode, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "merge: drop exec bit"], cwd=aud_mode, check=True)
                pm = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud_mode), "--base", base_m, "--stage", "cui", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(pm.returncode, 1, f"Merge dropping exec bit (100755->100644) MUST invalidate pre-merge PASS! out={pm.stdout}")

                # ── R33 #1: `_reserve_dispatch_slot` persists `stdout_jsonl` in `STARTING` slot for wrapper jobs! ──
                ok_r33, _, _, _ = loopctl._reserve_dispatch_slot(
                    repo, rd, job_id="agy-slot-r33", harness="agy", workdir=repo, branch="main",
                    spawn_token="tok-r33", from_role="agy", is_rework=False, force=True,
                    backend="wrapper", pid_file=str(rd / "jobs" / "agy-slot-r33.pid.json"),
                    exit_file=str(rd / "jobs" / "agy-slot-r33.exit.json"),
                    stdout_jsonl=str(rd / "jobs" / "agy-slot-r33.jsonl"),
                )
                self.assertTrue(ok_r33)
                j_r33 = loopctl._find_job_in_manifest(loopctl.load_manifest(rd), "agy-slot-r33")
                self.assertEqual(j_r33["stdout_jsonl"], str(rd / "jobs" / "agy-slot-r33.jsonl"))

                # ── R33 #2: Delayed `_commit_started_job()` MUST NEVER overwrite already-COMPLETED job or drop delivery_synced! ──
                m_comp = loopctl.load_manifest(rd)
                m_comp["jobs"] = [
                    {"job_id": "cx-late-r33", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "status": "COMPLETED", "delivery_synced": True,
                     "completed_log_offset": 4096, "completed_reply_ts": "2026-12-09T12:00:00Z",
                     "delivery_commit_full": head32, "session_id": "sid-done-r33", "spawn_token": "tok-late-33"}
                ]
                loopctl.save_manifest(rd, m_comp)
                ok_late, _ = loopctl._commit_started_job(
                    repo, rd,
                    {"job_id": "cx-late-r33", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "status": "RUNNING", "tmux_window_id": "@99", "spawn_token": "tok-late-33"},
                    harness="codex", spawn_token="tok-late-33", force=False,
                )
                self.assertTrue(ok_late)
                j_after_late = loopctl._find_job_in_manifest(loopctl.load_manifest(rd), "cx-late-r33")
                self.assertEqual(j_after_late["status"], "COMPLETED", "Delayed _commit_started_job MUST preserve COMPLETED!")
                self.assertTrue(j_after_late["delivery_synced"], "Delayed _commit_started_job MUST preserve delivery_synced!")
                self.assertEqual(j_after_late["completed_log_offset"], 4096)
                self.assertEqual(j_after_late["tmux_window_id"], "@99")

                # ── R33 #3: Uncommitted legacy WAL event (no `reply_ts`) at `12:00:00Z` with `ev_gen > cur_gen`
                #            MUST NOT swallow a `.800Z` newer turn with identical body (ZERO +1s fudge)! ──
                m_win_a = loopctl.load_manifest(rd)
                m_win_a["delivery_generation"] = 4
                loopctl.save_manifest(rd, m_win_a)
                t_sec33 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-legacy-win-a-33", "timestamp": t_sec33.isoformat(), "role": "codex",
                     "event": "delivery", "summary": "uncommitted old", "body": "WIN_A_OK",
                     "delivery_generation": 5, "phase": "POST_VERIFIER", "session_id": "sid-wina-33"},
                )
                ev_800, _ = loopctl._find_recorded_delivery_event(
                    rd, sid="sid-wina-33", body="WIN_A_OK",
                    msg_ts=(t_sec33 + timedelta(milliseconds=800)).isoformat(), manifest=m_win_a,
                )
                self.assertIsNone(ev_800, "Legacy WAL without reply_ts MUST NOT swallow +800ms newer turn even in Window A!")

                # ── R33 #4: Evil mode-only merge (`100755->100644`) with ZERO reports in repo MUST FAIL default audit! ──
                aud_z = root / "audit-r33-zero-rep-evil-merge"
                aud_z.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=aud_z, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=aud_z, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=aud_z, check=True)
                (aud_z / "scripts").mkdir()
                run_sh = aud_z / "scripts" / "run.sh"
                run_sh.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
                os.chmod(run_sh, 0o755)
                subprocess.run(["git", "add", "."], cwd=aud_z, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: base no reports"], cwd=aud_z, check=True)
                base_z = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=aud_z, text=True).strip()
                subprocess.run(["git", "checkout", "-q", "-b", "side-z"], cwd=aud_z, check=True)
                (aud_z / "README.md").write_text("side\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud_z, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: side"], cwd=aud_z, check=True)
                subprocess.run(["git", "checkout", "-q", "-"], cwd=aud_z, check=True)
                (aud_z / "NOTES.md").write_text("main\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=aud_z, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "docs: main"], cwd=aud_z, check=True)
                subprocess.run(["git", "merge", "--no-ff", "--no-commit", "side-z"], cwd=aud_z, check=True)
                os.chmod(run_sh, 0o644)
                subprocess.run(["git", "add", "."], cwd=aud_z, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "merge: drop exec bit with zero reports"], cwd=aud_z, check=True)
                pz = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud_z), "--base", base_z, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(pz.returncode, 1, f"Evil mode-only merge with zero reports MUST FAIL default audit! out={pz.stdout}")

                # ── R34 #1: Delayed dispatch event (`failover` / `handoff_to_cc` / `delegate_task`) for an
                #            ALREADY-COMPLETED job MUST NOT regress phase or bump delivery_generation inside lock! ──
                m_r34 = loopctl.load_manifest(rd)
                m_r34["phase"] = "POST_VERIFIER"
                m_r34["delivery_generation"] = 12
                m_r34["verdict"] = "PASS"
                m_r34["verdict_generation"] = 12
                m_r34["jobs"] = [
                    {"job_id": "job-done-r34", "harness": "claude", "backend": "claude_bg", "mode": "write",
                     "workdir": str(repo), "status": "COMPLETED", "session_id": "sid-old-A-r34", "spawn_token": "tok-34"}
                ]
                m_r34["cc_session_id"] = "sid-new-B-r34"
                m_r34["sessions"]["claude"]["session_id"] = "sid-new-B-r34"
                loopctl.save_manifest(rd, m_r34)
                loopctl.append_event(
                    repo, rd, role="agy", event="handoff_to_cc", summary="late dispatch",
                    body="prompt", phase="CC_EXECUTING", verdict="PENDING",
                    extra={"job_id": "job-done-r34"},
                )
                m_r34_after = loopctl.load_manifest(rd)
                self.assertEqual(m_r34_after["phase"], "POST_VERIFIER", "Late dispatch event MUST NOT regress POST_VERIFIER!")
                self.assertEqual(m_r34_after["delivery_generation"], 12, "Late dispatch event MUST NOT bump delivery_generation!")
                self.assertEqual(m_r34_after["verdict"], "PASS", "Late dispatch event MUST NOT invalidate PASS!")

                # ── R34 #2: Delayed `_commit_started_job` for finished Job A MUST NOT overwrite newer Session B! ──
                ok_c34, _ = loopctl._commit_started_job(
                    repo, rd,
                    {"job_id": "job-done-r34", "harness": "claude", "backend": "claude_bg", "mode": "write",
                     "workdir": str(repo), "status": "RUNNING", "session_id": "sid-old-A-r34", "spawn_token": "tok-34"},
                    harness="claude", spawn_token="tok-34", session_id="sid-old-A-r34",
                )
                self.assertTrue(ok_c34)
                m_c34_after = loopctl.load_manifest(rd)
                self.assertEqual(m_c34_after["cc_session_id"], "sid-new-B-r34", "Delayed commit of finished Job A MUST NOT overwrite newer Session B!")
                self.assertEqual(m_c34_after["sessions"]["claude"]["session_id"], "sid-new-B-r34")

                # ── R34 #3 + #4: `logged_epoch` matches `.200Z` logged at `.300Z` AND rejects `.800Z`;
                #                 AND a subsequent non-phase `cc_progress` event MUST NOT block phase healing! ──
                m_p34 = loopctl.load_manifest(rd)
                m_p34["phase"] = "CODEX_EXECUTING"
                m_p34["delivery_generation"] = 20
                loopctl.save_manifest(rd, m_p34)
                t_base34 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-logged-ep-34", "timestamp": t_base34.isoformat(),
                     "logged_epoch": (t_base34 + timedelta(milliseconds=300)).timestamp(),
                     "role": "codex", "event": "delivery", "summary": "uncommitted", "body": "MICRO_OK",
                     "delivery_generation": 21, "phase": "POST_VERIFIER", "session_id": "sid-micro-34"},
                )
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-nonphase-34", "timestamp": t_base34.isoformat(),
                     "role": "claude", "event": "cc_progress", "summary": "heartbeat", "body": ""},
                )
                ev_200, latest_phase_200 = loopctl._find_recorded_delivery_event(
                    rd, sid="sid-micro-34", body="MICRO_OK",
                    msg_ts=(t_base34 + timedelta(milliseconds=200)).isoformat(), manifest=m_p34,
                )
                self.assertIsNotNone(ev_200, "Original .200Z reply logged at .300Z MUST match via logged_epoch!")
                self.assertTrue(latest_phase_200, "Non-phase cc_progress after delivery MUST NOT block phase healing!")
                ev_800_m, _ = loopctl._find_recorded_delivery_event(
                    rd, sid="sid-micro-34", body="MICRO_OK",
                    msg_ts=(t_base34 + timedelta(milliseconds=800)).isoformat(), manifest=m_p34,
                )
                self.assertIsNone(ev_800_m, "New .800Z reply after .300Z logged_epoch MUST NOT be swallowed!")
                loopctl._reconcile_manifest_from_recorded_delivery(
                    m_p34, ev_200, is_latest_event=latest_phase_200,
                )
                self.assertEqual(m_p34["phase"], "POST_VERIFIER", "Phase MUST heal to POST_VERIFIER even after non-phase cc_progress!")

                # ── R34 #5: Report with `generated_at` 4s BEFORE evil mode merge (committed AFTER merge)
                #            MUST be rejected (ZERO +5s grace on embedded timestamp)! ──
                merge_ts = int(subprocess.check_output(["git", "show", "-s", "--format=%ct", "HEAD"], cwd=aud_z, text=True).strip())
                (aud_z / "e2e" / "reports").mkdir(parents=True)
                (aud_z / "e2e" / "reports" / "cli-smoke.json").write_text(
                    json.dumps({"stage": "cli", "passed": 5, "failed": 0, "generated_at": merge_ts - 4}),
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "."], cwd=aud_z, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "test: commit pre-merge report after merge"], cwd=aud_z, check=True)
                pz5 = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve().parent / "audit_commits.py"),
                     "--repo", str(aud_z), "--base", base_z, "--stage", "full", "--json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(pz5.returncode, 1, f"Report with embedded generated_at 4s before evil merge MUST be rejected! out={pz5.stdout}")

                # ── R35 #1: `late_dispatch_log=True` after `verifier_audit PASS` MUST NOT block signoff,
                #            AND `late_dispatch_log=True` after uncommitted delivery MUST NOT block phase healing! ──
                m_s35 = loopctl.load_manifest(rd)
                m_s35["phase"] = "POST_VERIFIER"
                m_s35["delivery_generation"] = 30
                m_s35["verdict"] = "PASS"
                m_s35["verdict_generation"] = 30
                m_s35["verdict_head"] = head32[:7]
                m_s35["verdict_head_full"] = head32
                m_s35["verdict_event"] = "verifier_audit"
                m_s35["jobs"] = [
                    {"job_id": "job-pass-r35", "harness": "codex", "backend": "wrapper", "mode": "write",
                     "workdir": str(repo), "status": "COMPLETED", "delivery_synced": True, "delivery_commit_full": head32}
                ]
                loopctl.save_manifest(rd, m_s35)
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-pass-35", "timestamp": loopctl.now_iso(), "role": "agy",
                     "event": "verifier_audit", "verdict": "PASS", "summary": "PASS",
                     "git_head": head32[:7], "git_head_full": head32, "delivery_generation": 30},
                )
                # Append late_dispatch_log=True AFTER verifier_audit PASS!
                loopctl.append_event(
                    repo, rd, role="agy", event="delegate_task", summary="late dispatch after pass",
                    body="prompt", phase="CODEX_EXECUTING", verdict="PENDING",
                    extra={"job_id": "job-pass-r35"},
                )
                ok_so35, blockers_35, _ = loopctl._evaluate_signoff_gate(
                    loopctl.load_manifest(rd), loopctl.load_events(rd), repo=repo, skip_ux=True,
                )
                self.assertTrue(ok_so35, f"late_dispatch_log=True MUST NOT invalidate same-gen PASS for signoff! blockers={blockers_35}")

                # Uncommitted delivery followed by late_dispatch_log=True -> phase healing STILL sees latest phase event!
                m_h35 = loopctl.load_manifest(rd)
                m_h35["phase"] = "CODEX_EXECUTING"
                m_h35["delivery_generation"] = 31
                loopctl.save_manifest(rd, m_h35)
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-deliv-35", "timestamp": loopctl.now_iso(), "role": "codex",
                     "event": "delivery", "summary": "done", "body": "DONE_35",
                     "delivery_generation": 32, "phase": "POST_VERIFIER", "job_id": "job-heal-35"},
                )
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-late-35", "timestamp": loopctl.now_iso(), "role": "agy",
                     "event": "delegate_task", "summary": "late", "body": "",
                     "delivery_generation": 31, "late_dispatch_log": True, "job_id": "job-heal-35"},
                )
                ev_h35, latest_h35 = loopctl._find_recorded_delivery_event(rd, job_id="job-heal-35", manifest=m_h35)
                self.assertIsNotNone(ev_h35)
                self.assertTrue(latest_h35, "late_dispatch_log=True after delivery MUST NOT block phase healing!")

                # ── R35 #2: RUNNING job with `delivery_synced=True` (via inspect-cc) MUST NOT be regressed by late dispatch! ──
                m_cc35 = loopctl.load_manifest(rd)
                m_cc35["phase"] = "POST_VERIFIER"
                m_cc35["delivery_generation"] = 40
                m_cc35["jobs"] = [
                    {"job_id": "cc-synced-run-35", "harness": "claude", "backend": "claude_bg", "mode": "write",
                     "workdir": str(repo), "status": "RUNNING", "delivery_synced": True}
                ]
                loopctl.save_manifest(rd, m_cc35)
                loopctl.append_event(
                    repo, rd, role="agy", event="handoff_to_cc", summary="late handoff after inspect-cc sync",
                    body="prompt", phase="CC_EXECUTING", verdict="PENDING",
                    extra={"job_id": "cc-synced-run-35"},
                )
                m_cc35_after = loopctl.load_manifest(rd)
                self.assertEqual(m_cc35_after["phase"], "POST_VERIFIER", "RUNNING+delivery_synced=True job MUST NOT regress phase!")
                self.assertEqual(m_cc35_after["delivery_generation"], 40, "RUNNING+delivery_synced=True job MUST NOT bump generation!")

                # ── R36 #1: Uncommitted WAL `cc_delivery` (before manifest save) blocks late `handoff_to_cc` inside lock
                #            so retry still heals `POST_VERIFIER` cleanly! ──
                m_w36 = loopctl.load_manifest(rd)
                m_w36["phase"] = "CC_EXECUTING"
                m_w36["delivery_generation"] = 50
                m_w36["jobs"] = [
                    {"job_id": "cc-wal-r36", "harness": "claude", "backend": "claude_bg", "mode": "write",
                     "workdir": str(repo), "status": "RUNNING", "delivery_synced": False}
                ]
                loopctl.save_manifest(rd, m_w36)
                loopctl._append_jsonl_line(
                    rd / loopctl.EVENTS_FILE,
                    {"event_id": "ev-cc-wal-36", "timestamp": loopctl.now_iso(), "role": "claude",
                     "event": "cc_delivery", "summary": "done", "body": "WAL_36",
                     "delivery_generation": 51, "phase": "POST_VERIFIER", "job_id": "cc-wal-r36"},
                )
                loopctl.append_event(
                    repo, rd, role="agy", event="handoff_to_cc", summary="late handoff after uncommitted WAL",
                    body="prompt", phase="CC_EXECUTING", extra={"job_id": "cc-wal-r36"},
                )
                m_w36_mid = loopctl.load_manifest(rd)
                self.assertEqual(m_w36_mid["delivery_generation"], 50, "Late handoff after WAL cc_delivery MUST NOT bump gen to 51!")
                ev_w36, latest_w36 = loopctl._find_recorded_delivery_event(rd, job_id="cc-wal-r36", manifest=m_w36_mid)
                self.assertIsNotNone(ev_w36)
                self.assertTrue(latest_w36)
                loopctl._reconcile_manifest_from_recorded_delivery(
                    m_w36_mid, ev_w36, job_id="cc-wal-r36", is_latest_event=latest_w36,
                )
                self.assertEqual(m_w36_mid["phase"], "POST_VERIFIER", "Retry after late handoff MUST still heal POST_VERIFIER!")
                self.assertEqual(m_w36_mid["delivery_generation"], 51)

                # ── R36 #2: Whole-second `completed_reply_ts` (`12:00:05+00:00`) covers `.800Z` reply & `.850Z` task_complete! ──
                _, max_incl_36, _ = loopctl._job_log_upper_bounds(
                    None,
                    {"job_id": "cx-sync-36", "status": "COMPLETED", "completed_reply_ts": "2026-12-09T12:00:05+00:00"},
                    None,
                )
                self.assertGreaterEqual(
                    max_incl_36,
                    loopctl.parse_iso_epoch("2026-12-09T12:00:05.850Z"),
                    "Whole-second completed_reply_ts MUST NOT truncate same-second .850Z task_complete!",
                )
            finally:
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr

    def test_r37_refactor_audit_invariants_b1_b2_n1_n8(self) -> None:
        """Regression guard for B1 (pid_file single-read/fail-closed), B2 (tri-state claim/exit), N1 (lazy JSONL), N8 (fchmod+fsync)."""
        import types
        import _common
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            old_wr = os.environ.get("HARNESS_LOOP_WRITERS_DIR")
            os.environ["HARNESS_LOOP_WRITERS_DIR"] = str(root / "writers")
            try:
                # ── B1a: pid_file with invalid UTF-8 byte in extra field + recycled PID -> RECYCLED, 0 signals ──
                pf_bad_utf8 = root / "bad_utf8.pid.json"
                raw_pf = (
                    b'{"child_pid": 43210, "child_pgid": 43210, "wrapper_pid": 43209, '
                    b'"child_lstart": "Mon Jan  1 00:00:01 2026", "wrapper_lstart": "Mon Jan  1 00:00:00 2026", '
                    b'"spawn_token": "tok-b1", "note": "bad-\xff-byte"}'
                )
                pf_bad_utf8.write_bytes(raw_pf)
                job_b1a = {
                    "job_id": "job-b1a", "harness": "codex", "backend": "wrapper",
                    "workdir": str(repo), "pid": 0, "child_pgid": 0, "wrapper_pid": 0,
                    "pid_file": str(pf_bad_utf8),
                }
                with mock.patch.object(loopctl, "_pid_exists_syscall", return_value=True), \
                     mock.patch.object(loopctl, "_pgid_exists_syscall", return_value=True), \
                     mock.patch.object(loopctl, "_read_pid_lstart", return_value=(True, "Tue Dec 16 12:00:00 2026")), \
                     mock.patch.object(loopctl, "_verify_pid_pgid_match", return_value=("MATCH", "")), \
                     mock.patch.object(loopctl, "_terminate_os_target") as mock_term:
                    pid_a, pgid_a, wpid_a, pf_st_a, pdata_a = loopctl._read_pid_file_snapshot(job_b1a)
                    self.assertEqual((pid_a, pgid_a, wpid_a, pf_st_a), (43210, 43210, 43209, "OK"))
                    ent_a = loopctl._verify_job_entities_identity(
                        job_b1a, pid=pid_a, pgid=pgid_a, wrapper_pid=wpid_a, pid_file_snap=(pf_st_a, pdata_a)
                    )
                    self.assertEqual(ent_a["child"][0], "RECYCLED")
                    self.assertEqual(ent_a["wrapper"][0], "RECYCLED")
                    self.assertEqual(ent_a["pgid"][0], "RECYCLED")
                    stop_ok_a, _, err_a = loopctl._stop_job_worker_checked(job_b1a, "codex", repo, "")
                    self.assertTrue(stop_ok_a, f"Recycled PIDs should skip safely without error: {err_a}")
                    self.assertEqual(mock_term.call_count, 0, "Recycled PID MUST receive 0 termination calls!")

                # ── B1b: Corrupt/unreadable pid_file fails closed to UNKNOWN, 0 signals, stop_ok=False ──
                pf_corrupt = root / "corrupt.pid.json"
                pf_corrupt.write_bytes(b"{truncated")
                job_b1b = {
                    "job_id": "job-b1b", "harness": "codex", "backend": "wrapper",
                    "workdir": str(repo), "pid": 43211, "child_pgid": 43211, "wrapper_pid": 0,
                    "pid_file": str(pf_corrupt),
                }
                with mock.patch.object(loopctl, "_pid_exists_syscall", return_value=True), \
                     mock.patch.object(loopctl, "_pgid_exists_syscall", return_value=True), \
                     mock.patch.object(loopctl, "_read_pid_command", return_value=(True, "sleep 999")), \
                     mock.patch.object(loopctl, "_verify_pid_pgid_match", return_value=("MATCH", "")), \
                     mock.patch.object(loopctl, "_terminate_os_target") as mock_term_b:
                    st_b, _ = loopctl._probe_job_liveness(job_b1b, repo=repo)
                    self.assertEqual(st_b, "UNKNOWN")
                    stop_ok_b, _, err_b = loopctl._stop_job_worker_checked(job_b1b, "codex", repo, "")
                    self.assertFalse(stop_ok_b, "Unreadable pid_file MUST fail closed (stop_ok=False)!")
                    self.assertTrue(err_b)
                    self.assertEqual(mock_term_b.call_count, 0, "Unreadable pid_file MUST NOT kill unverified PID!")

                # Even with pid=0/pgid=0, unreadable pid_file MUST return UNKNOWN and stop_ok=False
                job_b1b_zero = {
                    "job_id": "job-b1b0", "harness": "codex", "backend": "wrapper",
                    "workdir": str(repo), "pid": 0, "child_pgid": 0, "wrapper_pid": 0,
                    "pid_file": str(pf_corrupt),
                }
                st_b0, _ = loopctl._probe_job_liveness(job_b1b_zero, repo=repo)
                self.assertEqual(st_b0, "UNKNOWN")
                stop_ok_b0, _, err_b0 = loopctl._stop_job_worker_checked(job_b1b_zero, "codex", repo, "")
                self.assertFalse(stop_ok_b0)
                self.assertIn("unreadable pid_file", err_b0)

                # ── B1c: uncertain launch fallback probe preserves spawn_token ──
                rd_b1c = root / "run_b1c"
                rd_b1c.mkdir()
                (rd_b1c / loopctl.MANIFEST_FILE).write_text(json.dumps({"jobs": []}), encoding="utf-8")
                captured_probes: list[dict[str, object]] = []
                def _capture_stop(probe_job: dict[str, object], *_a: object, **_kw: object) -> tuple[bool, bool, str]:
                    captured_probes.append(dict(probe_job))
                    return True, False, ""
                with mock.patch.object(loopctl, "_stop_job_worker_checked", side_effect=_capture_stop), \
                     mock.patch.object(loopctl, "_probe_job_liveness", return_value=("STOPPED", "")):
                    ok_b1c, err_b1c = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, rd_b1c, repo, job_id="job-b1c", spawn_token="tok-preserved-b1c",
                        harness="codex", pid_file=root / "absent.pid.json",
                    )
                self.assertTrue(ok_b1c, err_b1c)
                self.assertTrue(captured_probes, "Expected fallback probe target")
                self.assertEqual(captured_probes[0].get("spawn_token"), "tok-preserved-b1c")

                # ── B1-R: PID field type corruption (`child_pgid: [12345]`) MUST fail closed across ALL 5 paths ──
                pf_bad_type = root / "bad_type.pid.json"
                pf_bad_type.write_text(
                    json.dumps({"child_pid": 12345, "child_pgid": [12345], "wrapper_pid": 0, "spawn_token": "T"}),
                    encoding="utf-8",
                )
                rd_b1r = root / "run_b1r"
                rd_b1r.mkdir()
                b1r_job = {
                    "job_id": "job-b1r", "harness": "codex", "backend": "wrapper", "mode": "write",
                    "workdir": str(repo), "status": "RUNNING", "pid": 0, "child_pgid": 0, "wrapper_pid": 0,
                    "pid_file": str(pf_bad_type), "spawn_token": "T",
                }
                (rd_b1r / loopctl.MANIFEST_FILE).write_text(
                    json.dumps({"run_id": "r-b1r", "phase": "CODEX_EXECUTING", "delivery_generation": 1, "jobs": [b1r_job]}),
                    encoding="utf-8",
                )
                claim_b1r = loopctl._writer_claim_path(repo, repo)
                claim_b1r.parent.mkdir(parents=True, exist_ok=True)
                claim_b1r.write_text(
                    json.dumps({
                        "run_id": "r-b1r", "job_id": "job-b1r", "spawn_token": "T", "harness": "codex",
                        "backend": "wrapper", "workdir": str(repo.resolve()), "state": "RUNNING",
                        "pid": 0, "pgid": 0, "wrapper_pid": 0, "pid_file": str(pf_bad_type),
                    }),
                    encoding="utf-8",
                )
                with mock.patch.object(loopctl, "_pid_exists_syscall", return_value=True), \
                     mock.patch.object(loopctl, "_pgid_exists_syscall", return_value=True), \
                     mock.patch.object(loopctl, "_read_pid_command", return_value=(True, "sleep 999")), \
                     mock.patch.object(loopctl, "_pid_has_job_env_marker", return_value=False), \
                     mock.patch.object(loopctl, "_terminate_os_target") as mock_term_b1r:
                    # 1) Rival acquire blocked, original claim preserved
                    ok_acq_b1r, conf_b1r, _ = loopctl._acquire_workdir_writer_claim(
                        repo, repo, run_id="r-b1r", job_id="rival-b1r", harness="claude", backend="wrapper", force=False,
                    )
                    self.assertFalse(ok_acq_b1r, f"Rival MUST NOT take claim with corrupt pid_file field! {conf_b1r}")
                    self.assertTrue(any(c.get("liveness") == "UNKNOWN" for c in conf_b1r))
                    self.assertEqual(json.loads(claim_b1r.read_text(encoding="utf-8")).get("job_id"), "job-b1r")

                    # 2) Cancel fails closed: keeps RUNNING, keeps claim, 0 termination calls
                    ok_can_b1r, err_can_b1r = loopctl._request_cancel_and_stop_job(repo, rd_b1r, "job-b1r")
                    self.assertFalse(ok_can_b1r, "Cancel MUST fail closed on corrupt pid_file field!")
                    self.assertTrue(err_can_b1r)
                    self.assertEqual(mock_term_b1r.call_count, 0, "Corrupt pid_file MUST receive 0 termination calls!")
                    self.assertEqual(loopctl.load_manifest(rd_b1r)["jobs"][0]["status"], "RUNNING")
                    self.assertTrue(claim_b1r.exists(), "Failed cancel MUST keep writer claim!")

                    # 3) Uncertain launch verification fails closed
                    ok_unc_b1r, err_unc_b1r = loopctl._mark_slot_cancel_and_verify_uncertain_launch(
                        repo, rd_b1r, repo, job_id="job-b1r", spawn_token="T", harness="codex", pid_file=pf_bad_type,
                    )
                    self.assertFalse(ok_unc_b1r, "Uncertain launch MUST fail closed on corrupt pid_file field!")
                    self.assertTrue(err_unc_b1r)

                    # 4) Signoff gate: positive control PASSES with clean pid_file, BLOCKS specifically on corrupt pid_file (N1)
                    sha_b1r = "abc1234" * 5 + "abcde"
                    ev_so_b1r = [{
                        "event": "verifier_audit", "verdict": "PASS", "delivery_generation": 1,
                        "git_head_full": sha_b1r,
                    }]
                    m_so_clean = {
                        "phase": "POST_VERIFIER", "delivery_generation": 1, "verdict": "PASS",
                        "verdict_generation": 1, "verdict_head": sha_b1r[:7], "verdict_head_full": sha_b1r,
                        "verdict_event": "verifier_audit",
                        "jobs": [{**b1r_job, "status": "COMPLETED", "pid_file": str(root / "clean_absent.pid.json"), "delivery_synced": True, "delivery_commit_full": sha_b1r}],
                    }
                    m_so_b1r = {
                        **m_so_clean,
                        "jobs": [{**b1r_job, "status": "COMPLETED", "delivery_synced": True, "delivery_commit_full": sha_b1r}],
                    }
                    with mock.patch.object(loopctl, "git_head_full", return_value=sha_b1r), \
                         mock.patch.object(loopctl, "git_status_short_checked", return_value=(True, [], "")):
                        ok_so_clean, blk_clean, _ = loopctl._evaluate_signoff_gate(m_so_clean, ev_so_b1r, repo=repo, skip_ux=True)
                        self.assertTrue(ok_so_clean, f"Positive signoff control MUST pass! blockers={blk_clean}")
                        ok_so_b1r, blk_b1r, _ = loopctl._evaluate_signoff_gate(m_so_b1r, ev_so_b1r, repo=repo, skip_ux=True)
                    self.assertFalse(ok_so_b1r, "Signoff gate MUST block COMPLETED job with corrupt pid_file!")
                    self.assertTrue(any("job-b1r" in b and "UNKNOWN" in b for b in blk_b1r), f"Unexpected blockers: {blk_b1r}")

                # 5) Runtime lease cleanup guards (global + default pf.cleanup_runtime_dir) with ALL processes STOPPED (N2 + B2)
                with mock.patch.object(loopctl, "_pid_exists_syscall", return_value=False), \
                     mock.patch.object(loopctl, "_pgid_exists_syscall", return_value=False):
                    self.assertFalse(
                        loopctl._is_runtime_lease_active_global(
                            root / "rt_b1r",
                            {"state": "RELEASED", "worker_pid": 0, "worker_pgid": 0, "wrapper_pid": 0, "pid_file": str(root / "absent.pid.json")},
                            claude_all_checked=(True, [], ""),
                        ),
                        "Positive control: RELEASED lease with absent pid_file and stopped procs MUST be cleanable!",
                    )
                    self.assertTrue(
                        loopctl._is_runtime_lease_active_global(
                            root / "rt_b1r",
                            {"state": "RELEASED", "worker_pid": 0, "worker_pgid": 0, "wrapper_pid": 0, "pid_file": str(pf_bad_type)},
                            claude_all_checked=(True, [], ""),
                        ),
                        "Corrupt pid_file MUST block global runtime cleanup even when all OS probes report STOPPED!",
                    )

                # B1: Corrupt pid_file mixing bad child_pgid + different wrapper_pid sharing same-second lstart MUST send 0 signals!
                pf_mix = root / "mix_same_sec.pid.json"
                pf_mix.write_text(
                    json.dumps({"child_pgid": [44000], "wrapper_pid": 44002}),
                    encoding="utf-8",
                )
                rd_mix = root / "run_mix"
                rd_mix.mkdir()
                mix_job = {
                    "job_id": "job-mix", "harness": "codex", "backend": "wrapper", "mode": "write",
                    "workdir": str(repo), "status": "RUNNING", "pid": 0, "child_pgid": 0,
                    "wrapper_pid": 44000, "wrapper_lstart": "Mon Jan  1 00:00:00 2026",
                    "pid_file": str(pf_mix), "spawn_token": "tok-mix",
                }
                (rd_mix / loopctl.MANIFEST_FILE).write_text(
                    json.dumps({"run_id": "r-mix", "phase": "CODEX_EXECUTING", "delivery_generation": 1, "jobs": [mix_job]}),
                    encoding="utf-8",
                )
                with mock.patch.object(loopctl, "_pid_exists_syscall", side_effect=lambda p: p == 44002), \
                     mock.patch.object(loopctl, "_pgid_exists_syscall", return_value=False), \
                     mock.patch.object(loopctl, "_read_pid_lstart", return_value=(True, "Mon Jan  1 00:00:00 2026")), \
                     mock.patch.object(loopctl, "_read_pid_command", return_value=(True, "unrelated-daemon")), \
                     mock.patch.object(loopctl, "_pid_has_job_env_marker", return_value=False), \
                     mock.patch.object(loopctl, "_terminate_os_target") as mock_term_mix:
                    ok_mix, err_mix = loopctl._request_cancel_and_stop_job(repo, rd_mix, "job-mix")
                    self.assertFalse(ok_mix, "Mixed corrupt pid_file cancel MUST fail closed!")
                    self.assertIn("unreadable pid_file", err_mix)
                    self.assertEqual(mock_term_mix.call_count, 0, "Corrupt pid_file MUST NEVER target unrelated PID 44002!")
                    # B1: Foreign pid_file with conflicting spawn_token + real lstart of unrelated procs 44002/44003 -> 0 signals!
                    pf_foreign = root / "foreign_task.pid.json"
                    pf_foreign.write_text(
                        json.dumps({
                            "wrapper_pid": 44002, "child_pid": 44003, "child_pgid": 44002,
                            "wrapper_lstart": "Mon Jan  1 00:00:00 2026", "child_lstart": "Mon Jan  1 00:00:00 2026",
                            "spawn_token": "foreign",
                        }),
                        encoding="utf-8",
                    )
                    rd_for = root / "run_foreign"
                    rd_for.mkdir()
                    for_job = {
                        "job_id": "job-for", "harness": "codex", "backend": "wrapper", "mode": "write",
                        "workdir": str(repo), "status": "RUNNING", "pid": 44001, "child_pgid": 44000,
                        "wrapper_pid": 44000, "wrapper_lstart": "Sun Dec 31 23:00:00 2025",
                        "child_lstart": "Sun Dec 31 23:00:00 2025",
                        "pid_file": str(pf_foreign), "spawn_token": "own",
                    }
                    (rd_for / loopctl.MANIFEST_FILE).write_text(
                        json.dumps({"run_id": "r-for", "phase": "CODEX_EXECUTING", "delivery_generation": 1, "jobs": [for_job]}),
                        encoding="utf-8",
                    )
                    with mock.patch.object(loopctl, "_pid_exists_syscall", side_effect=lambda p: p in (44002, 44003)), \
                         mock.patch.object(loopctl, "_pgid_exists_syscall", side_effect=lambda g: g == 44002), \
                         mock.patch.object(loopctl, "_verify_pid_pgid_match", return_value=("MATCH", "")):
                        ok_for, _ = loopctl._request_cancel_and_stop_job(repo, rd_for, "job-for")
                        self.assertFalse(ok_for, "Foreign pid_file token conflict MUST fail closed!")
                        self.assertEqual(mock_term_mix.call_count, 0, "Foreign pid_file MUST send 0 signals!")

                        # Variant 2: legacy manifest lacking started_at/spawn_token/runtime_dir + conflicting PID override -> 0 signals!
                        leg_job = {
                            "job_id": "job-leg", "harness": "codex", "backend": "wrapper", "mode": "write",
                            "workdir": str(repo), "status": "RUNNING", "pid": 44001, "child_pgid": 0,
                            "wrapper_pid": 44000, "pid_file": str(pf_foreign),
                        }
                        rd_leg = root / "run_leg"
                        rd_leg.mkdir()
                        (rd_leg / loopctl.MANIFEST_FILE).write_text(
                            json.dumps({"run_id": "r-leg", "phase": "CODEX_EXECUTING", "delivery_generation": 1, "jobs": [leg_job]}),
                            encoding="utf-8",
                        )
                        ok_leg, _ = loopctl._request_cancel_and_stop_job(repo, rd_leg, "job-leg")
                        self.assertFalse(ok_leg, "Legacy conflicting PID override MUST fail closed!")
                        self.assertEqual(mock_term_mix.call_count, 0, "Legacy conflicting PID override MUST send 0 signals!")

                    # N3 mutation-proof: 3 independent SINGLE-field conflict checks (token-only, wrapper_pid-only, child_pid-only)
                    with mock.patch.object(loopctl, "_pid_exists_syscall", side_effect=lambda p: p in (44000, 44001, 44002, 44003)), \
                         mock.patch.object(loopctl, "_pgid_exists_syscall", side_effect=lambda g: g in (44000, 44002)), \
                         mock.patch.object(loopctl, "_verify_pid_pgid_match", return_value=("MATCH", "")):
                        # 1) Token-only conflict (identical PIDs, ONLY spawn_token differs)
                        pf_tok_only = root / "tok_only.pid.json"
                        pf_tok_only.write_text(json.dumps({
                            "wrapper_pid": 44000, "child_pid": 44001, "child_pgid": 44000,
                            "wrapper_lstart": "Sun Dec 31 23:00:00 2025", "child_lstart": "Sun Dec 31 23:00:00 2025",
                            "spawn_token": "foreign",
                        }), encoding="utf-8")
                        self.assertEqual(
                            loopctl._load_pid_file_checked({**for_job, "pid_file": str(pf_tok_only)})[0],
                            "UNREADABLE",
                            "Token-only conflict MUST mark pid_file UNREADABLE!",
                        )
                        # 2) Wrapper-PID-only conflict (identical spawn_token & child_pid, ONLY wrapper_pid differs)
                        pf_wp_only = root / "wp_only.pid.json"
                        pf_wp_only.write_text(json.dumps({
                            "wrapper_pid": 44002, "child_pid": 44001, "child_pgid": 44000,
                            "spawn_token": "own",
                        }), encoding="utf-8")
                        self.assertEqual(
                            loopctl._read_pid_file_snapshot({**for_job, "pid_file": str(pf_wp_only)})[3],
                            "UNREADABLE",
                            "Wrapper-PID-only conflict MUST mark snapshot UNREADABLE!",
                        )
                        # 3) Child-PID-only conflict (identical spawn_token & wrapper_pid, ONLY child_pid differs)
                        pf_cp_only = root / "cp_only.pid.json"
                        pf_cp_only.write_text(json.dumps({
                            "wrapper_pid": 44000, "child_pid": 44003, "child_pgid": 44000,
                            "spawn_token": "own",
                        }), encoding="utf-8")
                        self.assertEqual(
                            loopctl._read_pid_file_snapshot({**for_job, "pid_file": str(pf_cp_only)})[3],
                            "UNREADABLE",
                            "Child-PID-only conflict MUST mark snapshot UNREADABLE!",
                        )

                        # B1-R end-to-end: startup pollution (stale pid_file lacking spawn_token/wrapper_pid) + late real pid_file + cancel -> 0 signals to 44002!
                        pf_stale = root / "stale_start.pid.json"
                        pf_stale.write_text(json.dumps({
                            "child_pid": 44003, "child_pgid": 44002,
                            "child_lstart": "Mon Jan  1 00:00:00 2026",
                        }), encoding="utf-8")
                        spec_b1r = root / "b1r_start.spec.json"
                        spec_b1r.write_text(json.dumps({"job_id": "job-b1r-s", "spawn_token": "tok-real-s"}), encoding="utf-8")
                        fake_wp_s = mock.Mock()
                        fake_wp_s.pid = 55500
                        fake_wp_s.poll.return_value = 0
                        with mock.patch.object(loopctl.subprocess, "Popen", return_value=fake_wp_s):
                            _, _, sp_pid, sp_pgid, sp_wpid, _, sp_clstart = loopctl._launch_wrapper_process(
                                spec_b1r, use_tmux=False, tmux_sess="", repo=repo, win_name="w",
                                workdir=repo, pid_file=pf_stale, exit_file=root / "b1r_s.exit.json",
                                run_id="r-b1r-s", proc_env=dict(os.environ), poll_sec=0.05, read_lstarts=True,
                            )
                        self.assertNotEqual(sp_pid, 44003, "Startup polling MUST NOT adopt stale pid_file lacking wrapper_pid/spawn_token!")
                        self.assertNotEqual(sp_pgid, 44002)
                        self.assertEqual(sp_clstart, "")

                        # Even if a manifest was ALREADY polluted with 44003/44002 + real lstart and real pid_file later arrives -> 0 signals to 44002!
                        pf_real_late = root / "real_late.pid.json"
                        pf_real_late.write_text(json.dumps({
                            "wrapper_pid": 55500, "child_pid": 55501, "child_pgid": 55500,
                            "spawn_token": "tok-real-s",
                        }), encoding="utf-8")
                        rd_pol = root / "run_polluted"
                        rd_pol.mkdir()
                        pol_job = {
                            "job_id": "job-pol", "harness": "codex", "backend": "wrapper", "mode": "write",
                            "workdir": str(repo), "status": "RUNNING", "pid": 44003, "child_pgid": 44002,
                            "wrapper_pid": 55500, "child_lstart": "Mon Jan  1 00:00:00 2026",
                            "pid_file": str(pf_real_late), "spawn_token": "tok-real-s",
                        }
                        (rd_pol / loopctl.MANIFEST_FILE).write_text(
                            json.dumps({"run_id": "r-pol", "phase": "CODEX_EXECUTING", "delivery_generation": 1, "jobs": [pol_job]}),
                            encoding="utf-8",
                        )
                        ok_pol, _ = loopctl._request_cancel_and_stop_job(repo, rd_pol, "job-pol")
                        self.assertFalse(ok_pol, "Conflicted polluted manifest MUST fail closed!")
                        self.assertEqual(mock_term_mix.call_count, 0, "Conflicted lstart MUST NEVER authorize killing PGID 44002!")

                    # Even with valid pid_file overriding wrapper_pid=44002 (no wrapper_lstart), NEVER bind 44000's lstart to 44002!
                    pf_diff_wp = root / "diff_wp.pid.json"
                    pf_diff_wp.write_text(json.dumps({"wrapper_pid": 44002}), encoding="utf-8")
                    ent_diff = loopctl._verify_job_entities_identity(
                        {**mix_job, "pid_file": str(pf_diff_wp)}, pid=0, pgid=0, wrapper_pid=44002,
                    )
                    self.assertEqual(ent_diff["wrapper"][0], "UNKNOWN", "Old wrapper_lstart MUST NOT bind to different wrapper_pid!")

                # B2 + N3: Independent PID overflow check (NO list!), stopped-proc UNREADABLE cleanup guard, and startup polling guard
                pf_neg = root / "neg_wp.pid.json"
                pf_neg.write_text(json.dumps({"wrapper_pid": -1}), encoding="utf-8")
                pf_over = root / "over_pid.pid.json"
                pf_over.write_text(json.dumps({"child_pid": 2**100}), encoding="utf-8")
                self.assertEqual(_common.read_pid_file_checked(pf_neg)[0], "UNREADABLE")
                self.assertEqual(_common.read_pid_file_checked(pf_over)[0], "UNREADABLE")
                rt_root_b2 = root / "rt_b2_root"
                rt_dir_b2 = rt_root_b2 / "run-b2" / "job-b2"
                rt_dir_b2.mkdir(parents=True)
                loopctl.pf.write_runtime_lease(
                    rt_dir_b2, job_id="job-b2", harness="codex", backend="wrapper",
                    state="RELEASED", pid_file=str(pf_neg),
                )
                loopctl.pf.update_runtime_lease(
                    rt_dir_b2, expected_job_id="job-b2", wrapper_pid=44001,
                )
                # Case A: live wrapper_pid + negative pid_file
                with mock.patch.object(loopctl.pf, "_pid_exists_fast", side_effect=lambda p: p == 44001), \
                     mock.patch.object(loopctl.pf, "_pgid_exists_fast", return_value=False):
                    self.assertFalse(loopctl.pf.cleanup_runtime_dir(rt_dir_b2, runtime_root=rt_root_b2))
                # Case B (N3 mutation-proof): ALL processes STOPPED + unreadable pid_file -> MUST STILL block deletion!
                with mock.patch.object(loopctl.pf, "_pid_exists_fast", return_value=False), \
                     mock.patch.object(loopctl.pf, "_pgid_exists_fast", return_value=False):
                    self.assertFalse(
                        loopctl.pf.cleanup_runtime_dir(rt_dir_b2, runtime_root=rt_root_b2),
                        "cleanup_runtime_dir MUST block deletion on UNREADABLE pid_file even when all OS probes report STOPPED!",
                    )
                self.assertTrue(rt_dir_b2.exists(), "Protected runtime dir MUST remain intact!")
                # Positive control: clean absent pid_file + all procs stopped -> cleanup_runtime_dir succeeds
                rt_dir_b2_ok = rt_root_b2 / "run-b2" / "job-b2-clean"
                rt_dir_b2_ok.mkdir(parents=True)
                loopctl.pf.write_runtime_lease(
                    rt_dir_b2_ok, job_id="job-b2-clean", harness="codex", backend="wrapper",
                    state="RELEASED", pid_file=str(root / "absent_b2.pid.json"),
                )
                with mock.patch.object(loopctl.pf, "_pid_exists_fast", return_value=False), \
                     mock.patch.object(loopctl.pf, "_pgid_exists_fast", return_value=False):
                    self.assertTrue(loopctl.pf.cleanup_runtime_dir(rt_dir_b2_ok, runtime_root=rt_root_b2))
                self.assertFalse(rt_dir_b2_ok.exists())

                # N3 direct startup polling guard: corrupt pid_file during non-tmux startup MUST NOT adopt child_pid=12345
                spec_poll = root / "poll.spec.json"
                spec_poll.write_text(json.dumps({"job_id": "j-poll", "spawn_token": "tok-poll"}), encoding="utf-8")
                pf_poll_bad = root / "poll_bad.pid.json"
                pf_poll_bad.write_text(json.dumps({"child_pid": 12345, "child_pgid": [12345]}), encoding="utf-8")
                ex_poll = root / "poll_bad.exit.json"
                fake_proc = mock.Mock()
                fake_proc.pid = 55500
                fake_proc.poll.return_value = 0
                with mock.patch.object(loopctl.subprocess, "Popen", return_value=fake_proc):
                    _, _, p_tpid, p_tpgid, p_wpid, _, _ = loopctl._launch_wrapper_process(
                        spec_poll, use_tmux=False, tmux_sess="", repo=repo, win_name="w",
                        workdir=repo, pid_file=pf_poll_bad, exit_file=ex_poll, run_id="r-poll",
                        proc_env=dict(os.environ), poll_sec=0.1, read_lstarts=False,
                    )
                self.assertEqual((p_tpid, p_tpgid, p_wpid), (55500, 55500, 55500), "Startup polling MUST reject corrupt pid_file!")

                # B4: materialize_claude_runtime MUST refuse degraded runtime when user settings.json has invalid UTF-8
                bad_claude_cfg = root / "bad_claude_settings.json"
                bad_claude_cfg.write_bytes(
                    b'{"permissions":{"deny":["Bash(rm:*)"]},"hooks":{"PreToolUse":[{"matcher":"*"}]},"note":"bad-\xff"}\n'
                )
                with mock.patch.object(loopctl.pf, "_load_provider_raw_config", return_value=({"id": "p1", "name": "P1"}, {"env": {"ANTHROPIC_API_KEY": "sk-test"}})):
                    with self.assertRaises(ValueError):
                        loopctl.pf.materialize_claude_runtime(
                            "p1", run_slug="r-b4", job_id="j-b4",
                            user_settings_path=bad_claude_cfg, runtime_root=rt_root_b2, dry_run=True,
                        )
                    ok_b4 = loopctl.pf.materialize_claude_runtime(
                        "p1", run_slug="r-b4", job_id="j-b4-ok",
                        user_settings_path=root / "absent_claude_settings.json", runtime_root=rt_root_b2, dry_run=True,
                    )
                    self.assertEqual(ok_b4["harness"], "claude")

                # B3: Corrupt UTF-8 board.json blocks signoff & refuses overwrite; corrupt heavy_slots.json refuses slot grant/overwrite
                import coordinator_ops as cop_mod
                import workflow_board as wb_mod

                rd_b3 = root / "run_b3"
                rd_b3.mkdir()
                bad_board = rd_b3 / wb_mod.BOARD_FILENAME
                bad_board_bytes = b'{"tasks": [{"id": "T-1", "title": "bad-\xff"}], "findings": [{"id": "F-1", "severity": "BLOCKING", "status": "open"}]}\n'
                bad_board.write_bytes(bad_board_bytes)
                with self.assertRaises(wb_mod.BoardError):
                    wb_mod.add_task(rd_b3, "new task")
                self.assertEqual(bad_board.read_bytes(), bad_board_bytes, "Corrupt board.json MUST NOT be overwritten!")
                with mock.patch.object(loopctl, "git_head_full", return_value=sha_b1r), \
                     mock.patch.object(loopctl, "git_status_short_checked", return_value=(True, [], "")):
                    ok_so_b3, blk_b3, _ = loopctl._evaluate_signoff_gate(
                        {**m_so_clean, "jobs": []}, ev_so_b1r, repo=repo, run_dir=rd_b3, skip_ux=True,
                    )
                self.assertFalse(ok_so_b3, "Corrupt board.json MUST block signoff!")
                self.assertTrue(any("任务板文件损坏" in b for b in blk_b3), f"Unexpected blockers: {blk_b3}")

                bad_slots = repo / ".agent-loop" / cop_mod.SLOTS_FILENAME
                bad_slots.parent.mkdir(parents=True, exist_ok=True)
                bad_slots_bytes = b'{"capacity": 1, "holders": [{"owner": "live-\xff", "pid": 0}]}\n'
                bad_slots.write_bytes(bad_slots_bytes)
                with self.assertRaises(cop_mod.CoordinatorOpsError):
                    cop_mod.slot_request(repo, "rival-slot-owner")
                self.assertEqual(bad_slots.read_bytes(), bad_slots_bytes, "Corrupt heavy_slots.json MUST NOT be overwritten!")

                claim_b1r.unlink(missing_ok=True)

                # ── B2a: writer claim with invalid UTF-8 byte still blocks rival and resists non-owner release ──
                claim_path = loopctl._writer_claim_path(repo, repo)
                claim_path.parent.mkdir(parents=True, exist_ok=True)
                claim_bytes = (
                    f'{{"run_id":"r1","job_id":"owner-job","spawn_token":"tok-own","harness":"codex",'
                    f'"backend":"wrapper","workdir":{json.dumps(str(repo.resolve()))},'
                    f'"state":"STARTING","owner_pid":{os.getpid()},"session_name":"bad-'
                ).encode("utf-8") + b'\xff-sess"}'
                claim_path.write_bytes(claim_bytes)
                ok_acq, conflicts_a, _ = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="r1", job_id="rival-job", harness="claude", backend="wrapper", force=False,
                )
                self.assertFalse(ok_acq, "Rival MUST NOT overwrite live claim containing bad UTF-8 byte!")
                self.assertTrue(any(c.get("liveness") == "ALIVE" for c in conflicts_a), f"conflicts={conflicts_a}")
                self.assertFalse(loopctl._release_workdir_writer_claim(repo, repo, job_id="rival-job", spawn_token="tok-rival"))
                self.assertTrue(claim_path.exists(), "Non-owner MUST NOT unlink live claim with bad UTF-8 byte!")

                # ── B2b: corrupt/unreadable writer claim blocks acquire, reports conflict, resists release, and reports claim_released=False ──
                claim_path.write_bytes(b"{corrupt-claim")
                ok_acq_c, conflicts_c, _ = loopctl._acquire_workdir_writer_claim(
                    repo, repo, run_id="r1", job_id="rival-job", harness="claude", backend="wrapper", force=False,
                )
                self.assertFalse(ok_acq_c)
                self.assertTrue(any(c.get("reason") == "unreadable_writer_claim" for c in conflicts_c))
                confs_scan = loopctl.find_active_write_conflicts(
                    repo, {"jobs": []}, repo, claude_agents_checked=(True, [], "")
                )
                self.assertTrue(any(c.get("reason") == "unreadable_writer_claim" for c in confs_scan))
                self.assertFalse(loopctl._release_workdir_writer_claim(repo, repo, job_id="owner-job", spawn_token="tok-own"))
                self.assertTrue(claim_path.exists(), "Unreadable claim file MUST NEVER be unlinked by release!")

                rd_b2 = root / "run_b2"
                rd_b2.mkdir()
                (rd_b2 / loopctl.MANIFEST_FILE).write_text(
                    json.dumps({
                        "run_id": "r-b2", "phase": "CODEX_EXECUTING", "delivery_generation": 1,
                        "jobs": [{"job_id": "owner-job", "harness": "codex", "backend": "wrapper", "mode": "write", "workdir": str(repo), "status": "RUNNING"}],
                    }),
                    encoding="utf-8",
                )
                with mock.patch.object(loopctl, "_probe_job_liveness", return_value=("STOPPED", "")), \
                     mock.patch.object(loopctl, "render_dialogue", return_value=None):
                    term_res = loopctl._update_job_terminal_state(
                        repo, rd_b2, "owner-job", reason="COMPLETED", sid="", log_path=None,
                    )
                self.assertFalse(term_res["claim_released"], "Unreadable claim MUST report claim_released=False!")
                self.assertTrue(claim_path.exists(), "Unreadable claim MUST remain on disk after terminal update!")

                # T1: Terminal update MUST pass spawn_token so same job_id with different token is NEVER released
                claim_path.write_text(
                    json.dumps({
                        "run_id": "r-b2", "job_id": "owner-job", "spawn_token": "tok-NEW",
                        "harness": "codex", "backend": "wrapper", "workdir": str(repo.resolve()), "state": "RUNNING",
                    }),
                    encoding="utf-8",
                )
                (rd_b2 / loopctl.MANIFEST_FILE).write_text(
                    json.dumps({
                        "run_id": "r-b2", "phase": "CODEX_EXECUTING", "delivery_generation": 1,
                        "jobs": [{"job_id": "owner-job", "spawn_token": "tok-OLD", "harness": "codex", "backend": "wrapper", "mode": "write", "workdir": str(repo), "status": "RUNNING"}],
                    }),
                    encoding="utf-8",
                )
                with mock.patch.object(loopctl, "_probe_job_liveness", return_value=("STOPPED", "")), \
                     mock.patch.object(loopctl, "render_dialogue", return_value=None):
                    term_tok = loopctl._update_job_terminal_state(
                        repo, rd_b2, "owner-job", reason="COMPLETED", sid="", log_path=None,
                    )
                self.assertFalse(term_tok["claim_released"], "Mismatched spawn_token claim MUST NOT be released!")
                self.assertTrue(claim_path.exists())

                # ── B2c: exit_file with invalid UTF-8 + group_stopped=false (and corrupt exit_file) -> UNKNOWN ──
                ef_bad = root / "bad_utf8.exit.json"
                ef_bad.write_bytes(b'{"exit_code": 0, "group_stopped": false, "msg": "bad-\xff"}')
                st_ex1, _ = loopctl._probe_writer_claim_state({
                    "job_id": "j-ex1", "harness": "codex", "backend": "wrapper",
                    "workdir": str(repo), "status": "RUNNING", "exit_file": str(ef_bad),
                })
                self.assertEqual(st_ex1, "UNKNOWN", "exit_file with bad UTF-8 & group_stopped=false MUST be UNKNOWN!")
                ef_corrupt = root / "corrupt.exit.json"
                ef_corrupt.write_bytes(b"{corrupt")
                st_ex2, _ = loopctl._probe_writer_claim_state({
                    "job_id": "j-ex2", "harness": "codex", "backend": "wrapper",
                    "workdir": str(repo), "status": "RUNNING", "exit_file": str(ef_corrupt),
                })
                self.assertEqual(st_ex2, "UNKNOWN", "Corrupt exit_file MUST be UNKNOWN!")

                # ── N1: _iter_tail_json_records is a lazy generator (not a list) ──
                it = loopctl._iter_tail_json_records(['{"a": 1}\n', 'not-json\n', '{"a": 2}\n'])
                self.assertIsInstance(it, types.GeneratorType)
                self.assertEqual(list(it), [{"a": 1}, {"a": 2}])

                # ── N8 + N3: atomic_write_text uses fchmod before close and write_json_atomic fsyncs by default ──
                sec_file = root / "secret.json"
                fchmod_calls: list[int] = []
                fsync_calls: list[int] = []
                orig_fchmod = os.fchmod
                orig_fsync = os.fsync
                with mock.patch.object(_common.os, "fchmod", side_effect=lambda fd, m: (fchmod_calls.append(m), orig_fchmod(fd, m))), \
                     mock.patch.object(_common.os, "fsync", side_effect=lambda fd: (fsync_calls.append(fd), orig_fsync(fd))):
                    _common.write_json_atomic(sec_file, {"k": 1}, mode=0o600)
                self.assertEqual(fchmod_calls, [0o600], "atomic_write_text MUST call os.fchmod on open fd!")
                self.assertGreaterEqual(len(fsync_calls), 1, "write_json_atomic MUST fsync by default!")
                self.assertEqual(sec_file.stat().st_mode & 0o777, 0o600)
            finally:
                if old_wr is None:
                    os.environ.pop("HARNESS_LOOP_WRITERS_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_WRITERS_DIR"] = old_wr


if __name__ == "__main__":
    unittest.main()
