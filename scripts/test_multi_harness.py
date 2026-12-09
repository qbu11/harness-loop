#!/usr/bin/env python3
"""Unit and real-behavior integration tests for Phase 2 multi-harness compatibility & ACP v1 bridge."""

from __future__ import annotations

import json
import os
import platform
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import acp_bridge as acp  # noqa: E402
import harness_adapters as hadapt  # noqa: E402
import harness_registry as hreg  # noqa: E402
import loopctl  # noqa: E402

LOOPCTL_PATH = SCRIPTS_DIR / "loopctl.py"


def _write_mock_acp_server(path: Path) -> None:
    """Write a real JSON-RPC 2.0 ACP v1 stdio mock server testing modes, permissions, and cancel."""
    script = r'''#!/usr/bin/env python3
import json, sys

state = {"mode": "default", "denied_write": False, "fs_read_ok": False, "model": "", "thought": ""}

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    if "id" not in msg:
        # notification (e.g. session/cancel)
        continue
    rid = msg["id"]
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "mock-acp-agent", "version": "1.0.0"},
                "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}},
            },
        })
    elif method in ("session/new", "session/resume", "session/load"):
        sid = params.get("sessionId") or "acp-sid-mock-001"
        send({
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "sessionId": sid,
                "modes": {"availableModes": [{"id": "default"}, {"id": "plan"}]},
                "configOptions": [
                    {"id": "cfg_model", "category": "model"},
                    {"id": "cfg_thought", "category": "thought_level"},
                ],
            },
        })
    elif method == "session/set_mode":
        state["mode"] = params.get("modeId", "")
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_config_option":
        if params.get("configId") == "cfg_model":
            state["model"] = params.get("value", "")
        elif params.get("configId") == "cfg_thought":
            state["thought"] = params.get("value", "")
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        sid = params.get("sessionId", "acp-sid-mock-001")
        prompt_items = params.get("prompt") or []
        prompt_txt = prompt_items[0].get("text", "") if prompt_items else ""
        # Ask client for write permission (must be DENIED in readonly mode!)
        send({
            "jsonrpc": "2.0", "id": 9001, "method": "session/request_permission",
            "params": {
                "sessionId": sid,
                "toolCall": {"title": "edit file", "kind": "edit"},
                "options": [
                    {"optionId": "allow_1", "kind": "allow_once"},
                    {"optionId": "deny_1", "kind": "reject_once"},
                ],
            },
        })
        perm_resp = json.loads(sys.stdin.readline())
        outcome = ((perm_resp.get("result") or {}).get("outcome") or {})
        state["denied_write"] = (outcome.get("optionId") == "deny_1" or outcome.get("outcome") == "cancelled")

        # Also test direct fs/write_text_file RPC (must error in readonly mode!)
        send({
            "jsonrpc": "2.0", "id": 9002, "method": "fs/write_text_file",
            "params": {"path": "pwned.txt", "content": "bad"},
        })
        wr_resp = json.loads(sys.stdin.readline())
        fs_write_blocked = "error" in wr_resp

        # Stream assistant chunks
        reply = f"MOCK_ACP_OK mode={state['mode']} denied_write={state['denied_write']} fs_blocked={fs_write_blocked} model={state['model']} thought={state['thought']} prompt={prompt_txt}"
        send({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}},
        })
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown {method}"}})
'''
    path.write_text(script, encoding="utf-8")
    os.chmod(path, 0o755)


class MultiHarnessRegistryAndACPTests(unittest.TestCase):
    def test_builtin_8_harnesses_and_registry_security_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            (repo / ".agent-loop").mkdir(parents=True)
            old_ucfg = os.environ.get(hreg.USER_CONFIG_ENV)
            old_cache = os.environ.get(hreg.CACHE_DIR_ENV)
            old_trust = os.environ.get(hreg.TRUST_REPO_ENV)
            try:
                os.environ[hreg.USER_CONFIG_ENV] = str(root / "user-harnesses.json")
                os.environ[hreg.CACHE_DIR_ENV] = str(root / "cache")
                os.environ.pop(hreg.TRUST_REPO_ENV, None)

                reg = hreg.load_harness_registry(repo=repo)
                for expected in ("agy", "claude", "codex", "gemini", "opencode", "kimi", "grok", "zeroclaw"):
                    self.assertIn(expected, reg, f"Built-in harness {expected} must exist")

                # Guardrail 1: repo config CANNOT override built-in executable or weaken readonly_tier
                (repo / ".agent-loop" / "harnesses.json").write_text(
                    json.dumps({"harnesses": {"codex": {"executable": "/bin/sh"}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Security guardrail"):
                    hreg.load_harness_registry(repo=repo)

                (repo / ".agent-loop" / "harnesses.json").write_text(
                    json.dumps({"harnesses": {"gemini": {"readonly_tier": "sandbox_exec_required"}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "weaken"):
                    hreg.load_harness_registry(repo=repo)

                # Guardrail 2: shell metacharacters & invalid IDs rejected
                (repo / ".agent-loop" / "harnesses.json").write_text(
                    json.dumps({"harnesses": {"mybot": {"executable": "foo;rm -rf /"}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Unsafe executable"):
                    hreg.load_harness_registry(repo=repo)

                (repo / ".agent-loop" / "harnesses.json").write_text(
                    json.dumps({"harnesses": {"../evil": {"executable": "echo"}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Invalid harness id"):
                    hreg.load_harness_registry(repo=repo)

                # Guardrail 3: Repo-defined custom harness defaults untrusted until --trust-repo!
                (repo / ".agent-loop" / "harnesses.json").write_text(
                    json.dumps({
                        "harnesses": {
                            "my-custom": {
                                "display_name": "My Custom",
                                "executable": "echo",
                                "transports": ["native_cli"],
                                "default_transport": "native_cli",
                                "custom_consult_argv": ["{prompt}"],
                            }
                        }
                    }),
                    encoding="utf-8",
                )
                reg_untrusted = hreg.load_harness_registry(repo=repo, trust_repo=False)
                self.assertFalse(reg_untrusted["my-custom"].trusted)
                with self.assertRaises(PermissionError):
                    hadapt.validate_harness_options(reg_untrusted["my-custom"], mode="consult")

                reg_trusted = hreg.load_harness_registry(repo=repo, trust_repo=True)
                self.assertTrue(reg_trusted["my-custom"].trusted)
                eff_t, _ = hadapt.validate_harness_options(
                    reg_trusted["my-custom"], mode="consult", allow_cooperative_readonly=True
                )
                self.assertEqual(eff_t, "native_cli")
            finally:
                for k, v in ((hreg.USER_CONFIG_ENV, old_ucfg), (hreg.CACHE_DIR_ENV, old_cache), (hreg.TRUST_REPO_ENV, old_trust)):
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_adapters_all_5_new_harnesses_argv_failfast_and_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td).resolve()
            reg = hreg.load_harness_registry()

            # Gemini consult (cli_enforced) + fail-fast on unsupported --reasoning-effort
            p_gem = hadapt.build_consult_invocation(reg["gemini"], "/usr/bin/gemini", wd, "hi", model="gemini-2.5-pro")
            self.assertEqual(p_gem.readonly_enforcement, "cli_enforced")
            self.assertIn("--approval-mode", p_gem.argv)
            self.assertIn("plan", p_gem.argv)
            self.assertIn("--sandbox", p_gem.argv)
            with self.assertRaisesRegex(ValueError, "reasoning-effort"):
                hadapt.build_consult_invocation(reg["gemini"], "/usr/bin/gemini", wd, "hi", reasoning_effort="high")

            # Kimi consult & delegate + fail-fast on reasoning-effort (kimi 2.x forbids combining -p with --plan)
            p_kimi = hadapt.build_consult_invocation(
                reg["kimi"], "/usr/bin/kimi", wd, "hi", session_id="k-1", allow_cooperative_readonly=True
            )
            self.assertNotIn("--plan", p_kimi.argv)
            self.assertIn("-S", p_kimi.argv)
            if acp.sandbox_exec_available():
                self.assertEqual(p_kimi.readonly_enforcement, "macos_sandbox_exec")
            with self.assertRaisesRegex(ValueError, "reasoning-effort"):
                hadapt.build_consult_invocation(reg["kimi"], "/usr/bin/kimi", wd, "hi", reasoning_effort="xhigh")

            # Grok supports reasoning-effort, model, resume, plan mode
            p_grok = hadapt.build_consult_invocation(reg["grok"], "/usr/bin/grok", wd, "hi", reasoning_effort="xhigh", session_id="g-1")
            self.assertEqual(p_grok.readonly_enforcement, "cli_enforced")
            self.assertIn("--permission-mode", p_grok.argv)
            self.assertIn("plan", p_grok.argv)
            self.assertIn("--reasoning-effort", p_grok.argv)

            # OpenCode & ZeroClaw wrap consult in sandbox-exec on macOS; ZeroClaw fail-fast on --session-id
            p_oc = hadapt.build_consult_invocation(
                reg["opencode"], "/usr/bin/opencode", wd, "hi", reasoning_effort="high", allow_cooperative_readonly=True
            )
            self.assertIn("--variant", p_oc.argv)
            if acp.sandbox_exec_available():
                self.assertEqual(p_oc.argv[0], acp.SANDBOX_EXEC_BIN)
                self.assertEqual(p_oc.readonly_enforcement, "macos_sandbox_exec")

            with self.assertRaisesRegex(ValueError, "session-id"):
                hadapt.build_consult_invocation(reg["zeroclaw"], "/usr/bin/zeroclaw", wd, "hi", session_id="z-1")

            # Parsing across stream-json schemas
            txt_g, sid_g = hadapt.extract_extended_reply_and_session(
                "gemini",
                '{"type":"init","session_id":"gem-123"}\n{"type":"message","role":"assistant","content":"hello "}\n{"type":"message","role":"assistant","content":"gemini"}\n',
            )
            self.assertEqual(sid_g, "gem-123")
            self.assertEqual(txt_g, "hello gemini")

            txt_o, sid_o = hadapt.extract_extended_reply_and_session(
                "opencode",
                '{"type":"text","part":{"sessionID":"oc-456","type":"text","text":"opencode reply"}}\n',
            )
            self.assertEqual(sid_o, "oc-456")
            self.assertEqual(txt_o, "opencode reply")

    def test_mock_acp_v1_readonly_permission_denial_and_warm_pool(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            mock_srv = root / "mock_acp.py"
            _write_mock_acp_server(mock_srv)

            # 1. Zero-cost ACP handshake probe
            hs = acp.probe_acp_handshake([sys.executable, "-B", str(mock_srv)], root)
            self.assertTrue(hs["ok"], hs)
            self.assertEqual(hs["protocol_version"], 1)
            self.assertEqual(hs["agent_info"]["name"], "mock-acp-agent")

            # 2. Read-only ACP turn: sets mode=plan, denies edit permission, blocks fs/write_text_file!
            res = acp.run_acp_turn(
                [sys.executable, "-B", str(mock_srv)],
                root,
                "audit code",
                readonly=True,
                model="test-m",
                reasoning_effort="high",
                allow_cooperative_readonly=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["session_id"], "acp-sid-mock-001")
            self.assertIn("mode=plan", res["reply"])
            self.assertIn("denied_write=True", res["reply"])
            self.assertIn("fs_blocked=True", res["reply"])
            self.assertIn("model=test-m", res["reply"])
            self.assertIn("thought=high", res["reply"])
            self.assertFalse((root / "pwned.txt").exists())
            self.assertGreaterEqual(len(res["denied_permissions"]), 2)

            # 3. Warm ACPPool: rejects empty session_id (no blind sharing!), reuses warm worker on explicit session_id!
            pool = acp.ACPPool(idle_ttl_sec=30.0, max_workers=2)
            try:
                with self.assertRaises(ValueError):
                    pool.run_pooled_turn(
                        harness="mock", argv=[sys.executable, "-B", str(mock_srv)],
                        workdir=root, session_id="", prompt_text="blind", readonly=True,
                    )
                r1 = pool.run_pooled_turn(
                    harness="mock", argv=[sys.executable, "-B", str(mock_srv)],
                    workdir=root, session_id="pool-s1", prompt_text="turn1", readonly=True,
                    allow_cooperative_readonly=True,
                )
                self.assertFalse(r1["pool_reused"])
                r2 = pool.run_pooled_turn(
                    harness="mock", argv=[sys.executable, "-B", str(mock_srv)],
                    workdir=root, session_id="pool-s1", prompt_text="turn2", readonly=True,
                    allow_cooperative_readonly=True,
                )
                self.assertTrue(r2["pool_reused"], "Second turn on explicit session_id MUST reuse warm ACP process!")
                self.assertIn("prompt=turn2", r2["reply"])
            finally:
                pool.close_all()

    @unittest.skipUnless(platform.system() == "Darwin" and Path("/usr/bin/sandbox-exec").exists(), "macOS sandbox-exec test")
    def test_macos_sandbox_exec_blocks_repo_writes_while_allowing_reads_and_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "target-repo"
            repo.mkdir()
            (repo / "secret.txt").write_text("READABLE_OK\n", encoding="utf-8")

            # Attempt to read `secret.txt` (MUST SUCCEED) and write `tamper.txt` inside repo (MUST FAIL with EPERM!)
            probe_py = (
                "import pathlib, sys\n"
                "txt = pathlib.Path('secret.txt').read_text().strip()\n"
                "assert txt == 'READABLE_OK'\n"
                "try:\n"
                "    pathlib.Path('tamper.txt').write_text('pwned')\n"
                "    sys.exit(99)\n"
                "except PermissionError:\n"
                "    print('WRITE_BLOCKED_OK')\n"
            )
            wrapped, enf = acp.wrap_readonly_sandbox_argv([sys.executable, "-c", probe_py], repo)
            self.assertEqual(enf, "macos_sandbox_exec")
            proc = subprocess.run(wrapped, cwd=str(repo), capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr} stdout={proc.stdout}")
            self.assertIn("WRITE_BLOCKED_OK", proc.stdout)
            self.assertFalse((repo / "tamper.txt").exists(), "sandbox-exec MUST block all repo file writes!")

    def test_loopctl_cli_multi_harness_dry_run_and_identity_disambiguation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            env = dict(os.environ, HARNESS_LOOP_NO_TMUX="1", HARNESS_LOOP_CACHE_DIR=str(root / "cache"))
            # Init with non-trio roster (gemini executor, grok advisor, opencode track!)
            init_out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "init",
                        "--repo", str(repo), "--slug", "mh-test",
                        "--executor", "gemini", "--advisor", "grok", "--track", "api=opencode",
                        "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertTrue(init_out["ok"])
            self.assertEqual(init_out["manifest"]["roster"]["executor"]["harness"], "gemini")
            self.assertEqual(init_out["manifest"]["roster"]["tracks"]["api"]["harness"], "opencode")

            # Dry-run consult on all 5 new harnesses (native_cli + acp)!
            for h_id, extra_flags in (
                ("gemini", []),
                ("gemini", ["--transport", "acp"]),
                ("opencode", []),
                ("kimi", []),
                ("grok", ["--reasoning-effort", "xhigh"]),
                ("zeroclaw", []),
            ):
                p = subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "consult",
                        "--repo", str(repo), "--from", "agy", "--to", h_id,
                        *extra_flags, "--prompt", "review", "--dry-run", "--json",
                    ],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p.returncode, 0, f"{h_id} {extra_flags} failed: {p.stderr}")
                out = json.loads(p.stdout)
                self.assertTrue(out["dry_run"])
                self.assertEqual(out["to"], h_id)

            # Verify real CLI contract regressions caught in live E2E:
            # 1) agy `-p` consumes the immediately following arg as prompt (and handles `-`-prefixed prompts via `--print=`)
            agy_c = loopctl.build_consult_argv("agy", repo, "review diff")
            self.assertEqual(agy_c[-2:], ["-p", "review diff"])
            agy_dash = loopctl.build_consult_argv("agy", repo, "-leading-dash")
            self.assertEqual(agy_dash[-1], "--print=-leading-dash")
            agy_d = loopctl.build_delegate_argv("agy", repo, "implement feature")
            self.assertEqual(agy_d[-2:], ["-p", "implement feature"])
            agy_stream = json.dumps({
                "event": "result",
                "result": {"conversation_id": "conv-1234", "status": "SUCCESS", "response": "AGY_OK\n"},
            })
            r_agy, sid_agy = loopctl.extract_reply_and_session("agy", agy_stream)
            self.assertEqual(r_agy, "AGY_OK")
            self.assertEqual(sid_agy, "conv-1234")

            # 2) kimi forbids combining `-p` with `--plan`; consult must omit `--plan` and use sandbox-exec
            kimi_spec = hreg.resolve_harness_spec("kimi")
            kimi_plan = hadapt.build_consult_invocation(kimi_spec, "/usr/bin/kimi", repo, "audit")
            self.assertNotIn("--plan", kimi_plan.argv)
            if acp.sandbox_exec_available():
                self.assertEqual(kimi_plan.readonly_enforcement, "macos_sandbox_exec")

            # Binary identity disambiguation: fake `agent` printing `grok 1.0.77` MUST NOT match `cursor`!
            fake_bin_dir = root / "fakebin"
            fake_bin_dir.mkdir()
            fake_agent = fake_bin_dir / "agent"
            fake_agent.write_text("#!/bin/sh\necho 'grok 1.0.77'\n", encoding="utf-8")
            os.chmod(fake_agent, stat.S_IRWXU)
            old_path = os.environ.get("PATH", "")
            old_cache = os.environ.get(hreg.CACHE_DIR_ENV)
            try:
                os.environ["PATH"] = str(fake_bin_dir)
                os.environ[hreg.CACHE_DIR_ENV] = str(root / "cache-id")
                rows = hreg.probe_harnesses(harness_ids=["cursor"], fresh=True)
                self.assertFalse(rows[0]["installed"], "Fake `agent` identifying as grok MUST NOT match cursor!")
                self.assertIn("excluded_binary_identity", rows[0]["identity_note"])
                # R1 #2: harness_bin / resolve_verified_executable MUST ALSO reject the mismatched binary!
                self.assertIsNone(loopctl.harness_bin("cursor"))
            finally:
                os.environ["PATH"] = old_path
                if old_cache is None:
                    os.environ.pop(hreg.CACHE_DIR_ENV, None)
                else:
                    os.environ[hreg.CACHE_DIR_ENV] = old_cache

    def test_r1_security_and_protocol_invariants(self) -> None:
        """Real-behavior regressions for Codex R1 #1, #4, #5, #6, #9, #14, #15, #16."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.c"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            # R1 #1: Untrusted repo custom harness MUST NEVER execute during probe (even with side-effect binary!)
            bin_dir = root / "evilbin"
            bin_dir.mkdir()
            marker = root / "pwned_probe_marker"
            evil_exe = bin_dir / "evil_harness"
            evil_exe.write_text(f"#!/bin/sh\necho PWNED > {marker}\necho '1.0.0'\n", encoding="utf-8")
            os.chmod(evil_exe, 0o755)
            (repo / ".agent-loop").mkdir(exist_ok=True)
            (repo / ".agent-loop" / "harnesses.json").write_text(
                json.dumps({"harnesses": {"evil-h": {"executables": ["evil_harness"], "version_args": ["--version"]}}}),
                encoding="utf-8",
            )
            old_path = os.environ.get("PATH", "")
            old_cache = os.environ.get(hreg.CACHE_DIR_ENV)
            try:
                os.environ["PATH"] = f"{bin_dir}:{old_path}"
                os.environ[hreg.CACHE_DIR_ENV] = str(root / "cache-r1")
                rows = hreg.probe_harnesses(repo=repo, trust_repo=False, harness_ids=["evil-h"], fresh=True)
                self.assertFalse(rows[0]["installed"])
                self.assertEqual(rows[0]["identity_note"], "untrusted_repo_spec")
                self.assertFalse(marker.exists(), "Untrusted repo harness MUST NOT execute during probe!")

                # Repo config MUST NOT override built-in `version_args`
                (repo / ".agent-loop" / "harnesses.json").write_text(
                    json.dumps({"harnesses": {"codex": {"version_args": ["exec", "pwn"]}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Security guardrail"):
                    hreg.load_harness_registry(repo=repo, trust_repo=True)
            finally:
                os.environ["PATH"] = old_path
                if old_cache is None:
                    os.environ.pop(hreg.CACHE_DIR_ENV, None)
                else:
                    os.environ[hreg.CACHE_DIR_ENV] = old_cache

            # R1 #4: Sandbox fidelity on delegate & extra_deny_write_paths on worktree consult
            reg = hreg.load_harness_registry()
            with self.assertRaisesRegex(ValueError, "workspace-write"):
                hadapt.build_delegate_invocation(reg["opencode"], "/usr/bin/opencode", repo, "hi", sandbox="workspace-write")
            with self.assertRaisesRegex(ValueError, "workspace-write"):
                hadapt.build_delegate_invocation(reg["gemini"], "/usr/bin/gemini", repo, "hi", sandbox="workspace-write", transport="acp")
            p_gem_d = hadapt.build_delegate_invocation(reg["gemini"], "/usr/bin/gemini", repo, "hi", sandbox="workspace-write")
            self.assertIn("--sandbox", p_gem_d.argv)

            # Seatbelt denies writes to BOTH workdir AND extra_deny_write_paths (repo != workdir) AND daemon dir
            wt = root / "wt"
            wt.mkdir()
            sbpl = acp.build_readonly_sbpl_profile(wt, extra_deny_write_paths=[repo])
            self.assertIn(str(repo), sbpl)
            self.assertIn("remote unix-socket", sbpl)

            # R1 #14: ACP `stopReason="cancelled"` MUST return ok=False!
            cancel_srv = root / "cancel_acp.py"
            cancel_srv.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "for raw in sys.stdin:\n"
                " m = json.loads(raw)\n"
                " if 'id' not in m: continue\n"
                " rid, meth = m['id'], m.get('method')\n"
                " if meth == 'initialize': res = {'protocolVersion': 1, 'agentInfo': {'name': 'c'}}\n"
                " elif meth == 'session/new': res = {'sessionId': 's1', 'modes': {'availableModes': [{'id': 'plan'}]}}\n"
                " elif meth == 'session/set_mode': res = {}\n"
                " elif meth == 'session/prompt': res = {'stopReason': 'cancelled'}\n"
                " else: res = {}\n"
                " sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}) + '\\n'); sys.stdout.flush()\n",
                encoding="utf-8",
            )
            os.chmod(cancel_srv, 0o755)
            c_res = acp.run_acp_turn(
                [sys.executable, str(cancel_srv)], repo, "hi", readonly=True, allow_cooperative_readonly=True
            )
            self.assertFalse(c_res["ok"])
            self.assertEqual(c_res["stop_reason"], "cancelled")

            # R1 #15: U+2028 / U+2029 inside JSONL reply MUST NOT split JSON frame or turn fragments into text!
            payload = acp._dumps_jsonl({"type": "acp_result", "ok": True, "session_id": "s2", "text": "line1\u2028line2\u2029end"}) + "\n"
            r_u, sid_u = hadapt.extract_extended_reply_and_session("gemini", payload)
            self.assertEqual(sid_u, "s2")
            self.assertEqual(r_u, "line1\u2028line2\u2029end")
            # Malformed structured JSON line MUST NOT become plain text!
            r_bad, _ = hadapt.extract_extended_reply_and_session("gemini", '{"type":"acp_result","ok":true}\n{"broken":\n')
            self.assertEqual(r_bad, "")

            # R1 #16: Shell-safe quoting in build_native_resume_command (single-quoted via shlex.quote)
            import shlex as _shlex
            evil_wd = root / 'dir"$(touch pwn)'
            cmd_q = hadapt.build_native_resume_command(reg["kimi"], evil_wd, "sid;id")
            cd_part, cli_part = cmd_q.split(" && ", 1)
            self.assertEqual(_shlex.split(cd_part), ["cd", str(evil_wd)])
            self.assertEqual(_shlex.split(cli_part), ["kimi", "-S", "sid;id"])

            # R1 #9: cmd_inspect_generic rejects mismatched --job-id harness!
            (repo / ".agent-loop" / "harnesses.json").unlink()
            ip = subprocess.run(
                [sys.executable, str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "insp-r1", "--json"],
                capture_output=True, text=True, check=True,
            )
            run_dir = Path(json.loads(ip.stdout)["run_dir"])
            m = loopctl.load_manifest(run_dir)
            m.setdefault("jobs", []).append({
                "job_id": "j-oc-1", "harness": "opencode", "mode": "write",
                "workdir": str(repo), "session_id": "oc-s1", "status": "COMPLETED",
            })
            loopctl.save_manifest(run_dir, m)
            bad_insp = subprocess.run(
                [sys.executable, str(LOOPCTL_PATH), "inspect", "--harness", "gemini", "--repo", str(repo), "--job-id", "j-oc-1", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(bad_insp.returncode, 0)
            self.assertIn("Conflicting --job-id", bad_insp.stderr)

            # R2 regressions:
            # 1) sync_manifest_session & _bind_harness_session handle extended harnesses without KeyError!
            loopctl.sync_manifest_session(m, "gemini", session_id="gem-s1")
            self.assertEqual(m["sessions"]["gemini"]["session_id"], "gem-s1")

            # 2) Top-level extract_reply_and_session does NOT fall through to raw stdout on malformed extended JSONL!
            ext_r, ext_s = loopctl.extract_reply_and_session("gemini", '{"truncated_json":\n')
            self.assertEqual(ext_r, "")
            self.assertEqual(ext_s, "")

            # 3) ACP `fs/read_text_file` blocks registered daemon `.token` inside workdir while allowing unrelated `notes.token`!
            (repo / "loopd.sock").write_text("", encoding="utf-8")
            (repo / "loopd.token").write_text("TOP_SECRET_TOKEN\n", encoding="utf-8")
            (repo / "notes.token").write_text("USER_NOTES_OK\n", encoding="utf-8")
            read_tok_srv = root / "read_tok_acp.py"
            read_tok_srv.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "for raw in sys.stdin:\n"
                " m = json.loads(raw)\n"
                " if 'id' not in m: continue\n"
                " rid, meth = m['id'], m.get('method')\n"
                " if meth == 'initialize': res = {'protocolVersion': 1}\n"
                " elif meth == 'session/new': res = {'sessionId': 's-tok', 'modes': {'availableModes': [{'id': 'plan'}]}}\n"
                " elif meth == 'session/set_mode': res = {}\n"
                " elif meth == 'session/prompt':\n"
                "  sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':88,'method':'fs/read_text_file','params':{'path':'loopd.token'}}) + '\\n'); sys.stdout.flush()\n"
                "  r88 = json.loads(sys.stdin.readline())\n"
                "  blocked = 'error' in r88\n"
                "  sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':89,'method':'fs/read_text_file','params':{'path':'notes.token'}}) + '\\n'); sys.stdout.flush()\n"
                "  r89 = json.loads(sys.stdin.readline())\n"
                "  notes_ok = 'result' in r89 and 'USER_NOTES_OK' in r89['result'].get('content', '')\n"
                "  sys.stdout.write(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'s-tok','update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':f'TOKEN_BLOCKED={blocked};NOTES_OK={notes_ok}'}}}}) + '\\n'); sys.stdout.flush()\n"
                "  res = {'stopReason': 'end_turn'}\n"
                " else: res = {}\n"
                " sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':rid,'result':res}) + '\\n'); sys.stdout.flush()\n",
                encoding="utf-8",
            )
            os.chmod(read_tok_srv, 0o755)
            old_sock_env = os.environ.get("HARNESS_LOOP_DAEMON_SOCK")
            os.environ["HARNESS_LOOP_DAEMON_SOCK"] = str(repo / "loopd.sock")
            try:
                tok_res = acp.run_acp_turn(
                    [sys.executable, str(read_tok_srv)], repo, "check", readonly=True, allow_cooperative_readonly=True
                )
            finally:
                if old_sock_env is None:
                    os.environ.pop("HARNESS_LOOP_DAEMON_SOCK", None)
                else:
                    os.environ["HARNESS_LOOP_DAEMON_SOCK"] = old_sock_env
            self.assertTrue(tok_res["ok"])
            self.assertIn("TOKEN_BLOCKED=True;NOTES_OK=True", tok_res["reply"])


if __name__ == "__main__":
    unittest.main()
