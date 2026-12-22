#!/usr/bin/env python3
"""Isolated tests for bin/harness-loop, setup_wizard.py, cli_picker.py,
scenes_handoff.match_spoken_scene, and install.sh.

Pure Python 3.9+ standard library unittest.
All HOME, HARNESS_LOOP_CONFIG, and Git repositories are strictly isolated inside TemporaryDirectory().
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Optional

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None  # type: ignore[assignment]

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPTS_DIR.parent
BIN_WRAPPER = SKILL_ROOT / "bin" / "harness-loop"
INSTALL_SH = SKILL_ROOT / "install.sh"
LOOPCTL = SCRIPTS_DIR / "loopctl.py"

os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
sys.path.insert(0, str(SCRIPTS_DIR))

import cli_picker as picker_mod
import harness_registry as hr_mod
import live_server as ls_mod
import scenes_handoff as sh_mod
import setup_wizard as sw_mod


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _snapshot_tree(root: Path) -> list[tuple[str, int]]:
    if not root.exists():
        return []
    entries: list[tuple[str, int]] = []
    for p in sorted(root.rglob("*")):
        try:
            st = p.lstat()
            entries.append((str(p.relative_to(root)), int(st.st_mtime_ns)))
        except OSError:
            pass
    return entries


class TestOnboardingAndPicker(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-onboard-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.cfg_dir = self.fake_home / ".config" / "harness-loop"
        self.cfg_path = self.cfg_dir / "registry.json"

        self.old_home = os.environ.get("HOME")
        self.old_cfg = os.environ.get("HARNESS_LOOP_CONFIG")
        self.old_no_open = os.environ.get("HARNESS_LOOP_NO_OPEN")
        os.environ["HOME"] = str(self.fake_home)
        os.environ["HARNESS_LOOP_CONFIG"] = str(self.cfg_path)
        os.environ["HARNESS_LOOP_NO_OPEN"] = "1"

        self.iso_env = dict(os.environ)

    def tearDown(self) -> None:
        for k, old in (
            ("HOME", self.old_home),
            ("HARNESS_LOOP_CONFIG", self.old_cfg),
            ("HARNESS_LOOP_NO_OPEN", self.old_no_open),
        ):
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bin_wrapper_multihop_symlink_and_doctor_zero_write_invariant(self) -> None:
        hop2 = self.tmp / "hop2" / "hl-link-2"
        hop1 = self.tmp / "hop1" / "hl-link-1"
        hop2.parent.mkdir(parents=True)
        hop1.parent.mkdir(parents=True)
        os.symlink(str(BIN_WRAPPER), str(hop2))
        os.symlink(str(hop2), str(hop1))

        before_home = _snapshot_tree(self.fake_home)

        p_doc = subprocess.run(
            [str(hop1), "doctor", "--json"],
            env=self.iso_env,
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(p_doc.stdout)
        for req_key in ("ok", "python_version", "skill_root", "binaries", "skill_mounts", "agy_brain_roots", "setup_status"):
            self.assertIn(req_key, doc)
        self.assertTrue(doc["ok"])
        self.assertEqual(Path(doc["skill_root"]).resolve(), SKILL_ROOT.resolve())

        # Zero-disk-write invariant for doctor
        after_home = _snapshot_tree(self.fake_home)
        self.assertEqual(before_home, after_home, "doctor --json must perform zero disk writes")

        p_dry = subprocess.run(
            [str(hop1), "setup", "--dry-run", "--json"],
            env=self.iso_env,
            capture_output=True,
            text=True,
            check=True,
        )
        dry = json.loads(p_dry.stdout)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(before_home, _snapshot_tree(self.fake_home), "setup --dry-run must perform zero disk writes")

    def test_setup_wizard_idempotence_backups_preserve_existing_and_toml_fallback(self) -> None:
        # 1. Pre-populate user configs with existing MCP servers, hooks, TOML comments/tables & custom notify
        claude_json = self.fake_home / ".claude.json"
        original_claude_json = json.dumps({"theme": "dark", "mcpServers": {"user-mcp": {"command": "echo", "args": ["1"]}}})
        claude_json.write_text(original_claude_json, encoding="utf-8")

        claude_settings = self.fake_home / ".claude" / "settings.json"
        claude_settings.parent.mkdir(parents=True, exist_ok=True)
        claude_settings.write_text(
            json.dumps({
                "model": "sonnet",
                "hooks": {
                    "PreToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "echo user-hook"}]}]
                },
            }),
            encoding="utf-8",
        )
        agy_mcp = self.fake_home / ".gemini" / "config" / "mcp_config.json"
        agy_mcp.parent.mkdir(parents=True, exist_ok=True)
        original_agy_mcp = json.dumps({"mcpServers": {"other": {"command": "true"}}})
        agy_mcp.write_text(original_agy_mcp, encoding="utf-8")

        codex_toml = self.fake_home / ".codex" / "config.toml"
        codex_toml.parent.mkdir(parents=True, exist_ok=True)
        original_codex = (
            "# User top-level comment\n"
            'model = "gpt-5"\n'
            'notify = ["sh", "-c", "echo custom-user-notify"]\n\n'
            "[profiles.fast]\n"
            'model = "o4-mini"\n\n'
            "[mcp_servers.user-tool]\n"
            'command = "echo"\n'
            'args = ["keep-me"]\n'
        )
        codex_toml.write_text(original_codex, encoding="utf-8")

        # Create a colliding file at ~/.local/bin/harness-loop to verify backup instead of rm
        cli_bin = self.fake_home / ".local" / "bin" / "harness-loop"
        cli_bin.parent.mkdir(parents=True, exist_ok=True)
        cli_bin.write_text("#!/bin/sh\necho old\n", encoding="utf-8")

        # 2. Dry-run leaves disk untouched
        dry_res = sw_mod.run_setup(dry_run=True, skip_scan=True)
        self.assertTrue(dry_res["ok"])
        self.assertEqual(codex_toml.read_text(encoding="utf-8"), original_codex)
        self.assertFalse(cli_bin.is_symlink())

        # 3. First real run: creates .bak.<ts> for modified files, NEVER touches MCP configs, preserves custom notify
        r1 = sw_mod.run_setup(skip_scan=True)
        self.assertTrue(r1["ok"])
        self.assertNotIn("mcp_claude", r1["steps"])
        self.assertNotIn("mcp_antigravity", r1["steps"])
        self.assertNotIn("mcp_status", r1["steps"]["codex_config"])
        self.assertEqual(r1["steps"]["codex_config"]["notify_status"], "preserved_existing")
        self.assertEqual(r1["steps"]["codex_config"]["status"], "preserved_existing")
        self.assertTrue(cli_bin.is_symlink())
        self.assertIn("backup", r1["steps"]["cli_bin"])
        self.assertTrue(Path(r1["steps"]["cli_bin"]["backup"]).exists())
        self.assertTrue(Path(r1["steps"]["claude_hooks"]["backup"]).is_file())
        self.assertNotIn("backup", r1["steps"]["codex_config"])

        # Guard: ~/.claude.json and ~/.gemini/config/mcp_config.json remain byte-for-byte untouched
        self.assertEqual(claude_json.read_text(encoding="utf-8"), original_claude_json)
        self.assertEqual(agy_mcp.read_text(encoding="utf-8"), original_agy_mcp)
        self.assertEqual(codex_toml.read_text(encoding="utf-8"), original_codex)

        # Guard: inspect_host_setup() reports no MCP section and `loopctl.py mcp` subcommand is removed
        insp = sw_mod.inspect_host_setup()
        self.assertNotIn("mcp", insp)
        self.assertFalse((SCRIPTS_DIR / "mcp_server.py").exists())
        p_no_mcp = subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "mcp"],
            env=self.iso_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(p_no_mcp.returncode, 0, "`loopctl.py mcp` must be removed")

        cs_data = json.loads(claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(cs_data["model"], "sonnet")
        pre_matchers = [e.get("matcher") for e in cs_data["hooks"]["PreToolUse"]]
        self.assertIn("Write", pre_matchers)
        self.assertIn("Bash", pre_matchers)
        self.assertIn("*", pre_matchers)
        self.assertEqual(len(cs_data["hooks"]["Stop"]), 1)

        # 4. Second run is idempotent (no new backups, all already_ok / preserved_existing)
        baks_before = sorted(p.name for p in self.fake_home.rglob("*.bak.*"))
        r2 = sw_mod.run_setup(skip_scan=True)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["steps"]["claude_hooks"]["status"], "already_ok")
        self.assertEqual(r2["steps"]["codex_config"]["status"], "preserved_existing")
        self.assertEqual(r2["steps"]["cli_bin"]["status"], "already_ok")
        self.assertEqual(baks_before, sorted(p.name for p in self.fake_home.rglob("*.bak.*")))

        # 5. --force-codex-notify overwrites custom notify in preamble while preserving comments & user sections
        r3 = sw_mod.run_setup(skip_scan=True, force_codex_notify=True)
        self.assertEqual(r3["steps"]["codex_config"]["notify_status"], "updated")
        self.assertTrue(Path(r3["steps"]["codex_config"]["backup"]).is_file())
        forced_toml = codex_toml.read_text(encoding="utf-8")
        self.assertIn("# User top-level comment", forced_toml)
        self.assertIn("[profiles.fast]", forced_toml)
        self.assertIn("[mcp_servers.user-tool]", forced_toml)
        self.assertNotIn("harness-loop]", forced_toml)
        self.assertIn("hooks", forced_toml)
        self.assertLess(forced_toml.index("notify = "), forced_toml.index("[profiles.fast]"))
        if tomllib is not None:
            parsed_forced = tomllib.loads(forced_toml)
            self.assertNotIn("harness-loop", parsed_forced.get("mcp_servers") or {})
            self.assertIn("user-tool", parsed_forced["mcp_servers"])

        # 6. Python 3.9/3.10 fallback (tomllib=None) places top-level notify strictly in preamble before first [section]
        sample_no_notify = (
            "# Header comment\n"
            'model = "gpt-5"\n\n'
            "[profiles.fast]\n"
            'model = "o4-mini"\n'
        )
        old_tomllib = sw_mod.tomllib
        sw_mod.tomllib = None  # type: ignore[assignment]
        try:
            fb_res = sw_mod._update_codex_toml_text(
                sample_no_notify,
                notify_argv=["python3", "-B", "/tmp/loopctl.py", "hooks", "emit", "--harness", "codex"],
                update_notify=True,
                force_codex_notify=False,
            )
            fb_parsed = sw_mod._parse_codex_toml(fb_res["text"])
        finally:
            sw_mod.tomllib = old_tomllib

        self.assertTrue(fb_res["changed"])
        self.assertEqual(fb_res["notify_status"], "added")
        self.assertTrue(fb_parsed["has_notify"])
        self.assertLess(fb_res["text"].index("notify = "), fb_res["text"].index("[profiles.fast]"))
        if tomllib is not None:
            real_parsed = tomllib.loads(fb_res["text"])
            self.assertIn("notify", real_parsed)
            self.assertNotIn("mcp_servers", real_parsed)

    def test_emit_live_hook_worktree_stdin_codex_argv_and_fast_silent_exit(self) -> None:
        repo = self.tmp / "emit_repo"
        _init_git_repo(repo)
        wt_dir = repo / ".worktrees" / "wt-emit"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt/emit", str(wt_dir), "HEAD"], cwd=repo, check=True)

        # 1. Without LiveServer: <50ms silent exit (both in-process & CLI)
        t0 = time.monotonic()
        no_srv = sw_mod.emit_live_hook(repo=repo, harness="claude", event="PreToolUse", stdin_text="{}")
        elapsed = time.monotonic() - t0
        self.assertTrue(no_srv["ok"])
        self.assertFalse(no_srv["emitted"])
        self.assertLess(elapsed, 0.05, f"emit_live_hook without live server took {elapsed*1000:.1f}ms")

        p_no = subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "hooks", "emit", "--repo", str(wt_dir), "--harness", "codex", '{"type":"agent-turn-complete"}'],
            env=self.iso_env,
            input="",
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p_no.returncode, 0)

        # 2. With standalone LiveServer running: emit from .worktrees/<name> via Claude stdin JSON & Codex positional JSON
        srv = ls_mod.LiveServer(repo, port=0, debounce_sec=0.02)
        srv.start_background()
        try:
            # Claude stdin JSON inside worktree
            claude_stdin = json.dumps({
                "session_id": "claude-wt-sid-1",
                "cwd": str(wt_dir),
                "tool_name": "Bash",
                "hook_event_name": "PreToolUse",
            })
            em1 = sw_mod.emit_live_hook(repo=wt_dir, harness="claude", stdin_text=claude_stdin)
            self.assertTrue(em1["emitted"], em1)
            self.assertEqual(em1["status_code"], 200)

            # Codex trailing positional JSON arg via CLI subprocess
            codex_payload = json.dumps({
                "type": "agent-turn-complete",
                "thread-id": "codex-thread-9",
                "cwd": str(wt_dir),
                "last-assistant-message": "Completed edits",
            })
            p_cx = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL), "hooks", "emit",
                    "--repo", str(wt_dir), "--harness", "codex", "--event", "notify", "--status", "idle", "--json",
                    codex_payload,
                ],
                env=self.iso_env,
                input="",
                capture_output=True,
                text=True,
                check=True,
            )
            cx_res = json.loads(p_cx.stdout)
            self.assertTrue(cx_res["emitted"], cx_res)

            snap = srv.store.snapshot()
            self.assertIn("claude-wt-sid-1", snap["sessions"])
            self.assertIn("codex-thread-9", snap["sessions"])
            self.assertEqual(snap["sessions"]["claude-wt-sid-1"]["tool_name"], "Bash")
            self.assertEqual(snap["sessions"]["codex-thread-9"]["status"], "idle")

            # Also verify `loopctl.py hooks snippet` picks up `.agent-loop/live/live-server.json` fallback
            p_snip = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL), "hooks", "snippet", "--repo", str(repo), "--json"],
                env=self.iso_env,
                capture_output=True,
                text=True,
                check=True,
            )
            snip = json.loads(p_snip.stdout)
            self.assertEqual(snip["endpoint_url"], srv.hook_url)
        finally:
            srv.stop()

    def test_cli_picker_cast_resume_handoff_and_ui_port_collision_sigterm(self) -> None:
        repo = self.tmp / "picker_repo"
        _init_git_repo(repo)
        hr_mod.add_member("alpha", "acp", [sys.executable, "-c", "print('ok')"])

        # 1. `cast` --plain --dry-run
        out_buf = io.StringIO()
        cast_res = picker_mod.run_picker(
            repo=repo,
            action="cast",
            task="inspect architecture",
            plain=True,
            dry_run=True,
            stdin=io.StringIO("1\n1\n"),
            stdout=out_buf,
        )
        self.assertTrue(cast_res["ok"], cast_res)
        self.assertTrue(cast_res["dry_run"])
        self.assertEqual(cast_res["scene"], "plan")

        # 2. `resume` gracefully handles missing latest_run.txt
        res_missing = picker_mod.run_picker(
            repo=repo,
            action="resume",
            plain=True,
            dry_run=True,
            stdin=io.StringIO("1\n"),
            stdout=io.StringIO(),
        )
        self.assertFalse(res_missing["ok"])
        self.assertEqual(res_missing["reason"], "no_active_run")

        # 3. `resume` excludes read-only consult jobs & `handoff` picks write job
        subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "init", "--repo", str(repo), "--slug", "pick-demo", "--json"],
            env=self.iso_env,
            capture_output=True,
            text=True,
            check=True,
        )
        rid = (repo / ".agent-loop" / "latest_run.txt").read_text(encoding="utf-8").strip()
        m_path = repo / ".agent-loop" / rid / "manifest.json"
        m = json.loads(m_path.read_text(encoding="utf-8"))
        m["jobs"] = [
            {"job_id": "consult-codex-1", "harness": "codex", "mode": "consult", "sandbox": "read-only", "session_id": "sid-ro-1", "status": "COMPLETED"},
            {"job_id": "job-claude-w1", "harness": "claude", "mode": "write", "workdir": str(repo), "session_id": "sid-rw-1", "status": "COMPLETED"},
        ]
        m_path.write_text(json.dumps(m), encoding="utf-8")

        res_resume = picker_mod.run_picker(
            repo=repo,
            action="resume",
            task="continue unit tests",
            plain=True,
            dry_run=True,
            stdin=io.StringIO("1\n"),
            stdout=io.StringIO(),
        )
        self.assertTrue(res_resume["ok"], res_resume)
        self.assertEqual(res_resume["job_id"], "job-claude-w1")
        self.assertEqual(res_resume["session_id"], "sid-rw-1")
        self.assertEqual(res_resume["excluded_consult_count"], 1)

        res_ho = picker_mod.run_picker(
            repo=repo,
            action="handoff",
            task="take over PR",
            plain=True,
            dry_run=True,
            stdin=io.StringIO("1\n1\n"),
            stdout=io.StringIO(),
        )
        self.assertTrue(res_ho["ok"], res_ho)
        self.assertEqual(res_ho["action"], "handoff")
        self.assertEqual(res_ho["instruction"], "take over PR")

        # 4. `ui` port collision fallback + clean SIGTERM shutdown
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = sock.getsockname()[1]
        proc: Optional[subprocess.Popen[str]] = None
        try:
            proc = subprocess.Popen(
                [
                    str(BIN_WRAPPER),
                    "ui",
                    "--repo",
                    str(repo),
                    "--port",
                    str(busy_port),
                    "--no-open",
                    "--json",
                ],
                env=self.iso_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert proc.stdout is not None
            lines: list[str] = []
            deadline = time.monotonic() + 8.0
            ui_info: dict[str, Any] = {}
            while time.monotonic() < deadline:
                ln = proc.stdout.readline()
                if not ln:
                    break
                lines.append(ln)
                joined = "".join(lines).strip()
                if joined.endswith("}"):
                    try:
                        ui_info = json.loads(joined)
                        break
                    except ValueError:
                        pass
            self.assertTrue(ui_info.get("ok"), f"ui failed to print JSON: {lines!r}")
            self.assertNotEqual(ui_info["port"], busy_port, "ui should fall back to ephemeral port on collision")
            meta_file = Path(ui_info["metadata_file"])
            self.assertTrue(meta_file.is_file())

            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
            self.assertFalse(meta_file.exists(), "ui SIGTERM shutdown must unlink owned live-server.json")
        finally:
            sock.close()
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            if proc is not None:
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_match_spoken_scene_targets_effort_and_all_8_commands(self) -> None:
        # Scenes + targets + effort
        r_rev = sh_mod.match_spoken_scene("让 GPT-6.3-Astra 用 xhigh 深度审一下这次代码改动")
        self.assertEqual(r_rev["kind"], "scene")
        self.assertEqual(r_rev["scene"], "review")
        self.assertIn("codex", r_rev["targets"])
        self.assertEqual(r_rev["effort"], "xhigh")

        r_plan = sh_mod.match_spoken_scene("这个架构让 Gemini 和 Claude 各出一份方案，用 high 深度")
        self.assertEqual(r_plan["kind"], "scene")
        self.assertEqual(r_plan["scene"], "plan")
        self.assertEqual(r_plan["targets"], ["gemini", "claude"])
        self.assertEqual(r_plan["effort"], "high")

        r_work = sh_mod.match_spoken_scene("这块交给 opencode 来做")
        self.assertEqual(r_work["scene"], "work")
        self.assertIn("opencode", r_work["targets"])

        # All 8 workbench / coordinator commands
        cmd_cases = [
            ("打开实时控制台", "ui"),
            ("launch the web workbench", "ui"),
            ("一键配置环境 hooks", "setup"),
            ("run onboarding setup", "setup"),
            ("打开交互式选择器", "pick"),
            ("查一下上下文体积", "context"),
            ("check context usage", "context"),
            ("申请重资源槽位", "slot"),
            ("slot status", "slot"),
            ("做个主控换班交接", "handoff"),
            ("交卷前预检", "wrapup"),
            ("run wrap-up check", "wrapup"),
            ("看一下任务看板和待决策", "board"),
            ("show task board", "board"),
        ]
        for text, expected_cmd in cmd_cases:
            res = sh_mod.match_spoken_scene(text)
            self.assertTrue(res["matched"], f"Expected match for {text!r}")
            self.assertEqual(res["kind"], "command", f"Expected command for {text!r}, got {res}")
            self.assertEqual(res["command"], expected_cmd, f"Mismatch for {text!r}: {res}")

    def test_install_sh_syntax_help_and_isolated_home_setup_smoke(self) -> None:
        p_syn = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True)
        self.assertEqual(p_syn.returncode, 0, p_syn.stderr)

        p_help = subprocess.run(["bash", str(INSTALL_SH), "--help"], capture_output=True, text=True)
        self.assertEqual(p_help.returncode, 0, p_help.stderr)
        self.assertIn("--setup", p_help.stdout)
        self.assertIn("~/.local/bin/harness-loop", p_help.stdout)

        # Isolated HOME smoke run of `bash install.sh --setup`
        p_inst = subprocess.run(
            ["bash", str(INSTALL_SH), "--setup"],
            env=self.iso_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(p_inst.returncode, 0, p_inst.stdout + "\n" + p_inst.stderr)
        self.assertTrue((self.fake_home / ".agents" / "skills" / "harness-loop" / "bin" / "harness-loop").is_file())
        self.assertTrue((self.fake_home / ".local" / "bin" / "harness-loop").is_symlink())
        self.assertTrue((self.fake_home / ".claude" / "skills" / "harness-loop").is_symlink())
        self.assertTrue((self.fake_home / ".codex" / "skills" / "harness-loop").is_symlink())
        self.assertTrue((self.fake_home / ".gemini" / "config" / "skills" / "harness-loop").is_symlink())
        self.assertTrue((self.fake_home / ".gemini" / "antigravity-cli" / "skills" / "harness-loop").is_symlink())
        self.assertFalse((self.fake_home / ".claude.json").exists(), "setup must not create Claude MCP config")
        self.assertFalse(
            (self.fake_home / ".gemini" / "config" / "mcp_config.json").exists(),
            "setup must not create Antigravity MCP config",
        )
        self.assertTrue((self.fake_home / ".claude" / "settings.json").is_file())
        self.assertTrue((self.fake_home / ".codex" / "config.toml").is_file())
        self.assertNotIn("mcp_servers", (self.fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
        self.assertIn("harness-loop doctor", p_inst.stdout)


if __name__ == "__main__":
    unittest.main()
