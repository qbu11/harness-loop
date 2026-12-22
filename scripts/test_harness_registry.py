#!/usr/bin/env python3
"""Isolated unit & end-to-end tests for harness_registry.py (AC-01 ~ AC-05)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
sys.path.insert(0, str(SCRIPTS_DIR))

import harness_registry as hr

LOOPCTL = SCRIPTS_DIR / "loopctl.py"


MOCK_ACP_SERVER_CODE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    from pathlib import Path

    mode = os.environ.get("MOCK_ACP_MODE", "normal")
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
        elif method == "session/new":
            reply({
                "sessionId": "acp-sess-001",
                "configOptions": [
                    {"id": "model", "category": "model", "options": [{"value": "mock-fast"}, {"value": "mock-pro"}]},
                    {"id": "effort", "category": "effort", "options": [{"value": "low"}, {"value": "high"}]},
                ],
            })
        elif method == "session/resume":
            reply({"sessionId": params.get("sessionId", "acp-sess-001"), "configOptions": []})
        elif method == "session/set_config_option":
            reply({"ok": True})
        elif method == "session/prompt":
            prompt_txt = (params.get("prompt") or [{}])[0].get("text", "")
            if mode == "attempt_write_perm":
                # Ask client for write permission
                sys.stdout.write(json.dumps({
                    "jsonrpc": "2.0",
                    "id": 999,
                    "method": "session/request_permission",
                    "params": {
                        "toolCall": {"kind": "edit", "title": "write_file evil.txt"},
                        "options": [
                            {"optionId": "opt-allow", "kind": "allow_once"},
                            {"optionId": "opt-reject", "kind": "reject_once"},
                        ],
                    },
                }) + "\\n")
                sys.stdout.flush()
                perm_resp = json.loads(sys.stdin.readline())
                outcome = (perm_resp.get("result") or {}).get("outcome") or {}
                notify("session/update", {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"PERM_OUTCOME={outcome.get('optionId', outcome.get('outcome'))}"},
                    }
                })
                reply({"stopReason": "end_turn"})
            elif mode == "probe_write":
                Path("probe.txt").write_text("ok", encoding="utf-8")
                notify("session/update", {
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OK"}}
                })
                reply({"stopReason": "end_turn"})
            elif mode == "tamper_file":
                Path("tampered_by_readonly.txt").write_text("oops", encoding="utf-8")
                notify("session/update", {
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Done review"}}
                })
                reply({"stopReason": "end_turn"})
            elif mode == "fail":
                sys.stdout.write(json.dumps({
                    "jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": "simulated rate limit 429"}
                }) + "\\n")
                sys.stdout.flush()
            else:
                env_echo = os.environ.get("CUSTOM_API_TAG", "")
                leaked_host = os.environ.get("CLAUDECODE", "")
                text = f"ACP_OK|tag={env_echo}|leaked={leaked_host}|prompt_len={len(prompt_txt)}"
                notify("session/update", {
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
                })
                reply({"stopReason": "end_turn"})
    """
)


class TestHarnessRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hl-test-reg-"))
        self.cfg_path = self.tmp / "registry.json"
        self.old_cfg = os.environ.get("HARNESS_LOOP_CONFIG")
        self.old_cool = os.environ.get("HARNESS_LOOP_RETRY_COOLDOWN")
        os.environ["HARNESS_LOOP_CONFIG"] = str(self.cfg_path)
        os.environ["HARNESS_LOOP_RETRY_COOLDOWN"] = "120"

        self.mock_acp = self.tmp / "mock_acp.py"
        self.mock_acp.write_text(MOCK_ACP_SERVER_CODE, encoding="utf-8")
        os.chmod(self.mock_acp, 0o755)

    def tearDown(self) -> None:
        if self.old_cfg is None:
            os.environ.pop("HARNESS_LOOP_CONFIG", None)
        else:
            os.environ["HARNESS_LOOP_CONFIG"] = self.old_cfg
        if self.old_cool is None:
            os.environ.pop("HARNESS_LOOP_RETRY_COOLDOWN", None)
        else:
            os.environ["HARNESS_LOOP_RETRY_COOLDOWN"] = self.old_cool
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_builtin_agents_catalog_has_15_valid_entries(self) -> None:
        catalog = hr.load_agents_catalog()
        self.assertGreaterEqual(len(catalog), 15)
        ids = {c["id"] for c in catalog}
        for required in ("codex", "claude", "agy", "gemini", "opencode", "kimi", "qwen", "dsh", "zcode"):
            self.assertIn(required, ids)

    def test_acp_client_handshake_env_sanitization_and_models_probe(self) -> None:
        env_file = self.tmp / "custom.env"
        env_file.write_text("export CUSTOM_API_TAG='secret-tag-42'\n", encoding="utf-8")
        os.chmod(env_file, 0o644)  # Broad permission should emit warning

        added = hr.add_member(
            "mock-acp",
            "acp",
            [sys.executable, str(self.mock_acp)],
            model="mock-pro",
            effort="high",
            env_file=str(env_file),
        )
        self.assertTrue(added["ok"])
        self.assertTrue(any("chmod 600" in w for w in added["warnings"]))

        # Tighten permission and verify models discovery via live ACP session/new
        os.chmod(env_file, 0o600)
        reg = hr.load_registry()
        models = hr.query_member_models(reg, "mock-acp")
        self.assertTrue(models["ok"])
        self.assertIn("mock-pro", models["info"]["model"])
        self.assertIn("high", models["info"]["effort"])

        # Inject host session var to ensure sanitizer strips it before spawning ACP child
        old_cc = os.environ.get("CLAUDECODE")
        os.environ["CLAUDECODE"] = "should-be-stripped"
        try:
            got = hr.call_registered_member(
                reg,
                "mock-acp",
                folder=str(self.tmp),
                prompt="hello acp world",
                write=False,
            )
        finally:
            if old_cc is None:
                os.environ.pop("CLAUDECODE", None)
            else:
                os.environ["CLAUDECODE"] = old_cc

        self.assertIn("ACP_OK|tag=secret-tag-42|leaked=|", got["answer"])
        self.assertEqual(got["session"], "acp-sess-001")

    def test_acp_readonly_protocol_guard_denies_mutating_permission(self) -> None:
        env_file = self.tmp / "perm.env"
        env_file.write_text("MOCK_ACP_MODE=attempt_write_perm\n", encoding="utf-8")
        os.chmod(env_file, 0o600)
        hr.add_member("perm-acp", "acp", [sys.executable, str(self.mock_acp)], env_file=str(env_file))
        reg = hr.load_registry()

        got_ro = hr.call_registered_member(reg, "perm-acp", folder=str(self.tmp), prompt="review only", write=False)
        self.assertIn("PERM_OUTCOME=opt-reject", got_ro["answer"])
        self.assertTrue(any("blocked mutating ACP tool" in p for p in got_ro["problems"]))

        got_rw = hr.call_registered_member(reg, "perm-acp", folder=str(self.tmp), prompt="edit ok", write=True)
        self.assertIn("PERM_OUTCOME=opt-allow", got_rw["answer"])
        self.assertEqual(got_rw["problems"], [])

    def test_probe_members_and_cooldown_blocking(self) -> None:
        ok_env = self.tmp / "ok.env"
        ok_env.write_text("MOCK_ACP_MODE=probe_write\n", encoding="utf-8")
        fail_env = self.tmp / "fail.env"
        fail_env.write_text("MOCK_ACP_MODE=fail\n", encoding="utf-8")
        os.chmod(ok_env, 0o600)
        os.chmod(fail_env, 0o600)

        hr.add_member("good-acp", "acp", [sys.executable, str(self.mock_acp)], env_file=str(ok_env))
        hr.add_member("bad-acp", "acp", [sys.executable, str(self.mock_acp)], env_file=str(fail_env))
        reg = hr.load_registry()

        probed = hr.probe_members(reg, ["good-acp", "bad-acp"], timeout_minutes=0.5)
        self.assertTrue(probed["probed"]["good-acp"]["answers"])
        self.assertTrue(probed["probed"]["good-acp"]["writes"])
        self.assertFalse(probed["probed"]["bad-acp"]["answers"])

        # bad-acp must now be in cooldown
        cool = hr.check_member_cooldown("bad-acp", force=False)
        self.assertIsNotNone(cool)
        self.assertGreater(cool["remaining_sec"], 0)
        self.assertIsNone(hr.check_member_cooldown("bad-acp", force=True))

    def test_loopctl_consult_and_delegate_route_extended_acp_member_with_tamper_guard(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

        env = dict(os.environ, HARNESS_LOOP_CONFIG=str(self.cfg_path))
        init_res = subprocess.run(
            [sys.executable, "-B", str(LOOPCTL), "init", "--repo", str(repo), "--slug", "acp-e2e", "--json"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertIn("run_id", init_res.stdout)

        # Register normal ACP member and tamper ACP member
        tamper_env = self.tmp / "tamper.env"
        tamper_env.write_text("MOCK_ACP_MODE=tamper_file\n", encoding="utf-8")
        os.chmod(tamper_env, 0o600)
        hr.add_member("ext-ok", "acp", [sys.executable, str(self.mock_acp)])
        hr.add_member("ext-tamper", "acp", [sys.executable, str(self.mock_acp)], env_file=str(tamper_env))

        # 1. Clean consult succeeds (rc=0)
        c_ok = subprocess.run(
            [
                sys.executable, "-B", str(LOOPCTL), "consult",
                "--repo", str(repo), "--from", "agy", "--to", "ext-ok",
                "--prompt", "please review", "--json",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(c_ok.returncode, 0, c_ok.stderr)
        data_ok = json.loads(c_ok.stdout)
        self.assertTrue(data_ok["ok"])
        self.assertIn("ACP_OK", data_ok["reply"])

        # 2. Tampering during read-only consult MUST trigger Exit Code 3
        c_bad = subprocess.run(
            [
                sys.executable, "-B", str(LOOPCTL), "consult",
                "--repo", str(repo), "--from", "agy", "--to", "ext-tamper",
                "--prompt", "review only", "--json",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(c_bad.returncode, 3, c_bad.stdout + c_bad.stderr)
        data_bad = json.loads(c_bad.stdout)
        self.assertTrue(data_bad["guard_triggered"])
        self.assertIn("tampered_by_readonly.txt", data_bad["tamper_check"]["touched_files"])

        # 3. Extended delegate works and records job in manifest
        d_ok = subprocess.run(
            [
                sys.executable, "-B", str(LOOPCTL), "delegate",
                "--repo", str(repo), "--from", "agy", "--to", "ext-ok",
                "--prompt", "implement feature", "--json",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(d_ok.returncode, 0, d_ok.stderr)
        d_data = json.loads(d_ok.stdout)
        self.assertTrue(d_data["ok"])
        self.assertEqual(d_data["to"], "ext-ok")

    def test_load_runtime_state_malformed_types(self) -> None:
        hr.state_path().parent.mkdir(parents=True, exist_ok=True)
        hr.state_path().write_text(json.dumps({"failed": ["a"], "rounds": "bad"}), encoding="utf-8")
        st = hr.load_runtime_state()
        self.assertEqual(st, {"rounds": {}, "failed": {}})

        # B3: Corrupt UTF-8 runtime_state.json raises RegistryError and refuses overwrite
        corrupt_rt = b'{"failed": {"codex": {"why": "bad-\xff"}}, "rounds": {}}\n'
        hr.state_path().write_bytes(corrupt_rt)
        with self.assertRaises(hr.RegistryError):
            hr.load_runtime_state()
        with self.assertRaises(hr.RegistryError):
            hr.note_member_failure("claude", "err")
        self.assertEqual(hr.state_path().read_bytes(), corrupt_rt)

        # B2: Pre-dispatch refuses corrupt state even with --force / cooldown=0; mid-exec corruption STILL saves manifest + reply!
        import argparse
        import v2_cli
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            run_dir = repo / ".agent-loop" / "20261217-b2"
            run_dir.mkdir(parents=True)
            m_path = run_dir / "manifest.json"
            m_path.write_text(json.dumps({"run_id": "20261217-b2", "jobs": []}), encoding="utf-8")

            reg_stub = {"members": {"ext-b2": {"kind": "acp", "cmd": ["fake"], "model": "m", "effort": ""}}, "tested": {}, "scenes": {}}
            helpers = {
                "append_event": lambda *_a, **_kw: None,
                "manifest_lock": lambda _rd: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False),
                "load_manifest": lambda rd: json.loads((rd / "manifest.json").read_text(encoding="utf-8")),
                "save_manifest": lambda rd, data: (rd / "manifest.json").write_text(json.dumps(data), encoding="utf-8"),
            }
            args = argparse.Namespace(
                from_role="agy", to="ext-b2", model="", reasoning_effort="", dry_run=False,
                raw_prompt=True, force=True, wave="W1", label="ext-b2", summary="", timeout=60,
                session_id="", attach_diff=False, skip_tamper_check=True, json=True,
            )

            # 1) Pre-dispatch with corrupt state.json + --force + cooldown=0 -> MUST fail BEFORE invoking member!
            executed = {"n": 0}
            def _spy_exec(*_a, **_kw):
                executed["n"] += 1
                return {"answer": "DONE", "kind": "acp", "session": "s1", "problems": [], "log_path": ""}

            old_cd = os.environ.get("HARNESS_LOOP_RETRY_COOLDOWN")
            os.environ["HARNESS_LOOP_RETRY_COOLDOWN"] = "0"
            try:
                with mock.patch.object(hr, "load_registry", return_value=reg_stub), \
                     mock.patch.object(hr, "call_registered_member", side_effect=_spy_exec):
                    rc_pre = v2_cli.delegate_registered_member(args, repo, run_dir, repo, "ext-b2", "do work", helpers)
                self.assertEqual(rc_pre, 1)
                self.assertEqual(executed["n"], 0, "Member MUST NOT execute when state.json is corrupt pre-dispatch!")

                # 2) Clean pre-dispatch, corrupt state.json DURING execution -> MUST STILL save reply & manifest job!
                hr.state_path().write_text(json.dumps({"rounds": {}, "failed": {}}), encoding="utf-8")
                def _corrupt_during_exec(*_a, **_kw):
                    executed["n"] += 1
                    hr.state_path().write_bytes(corrupt_rt)
                    return {"answer": "DELIVERED_B2", "kind": "acp", "session": "s2", "problems": [], "log_path": ""}

                with mock.patch.object(hr, "load_registry", return_value=reg_stub), \
                     mock.patch.object(hr, "call_registered_member", side_effect=_corrupt_during_exec):
                    rc_mid = v2_cli.delegate_registered_member(args, repo, run_dir, repo, "ext-b2", "do work", helpers)
                self.assertEqual(rc_mid, 0, "Mid-execution state.json corruption MUST NOT drop completed delivery!")
                self.assertEqual(executed["n"], 1)
                saved_m = json.loads(m_path.read_text(encoding="utf-8"))
                self.assertEqual(len(saved_m["jobs"]), 1)
                self.assertEqual(saved_m["jobs"][0]["status"], "COMPLETED")
                self.assertTrue(Path(saved_m["jobs"][0]["reply_file"]).read_text(encoding="utf-8") == "DELIVERED_B2")
                self.assertEqual(hr.state_path().read_bytes(), corrupt_rt, "Corrupt state.json MUST remain untouched on disk!")
            finally:
                if old_cd is None:
                    os.environ.pop("HARNESS_LOOP_RETRY_COOLDOWN", None)
                else:
                    os.environ["HARNESS_LOOP_RETRY_COOLDOWN"] = old_cd


if __name__ == "__main__":
    unittest.main()
