#!/usr/bin/env python3
"""Guards for the role split: Claude coordinates, Codex writes/reviews, Gemini plans and writes ordinary code."""
import os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import loopctl
import harness_registry as hr
import scenes_handoff as sh
import workspace_ops as wops

ROOT = Path(__file__).resolve().parent.parent


class LocalDefaultsTest(unittest.TestCase):
    def test_default_roster(self):
        a = loopctl.build_parser().parse_args(["init", "--slug", "x"])
        self.assertEqual((a.architect, a.executor, a.verifier, a.advisor), ("claude", "codex", "claude", "agy"))

    def test_gemini_goes_through_bridge(self):
        argv = loopctl.build_delegate_argv("agy", ROOT, "改代码")
        self.assertTrue(argv[0].endswith("bin/agy-bridge"))
        r = subprocess.run(loopctl.build_consult_argv("agy", ROOT, "问题", session_id="abc"), capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)

    def test_scene_routing(self):
        self.assertEqual(sh.load_scene("work")["prefer"], ["codex", "agy"])
        self.assertEqual(sh.load_scene("plan")["prefer"], ["carbon", "agy"])
        self.assertEqual(sh.load_scene("review")["prefer"], ["codex"])

    def test_no_write_dispatch_on_main(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HARNESS_LOOP_ALLOW_MAIN": ""}):
            subprocess.run(["git", "init", "-q", "-b", "main", d], check=True)
            with self.assertRaises(wops.WorkspaceError):
                wops.require_work_branch(Path(d))
            subprocess.run(["git", "-C", d, "switch", "-q", "-c", "feat/x"], check=True)
            wops.require_work_branch(Path(d))

    def test_every_write_entry_point_refuses_main(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HARNESS_LOOP_ALLOW_MAIN": ""}):
            repo = Path(d).resolve()
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
            reg = {"members": {"codex": {"kind": "codex", "cmd": ["true"]}}, "tested": {}, "scenes": {}}
            with self.assertRaisesRegex(wops.WorkspaceError, "main"):
                hr.call_registered_member(reg, "codex", folder=str(repo), prompt="x", write=True)
            with mock.patch.object(hr, "load_registry", lambda auto_scan=False: reg), self.assertRaisesRegex(wops.WorkspaceError, "main"):
                sh.run_cast("work", repo, "x", to_members=["codex"], force=True)
            cli = [sys.executable, "-B", str(ROOT / "scripts" / "loopctl.py")]
            subprocess.run([*cli, "init", "--repo", str(repo), "--slug", "g", "--json"], check=True, capture_output=True)
            for cmd in (["delegate", "--from", "claude", "--to", "codex", "--no-tmux"], ["dispatch-cc"], ["send-cc"]):
                r = subprocess.run([*cli, *cmd, "--repo", str(repo), "--prompt", "x", "--dry-run"], capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0, cmd)
                self.assertIn("Refusing to dispatch write work on main", r.stderr, cmd)

    def test_review_uses_registry_model_and_raises_effort(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d).resolve()
            subprocess.run(["git", "init", "-q", "-b", "feat/x", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
            (repo / "billing.py").write_text("x")
            reg = {"members": {"codex": {"kind": "codex", "cmd": ["true"], "model": "writer"}}, "tested": {},
                   "scenes": {"review": {"set": {"codex": {"model": "reviewer", "effort": "high"}}}}}
            seen = {}
            def call(_reg, name, **kw):
                seen.update(kw)
                return {"answer": "ok", "session": "s"}
            with mock.patch.object(hr, "load_registry", lambda auto_scan=False: reg), mock.patch.object(hr, "call_registered_member", call), \
                    mock.patch.object(hr, "check_member_cooldown", lambda *a, **k: None), mock.patch.object(hr, "note_member_success", lambda *a: None):
                sh.run_cast("review", repo, "x", to_members=["codex"])
                self.assertEqual(sh.review_defaults("codex", repo), ("reviewer", "xhigh"))
            self.assertEqual((seen["model"], seen["effort"], seen["write"]), ("reviewer", "xhigh", False))
        src = (ROOT / "scripts" / "loopctl.py").read_text(encoding="utf-8")
        self.assertIn("review_defaults(", src[src.index("def cmd_consult("):src.index("def cmd_consult(") + 12000])

    def test_spoken_gemini_names_reach_real_members(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "registry.json"; p.write_text("{}")
            reg = {"members": {n: {} for n in ("codex", "agy", "helium", "carbon")}}
            with mock.patch.object(hr, "config_path", lambda: p), mock.patch.object(hr, "load_registry", lambda auto_scan=False: reg):
                for text, want in (("也让 Gemini 独立出一份方案", ["carbon"]), ("这块交给 Gemini 去做", ["agy"]), ("这块交给 Neon 去做", ["agy"]), ("这块交给 Helium 去做", ["helium"])):
                    self.assertEqual(sh.match_spoken_scene(text)["targets"], want, text)

    def test_sensitive_paths_raise_review_effort(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            subprocess.run(["git", "init", "-q", d], check=True)
            (repo / "table.py").write_text("x")
            self.assertEqual(sh.bump_review_effort("high", repo), "high")
            (repo / "billing.py").write_text("x")
            self.assertEqual(sh.bump_review_effort("high", repo), "xhigh")

    def test_docs_and_snippet_agree(self):
        body = loopctl.AGENTS_SNIPPET.split("\n\n", 1)[1].split("<!--")[0].strip()
        self.assertIn(body, (ROOT / "references" / "full-guide.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
