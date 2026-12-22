#!/usr/bin/env python3
"""Guards for the role split: Claude coordinates, Codex writes/reviews, Gemini plans and writes ordinary code."""
import os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import loopctl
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
