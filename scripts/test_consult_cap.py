#!/usr/bin/env python3
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
import loopctl  # noqa: E402


def _init_git_repo(repo: Path, rel_file: str) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    target = repo / rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", rel_file], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


class TestConsultRoundCap(unittest.TestCase):
    def test_auto_detects_tooling_scope_and_caps_at_two_effective_rounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo, "scripts/release/gate.mjs")
            manifest = {
                "jobs": [
                    {"mode": "consult", "harness": "codex", "workdir": str(repo), "branch": "main", "status": "DONE", "started_at": loopctl.now_iso()},
                    {"mode": "consult", "harness": "codex", "workdir": str(repo), "branch": "main", "status": "FAILED", "started_at": loopctl.now_iso()},
                    {"mode": "consult", "harness": "codex", "workdir": str(repo), "branch": "main", "status": "TIMEOUT", "started_at": loopctl.now_iso()},
                ]
            }
            under = loopctl._evaluate_consult_round_cap(
                manifest, to_harness="codex", workdir=repo, branch="main", explicit_max=None, explicit_scope="auto",
            )
            self.assertEqual(under["review_scope"], "tooling")
            self.assertEqual(under["max_consult_rounds"], 2)
            self.assertEqual(under["consult_rounds"], 1)
            self.assertFalse(under["exceeded"])

            manifest["jobs"].append(
                {"mode": "consult", "harness": "codex", "workdir": str(repo), "branch": "main", "status": "DONE", "started_at": loopctl.now_iso()}
            )
            at_cap = loopctl._evaluate_consult_round_cap(
                manifest, to_harness="codex", workdir=repo, branch="main", explicit_max=None, explicit_scope="auto",
            )
            self.assertEqual(at_cap["consult_rounds"], 2)
            self.assertTrue(at_cap["exceeded"])

    def test_business_scope_caps_at_two_rounds_default_timeout_300_and_cli_blocks_without_force(self) -> None:
        self.assertEqual(loopctl.DEFAULT_CONSULT_ROUNDS_TOOLING, 2)
        self.assertEqual(loopctl.DEFAULT_CONSULT_ROUNDS_BUSINESS, 2)
        self.assertEqual(loopctl.DEFAULT_CONSULT_TIMEOUT_SECONDS, 300)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo, "apps/api/src/orders.ts")
            init_res = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS_DIR / "loopctl.py"), "init",
                    "--repo", str(repo), "--slug", "demo", "--json",
                ],
                capture_output=True, text=True, check=True,
            )
            init_payload = json.loads(init_res.stdout)
            run_dir = Path(init_payload["run_dir"])
            manifest_path = run_dir / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["jobs"] = [
                {"mode": "consult", "harness": "codex", "workdir": str(repo), "branch": "main", "status": "DONE", "started_at": loopctl.now_iso()},
                {"mode": "consult", "harness": "codex", "workdir": str(repo), "branch": "main", "status": "DONE", "started_at": loopctl.now_iso()},
            ]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            blocked = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS_DIR / "loopctl.py"), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "codex", "--prompt", "review diff", "--json",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(blocked.returncode, 2, msg=f"stdout={blocked.stdout} stderr={blocked.stderr}")
            payload = json.loads(blocked.stdout)
            self.assertEqual(payload["ok"], False)
            self.assertEqual(payload["exit_reason_code"], "MAX_CONSULT_ROUNDS")
            self.assertEqual(payload["next_action"], "complete_in_current_harness")
            self.assertEqual(payload["review_scope"], "business")
            self.assertEqual(payload["consult_rounds"], 2)
            self.assertEqual(payload["max_consult_rounds"], 2)
            self.assertIn("current host harness", payload["error"])

            dry = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS_DIR / "loopctl.py"), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "codex", "--prompt", "review diff", "--dry-run", "--json",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(dry.returncode, 0)
            dry_payload = json.loads(dry.stdout)
            self.assertEqual(dry_payload["timeout_sec"], 300)


if __name__ == "__main__":
    unittest.main()
