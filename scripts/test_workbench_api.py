#!/usr/bin/env python3
"""Isolated API, Security, SSE Streaming & Mutation Tests for Web Workbench (`scripts/live_server.py`).

Pure Python 3.9+ standard library unittest.
All HOME, HARNESS_LOOP_CONFIG, and Git repositories are strictly isolated inside TemporaryDirectory().
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent
os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
sys.path.insert(0, str(SCRIPTS_DIR))

import coordinator_ops as cop_mod
import harness_registry as hr_mod
import live_server as ls_mod
import loopctl
import workbench_ui as ui_mod


MOCK_ACP_STREAM_CODE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys, time

    mode = os.environ.get("MOCK_ACP_STREAM_MODE", "fast")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        def reply(result):
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\\n")
            sys.stdout.flush()

        def notify(m, p):
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": m, "params": p}) + "\\n")
            sys.stdout.flush()

        if method == "initialize":
            reply({
                "protocolVersion": 1,
                "agentCapabilities": {"sessionCapabilities": {"resume": {}}, "loadSession": True},
            })
        elif method in ("session/new", "session/resume"):
            reply({
                "sessionId": "acp-wb-001",
                "configOptions": [
                    {"id": "model", "category": "model", "options": [{"value": "mock-fast"}, {"value": "mock-pro"}]},
                    {"id": "effort", "category": "effort", "options": [{"value": "low"}, {"value": "high"}]},
                ],
            })
        elif method == "session/set_config_option":
            reply({"ok": True})
        elif method == "session/prompt":
            prompt_txt = (params.get("prompt") or [{}])[0].get("text", "")
            if mode == "slow":
                notify("session/update", {
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-1",
                        "title": "slow_step",
                        "kind": "read",
                        "status": "in_progress",
                    }
                })
                for i in range(60):
                    notify("session/update", {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"SLOW_TICK_{i}\\n"},
                        }
                    })
                    time.sleep(0.25)
                reply({"stopReason": "end_turn"})
            else:
                notify("session/update", {
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-fast",
                        "title": "read_repo",
                        "kind": "read",
                        "status": "completed",
                    }
                })
                notify("session/update", {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"ACP_ECHO_OK|len={len(prompt_txt)}"},
                    }
                })
                reply({"stopReason": "end_turn"})
    """
)


def _init_git_repo(repo: Path, *, with_commit: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    if with_commit:
        (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: initial commit"], cwd=repo, check=True)


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: Any = None,
    headers: Optional[dict[str, str]] = None,
    raw_body: Optional[bytes] = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    hdrs = dict(headers or {})
    data: Optional[bytes] = raw_body
    if data is None and body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {}), dict(resp.headers.items())
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"raw": raw}
        return err.code, parsed, dict(err.headers.items())


def _extract_ui_token(base_url: str) -> tuple[str, dict[str, str], str]:
    with urllib.request.urlopen(base_url + "/", timeout=5) as resp:
        html = resp.read().decode("utf-8")
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
    m = re.search(r"window\.__HL_TOKEN__\s*=\s*(\"[^\"]+\")", html)
    assert m is not None, "UI token missing in rendered HTML"
    return json.loads(m.group(1)), hdrs, html


class _SSEClient:
    """Simple thread-safe SSE reader over raw socket/http.client for testing /api/events."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.events: list[tuple[str, dict[str, Any], str]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._conn: Optional[http.client.HTTPConnection] = None
        self._sock: Optional[socket.socket] = None
        self._connected = threading.Event()
        self.status: int = 0
        self.headers: dict[str, str] = {}
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self, timeout: float = 3.0) -> None:
        self._thread.start()
        if not self._connected.wait(timeout=timeout):
            raise TimeoutError("SSE client failed to connect in time")

    def _run(self) -> None:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10.0)
        self._conn = conn
        try:
            conn.request("GET", "/api/events", headers={"Accept": "text/event-stream"})
            resp = conn.getresponse()
            self.status = resp.status
            self.headers = {k.lower(): v for k, v in resp.getheaders()}
            self._sock = resp.fp.raw._sock if hasattr(resp.fp, "raw") else None  # type: ignore[attr-defined]
            self._connected.set()
            cur_ev = ""
            cur_id = ""
            cur_data: list[str] = []
            while not self._stop.is_set():
                raw_ln = resp.fp.readline()
                if not raw_ln:
                    break
                ln = raw_ln.decode("utf-8", errors="replace").rstrip("\r\n")
                if ln == "":
                    if cur_data:
                        joined = "\n".join(cur_data)
                        try:
                            payload = json.loads(joined)
                        except ValueError:
                            payload = {"raw": joined}
                        with self._lock:
                            self.events.append((cur_ev or "message", payload, cur_id))
                    cur_ev = ""
                    cur_id = ""
                    cur_data = []
                    continue
                if ln.startswith("event:"):
                    cur_ev = ln[6:].strip()
                elif ln.startswith("id:"):
                    cur_id = ln[3:].strip()
                elif ln.startswith("data:"):
                    cur_data.append(ln[5:].strip())
        except OSError:
            self._connected.set()
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def wait_for(self, event_type: str, predicate: Any = None, timeout: float = 5.0) -> tuple[str, dict[str, Any], str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                for ev in self.events:
                    if ev[0] == event_type and (predicate is None or predicate(ev[1])):
                        return ev
            time.sleep(0.05)
        with self._lock:
            seen = [(e[0], e[1].get("subtype") or e[1].get("action")) for e in self.events]
        raise AssertionError(f"Timed out waiting for SSE event {event_type!r}; seen={seen}")

    def close(self) -> None:
        self._stop.set()
        if self._conn is not None and self._conn.sock is not None:
            try:
                self._conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._conn.close()
            except Exception:
                pass
        self._thread.join(timeout=2.0)


class TestWorkbenchAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-wbapi-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.cfg_path = self.tmp / "cfg" / "registry.json"

        self.old_home = os.environ.get("HOME")
        self.old_cfg = os.environ.get("HARNESS_LOOP_CONFIG")
        self.old_cool = os.environ.get("HARNESS_LOOP_RETRY_COOLDOWN")
        os.environ["HOME"] = str(self.fake_home)
        os.environ["HARNESS_LOOP_CONFIG"] = str(self.cfg_path)
        os.environ["HARNESS_LOOP_RETRY_COOLDOWN"] = "120"

        self.repo = self.tmp / "repo"
        _init_git_repo(self.repo, with_commit=True)

        self.mock_acp = self.tmp / "mock_acp_stream.py"
        self.mock_acp.write_text(MOCK_ACP_STREAM_CODE, encoding="utf-8")
        os.chmod(self.mock_acp, 0o755)

        self.servers: list[ls_mod.LiveServer] = []

    def tearDown(self) -> None:
        for srv in reversed(self.servers):
            try:
                srv.stop()
            except Exception:
                pass
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        if self.old_cfg is None:
            os.environ.pop("HARNESS_LOOP_CONFIG", None)
        else:
            os.environ["HARNESS_LOOP_CONFIG"] = self.old_cfg
        if self.old_cool is None:
            os.environ.pop("HARNESS_LOOP_RETRY_COOLDOWN", None)
        else:
            os.environ["HARNESS_LOOP_RETRY_COOLDOWN"] = self.old_cool
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start_server(self, repo: Optional[Path] = None, run_dir: Optional[Path] = None) -> tuple[ls_mod.LiveServer, dict[str, Any]]:
        srv = ls_mod.LiveServer(repo or self.repo, run_dir=run_dir, port=0, debounce_sec=0.02)
        self.servers.append(srv)
        info = srv.start_background()
        return srv, info

    def _register_mock_acp(self, name: str = "mock-fast", *, mode: str = "fast") -> None:
        env_file = self.tmp / f"{name}.env"
        env_file.write_text(f"MOCK_ACP_STREAM_MODE={mode}\n", encoding="utf-8")
        os.chmod(env_file, 0o600)
        hr_mod.add_member(name, "acp", [sys.executable, str(self.mock_acp)], env_file=str(env_file))
        with hr_mod.registry_lock():
            reg = hr_mod.load_registry(auto_scan=False)
            reg.setdefault("tested", {})[name] = {"answers": True, "writes": True}
            hr_mod.save_registry(reg)

    def test_standalone_boot_gitignore_409_guards_dynamic_adoption_and_pid_stop(self) -> None:
        # Pre-create .agent-loop without .gitignore to confirm LiveServer enforces '*' in .gitignore
        (self.repo / ".agent-loop").mkdir(parents=True, exist_ok=True)
        srv, info = self._start_server()

        gitignore = self.repo / ".agent-loop" / ".gitignore"
        self.assertTrue(gitignore.is_file())
        self.assertIn("*", [ln.strip() for ln in gitignore.read_text(encoding="utf-8").splitlines()])

        self.assertFalse(info["has_active_run"])
        live_meta = self.repo / ".agent-loop" / "live" / ls_mod.LIVE_SERVER_FILE
        self.assertTrue(live_meta.is_file())
        if os.name == "posix":
            self.assertEqual(os.stat(live_meta).st_mode & 0o777, 0o600)

        code, health, _ = _http_json(srv.base_url + "/api/health")
        self.assertEqual(code, 200)
        self.assertFalse(health["has_active_run"])

        code, st, _ = _http_json(srv.base_url + "/api/state")
        self.assertEqual(code, 200)
        self.assertFalse(st["has_active_run"])
        self.assertEqual(st["phase"], "STANDALONE")

        ui_tok, html_hdrs, html = _extract_ui_token(srv.base_url)
        self.assertIn(ui_mod.WORKBENCH_TITLE, html)
        self.assertEqual(html_hdrs.get("cache-control"), "no-store")
        self.assertEqual(html_hdrs.get("x-content-type-options"), "nosniff")
        hdr = {"X-HL-Token": ui_tok}

        # Endpoints requiring an active run must return 409 no_active_run
        no_run_endpoints = [
            ("/api/board/tasks", {"title": "T1"}),
            ("/api/board/findings", {"file": "app.py", "line": 1, "summary": "s"}),
            ("/api/board/decisions", {"question": "Q?", "options": ["A", "B"]}),
            ("/api/board/retro", {}),
            ("/api/board/rework-brief", {}),
            ("/api/coordinator/handoff", {"doing_now": "x"}),
            ("/api/handoff", {"to_harness": "codex"}),
            ("/api/exit/evaluate", {}),
            ("/api/exit/react", {"category": "ci_failed"}),
        ]
        for ep, payload in no_run_endpoints:
            c, res, _ = _http_json(srv.base_url + ep, method="POST", body=payload, headers=hdr)
            self.assertEqual(c, 409, f"Expected 409 for {ep}, got {c}: {res}")
            self.assertEqual(res.get("code"), "no_active_run", f"Unexpected code for {ep}: {res}")

        # Dynamic adoption on POST /api/run/init
        c_init, init_res, _ = _http_json(
            srv.base_url + "/api/run/init",
            method="POST",
            body={"slug": "adopted-run", "title": "Standalone Init", "max_rounds": 3},
            headers=hdr,
        )
        self.assertEqual(c_init, 200, init_res)
        self.assertTrue(init_res["ok"])
        self.assertTrue(srv.has_active_run)
        self.assertFalse(live_meta.exists(), "Old .agent-loop/live/live-server.json owned by PID should be removed")
        active_meta = Path(init_res["run_dir"]) / ls_mod.LIVE_SERVER_FILE
        self.assertTrue(active_meta.is_file())

        # Foreign-PID metadata file must NOT be unlinked on stop(); own PID must be unlinked
        meta_obj = json.loads(active_meta.read_text(encoding="utf-8"))
        meta_obj["pid"] = 999999999
        active_meta.write_text(json.dumps(meta_obj), encoding="utf-8")
        srv.stop()
        self.assertTrue(active_meta.is_file(), "Foreign PID metadata must not be deleted by stop()")

        # Restart and verify own-PID metadata is deleted cleanly
        srv2, _ = self._start_server(run_dir=Path(init_res["run_dir"]))
        self.assertEqual(json.loads(active_meta.read_text(encoding="utf-8"))["pid"], os.getpid())
        srv2.stop()
        self.assertFalse(active_meta.exists())

    def test_security_host_origin_auth_and_workdir_allowlist(self) -> None:
        srv, info = self._start_server()
        ui_tok, _, _ = _extract_ui_token(srv.base_url)

        # 1. Host header defense (DNS rebinding) via raw HTTPConnection
        for bad_host in ("evil.com:8765", "192.168.1.50:8765", f"127.0.0.1:{srv.port + 1}"):
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
            conn.putrequest("GET", "/api/health", skip_host=True)
            conn.putheader("Host", bad_host)
            conn.endheaders()
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 403, f"Host={bad_host} should be rejected")
            self.assertEqual(body.get("code"), "forbidden_host")

        for good_host in (f"127.0.0.1:{srv.port}", f"localhost:{srv.port}", f"[::1]:{srv.port}"):
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
            conn.putrequest("GET", "/api/health", skip_host=True)
            conn.putheader("Host", good_host)
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            conn.close()
            self.assertEqual(resp.status, 200, f"Host={good_host} should be allowed")

        # 2. Origin header defense on mutating endpoints
        c_org, b_org, _ = _http_json(
            srv.base_url + "/api/harnesses/scan",
            method="POST",
            body={},
            headers={"X-HL-Token": ui_tok, "Origin": "https://evil.example"},
        )
        self.assertEqual(c_org, 403)
        self.assertEqual(b_org.get("code"), "forbidden_origin")

        c_ok_org, _, _ = _http_json(
            srv.base_url + "/api/notify/config",
            method="POST",
            body={"enable_macos": False},
            headers={"X-HL-Token": ui_tok, "Origin": f"http://localhost:{srv.port}"},
        )
        self.assertEqual(c_ok_org, 200)

        # 3. POST /api/hooks/event strict Bearer auth & length/JSON checks
        c, b, _ = _http_json(
            info["hook_url"],
            method="POST",
            body={"harness": "claude", "event_type": "PreToolUse"},
            headers={"Authorization": "Bearer wrong"},
        )
        self.assertEqual(c, 401)
        self.assertEqual(b.get("error"), "unauthorized")

        c, b, _ = _http_json(
            info["hook_url"],
            method="POST",
            raw_body=b"",
            headers={"Authorization": f"Bearer {info['token']}", "Content-Length": "0"},
        )
        self.assertEqual(c, 400)

        c, b, _ = _http_json(
            info["hook_url"],
            method="POST",
            raw_body=b"{not-json",
            headers={"Authorization": f"Bearer {info['token']}", "Content-Type": "application/json"},
        )
        self.assertEqual(c, 400)

        c, b, _ = _http_json(
            info["hook_url"],
            method="POST",
            body={"harness": "claude", "session_id": "sec-1", "event_type": "PreToolUse"},
            headers={"Authorization": f"Bearer {info['token']}"},
        )
        self.assertEqual(c, 200)
        self.assertTrue(b["ok"])

        # 4. Dual-auth (X-HL-Token or Bearer) on mutating routes & /api/hooks/snippets
        c, b, _ = _http_json(srv.base_url + "/api/hooks/snippets")
        self.assertEqual(c, 401)
        self.assertEqual(b.get("code"), "unauthorized")

        c, b, _ = _http_json(srv.base_url + "/api/hooks/snippets", headers={"X-HL-Token": ui_tok})
        self.assertEqual(c, 200)
        self.assertIn("claude_settings_json", b)

        c, b, _ = _http_json(srv.base_url + "/api/hooks/snippets", headers={"Authorization": f"Bearer {info['token']}"})
        self.assertEqual(c, 200)

        c, b, _ = _http_json(srv.base_url + "/api/checkpoints/save", method="POST", body={"label": "noauth"})
        self.assertEqual(c, 401)

        # Empty body accepted as {} on non-hook POST routes, invalid JSON rejected with 400
        c, b, _ = _http_json(
            srv.base_url + "/api/checkpoints/save",
            method="POST",
            raw_body=b"",
            headers={"X-HL-Token": ui_tok, "Content-Length": "0"},
        )
        self.assertEqual(c, 200)
        c, b, _ = _http_json(
            srv.base_url + "/api/checkpoints/save",
            method="POST",
            raw_body=b"{bad",
            headers={"X-HL-Token": ui_tok},
        )
        self.assertEqual(c, 400)

        # 5. GET /api/diff workdir allowlist
        outside = self.tmp / "outside_dir"
        outside.mkdir()
        qs = urllib.parse.urlencode({"scope": "workspace", "workdir": str(outside)})
        c, b, _ = _http_json(srv.base_url + f"/api/diff?{qs}")
        self.assertEqual(c, 403)
        self.assertEqual(b.get("code"), "forbidden_workdir")

    def test_sse_realtime_events_cast_streaming_cancel_and_fast_stop(self) -> None:
        self._register_mock_acp("mock-fast", mode="fast")
        self._register_mock_acp("mock-slow", mode="slow")
        srv, info = self._start_server()
        ui_tok, _, _ = _extract_ui_token(srv.base_url)
        hdr = {"X-HL-Token": ui_tok}

        # Init run first
        c, _, _ = _http_json(srv.base_url + "/api/run/init", method="POST", body={"slug": "sse-demo"}, headers=hdr)
        self.assertEqual(c, 200)

        sse = _SSEClient("127.0.0.1", srv.port)
        sse.start(timeout=3.0)
        try:
            self.assertEqual(sse.status, 200)
            self.assertIn("text/event-stream", sse.headers.get("content-type", ""))
            self.assertIn("no-store", sse.headers.get("cache-control", ""))

            # 1. Immediate snapshot
            ev_snap = sse.wait_for("snapshot", timeout=3.0)
            self.assertTrue(ev_snap[1]["ok"])
            self.assertTrue(ev_snap[1]["has_active_run"])

            # 2. hook_event
            c, _, _ = _http_json(
                info["hook_url"],
                method="POST",
                body={"harness": "codex", "session_id": "sse-s1", "event_type": "notify", "status": "idle"},
                headers={"Authorization": f"Bearer {info['token']}"},
            )
            self.assertEqual(c, 200)
            ev_hk = sse.wait_for("hook_event", lambda d: (d.get("entry") or {}).get("session_id") == "sse-s1", timeout=3.0)
            self.assertEqual(ev_hk[1]["entry"]["harness"], "codex")

            # 3. board_event
            c, _, _ = _http_json(
                srv.base_url + "/api/board/tasks",
                method="POST",
                body={"title": "SSE board task", "task_id": "T-SSE"},
                headers=hdr,
            )
            self.assertEqual(c, 200)
            ev_bd = sse.wait_for("board_event", lambda d: d.get("action") == "task_added", timeout=3.0)
            self.assertEqual(len(ev_bd[1]["board"]["tasks"]), 1)

            # 4. coordinator_event
            c, _, _ = _http_json(
                srv.base_url + "/api/coordinator/slots/request",
                method="POST",
                body={"owner": "sse-worker", "command": "test"},
                headers=hdr,
            )
            self.assertEqual(c, 200)
            sse.wait_for("coordinator_event", lambda d: d.get("action") == "slot_requested", timeout=3.0)

            # 5. run_event from mock ACP echo cast streaming
            c_cast, cast_res, _ = _http_json(
                srv.base_url + "/api/cast",
                method="POST",
                body={"scene": "ask", "to": "mock-fast", "task": "hello streaming"},
                headers=hdr,
            )
            self.assertEqual(c_cast, 202, cast_res)
            rkey = cast_res["run_key"]
            sse.wait_for("run_event", lambda d: d.get("job_id") == rkey and d.get("subtype") == "cast_started", timeout=3.0)
            sse.wait_for(
                "run_event",
                lambda d: d.get("job_id") == rkey and "ACP_ECHO_OK" in str(d.get("line") or ""),
                timeout=6.0,
            )
            sse.wait_for("run_event", lambda d: d.get("job_id") == rkey and d.get("subtype") == "cast_completed", timeout=6.0)

            # 6. Mid-flight cast cancellation
            c_slow, slow_res, _ = _http_json(
                srv.base_url + "/api/cast",
                method="POST",
                body={"scene": "ask", "to": "mock-slow", "task": "slow task"},
                headers=hdr,
            )
            self.assertEqual(c_slow, 202, slow_res)
            slow_key = slow_res["run_key"]
            sse.wait_for(
                "run_event",
                lambda d: d.get("job_id") == slow_key and "SLOW_TICK_" in str(d.get("line") or ""),
                timeout=6.0,
            )
            c_can, can_res, _ = _http_json(
                srv.base_url + f"/api/jobs/{urllib.parse.quote(slow_key)}/cancel",
                method="POST",
                body={},
                headers=hdr,
            )
            self.assertEqual(c_can, 200, can_res)
            self.assertEqual(can_res["status"], "CANCELLED")
            sse.wait_for(
                "run_event",
                lambda d: d.get("job_id") == slow_key and d.get("subtype") == "job_cancelled",
                timeout=4.0,
            )

            # 7. Fast LiveServer.stop() WITHOUT closing SSE client first (verifies sentinel unblock < 2s)
            t0 = time.monotonic()
            srv.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0, f"LiveServer.stop() hung with active SSE subscriber ({elapsed:.2f}s)")
        finally:
            sse.close()

    def test_diff_scopes_unborn_head_and_claude_bg_logs(self) -> None:
        # 1. Unborn HEAD repo diff (staged + untracked, zero commits)
        unborn_repo = self.tmp / "unborn_repo"
        _init_git_repo(unborn_repo, with_commit=False)
        (unborn_repo / "staged.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged.py"], cwd=unborn_repo, check=True)
        (unborn_repo / "untracked.py").write_text("y = 2\n", encoding="utf-8")

        srv_u, _ = self._start_server(repo=unborn_repo)
        c, diff_u, _ = _http_json(srv_u.base_url + "/api/diff?scope=workspace")
        self.assertEqual(c, 200, diff_u)
        paths_u = {f["path"] for f in diff_u["files"]}
        self.assertIn("staged.py", paths_u)
        self.assertIn("untracked.py", paths_u)
        c_ub, diff_ub, _ = _http_json(srv_u.base_url + "/api/diff?scope=workspace&base=HEAD")
        self.assertEqual(c_ub, 200, diff_ub)
        self.assertIn("staged.py", {f["path"] for f in diff_ub["files"]})
        srv_u.stop()

        # 2. Normal repo: workspace + untracked + base + worktree + checkpoint + claude_bg JSONL logs
        srv, _ = self._start_server()
        ui_tok, _, _ = _extract_ui_token(srv.base_url)
        hdr = {"X-HL-Token": ui_tok}
        _http_json(srv.base_url + "/api/run/init", method="POST", body={"slug": "diff-logs"}, headers=hdr)

        # Save checkpoint 1 before edits
        c, cp1, _ = _http_json(srv.base_url + "/api/checkpoints/save", method="POST", body={"label": "cp1"}, headers=hdr)
        self.assertEqual(c, 200)

        # Modify tracked + add untracked
        (self.repo / "app.py").write_text("def greet():\n    return 'hi updated'\n", encoding="utf-8")
        (self.repo / "extra.py").write_text("VAL = 42\n", encoding="utf-8")
        c, cp2, _ = _http_json(srv.base_url + "/api/checkpoints/save", method="POST", body={"label": "cp2"}, headers=hdr)
        self.assertEqual(c, 200)

        # Workspace diff without base and with base=HEAD
        for qs in ("scope=workspace", "scope=workspace&base=HEAD"):
            code, res, _ = _http_json(srv.base_url + f"/api/diff?{qs}")
            self.assertEqual(code, 200, res)
            by_path = {f["path"]: f for f in res["files"]}
            self.assertIn("app.py", by_path)
            self.assertIn("extra.py", by_path)
            self.assertTrue(by_path["extra.py"]["is_untracked"])
            self.assertTrue(len(by_path["app.py"]["hunks"]) >= 1)

        # Checkpoint diff
        q_chk = urllib.parse.urlencode({"scope": "checkpoint", "from_ref": cp1["ref"], "to_ref": cp2["ref"]})
        code, res_chk, _ = _http_json(srv.base_url + f"/api/diff?{q_chk}")
        self.assertEqual(code, 200, res_chk)
        self.assertIn("extra.py", {f["path"] for f in res_chk["files"]})

        # Worktree diff
        c, wt_res, _ = _http_json(srv.base_url + "/api/worktrees/create", method="POST", body={"name": "wt-d"}, headers=hdr)
        self.assertEqual(c, 200, wt_res)
        wt_path = Path(wt_res["path"])
        (wt_path / "wt_file.py").write_text("WT = 1\n", encoding="utf-8")
        c, res_wt, _ = _http_json(srv.base_url + "/api/diff?scope=worktree&name=wt-d")
        self.assertEqual(c, 200, res_wt)
        self.assertIn("wt_file.py", {f["path"] for f in res_wt["files"]})

        # claude_bg JSONL log tailing via GET /api/runs/<job_id>/logs
        encoded_cwd = re.sub(r"[^A-Za-z0-9]", "-", str(self.repo.resolve()))
        claude_proj = self.fake_home / ".claude" / "projects" / encoded_cwd
        claude_proj.mkdir(parents=True, exist_ok=True)
        sid = "claude-bg-sess-777"
        (claude_proj / f"{sid}.jsonl").write_text(
            "\n".join([
                json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"path": "app.py"}}]}}),
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "CLAUDE_BG_LOG_LINE_OK"}]}}),
            ]) + "\n",
            encoding="utf-8",
        )
        m_path = srv.run_dir / "manifest.json"
        m = json.loads(m_path.read_text(encoding="utf-8"))
        m["jobs"].append({
            "job_id": "job-claude-bg-1",
            "harness": "claude",
            "mode": "write",
            "workdir": str(self.repo),
            "session_id": sid,
            "stdout_jsonl": "",
            "status": "RUNNING",
        })
        m_path.write_text(json.dumps(m), encoding="utf-8")

        c_logs, logs_res, _ = _http_json(srv.base_url + "/api/runs/job-claude-bg-1/logs?tail=50")
        self.assertEqual(c_logs, 200, logs_res)
        lines = [e["line"] for e in logs_res["entries"]]
        self.assertTrue(any("Edit" in ln for ln in lines), lines)
        self.assertTrue(any("CLAUDE_BG_LOG_LINE_OK" in ln for ln in lines), lines)

    def test_all_mutations_board_worktrees_checkpoints_coordinator_exit_harnesses_notify(self) -> None:
        self._register_mock_acp("mock-fast", mode="fast")
        srv, _ = self._start_server()
        ui_tok, _, _ = _extract_ui_token(srv.base_url)
        hdr = {"X-HL-Token": ui_tok}

        # 0. Init Run with max_rounds=1 to also test max_rounds rework-brief guard
        c, init_res, _ = _http_json(
            srv.base_url + "/api/run/init",
            method="POST",
            body={"slug": "full-mut", "max_rounds": 1},
            headers=hdr,
        )
        self.assertEqual(c, 200, init_res)

        # 1. Extended delegate + reply + switch(handoff) + standalone handoff
        c, del_res, _ = _http_json(
            srv.base_url + "/api/jobs/delegate",
            method="POST",
            body={"to": "mock-fast", "prompt": "implement X", "wave": "W1", "label": "worker-x"},
            headers=hdr,
        )
        self.assertEqual(c, 202, del_res)
        del_key = del_res["run_key"]
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            _, lres, _ = _http_json(srv.base_url + f"/api/runs/{urllib.parse.quote(del_key)}/logs")
            if lres.get("status") == "COMPLETED":
                break
            time.sleep(0.05)
        self.assertEqual(lres.get("status"), "COMPLETED")
        self.assertIn("ACP_ECHO_OK", lres.get("reply", ""))

        # Terminal-status preservation on /cancel (already COMPLETED must not flip to CANCELLED)
        c_term_can, term_can_res, _ = _http_json(
            srv.base_url + f"/api/jobs/{urllib.parse.quote(del_key)}/cancel",
            method="POST",
            body={},
            headers=hdr,
        )
        self.assertEqual(c_term_can, 200, term_can_res)
        self.assertEqual(term_can_res.get("status"), "COMPLETED")
        self.assertTrue(term_can_res.get("already_terminal"))

        # 400 invalid_input on non-integer max_rounds / check_timeout
        c_bad_init, bad_init_res, _ = _http_json(
            srv.base_url + "/api/run/init",
            method="POST",
            body={"slug": "bad-int", "max_rounds": "not-an-int"},
            headers=hdr,
        )
        self.assertEqual(c_bad_init, 400, bad_init_res)
        self.assertEqual(bad_init_res.get("code"), "invalid_input")

        c_bad_cmp, bad_cmp_res, _ = _http_json(
            srv.base_url + "/api/worktrees/compare",
            method="POST",
            body={"names": ["wt-a"], "check_timeout": "abc"},
            headers=hdr,
        )
        self.assertEqual(c_bad_cmp, 400, bad_cmp_res)
        self.assertEqual(bad_cmp_res.get("code"), "invalid_input")

        c_rep, rep_res, _ = _http_json(
            srv.base_url + f"/api/jobs/{urllib.parse.quote(del_key)}/reply",
            method="POST",
            body={"prompt": "follow-up check"},
            headers=hdr,
        )
        self.assertEqual(c_rep, 202, rep_res)

        c_sw, sw_res, _ = _http_json(
            srv.base_url + f"/api/jobs/{urllib.parse.quote(del_key)}/switch",
            method="POST",
            body={"mode": "handoff", "to_harness": "codex", "instruction": "finish review"},
            headers=hdr,
        )
        self.assertEqual(c_sw, 200, sw_res)
        self.assertTrue(Path(sw_res["handoff_file"]).is_file())

        # 2. Board Tasks, DAG 409 gate, Findings, Resolve, Rework-Brief 409 guards, Decisions, Retro
        _http_json(srv.base_url + "/api/board/tasks", method="POST", body={"task_id": "T-1", "title": "Base"}, headers=hdr)
        _http_json(
            srv.base_url + "/api/board/tasks",
            method="POST",
            body={"task_id": "T-2", "title": "Child", "depends_on": ["T-1"]},
            headers=hdr,
        )

        # Unmet depends_on -> 409
        c, b, _ = _http_json(
            srv.base_url + "/api/board/tasks/T-2/move",
            method="POST",
            body={"to_column": "in_progress"},
            headers=hdr,
        )
        self.assertEqual(c, 409, b)

        # Rework brief dispatch with 0 open findings -> 409
        c, b, _ = _http_json(
            srv.base_url + "/api/board/rework-brief",
            method="POST",
            body={"dispatch": True, "to_harness": "mock-fast"},
            headers=hdr,
        )
        self.assertEqual(c, 409, b)
        self.assertEqual(b.get("code"), "no_open_findings")

        # Add BLOCKING finding tied to T-1
        c, f_res, _ = _http_json(
            srv.base_url + "/api/board/findings",
            method="POST",
            body={
                "file": "app.py",
                "line": 2,
                "severity": "BLOCKING",
                "root_cause": "missing_guard",
                "summary": "Need input guard",
                "task_id": "T-1",
            },
            headers=hdr,
        )
        self.assertEqual(c, 200, f_res)
        fid = f_res["finding"]["id"]

        # Open BLOCKING finding blocks moving T-1 -> done (409)
        c, b, _ = _http_json(
            srv.base_url + "/api/board/tasks/T-1/move",
            method="POST",
            body={"to_column": "done"},
            headers=hdr,
        )
        self.assertEqual(c, 409, b)

        # Build rework brief (non-dispatch 200)
        c, rb, _ = _http_json(srv.base_url + "/api/board/rework-brief", method="POST", body={"task_id": "T-1"}, headers=hdr)
        self.assertEqual(c, 200, rb)
        self.assertEqual(rb["open_count"], 1)
        self.assertIn("app.py:2", rb["brief"])

        # Bump manifest round=1 == max_rounds=1 to verify max_rounds_reached 409 guard on dispatch=true
        m_path = srv.run_dir / "manifest.json"
        m = json.loads(m_path.read_text(encoding="utf-8"))
        m["round"] = 1
        m_path.write_text(json.dumps(m), encoding="utf-8")
        c, b, _ = _http_json(
            srv.base_url + "/api/board/rework-brief",
            method="POST",
            body={"dispatch": True, "to_harness": "mock-fast"},
            headers=hdr,
        )
        self.assertEqual(c, 409, b)
        self.assertEqual(b.get("code"), "max_rounds_reached")

        # Resolve finding -> T-1 -> done -> T-2 -> in_progress
        c, _, _ = _http_json(
            srv.base_url + f"/api/board/findings/{urllib.parse.quote(fid)}/resolve",
            method="POST",
            body={"status": "fixed", "resolution": "Guarded"},
            headers=hdr,
        )
        self.assertEqual(c, 200)
        c, _, _ = _http_json(srv.base_url + "/api/board/tasks/T-1/move", method="POST", body={"to_column": "done"}, headers=hdr)
        self.assertEqual(c, 200)
        c, _, _ = _http_json(srv.base_url + "/api/board/tasks/T-2/move", method="POST", body={"to_column": "in_progress"}, headers=hdr)
        self.assertEqual(c, 200)

        # Decisions + resolve
        c, d_res, _ = _http_json(
            srv.base_url + "/api/board/decisions",
            method="POST",
            body={"question": "Use SQLite or JSON?", "options": ["SQLite", "JSON"], "recommended": "JSON"},
            headers=hdr,
        )
        self.assertEqual(c, 200, d_res)
        did = d_res["decision"]["id"]
        c, dr_res, _ = _http_json(
            srv.base_url + f"/api/board/decisions/{urllib.parse.quote(did)}/resolve",
            method="POST",
            body={"choice": "JSON"},
            headers=hdr,
        )
        self.assertEqual(c, 200, dr_res)
        self.assertEqual(dr_res["decision"]["status"], "decided")

        # Retro
        c, ret_res, _ = _http_json(
            srv.base_url + "/api/board/retro",
            method="POST",
            body={"manual_lessons": ["API Lock: Serialize board updates per run_dir"], "tags": ["api"]},
            headers=hdr,
        )
        self.assertEqual(c, 200, ret_res)
        self.assertGreaterEqual(ret_res["added_count"], 1)

        # 3. Worktrees create/compare/merge/cleanup + 409 conflict guard
        c, wt_a, _ = _http_json(srv.base_url + "/api/worktrees/create", method="POST", body={"name": "wt-a"}, headers=hdr)
        self.assertEqual(c, 200, wt_a)
        c, wt_b, _ = _http_json(srv.base_url + "/api/worktrees/create", method="POST", body={"name": "wt-b"}, headers=hdr)
        self.assertEqual(c, 200, wt_b)

        p_a = Path(wt_a["path"])
        (p_a / "app.py").write_text("def greet():\n    return 'from-wt-a'\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=p_a, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: wt-a"], cwd=p_a, check=True)

        p_b = Path(wt_b["path"])
        (p_b / "app.py").write_text("def greet():\n    return 'from-wt-b'\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=p_b, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: wt-b"], cwd=p_b, check=True)

        c, cmp_res, _ = _http_json(
            srv.base_url + "/api/worktrees/compare",
            method="POST",
            body={"names": ["wt-a", "wt-b"], "check_cmd": f"{sys.executable} -B -c \"import app; assert app.greet() == 'from-wt-a'\""},
            headers=hdr,
        )
        self.assertEqual(c, 200, cmp_res)
        by_n = {cand["name"]: cand for cand in cmp_res["candidates"]}
        self.assertTrue(by_n["wt-a"]["check"]["passed"])
        self.assertFalse(by_n["wt-b"]["check"]["passed"])

        # Merge winner wt-a (200), then merge conflicting wt-b (409)
        c, m_ok, _ = _http_json(srv.base_url + "/api/worktrees/merge", method="POST", body={"name": "wt-a", "strategy": "ff-only"}, headers=hdr)
        self.assertEqual(c, 200, m_ok)
        c, m_bad, _ = _http_json(srv.base_url + "/api/worktrees/merge", method="POST", body={"name": "wt-b", "strategy": "merge"}, headers=hdr)
        self.assertEqual(c, 409, m_bad)
        subprocess.run(["git", "merge", "--abort"], cwd=self.repo, capture_output=True)

        c, _, _ = _http_json(srv.base_url + "/api/worktrees/cleanup", method="POST", body={"name": "wt-a", "delete_branch": True}, headers=hdr)
        self.assertEqual(c, 200)
        c, _, _ = _http_json(srv.base_url + "/api/worktrees/cleanup", method="POST", body={"name": "wt-b", "force": True, "delete_branch": True}, headers=hdr)
        self.assertEqual(c, 200)

        # 4. Checkpoints save & restore
        c, cp_before, _ = _http_json(srv.base_url + "/api/checkpoints/save", method="POST", body={"label": "clean-state"}, headers=hdr)
        self.assertEqual(c, 200)
        (self.repo / "app.py").write_text("CORRUPTED = True\n", encoding="utf-8")
        c, cp_rest, _ = _http_json(
            srv.base_url + "/api/checkpoints/restore",
            method="POST",
            body={"ref": cp_before["ref"], "safety_backup": True},
            headers=hdr,
        )
        self.assertEqual(c, 200, cp_rest)
        self.assertIn("from-wt-a", (self.repo / "app.py").read_text(encoding="utf-8"))

        # 5. Coordinator context, slots, handoff, wrapup
        c, ctx_res, _ = _http_json(srv.base_url + "/api/coordinator/context?hours=3")
        self.assertEqual(c, 200, ctx_res)
        self.assertIn("sessions", ctx_res)

        c, sl_req, _ = _http_json(
            srv.base_url + "/api/coordinator/slots/request",
            method="POST",
            body={"owner": "w1", "command": "test"},
            headers=hdr,
        )
        self.assertEqual(c, 200, sl_req)
        self.assertTrue(sl_req["granted"])
        c, sl_stat, _ = _http_json(srv.base_url + "/api/coordinator/slots")
        self.assertEqual(c, 200, sl_stat)
        self.assertEqual(len(sl_stat["state"]["holders"]), 1)
        c, sl_rel, _ = _http_json(
            srv.base_url + "/api/coordinator/slots/release",
            method="POST",
            body={"owner": "w1", "result": "ok"},
            headers=hdr,
        )
        self.assertEqual(c, 200, sl_rel)

        c, ho_res, _ = _http_json(
            srv.base_url + "/api/coordinator/handoff",
            method="POST",
            body={"doing_now": "API verification"},
            headers=hdr,
        )
        self.assertEqual(c, 200, ho_res)
        self.assertTrue(Path(ho_res["latest_handover_file"]).is_file())

        c, wu_res, _ = _http_json(srv.base_url + "/api/coordinator/wrapup", method="POST", body={}, headers=hdr)
        self.assertEqual(c, 200, wu_res)
        self.assertTrue(wu_res["ok"])

        # 6. Exit evaluate & react
        c, ev_res, _ = _http_json(srv.base_url + "/api/exit/evaluate", method="POST", body={"sample_progress": True}, headers=hdr)
        self.assertEqual(c, 200, ev_res)
        self.assertIn("action", ev_res["decision"])

        c, bad_react, _ = _http_json(srv.base_url + "/api/exit/react", method="POST", body={}, headers=hdr)
        self.assertEqual(bad_react.get("code"), "missing_reaction")
        self.assertEqual(c, 400)

        c, react_res, _ = _http_json(
            srv.base_url + "/api/exit/react",
            method="POST",
            body={"category": "ci_failed", "summary": "unit failure"},
            headers=hdr,
        )
        self.assertEqual(c, 200, react_res)

        # 7. Harnesses scan / models / test / reset-cooldown
        c, hr_list, _ = _http_json(srv.base_url + "/api/harnesses")
        self.assertEqual(c, 200, hr_list)
        self.assertIn("mock-fast", hr_list["members"])

        c, mod_res, _ = _http_json(srv.base_url + "/api/harnesses/mock-fast/models")
        self.assertEqual(c, 200, mod_res)
        self.assertIn("mock-pro", mod_res["info"]["model"])

        c, scan_res, _ = _http_json(srv.base_url + "/api/harnesses/scan", method="POST", body={}, headers=hdr)
        self.assertEqual(c, 200, scan_res)

        c, test_res, _ = _http_json(
            srv.base_url + "/api/harnesses/test",
            method="POST",
            body={"members": ["mock-fast"]},
            headers=hdr,
        )
        self.assertEqual(c, 202, test_res)

        hr_mod.note_member_failure("mock-fast", "simulated error")
        self.assertIsNotNone(hr_mod.check_member_cooldown("mock-fast"))
        c, rst_res, _ = _http_json(
            srv.base_url + "/api/harnesses/reset-cooldown",
            method="POST",
            body={"member": "mock-fast"},
            headers=hdr,
        )
        self.assertEqual(c, 200, rst_res)
        self.assertIn("mock-fast", rst_res["cleared"])
        self.assertIsNone(hr_mod.check_member_cooldown("mock-fast"))

        # 8. Notify config & test with real loopback webhook receiver
        received: list[dict[str, Any]] = []

        class Receiver(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or "0")
                received.append(json.loads(self.rfile.read(n).decode("utf-8")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        wh_httpd = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
        wh_port = wh_httpd.server_address[1]
        threading.Thread(target=wh_httpd.serve_forever, daemon=True).start()
        try:
            wh_url = f"http://127.0.0.1:{wh_port}/notify"
            c, nc_res, _ = _http_json(
                srv.base_url + "/api/notify/config",
                method="POST",
                body={"webhook_url": wh_url, "enable_macos": False, "on_events": ["run_event", "ESCALATED"]},
                headers=hdr,
            )
            self.assertEqual(c, 200, nc_res)
            self.assertEqual(nc_res["notify_config"]["webhook_url"], wh_url)

            _, st_after, _ = _http_json(srv.base_url + "/api/state")
            self.assertEqual(st_after["notify_config"]["webhook_url"], wh_url)

            c, nt_res, _ = _http_json(
                srv.base_url + "/api/notify/test",
                method="POST",
                body={"title": "WB Notify", "message": "hello webhook"},
                headers=hdr,
            )
            self.assertEqual(c, 200, nt_res)
            self.assertTrue(nt_res["ok"])
            self.assertTrue(any(r.get("title") == "WB Notify" and r.get("message") == "hello webhook" for r in received), received)
        finally:
            wh_httpd.shutdown()
            wh_httpd.server_close()


if __name__ == "__main__":
    unittest.main()
