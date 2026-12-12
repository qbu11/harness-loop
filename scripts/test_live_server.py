#!/usr/bin/env python3
"""Isolated end-to-end tests for live_server.py (Loopback Hook HTTP receiver, Live Dashboard, Notify)."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import live_server as ls_mod
import loopctl

LOOPCTL = SCRIPTS_DIR / "loopctl.py"


class TestLiveServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-live-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        (self.repo / "hello.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "hello.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "init", "--repo", str(self.repo), "--slug", "live-demo", "--json"],
            capture_output=True, text=True, check=True,
        )
        self.run_dir = loopctl.resolve_run_dir(self.repo, None)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_live_server_hook_auth_debounce_dashboard_and_snippets(self) -> None:
        srv = ls_mod.LiveServer(self.repo, self.run_dir, port=0, debounce_sec=0.05)
        info = srv.start_background()
        try:
            # Metadata file must be 0600 on POSIX
            if os.name == "posix":
                mode = os.stat(info["metadata_file"]).st_mode & 0o777
                self.assertEqual(mode, 0o600)

            # 1. Missing/wrong bearer token returns 401
            bad_req = urllib.request.Request(
                info["hook_url"],
                data=json.dumps({"harness": "claude", "event_type": "PreToolUse"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            # 2. Valid bearer token ingests event and persists after debounce
            good_req = urllib.request.Request(
                info["hook_url"],
                data=json.dumps({"harness": "claude", "session_id": "s-1", "event_type": "PreToolUse", "tool_name": "Edit"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {info['token']}"},
                method="POST",
            )
            with urllib.request.urlopen(good_req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["entry"]["status"], "running")

            time.sleep(0.15)
            persisted = json.loads((self.run_dir / ls_mod.LIVE_HOOKS_FILE).read_text(encoding="utf-8"))
            self.assertEqual(persisted["version"], ls_mod.HOOK_STORE_VERSION)
            self.assertIn("s-1", persisted["sessions"])

            # 3. Dashboard HTML and /api/state JSON work
            with urllib.request.urlopen(info["dashboard_url"] + "/", timeout=3) as r_html:
                html = r_html.read().decode("utf-8")
                self.assertIn("harness-loop 实时控制台", html)
            with urllib.request.urlopen(info["dashboard_url"] + "/api/state", timeout=3) as r_state:
                st = json.loads(r_state.read().decode("utf-8"))
                self.assertTrue(st["ok"])
                self.assertEqual(st["slug"], "live-demo")
                self.assertIn("s-1", st["hooks"]["sessions"])

            # 4. Hook snippets include 1.5s backstop
            snips = ls_mod.generate_hook_snippets(info["hook_url"], info["token"])
            self.assertIn("--max-time 1.5", snips["generic_shell"])
            self.assertIn("PreToolUse", snips["claude_settings_json"]["hooks"])
        finally:
            srv.stop()

    def test_notify_webhook_and_graceful_degradation(self) -> None:
        received: list[dict] = []

        class Receiver(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or "0")
                received.append(json.loads(self.rfile.read(n).decode("utf-8")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            res = ls_mod.dispatch_notification(
                "Wave Done", "All 2 jobs completed", level="info", webhook_url=f"http://127.0.0.1:{port}/hook"
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["title"], "Wave Done")
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Unreachable endpoint degrades gracefully without raising
        degraded = ls_mod.dispatch_notification(
            "Fail test", "unreachable", webhook_url="http://127.0.0.1:1/dead", timeout_sec=0.5
        )
        self.assertFalse(degraded["ok"])
        self.assertFalse(degraded["channels"]["webhook"]["ok"])


if __name__ == "__main__":
    unittest.main()
