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

    def test_refactor_invariants_notify_empty_manifest_local_tz_lazy_html_sse_lock(self) -> None:
        import datetime as _dt
        from unittest import mock

        # N4: _now_iso() returns local timezone offset (matching datetime.now().astimezone())
        local_sample = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        ts = ls_mod._now_iso()
        self.assertEqual(ts[-6:], local_sample[-6:], f"_now_iso() must preserve local tz offset: {ts} vs {local_sample}")

        # N6: Importing workbench_ui performs zero disk reads until HTML is requested
        probe_script = (
            "import sys; sys.path.insert(0, 'scripts'); "
            "import workbench_ui; "
            "assert workbench_ui._WORKBENCH_HTML_CACHE is None, 'HTML read eagerly at import!'; "
            "assert len(workbench_ui.WORKBENCH_HTML) > 1000; "
            "assert workbench_ui._WORKBENCH_HTML_CACHE is not None"
        )
        p = subprocess.run(
            [sys.executable, "-B", "-c", probe_script],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

        # N3 + N7: update_notify_config persists into empty `{}` manifest & catches OSError; _format_sse_frame avoids subscriber copy
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            run_dir = repo / ".agent-loop" / "runs" / "r-empty"
            run_dir.mkdir(parents=True)
            m_path = run_dir / "manifest.json"
            m_path.write_text("{}\n", encoding="utf-8")
            srv = ls_mod.LiveServer(repo, run_dir, port=0)
            try:
                srv.update_notify_config({"webhook_url": "https://example.invalid/hook", "enable_macos": True})
                saved = json.loads(m_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["notify_config"]["webhook_url"], "https://example.invalid/hook")
                self.assertTrue(saved["notify_config"]["enable_macos"])

                with mock.patch.object(ls_mod, "write_json_atomic", side_effect=OSError("disk full")):
                    cfg = srv.update_notify_config({"enable_macos": False})
                    self.assertFalse(cfg["enable_macos"])

                # N7: _format_sse_frame serializes outside _sse_lock without touching _sse_subscribers
                seq_before = srv._sse_seq
                frame = srv._format_sse_frame("heartbeat", {"ts": ts})
                self.assertEqual(srv._sse_seq, seq_before + 1)
                self.assertIn("event: heartbeat\n", frame)
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
