#!/usr/bin/env python3
"""Guards for this machine's role split: Claude coordinates, Codex writes/reviews, Gemini only advises."""
import subprocess, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import loopctl
import scenes_handoff as sh

ROOT = Path(__file__).resolve().parent.parent


class LocalDefaultsTest(unittest.TestCase):
    def test_default_roster(self):
        a = loopctl.build_parser().parse_args(["init", "--slug", "x"])
        self.assertEqual((a.architect, a.executor, a.verifier, a.advisor), ("claude", "codex", "claude", "agy"))

    def test_gemini_adapter_refuses_writes_and_resume(self):
        argv = loopctl.build_delegate_argv("agy", ROOT, "改代码")
        self.assertTrue(argv[0].endswith("bin/agy-advisor"))
        r = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("只做顾问", r.stderr)
        r = subprocess.run(loopctl.build_consult_argv("agy", ROOT, "问题", session_id="abc"), capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)

    def test_only_codex_gets_write_work(self):
        self.assertEqual(sh.load_scene("work")["prefer"], ["codex"])
        self.assertEqual(sh.load_scene("plan")["prefer"], ["agy"])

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
        self.assertIn(body, (ROOT / "SKILL.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
