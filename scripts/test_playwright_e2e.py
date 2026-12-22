#!/usr/bin/env python3
"""Real-browser Playwright E2E test for the harness-loop Web Workbench.

- Gracefully skips via `unittest.SkipTest` when `playwright` is not importable
  (e.g. vanilla system python3).
- Executes full end-to-end Chromium browser verification across all 5 tabs when
  run under an environment with Playwright (e.g. `/Users/charles/wechat-venv/bin/python`).
- Isolates HOME, HARNESS_LOOP_CONFIG, and Git repository in TemporaryDirectory().
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Any

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except ImportError:
    sync_playwright = None  # type: ignore[assignment]
    HAS_PLAYWRIGHT = False

SCRIPTS_DIR = Path(__file__).resolve().parent
os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
sys.path.insert(0, str(SCRIPTS_DIR))

import harness_registry as hr_mod
import live_server as ls_mod


MOCK_E2E_ACP_CODE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, sys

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
                "sessionId": "e2e-acp-sess-1",
                "configOptions": [
                    {"id": "model", "category": "model", "options": [{"value": "e2e-fast"}]},
                    {"id": "effort", "category": "effort", "options": [{"value": "medium"}]},
                ],
            })
        elif method == "session/set_config_option":
            reply({"ok": True})
        elif method == "session/prompt":
            prompt_txt = (params.get("prompt") or [{}])[0].get("text", "")
            notify("session/update", {
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-e2e-1",
                    "title": "inspect_workspace",
                    "kind": "read",
                    "status": "completed",
                }
            })
            notify("session/update", {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"ACP_E2E_ECHO_OK|chars={len(prompt_txt)}"},
                }
            })
            reply({"stopReason": "end_turn"})
    """
)


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright Python package is not installed in this interpreter")
class TestWebWorkbenchPlaywrightE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-pw-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.cfg_path = self.tmp / "cfg" / "registry.json"

        self.old_home = os.environ.get("HOME")
        self.old_cfg = os.environ.get("HARNESS_LOOP_CONFIG")
        self.old_cool = os.environ.get("HARNESS_LOOP_RETRY_COOLDOWN")
        self.old_pw_browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        if not self.old_pw_browsers and self.old_home:
            real_pw_cache = Path(self.old_home) / "Library" / "Caches" / "ms-playwright"
            if real_pw_cache.is_dir():
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(real_pw_cache)
        os.environ["HOME"] = str(self.fake_home)
        os.environ["HARNESS_LOOP_CONFIG"] = str(self.cfg_path)
        os.environ["HARNESS_LOOP_RETRY_COOLDOWN"] = "120"

        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "e2e@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "E2E"], cwd=self.repo, check=True)
        (self.repo / "app.py").write_text("def hello():\n    return 'v1'\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: init"], cwd=self.repo, check=True)

        # Prepare tracked modification + untracked file so Diff tab has rich hunks
        (self.repo / "app.py").write_text("def hello():\n    return 'v2-modified'\n", encoding="utf-8")
        (self.repo / "feature.py").write_text("def feat():\n    return 42\n", encoding="utf-8")

        self.mock_acp = self.tmp / "mock_e2e_acp.py"
        self.mock_acp.write_text(MOCK_E2E_ACP_CODE, encoding="utf-8")
        os.chmod(self.mock_acp, 0o755)
        hr_mod.add_member("mock-echo", "acp", [sys.executable, str(self.mock_acp)])
        with hr_mod.registry_lock():
            reg = hr_mod.load_registry(auto_scan=False)
            reg.setdefault("tested", {})["mock-echo"] = {"answers": True, "writes": True}
            hr_mod.save_registry(reg)

        self.server = ls_mod.LiveServer(self.repo, port=0, debounce_sec=0.02)
        self.info = self.server.start_background()

    def tearDown(self) -> None:
        try:
            self.server.stop()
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
        if self.old_pw_browsers is None:
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
        else:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = self.old_pw_browsers
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_workbench_5_tabs_e2e_flow(self) -> None:
        console_errors: list[str] = []
        page_errors: list[str] = []
        bad_http_responses: list[str] = []
        expected_409_seen: list[str] = []
        guard_state: dict[str, bool] = {"allow_409": False}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 960})
            page = context.new_page()

            def _on_console(msg: Any) -> None:
                if msg.type == "error":
                    txt = msg.text
                    if guard_state["allow_409"] and "409" in txt:
                        return
                    console_errors.append(txt)

            def _on_pageerror(err: Any) -> None:
                page_errors.append(str(err))

            def _on_response(resp: Any) -> None:
                if resp.status >= 400:
                    if guard_state["allow_409"] and resp.status == 409 and "/api/board/tasks/T-2/move" in resp.url:
                        expected_409_seen.append(f"{resp.status} {resp.url}")
                        return
                    bad_http_responses.append(f"{resp.status} {resp.url}")

            page.on("console", _on_console)
            page.on("pageerror", _on_pageerror)
            page.on("response", _on_response)

            try:
                page.goto(self.server.base_url, wait_until="domcontentloaded")

                # 0. Verify SSE connected + standalone mode -> Init Run
                page.locator('[data-testid="sse-status"]').wait_for(state="visible", timeout=5000)
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"sse-status\"]').textContent.includes('已连接')",
                    timeout=6000,
                )
                page.locator('[data-testid="standalone-badge"]').wait_for(state="visible", timeout=5000)

                page.click('[data-testid="btn-init-run"]')
                page.fill('[data-testid="init-slug"]', "e2e-demo")
                page.click('[data-testid="init-submit-btn"]')
                page.locator('[data-testid="standalone-badge"]').wait_for(state="hidden", timeout=5000)
                page.wait_for_function(
                    "() => !document.querySelector('[data-testid=\"phase-pill\"]').textContent.includes('STANDALONE')",
                    timeout=5000,
                )

                # 1. Tab 1: Cast launch + live SSE streaming output
                page.select_option('[data-testid="cast-scene"]', "ask")
                page.select_option('[data-testid="cast-to"]', "mock-echo")
                page.fill('[data-testid="cast-task"]', "Summarize repo status in E2E")
                page.click('[data-testid="cast-submit"]')

                page.locator('[data-testid^="thread-item-cast-ask-"]').first.wait_for(state="visible", timeout=5000)
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"thread-logs\"]').textContent.includes('ACP_E2E_ECHO_OK')",
                    timeout=8000,
                )

                # 2. Tab 2: Diff & clickable file:line comment (regression guard on modified hunk old_line == new_line) -> rework brief -> finding resolve
                page.click('[data-testid="tab-diff"]')
                page.click('[data-testid="diff-load-btn"]')
                page.locator('[data-diff-file-block="app.py"] .diff-line.add').first.wait_for(state="visible", timeout=5000)
                page.locator('[data-diff-file-block="app.py"] .diff-line.add').first.click()

                page.locator('[data-testid="inline-finding-form"]').wait_for(state="visible", timeout=3000)
                self.assertEqual(
                    page.locator('[data-testid="inline-finding-form"]').count(),
                    1,
                    "Modified hunk with old_line == new_line must render exactly one inline-finding-form",
                )
                page.select_option('[data-testid="finding-severity"]', "BLOCKING")
                page.fill('[data-testid="finding-root-cause"]', "missing-e2e-guard")
                page.fill('[data-testid="finding-summary"]', "Line needs explicit validation")
                page.click('[data-testid="finding-submit"]')

                page.locator('[data-testid="finding-card-F-001"]').wait_for(state="visible", timeout=5000)

                # Generate rework brief while F-001 is open
                page.click('[data-testid="build-rework-brief-btn"]')
                page.locator('[data-testid="rework-brief-output"]').wait_for(state="visible", timeout=5000)
                self.assertIn("missing-e2e-guard", page.locator('[data-testid="rework-brief-output"]').inner_text())

                # Resolve F-001
                page.click('[data-testid="resolve-finding-F-001"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"finding-card-F-001\"]').textContent.includes('fixed')",
                    timeout=5000,
                )

                # 3. Tab 3: Task DAG + guarded negative 409 dependency check + valid moves + Decision + Retro
                page.click('[data-testid="tab-board"]')

                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/api/board/tasks") and r.status == 200,
                    timeout=5000,
                ):
                    page.fill('[data-testid="task-title"]', "Upstream task")
                    page.fill('[data-testid="task-id"]', "T-1")
                    page.click('[data-testid="add-task-btn"]')
                page.locator('[data-testid="task-card-T-1"]').wait_for(state="visible", timeout=5000)

                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/api/board/tasks") and r.status == 200,
                    timeout=5000,
                ):
                    page.fill('[data-testid="task-title"]', "Downstream task")
                    page.fill('[data-testid="task-id"]', "T-2")
                    page.fill('[data-testid="task-depends-on"]', "T-1")
                    page.click('[data-testid="add-task-btn"]')
                page.locator('[data-testid="task-card-T-2"]').wait_for(state="visible", timeout=5000)

                # Guarded negative 409 check: move T-2 before T-1 is done.
                # Also verify draft preservation: selecting `in_progress` on #move-select-T-2 survives
                # both an SSE board_event re-render and an explicit refreshState() re-render.
                guard_state["allow_409"] = True
                try:
                    page.select_option('[data-testid="move-select-T-2"]', "in_progress")
                    self.assertEqual(page.locator('[data-testid="move-select-T-2"]').input_value(), "in_progress")

                    with page.expect_response(lambda r: "/api/state" in r.url and r.status == 200, timeout=5000):
                        page.click('[data-testid="btn-refresh"]')
                    self.assertEqual(
                        page.locator('[data-testid="move-select-T-2"]').input_value(),
                        "in_progress",
                        "#move-select-T-2 draft must survive refreshState() re-render",
                    )

                    # Trigger an out-of-band board mutation -> SSE board_event re-render
                    with page.expect_response(
                        lambda r: r.request.method == "POST" and r.url.endswith("/api/board/tasks") and r.status == 200,
                        timeout=5000,
                    ):
                        page.fill('[data-testid="task-title"]', "Side task for SSE board_event")
                        page.fill('[data-testid="task-id"]', "T-SSE-DRAFT")
                        page.click('[data-testid="add-task-btn"]')
                    page.locator('[data-testid="task-card-T-SSE-DRAFT"]').wait_for(state="visible", timeout=5000)
                    self.assertEqual(
                        page.locator('[data-testid="move-select-T-2"]').input_value(),
                        "in_progress",
                        "#move-select-T-2 draft must survive SSE board_event re-render",
                    )

                    page.click('[data-testid="move-btn-T-2"]')
                    page.locator('[data-testid="board-alert-banner"]').wait_for(state="visible", timeout=5000)
                    self.assertIn("409", page.locator('[data-testid="board-alert-banner"]').inner_text())
                finally:
                    guard_state["allow_409"] = False
                self.assertEqual(len(expected_409_seen), 1, "Expected exactly one guarded 409 on blocked DAG move")

                # Valid moves: T-1 -> done, then T-2 -> in_progress
                with page.expect_response(
                    lambda r: r.request.method == "POST" and "/api/board/tasks/T-1/move" in r.url and r.status == 200,
                    timeout=5000,
                ):
                    page.select_option('[data-testid="move-select-T-1"]', "done")
                    page.click('[data-testid="move-btn-T-1"]')
                page.locator('[data-testid="board-col-done"] [data-testid="task-card-T-1"]').wait_for(state="visible", timeout=5000)

                with page.expect_response(
                    lambda r: r.request.method == "POST" and "/api/board/tasks/T-2/move" in r.url and r.status == 200,
                    timeout=5000,
                ):
                    page.select_option('[data-testid="move-select-T-2"]', "in_progress")
                    page.click('[data-testid="move-btn-T-2"]')
                page.locator('[data-testid="board-col-in_progress"] [data-testid="task-card-T-2"]').wait_for(state="visible", timeout=5000)

                # Human Decision create + resolve
                page.fill('[data-testid="decision-question"]', "Ship E2E release?")
                page.fill('[data-testid="decision-options"]', "Approve, Defer")
                page.click('[data-testid="add-decision-btn"]')
                page.locator('[data-testid="resolve-decision-D-001-0"]').wait_for(state="visible", timeout=5000)
                page.click('[data-testid="resolve-decision-D-001-0"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"decision-card-D-001\"]').textContent.includes('Approve')",
                    timeout=5000,
                )

                # Retro extraction
                page.fill('[data-testid="retro-lessons"]', "E2E Guard: Always verify DAG transitions")
                page.fill('[data-testid="retro-tags"]', "e2e,dag")
                page.click('[data-testid="run-retro-btn"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"learnings-list\"]').textContent.includes('E2E Guard')",
                    timeout=5000,
                )

                # 4. Tab 4: Worktree create + Arena compare + Checkpoint save
                page.click('[data-testid="tab-workspace"]')
                page.fill('[data-testid="wt-name"]', "wt-e2e")
                page.click('[data-testid="wt-create-btn"]')
                page.locator('[data-testid="wt-select-wt-e2e"]').wait_for(state="visible", timeout=6000)

                page.check('[data-testid="wt-select-wt-e2e"]')
                page.fill('[data-testid="arena-check-cmd"]', f'{sys.executable} -B -c "print(\'arena-pass\')"')
                page.click('[data-testid="arena-compare-btn"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"arena-result\"]').textContent.includes('PASS')",
                    timeout=8000,
                )

                page.fill('[data-testid="chk-label"]', "e2e-snap")
                page.click('[data-testid="chk-save-btn"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"checkpoints-tbody\"]').textContent.includes('e2e-snap')",
                    timeout=5000,
                )

                # 5. Tab 5: Coordinator Context, Slot Request+Release, Wrapup, Harness Scan, Hook Snippets, Notify Config
                page.click('[data-testid="tab-coordinator"]')
                page.click('[data-testid="ctx-scan-btn"]')

                page.fill('[data-testid="slot-owner"]', "e2e-slot")
                page.fill('[data-testid="slot-command"]', "unittest")
                page.click('[data-testid="slot-request-btn"]')
                page.locator('[data-testid="slot-release-e2e-slot"]').wait_for(state="visible", timeout=5000)
                page.click('[data-testid="slot-release-e2e-slot"]')
                page.locator('[data-testid="slot-release-e2e-slot"]').wait_for(state="hidden", timeout=5000)

                page.click('[data-testid="coord-wrapup-btn"]')
                page.locator('[data-testid="coord-wrapup-output"]').wait_for(state="visible", timeout=5000)

                page.click('[data-testid="harness-scan-btn"]')
                page.locator('[data-testid="harness-models-mock-echo"]').wait_for(state="visible", timeout=5000)

                page.click('[data-testid="fetch-hook-snippets-btn"]')
                page.locator('[data-testid="hook-snippets-output"]').wait_for(state="visible", timeout=5000)
                self.assertIn("claude_settings_json", page.locator('[data-testid="hook-snippets-output"]').inner_text())

                page.fill('[data-testid="notify-events"]', "run_event,ESCALATED")
                page.click('[data-testid="notify-save-btn"]')

                # Verify SSE drawer captured events
                page.click('[data-testid="toggle-sse-drawer"]')
                page.locator('[data-testid="sse-drawer"]').wait_for(state="visible", timeout=3000)
                sse_count = int(page.locator("#sse-count-badge").inner_text().strip())
                self.assertGreater(sse_count, 0)
            finally:
                context.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Unexpected browser console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Unexpected browser page errors: {page_errors}")
        self.assertEqual(bad_http_responses, [], f"Unexpected HTTP >=400 responses: {bad_http_responses}")


if __name__ == "__main__":
    unittest.main()
