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
os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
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

        # N6: Importing full CLI chain (`loopctl -> v2_cli -> live_server -> workbench_ui`) performs ZERO HTML disk reads
        probe_script = (
            "import sys, pathlib\n"
            "sys.path.insert(0, 'scripts')\n"
            "orig_rt = pathlib.Path.read_text\n"
            "reads = []\n"
            "def spy_rt(self, *a, **kw):\n"
            "    if self.name == 'workbench.html':\n"
            "        reads.append(str(self))\n"
            "        raise FileNotFoundError('simulated missing workbench.html during import')\n"
            "    return orig_rt(self, *a, **kw)\n"
            "pathlib.Path.read_text = spy_rt\n"
            "import loopctl, v2_cli, live_server, workbench_ui\n"
            "assert reads == [], f'HTML read eagerly during import: {reads}'\n"
            "assert workbench_ui._WORKBENCH_HTML_CACHE is None\n"
            "pathlib.Path.read_text = orig_rt\n"
            "assert len(live_server.DASHBOARD_HTML) > 1000\n"
            "assert live_server.DASHBOARD_HTML == workbench_ui.WORKBENCH_HTML\n"
            "assert workbench_ui._WORKBENCH_HTML_CACHE is not None\n"
        )
        p = subprocess.run(
            [sys.executable, "-B", "-c", probe_script],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

        # N3 + N3-R + N7: manifest strict UTF-8 / surrogate safety & SSE lock/subscriber invariants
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

                # N3-R: Corrupt UTF-8 manifest (`jo\xffs`) MUST NEVER be lossily rewritten by update_notify_config or adopt_active_run
                bad_run = repo / ".agent-loop" / "runs" / "r-corrupt"
                bad_run.mkdir(parents=True)
                bad_m_path = bad_run / "manifest.json"
                corrupt_bytes = b'{"jo\xffs": [{"job_id": "j-live", "status": "RUNNING"}], "phase": "CODEX_EXECUTING"}\n'
                bad_m_path.write_bytes(corrupt_bytes)
                srv_bad = ls_mod.LiveServer(repo, bad_run, port=0)
                try:
                    srv_bad.update_notify_config({"webhook_url": "https://example.invalid/bad", "enable_macos": True})
                    self.assertEqual(bad_m_path.read_bytes(), corrupt_bytes, "Corrupt UTF-8 manifest MUST remain untouched!")
                finally:
                    srv_bad.stop()

                srv_adopt = ls_mod.LiveServer(repo, None, port=0)
                try:
                    srv_adopt.update_notify_config({"webhook_url": "https://example.invalid/adopt", "enable_macos": True})
                    self.assertTrue(srv_adopt.adopt_active_run(bad_run))
                    self.assertEqual(bad_m_path.read_bytes(), corrupt_bytes, "adopt_active_run MUST NOT rewrite corrupt UTF-8 manifest!")
                finally:
                    srv_adopt.stop()

                # N3-R surrogate: lone surrogate `\ud800` in manifest MUST NOT raise UnicodeEncodeError on write-back
                surr_run = repo / ".agent-loop" / "runs" / "r-surrogate"
                surr_run.mkdir(parents=True)
                surr_m_path = surr_run / "manifest.json"
                surr_raw = '{"note": "\\ud800", "jobs": []}\n'
                surr_m_path.write_text(surr_raw, encoding="utf-8")
                srv_surr = ls_mod.LiveServer(repo, surr_run, port=0)
                try:
                    cfg_s = srv_surr.update_notify_config({"enable_macos": True})
                    self.assertTrue(cfg_s["enable_macos"])
                    self.assertEqual(surr_m_path.read_text(encoding="utf-8"), surr_raw)
                finally:
                    srv_surr.stop()
                srv_adopt2 = ls_mod.LiveServer(repo, None, port=0)
                try:
                    srv_adopt2.update_notify_config({"enable_macos": True})
                    self.assertTrue(srv_adopt2.adopt_active_run(surr_run))
                    self.assertEqual(surr_m_path.read_text(encoding="utf-8"), surr_raw)
                finally:
                    srv_adopt2.stop()

                # B3: HookStateStore refuses to overwrite corrupt live_hooks.json, reports HTTP 500, AND recovers on repair/removal!
                bad_hooks_dir = repo / ".agent-loop" / "runs" / "r-bad-hooks"
                bad_hooks_dir.mkdir(parents=True)
                bad_hooks_path = bad_hooks_dir / ls_mod.LIVE_HOOKS_FILE
                bad_hooks_bytes = b'{"version": 2, "sessions": {"s1": {"message": "bad-\xff"}}, "recent_events": []}\n'
                bad_hooks_path.write_bytes(bad_hooks_bytes)
                srv_hk = ls_mod.LiveServer(repo, bad_hooks_dir, port=0, debounce_sec=0.0)
                info_hk = srv_hk.start_background()
                try:
                    # 1) While corrupt: POST /api/hooks/event returns HTTP 500 (NOT silent 200) and keeps corrupt file untouched
                    req_bad = urllib.request.Request(
                        info_hk["hook_url"],
                        data=json.dumps({"harness": "claude", "session_id": "s-pending", "event_type": "PreToolUse"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Authorization": f"Bearer {info_hk['token']}"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_hk:
                        urllib.request.urlopen(req_bad, timeout=3)
                    self.assertEqual(ctx_hk.exception.code, 500)
                    err_body = json.loads(ctx_hk.exception.read().decode("utf-8"))
                    self.assertFalse(err_body["ok"])
                    self.assertEqual(err_body["code"], "hooks_store_corrupt")
                    self.assertEqual(bad_hooks_path.read_bytes(), bad_hooks_bytes, "Corrupt live-hooks.json MUST NOT be overwritten!")

                    # 2) Repair file to valid v2 JSON -> next POST returns HTTP 200 and merges repaired + new events!
                    now_ep = time.time()
                    repaired = {
                        "version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts,
                        "sessions": {"s-repaired": {"harness": "codex", "session_id": "s-repaired", "status": "idle", "received_epoch": now_ep}},
                        "recent_events": [{"harness": "codex", "session_id": "s-repaired", "status": "idle", "received_epoch": now_ep}],
                    }
                    bad_hooks_path.write_text(json.dumps(repaired), encoding="utf-8")
                    req_ok = urllib.request.Request(
                        info_hk["hook_url"],
                        data=json.dumps({"harness": "claude", "session_id": "s-after", "event_type": "PreToolUse"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Authorization": f"Bearer {info_hk['token']}"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok, timeout=3) as resp_ok:
                        self.assertEqual(resp_ok.status, 200)
                        self.assertTrue(json.loads(resp_ok.read().decode("utf-8"))["ok"])
                    srv_hk.store.flush()
                    reloaded = ls_mod.HookStateStore(bad_hooks_dir, debounce_sec=0.0).snapshot()
                    self.assertIn("s-repaired", reloaded["sessions"], "Recovered disk sessions MUST be preserved on merge!")
                    self.assertIn("s-after", reloaded["sessions"], "Post-recovery hook event MUST persist!")
                    self.assertIn("s-pending", reloaded["sessions"], "Pending in-memory event MUST survive recovery!")

                    # B3-R: Same-session newer repaired `idle` beats older pending `running`, even with 200 backlog events!
                    b3r_dir = repo / ".agent-loop" / "runs" / "r-b3r-cap"
                    b3r_dir.mkdir(parents=True)
                    b3r_path = b3r_dir / ls_mod.LIVE_HOOKS_FILE
                    b3r_path.write_bytes(b'{"version": 2, "bad-\xff": 1}\n')
                    hs_cap = ls_mod.HookStateStore(b3r_dir, debounce_sec=0.0)
                    base_ep = time.time() - 500.0
                    for idx in range(ls_mod.MAX_RECENT_EVENTS):
                        with mock.patch.object(ls_mod.time, "time", return_value=base_ep + idx):
                            _, err_i = hs_cap.ingest_with_status({"harness": "claude", "session_id": "s-conflict", "event_type": "PreToolUse", "message": f"old-{idx}"})
                            self.assertTrue(err_i)
                    # Restore file with NEWER `idle` state for SAME session `s-conflict`
                    newer_ep = base_ep + ls_mod.MAX_RECENT_EVENTS + 50.0
                    repaired_newer = {
                        "version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts,
                        "sessions": {"s-conflict": {"harness": "claude", "session_id": "s-conflict", "event_type": "Stop", "status": "idle", "message": "disk-newer-idle", "received_epoch": newer_ep, "received_at": ts}},
                        "recent_events": [{"harness": "claude", "session_id": "s-conflict", "event_type": "Stop", "status": "idle", "message": "disk-newer-idle", "received_epoch": newer_ep, "received_at": ts}],
                    }
                    b3r_path.write_text(json.dumps(repaired_newer), encoding="utf-8")
                    with mock.patch.object(ls_mod.time, "time", return_value=newer_ep + 1.0):
                        _, err_rec = hs_cap.ingest_with_status({"harness": "codex", "session_id": "s-other", "event_type": "PreToolUse", "message": "post-repair"})
                        self.assertEqual(err_rec, "")
                    hs_cap.flush()
                    reloaded_cap = ls_mod.HookStateStore(b3r_dir, debounce_sec=0.0).snapshot()
                    self.assertEqual(reloaded_cap["sessions"]["s-conflict"]["status"], "idle", "Newer repaired disk `idle` MUST NOT regress to older pending `running`!")
                    self.assertTrue(any(e.get("message") == "disk-newer-idle" for e in reloaded_cap["recent_events"]), "Newer disk event MUST NOT be truncated out by 200 older backlog events!")
                    self.assertTrue(any(e.get("message") == "post-repair" for e in reloaded_cap["recent_events"]))

                    # B3-R-1: Cross-session capacity boundary (healthy file + 201 events in 250ms debounce, 200-event corruption backlog, & adopt retry)
                    b3r1_dir = repo / ".agent-loop" / "runs" / "r-b3r1-debounce"
                    b3r1_dir.mkdir(parents=True)
                    (b3r1_dir / ls_mod.LIVE_HOOKS_FILE).write_text(
                        json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {}, "recent_events": []}),
                        encoding="utf-8",
                    )
                    hs_deb = ls_mod.HookStateStore(b3r1_dir, debounce_sec=0.25)
                    hs_deb.ingest({"harness": "claude", "session_id": "s-A", "event_type": "PreToolUse", "message": "first"})
                    for idx in range(ls_mod.MAX_RECENT_EVENTS):
                        hs_deb.ingest({"harness": "codex", "session_id": "s-B", "event_type": "PreToolUse", "message": f"b-{idx}"})
                    hs_deb.flush()
                    reloaded_deb = ls_mod.HookStateStore(b3r1_dir, debounce_sec=0.0).snapshot()
                    self.assertIn("s-A", reloaded_deb["sessions"], "Session A MUST NOT be dropped when 200+ events for Session B arrive before flush!")
                    self.assertIn("s-B", reloaded_deb["sessions"])

                    # 200-event corruption backlog across two sessions -> repair + ingest MUST preserve first session!
                    b3r1_c_dir = repo / ".agent-loop" / "runs" / "r-b3r1-corrupt200"
                    b3r1_c_dir.mkdir(parents=True)
                    b3r1_c_path = b3r1_c_dir / ls_mod.LIVE_HOOKS_FILE
                    b3r1_c_path.write_bytes(b'{"version": 2, "bad-\xff": 1}\n')
                    hs_c200 = ls_mod.HookStateStore(b3r1_c_dir, debounce_sec=0.0)
                    hs_c200.ingest({"harness": "claude", "session_id": "s-first", "event_type": "PreToolUse"})
                    for idx in range(ls_mod.MAX_RECENT_EVENTS):
                        hs_c200.ingest({"harness": "codex", "session_id": "s-flood", "event_type": "PreToolUse", "message": f"f-{idx}"})
                    b3r1_c_path.write_text(
                        json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {}, "recent_events": []}),
                        encoding="utf-8",
                    )
                    hs_c200.ingest({"harness": "codex", "session_id": "s-after-fix", "event_type": "Stop"})
                    hs_c200.flush()
                    reloaded_c200 = ls_mod.HookStateStore(b3r1_c_dir, debounce_sec=0.0).snapshot()
                    self.assertIn("s-first", reloaded_c200["sessions"], "First session MUST survive 200-event corruption backlog + recovery!")
                    self.assertIn("s-flood", reloaded_c200["sessions"])
                    self.assertIn("s-after-fix", reloaded_c200["sessions"])

                    # adopt_run_dir failed initial write -> later retry MUST preserve migrated sessions
                    ad_src = repo / ".agent-loop" / "runs" / "r-ad-src"
                    ad_dst = repo / ".agent-loop" / "runs" / "r-ad-dst"
                    ad_src.mkdir(parents=True)
                    ad_dst.mkdir(parents=True)
                    hs_ad = ls_mod.HookStateStore(ad_src, debounce_sec=0.0)
                    hs_ad.ingest({"harness": "claude", "session_id": "s-migrated", "event_type": "PreToolUse"})
                    (ad_dst / ls_mod.LIVE_HOOKS_FILE).write_bytes(b'{"version": 2, "bad-\xff": 1}\n')
                    hs_ad.adopt_run_dir(ad_dst)
                    # Repair destination file to healthy v2 JSON and retry flush
                    (ad_dst / ls_mod.LIVE_HOOKS_FILE).write_text(
                        json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {}, "recent_events": []}),
                        encoding="utf-8",
                    )
                    hs_ad.flush()
                    reloaded_ad = ls_mod.HookStateStore(ad_dst, debounce_sec=0.0).snapshot()
                    self.assertIn("s-migrated", reloaded_ad["sessions"], "Migrated session MUST survive adopt_run_dir failure + retry!")

                    # adopt_run_dir failed initial write on HEALTHY target (OSError) -> later retry MUST preserve migrated sessions
                    ad_src2 = repo / ".agent-loop" / "runs" / "r-ad-oserr-src"
                    ad_dst2 = repo / ".agent-loop" / "runs" / "r-ad-oserr-dst"
                    ad_src2.mkdir(parents=True)
                    ad_dst2.mkdir(parents=True)
                    (ad_dst2 / ls_mod.LIVE_HOOKS_FILE).write_text(
                        json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {}, "recent_events": []}),
                        encoding="utf-8",
                    )
                    hs_ad2 = ls_mod.HookStateStore(ad_src2, debounce_sec=0.0)
                    hs_ad2.ingest({"harness": "claude", "session_id": "s-oserr", "event_type": "PreToolUse"})
                    with mock.patch.object(ls_mod, "write_json_atomic", side_effect=OSError("disk full")):
                        hs_ad2.adopt_run_dir(ad_dst2)
                    hs_ad2.flush()
                    reloaded_ad2 = ls_mod.HookStateStore(ad_dst2, debounce_sec=0.0).snapshot()
                    self.assertIn("s-oserr", reloaded_ad2["sessions"], "Migrated session MUST survive healthy-target OSError + retry!")

                    # B3-R-2: Same-timestamp distinct job_id events (J1 -> J2), progression (PreToolUse -> Stop), AND history prefix overlap!
                    b3r2_dir = repo / ".agent-loop" / "runs" / "r-b3r2-same-ts"
                    b3r2_dir.mkdir(parents=True)
                    fixed_ep = time.time()
                    (b3r2_dir / ls_mod.LIVE_HOOKS_FILE).write_text(
                        json.dumps({
                            "version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts,
                            "sessions": {"s-prog": {"harness": "claude", "session_id": "s-prog", "job_id": "J3", "event_type": "PreToolUse", "status": "running", "received_epoch": fixed_ep, "received_at": ts}},
                            "recent_events": [{"harness": "claude", "session_id": "s-prog", "job_id": "J3", "event_type": "PreToolUse", "status": "running", "received_epoch": fixed_ep, "received_at": ts}],
                        }),
                        encoding="utf-8",
                    )
                    hs_same = ls_mod.HookStateStore(b3r2_dir, debounce_sec=0.25)
                    with mock.patch.object(ls_mod.time, "time", return_value=fixed_ep):
                        hs_same.ingest({"harness": "claude", "session_id": "s-same", "job_id": "J1", "event_type": "PreToolUse", "message": "m"})
                        hs_same.ingest({"harness": "claude", "session_id": "s-same", "job_id": "J2", "event_type": "PreToolUse", "message": "m"})
                        hs_same.ingest({"harness": "claude", "session_id": "s-prog", "job_id": "J3", "event_type": "Stop"})
                    hs_same.flush()
                    reloaded_same = ls_mod.HookStateStore(b3r2_dir, debounce_sec=0.0).snapshot()
                    jids_seen = [e.get("job_id") for e in reloaded_same["recent_events"] if e.get("session_id") == "s-same"]
                    self.assertEqual(jids_seen, ["J1", "J2"], f"Same-timestamp events with distinct job_ids MUST NOT be deduplicated! got={jids_seen}")
                    self.assertEqual(reloaded_same["sessions"]["s-prog"]["status"], "idle", "Same-timestamp PreToolUse -> Stop MUST stay idle after flush!")

                    # B3-R-2 prefix overlap + 198/199/200 truncation boundary: migrated/replayed J1@t MUST NEVER regress completed Stop/J2@t!
                    for extra_n in (0, 198, 199, 200):
                        ov_src = repo / ".agent-loop" / "runs" / f"r-ov-src-{extra_n}"
                        ov_dst = repo / ".agent-loop" / "runs" / f"r-ov-dst-{extra_n}"
                        ov_src.mkdir(parents=True)
                        ov_dst.mkdir(parents=True)
                        ev_pre = {"harness": "claude", "session_id": "s-ov", "job_id": "J1", "event_type": "PreToolUse", "tool_name": "", "status": "running", "message": "", "received_at": ts, "received_epoch": fixed_ep}
                        ev_stop = {"harness": "claude", "session_id": "s-ov", "job_id": "J2", "event_type": "Stop", "tool_name": "", "status": "idle", "message": "", "received_at": ts, "received_epoch": fixed_ep}
                        filler = [
                            {"harness": "codex", "session_id": f"s-fill-{k}", "job_id": f"F{k}", "event_type": "PreToolUse", "tool_name": "", "status": "running", "message": "", "received_at": ts, "received_epoch": fixed_ep}
                            for k in range(extra_n)
                        ]
                        (ov_dst / ls_mod.LIVE_HOOKS_FILE).write_text(
                            json.dumps({
                                "version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts,
                                "sessions": {"s-ov": ev_stop, **{e["session_id"]: e for e in filler}},
                                "recent_events": ([ev_pre, ev_stop] + filler)[-ls_mod.MAX_RECENT_EVENTS:],
                            }),
                            encoding="utf-8",
                        )
                        (ov_src / ls_mod.LIVE_HOOKS_FILE).write_text(
                            json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {"s-ov": ev_pre}, "recent_events": [ev_pre]}),
                            encoding="utf-8",
                        )
                        hs_ov = ls_mod.HookStateStore(ov_src, debounce_sec=0.0)
                        hs_ov.adopt_run_dir(ov_dst)
                        reloaded_ov = ls_mod.HookStateStore(ov_dst, debounce_sec=0.0).snapshot()
                        self.assertEqual(reloaded_ov["sessions"]["s-ov"]["status"], "idle", f"extra_n={extra_n}: replayed J1@t MUST NOT regress Stop/J2@t!")
                        self.assertEqual(reloaded_ov["sessions"]["s-ov"]["job_id"], "J2", f"extra_n={extra_n}: job_id MUST stay J2!")
                        if extra_n == 0:
                            self.assertEqual([e["event_type"] for e in reloaded_ov["recent_events"]], ["PreToolUse", "Stop"])

                    # Corrupt-recovery 199-event truncation boundary: pre-repair J1@t MUST NOT regress repaired Stop/J2@t on flush!
                    cr_ov_dir = repo / ".agent-loop" / "runs" / "r-cr-ov-199"
                    cr_ov_dir.mkdir(parents=True)
                    cr_ov_path = cr_ov_dir / ls_mod.LIVE_HOOKS_FILE
                    cr_ov_path.write_bytes(b'{"version": 2, "bad-\xff": 1}\n')
                    hs_crov = ls_mod.HookStateStore(cr_ov_dir, debounce_sec=0.0)
                    with mock.patch.object(ls_mod.time, "time", return_value=fixed_ep):
                        hs_crov.ingest({"harness": "claude", "session_id": "s-ov", "job_id": "J1", "event_type": "PreToolUse"})
                    filler199 = [
                        {"harness": "codex", "session_id": f"s-cf-{k}", "job_id": f"CF{k}", "event_type": "PreToolUse", "tool_name": "", "status": "running", "message": "", "received_at": ts, "received_epoch": fixed_ep}
                        for k in range(199)
                    ]
                    cr_ov_path.write_text(
                        json.dumps({
                            "version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts,
                            "sessions": {"s-ov": ev_stop, **{e["session_id"]: e for e in filler199}},
                            "recent_events": ([ev_stop] + filler199)[-ls_mod.MAX_RECENT_EVENTS:],
                        }),
                        encoding="utf-8",
                    )
                    hs_crov.flush()
                    reloaded_crov = ls_mod.HookStateStore(cr_ov_dir, debounce_sec=0.0).snapshot()
                    self.assertEqual(reloaded_crov["sessions"]["s-ov"]["status"], "idle")
                    self.assertEqual(reloaded_crov["sessions"]["s-ov"]["job_id"], "J2")

                    # Consecutive adopt_run_dir paths (OSError-then-re-adopt & repair-debounce-then-re-adopt) across 199/200 MUST keep J2/idle!
                    for extra_c in (199, 200):
                        filler_c = [
                            {"harness": "codex", "session_id": f"s-cc-{extra_c}-{k}", "job_id": f"CC{k}", "event_type": "PreToolUse", "tool_name": "", "status": "running", "message": "", "received_at": ts, "received_epoch": fixed_ep}
                            for k in range(extra_c)
                        ]
                        # Path A: adopt hits OSError, then adopts a third dir before retry
                        d1 = repo / ".agent-loop" / "runs" / f"r-ca1-{extra_c}"
                        d2 = repo / ".agent-loop" / "runs" / f"r-ca2-{extra_c}"
                        d3 = repo / ".agent-loop" / "runs" / f"r-ca3-{extra_c}"
                        for dx in (d1, d2, d3):
                            dx.mkdir(parents=True)
                        (d1 / ls_mod.LIVE_HOOKS_FILE).write_text(
                            json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {"s-ov": ev_pre}, "recent_events": [ev_pre]}),
                            encoding="utf-8",
                        )
                        (d2 / ls_mod.LIVE_HOOKS_FILE).write_text(
                            json.dumps({
                                "version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts,
                                "sessions": {"s-ov": ev_stop, **{e["session_id"]: e for e in filler_c}},
                                "recent_events": ([ev_stop] + filler_c)[-ls_mod.MAX_RECENT_EVENTS:],
                            }),
                            encoding="utf-8",
                        )
                        hs_ca = ls_mod.HookStateStore(d1, debounce_sec=0.0)
                        with mock.patch.object(ls_mod, "write_json_atomic", side_effect=OSError("disk full")):
                            hs_ca.adopt_run_dir(d2)
                        hs_ca.adopt_run_dir(d3)
                        rel_ca = ls_mod.HookStateStore(d3, debounce_sec=0.0).snapshot()
                        self.assertEqual(rel_ca["sessions"]["s-ov"]["status"], "idle", f"OSError+re-adopt extra={extra_c} regressed!")
                        self.assertEqual(rel_ca["sessions"]["s-ov"]["job_id"], "J2")

                        # Path B: corrupt repaired + new event under 250ms debounce, then adopt_run_dir BEFORE flush
                        db1 = repo / ".agent-loop" / "runs" / f"r-cb1-{extra_c}"
                        db2 = repo / ".agent-loop" / "runs" / f"r-cb2-{extra_c}"
                        db1.mkdir(parents=True)
                        db2.mkdir(parents=True)
                        (db1 / ls_mod.LIVE_HOOKS_FILE).write_bytes(b'{"version": 2, "bad-\xff": 1}\n')
                        hs_cb = ls_mod.HookStateStore(db1, debounce_sec=0.25)
                        with mock.patch.object(ls_mod.time, "time", return_value=fixed_ep):
                            hs_cb.ingest({"harness": "claude", "session_id": "s-ov", "job_id": "J1", "event_type": "PreToolUse"})
                        (db1 / ls_mod.LIVE_HOOKS_FILE).write_text(
                            json.dumps({
                                "version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts,
                                "sessions": {"s-ov": ev_stop, **{e["session_id"]: e for e in filler_c}},
                                "recent_events": ([ev_stop] + filler_c)[-ls_mod.MAX_RECENT_EVENTS:],
                            }),
                            encoding="utf-8",
                        )
                        with mock.patch.object(ls_mod.time, "time", return_value=fixed_ep):
                            hs_cb.ingest({"harness": "codex", "session_id": "s-new-other", "event_type": "PreToolUse"})
                        hs_cb.adopt_run_dir(db2)
                        rel_cb = ls_mod.HookStateStore(db2, debounce_sec=0.0).snapshot()
                        self.assertEqual(rel_cb["sessions"]["s-ov"]["status"], "idle", f"repair+debounce+adopt extra={extra_c} regressed!")
                        self.assertEqual(rel_cb["sessions"]["s-ov"]["job_id"], "J2")

                    # Duplicate-key live event (debounce=0 and debounce>0) advances session consistently with recent_events
                    ev_stop_dup = {"harness": "claude", "session_id": "s-dup", "job_id": "JD", "event_type": "Stop", "tool_name": "", "status": "idle", "message": "", "received_at": ts, "received_epoch": fixed_ep}
                    ev_run_dup = {"harness": "claude", "session_id": "s-dup", "job_id": "JD", "event_type": "PreToolUse", "tool_name": "", "status": "running", "message": "", "received_at": ts, "received_epoch": fixed_ep}
                    for deb_idx, deb_val in enumerate((0.0, 0.25)):
                        dup_dir = repo / ".agent-loop" / "runs" / f"r-dup-live-{deb_idx}"
                        dup_dir.mkdir(parents=True)
                        (dup_dir / ls_mod.LIVE_HOOKS_FILE).write_text(
                            json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {"s-dup": ev_run_dup}, "recent_events": [ev_stop_dup, ev_run_dup]}),
                            encoding="utf-8",
                        )
                        hs_dup = ls_mod.HookStateStore(dup_dir, debounce_sec=deb_val)
                        with mock.patch.object(ls_mod.time, "time", return_value=fixed_ep), \
                             mock.patch.object(ls_mod, "_now_iso", return_value=ts):
                            hs_dup.ingest({"harness": "claude", "session_id": "s-dup", "job_id": "JD", "event_type": "Stop"})
                        hs_dup.flush()
                        rel_dup = ls_mod.HookStateStore(dup_dir, debounce_sec=0.0).snapshot()
                        self.assertEqual(rel_dup["sessions"]["s-dup"]["status"], "idle", f"debounce={deb_val}: live duplicate Stop MUST advance session!")
                        self.assertEqual(rel_dup["recent_events"][-1]["status"], "idle")

                    # Pre-corruption debounced +1 event downgraded to -1 upon UNREADABLE flush cannot regress repaired J2/idle
                    pre_cr_dir = repo / ".agent-loop" / "runs" / "r-pre-cr-deb"
                    pre_cr_dir.mkdir(parents=True)
                    pre_cr_path = pre_cr_dir / ls_mod.LIVE_HOOKS_FILE
                    pre_cr_path.write_text(
                        json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {}, "recent_events": []}),
                        encoding="utf-8",
                    )
                    hs_precr = ls_mod.HookStateStore(pre_cr_dir, debounce_sec=0.25)
                    with mock.patch.object(ls_mod.time, "time", return_value=fixed_ep):
                        hs_precr.ingest({"harness": "claude", "session_id": "s-ov", "job_id": "J1", "event_type": "PreToolUse"})
                    pre_cr_path.write_bytes(b'{"version": 2, "bad-\xff": 1}\n')
                    hs_precr.flush()  # observes UNREADABLE -> downgrades buffered J1 to pre-recovery (-1)
                    pre_cr_path.write_text(
                        json.dumps({"version": ls_mod.HOOK_STORE_VERSION, "updated_at": ts, "sessions": {"s-ov": ev_stop}, "recent_events": [ev_stop]}),
                        encoding="utf-8",
                    )
                    hs_precr.flush()
                    rel_precr = ls_mod.HookStateStore(pre_cr_dir, debounce_sec=0.0).snapshot()
                    self.assertEqual(rel_precr["sessions"]["s-ov"]["status"], "idle")
                    self.assertEqual(rel_precr["sessions"]["s-ov"]["job_id"], "J2")

                    # N1: Per-request persist_error isolation — healthy call returns "" even if a later call hits corruption
                    _, err_ok1 = hs_cap.ingest_with_status({"harness": "codex", "session_id": "s-iso", "event_type": "Stop"})
                    self.assertEqual(err_ok1, "")
                    b3r_path.write_bytes(b'{"version": 2, "corrupt-\xff": 1}\n')
                    _, err_bad2 = hs_cap.ingest_with_status({"harness": "codex", "session_id": "s-iso2", "event_type": "Stop"})
                    self.assertTrue(err_bad2)

                    # N1 + N2: Corrupt slots.json returns structured HTTP 500 JSON (not unhandled exception) and dashboard ok=False;
                    #          and corrupt state.json surfaces state_error even when HARNESS_LOOP_RETRY_COOLDOWN=0
                    bad_slots_p = repo / ".agent-loop" / "slots.json"
                    bad_slots_p.parent.mkdir(parents=True, exist_ok=True)
                    bad_slots_p.write_bytes(b'{"capacity": 1, "holders": [{"owner": "bad-\xff"}]}\n')
                    with self.assertRaises(urllib.error.HTTPError) as ctx_sl:
                        urllib.request.urlopen(info_hk["dashboard_url"] + "/api/coordinator/slots", timeout=3)
                    self.assertEqual(ctx_sl.exception.code, 500)
                    self.assertFalse(json.loads(ctx_sl.exception.read().decode("utf-8"))["ok"])
                    dash_st = ls_mod.collect_dashboard_state(repo, bad_hooks_dir, srv_hk.store, server=srv_hk)
                    self.assertFalse(dash_st["slots"]["ok"], "Dashboard MUST report slots ok=False when slots.json is corrupt!")

                    # N2: Check workbench.html handles slots.ok===false and harnesses.state_error without fake green
                    html_txt = ls_mod.DASHBOARD_HTML
                    self.assertIn("slotsRaw.ok === false", html_txt)
                    self.assertIn("state_error", html_txt)
                finally:
                    srv_hk.stop()

                # N7: Assert json.dumps runs OUTSIDE `_sse_lock` and `_format_sse_frame` NEVER iterates `_sse_subscribers`
                class CountingSet(set):
                    def __init__(self) -> None:
                        super().__init__()
                        self.iter_count = 0

                    def __iter__(self):
                        self.iter_count += 1
                        return super().__iter__()

                counting_subs = CountingSet()
                srv._sse_subscribers = counting_subs
                lock_states: list[bool] = []
                orig_dumps = ls_mod.json.dumps

                def _spy_dumps(*a, **kw):
                    lock_states.append(srv._sse_lock.locked())
                    return orig_dumps(*a, **kw)

                seq_before = srv._sse_seq
                with mock.patch.object(ls_mod.json, "dumps", side_effect=_spy_dumps):
                    frame = srv._format_sse_frame("heartbeat", {"ts": ts})
                    _, subs_copy = srv._next_sse_frame("run_event", {"ts": ts})
                self.assertEqual(srv._sse_seq, seq_before + 2)
                self.assertIn("event: heartbeat\n", frame)
                self.assertEqual(lock_states, [False, False], "SSE JSON serialization MUST run outside _sse_lock!")
                self.assertEqual(counting_subs.iter_count, 1, "_format_sse_frame MUST NOT copy/iterate _sse_subscribers!")
                self.assertEqual(subs_copy, [])
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
