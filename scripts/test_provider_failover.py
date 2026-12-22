#!/usr/bin/env python3
"""Isolated unit and integration tests for CC Switch provider failover & checkpoint recovery."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

os.environ.setdefault("HARNESS_LOOP_ALLOW_MAIN", "1")  # fixtures live on main
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import loopctl as lc  # noqa: E402
import provider_failover as pf  # noqa: E402


LOOPCTL_PATH = SCRIPTS_DIR / "loopctl.py"

FAKE_SECRETS = (
    "sk-fake-opencode-secret-111",
    "sk-fake-deepseek-secret-222",
    "sk-fake-kimi-secret-333",
    "sk-fake-codex-backup-a-444",
    "sk-fake-codex-backup-b-555",
)


def _create_synthetic_cc_switch_db(db_path: Path) -> None:
    """Create an isolated SQLite v26 CC Switch database with synthetic test fixtures."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA user_version = 26")
        conn.execute(
            """
            CREATE TABLE providers (
                id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                name TEXT NOT NULL,
                settings_config TEXT NOT NULL,
                website_url TEXT,
                category TEXT,
                created_at INTEGER,
                sort_index INTEGER,
                notes TEXT,
                meta TEXT NOT NULL DEFAULT '{}',
                is_current BOOLEAN NOT NULL DEFAULT 0,
                in_failover_queue BOOLEAN NOT NULL DEFAULT 0,
                cost_multiplier TEXT NOT NULL DEFAULT '1.0',
                limit_daily_usd TEXT,
                limit_monthly_usd TEXT,
                provider_type TEXT,
                PRIMARY KEY (id, app_type)
            )
            """
        )
        rows = [
            (
                "prov-gw-primary",
                "claude",
                "Gateway Primary",
                json.dumps(
                    {
                        "model": "deepseek-v4.1-flash[1M]",
                        "env": {
                            "ANTHROPIC_API_KEY": "sk-fake-opencode-secret-111",
                            "ANTHROPIC_BASE_URL": "https://relay.example.invalid/go",
                            "ANTHROPIC_MODEL": "deepseek-v4.1-flash[1M]",
                        },
                    }
                ),
                "https://relay.example.invalid",
                "third_party",
                0,
                "slow relay",
                1,
                1,
            ),
            (
                "prov-ds-official",
                "claude",
                "DeepSeek Official",
                json.dumps(
                    {
                        "env": {
                            "ANTHROPIC_API_KEY": "sk-fake-deepseek-secret-222",
                            "ANTHROPIC_BASE_URL": "https://api.deepseek.example.invalid/anthropic",
                            "ANTHROPIC_MODEL": "deepseek-v4-flash[1M]",
                        }
                    }
                ),
                "https://api.deepseek.example.invalid",
                "cn_official",
                1,
                "direct official",
                0,
                1,
            ),
            (
                "prov-kimi-plan",
                "claude",
                "Kimi Plan",
                json.dumps(
                    {
                        "model": "kimi-for-coding",
                        "env": {
                            "ANTHROPIC_AUTH_TOKEN": "sk-fake-kimi-secret-333",
                            "ANTHROPIC_BASE_URL": "https://api.kimi.example.invalid/coding/",
                            "ANTHROPIC_MODEL": "kimi-for-coding",
                        },
                    }
                ),
                "https://api.kimi.example.invalid",
                "cn_official",
                2,
                "coding plan",
                0,
                1,
            ),
            (
                "codex-official",
                "codex",
                "OpenAI Official",
                json.dumps({"auth": {}, "config": 'model = "gpt-6.2-sol"\n'}),
                "https://openai.example.invalid",
                "official",
                0,
                None,
                1,
                1,
            ),
            (
                "codex-backup-a",
                "codex",
                "Backup Relay A",
                json.dumps(
                    {
                        "auth": {"OPENAI_API_KEY": "sk-fake-codex-backup-a-444"},
                        "config": (
                            'model_provider = "relay_a"\n'
                            'model = "gpt-6.2-sol"\n'
                            '[model_providers.relay_a]\n'
                            'name = "RelayA"\n'
                            'base_url = "https://relay-a.example.invalid/v1"\n'
                            'wire_api = "responses"\n'
                        ),
                    }
                ),
                "https://relay-a.example.invalid",
                "aggregator",
                1,
                None,
                0,
                1,
            ),
            (
                "codex-backup-b",
                "codex",
                "Backup Relay B",
                json.dumps(
                    {
                        "auth": {"OPENAI_API_KEY": "sk-fake-codex-backup-b-555"},
                        "config": (
                            'model_provider = "relay_b"\n'
                            'model = "gpt-6.2-sol"\n'
                            '[model_providers.relay_b]\n'
                            'name = "RelayB"\n'
                            'base_url = "https://relay-b.example.invalid/v1"\n'
                            'wire_api = "responses"\n'
                        ),
                    }
                ),
                "https://relay-b.example.invalid",
                "aggregator",
                2,
                None,
                0,
                0,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO providers (id, app_type, name, settings_config, website_url, category, sort_index, notes, is_current, in_failover_queue)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _assert_no_secrets_in_text(test_case: unittest.TestCase, text: str, label: str = "output") -> None:
    for secret in FAKE_SECRETS:
        test_case.assertNotIn(secret, text, f"Secret leaked in {label}: {secret}")


def _write_fake_claude_shim(bin_dir: Path) -> Path:
    shim = bin_dir / "claude"
    shim.write_text(
        """#!/usr/bin/env python3
import hashlib, json, os, sys, time
from pathlib import Path

home = Path(os.environ["HOME"])
state_file = home / ".claude-mock" / "state.json"
argv_log = home / ".claude-mock" / "invocations.jsonl"
state_file.parent.mkdir(parents=True, exist_ok=True)

def load_state():
    if state_file.exists():
        return json.loads(state_file.read_text())
    return {"agents": []}

def save_state(st):
    state_file.write_text(json.dumps(st, indent=2))

args = sys.argv[1:]
if not args:
    sys.exit(0)

if args[0] == "--version":
    print("2.1.323-mock (Claude Code)")
    sys.exit(0)

if args[0] == "agents":
    print(json.dumps(load_state()["agents"]))
    sys.exit(0)

if args[0] == "stop":
    bg_id = args[1] if len(args) > 1 else ""
    st = load_state()
    for a in st["agents"]:
        if a.get("id") == bg_id:
            a["status"] = "idle"
            a["state"] = "stopped"
    save_state(st)
    sys.exit(0)

# Parse --bg call
bg = "--bg" in args
resume_sid = ""
settings_file = ""
setting_sources = ""
prompt = args[-1]
i = 0
while i < len(args):
    if args[i] == "--resume" and i + 1 < len(args):
        resume_sid = args[i + 1]
        i += 2
    elif args[i] == "--settings" and i + 1 < len(args):
        settings_file = args[i + 1]
        i += 2
    elif args[i] == "--setting-sources" and i + 1 < len(args):
        setting_sources = args[i + 1]
        i += 2
    else:
        i += 1

cfg_env = {}
if settings_file and Path(settings_file).exists():
    cfg_env = json.loads(Path(settings_file).read_text()).get("env", {})

api_key = cfg_env.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", "")
with argv_log.open("a") as fh:
    fh.write(json.dumps({
        "args": args,
        "resume_sid": resume_sid,
        "settings_file": settings_file,
        "setting_sources": setting_sources,
        "api_key_used": api_key,
        "env_anthropic_key": os.environ.get("ANTHROPIC_API_KEY", ""),
    }) + "\\n")

sid = resume_sid or "11111111-2222-3333-4444-555555555555"
bg_id = hashlib.sha1((sid + str(time.time())).encode()).hexdigest()[:8]
cwd = str(Path.cwd().resolve())
encoded_cwd = "".join(ch if ch.isalnum() else "-" for ch in cwd)
proj_dir = home / ".claude" / "projects" / encoded_cwd
proj_dir.mkdir(parents=True, exist_ok=True)
jsonl_path = proj_dir / f"{sid}.jsonl"

if api_key == "sk-fake-opencode-secret-111":
    # Primary stays busy and writes initial turn without finishing
    with jsonl_path.open("a") as fh:
        fh.write(json.dumps({
            "type": "assistant",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "message": {"stop_reason": "tool_use", "content": [{"type": "text", "text": "Primary Gateway working..."}]},
        }) + "\\n")
    st = load_state()
    st["agents"] = [a for a in st["agents"] if a.get("id") != bg_id]
    st["agents"].append({"id": bg_id, "sessionId": sid, "cwd": cwd, "status": "busy", "state": "running", "kind": "background"})
    save_state(st)
    print(f"Started background session {bg_id}")
    sys.exit(0)

if api_key == "sk-fake-deepseek-secret-222":
    # Backup succeeds on resume!
    st = load_state()
    st["agents"] = [a for a in st["agents"] if a.get("id") != bg_id]
    st["agents"].append({"id": bg_id, "sessionId": sid, "cwd": cwd, "status": "idle", "state": "done", "kind": "background"})
    save_state(st)
    with jsonl_path.open("a") as fh:
        fh.write(json.dumps({
            "type": "assistant",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.500Z", time.gmtime()),
            "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Recovered cleanly on DeepSeek Official."}]},
        }) + "\\n")
    print(f"Resumed background session {bg_id}")
    sys.exit(0)

print("Unexpected key", file=sys.stderr)
sys.exit(1)
""",
        encoding="utf-8",
    )
    os.chmod(shim, 0o755)
    return shim


def _write_fake_codex_shim(bin_dir: Path) -> Path:
    shim = bin_dir / "codex"
    shim.write_text(
        """#!/usr/bin/env python3
import json, os, re, sys, time, uuid
from datetime import datetime, timezone
from pathlib import Path

def now_utc_ms():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

home = Path(os.environ["HOME"])
codex_home = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
argv_log = home / ".codex-mock" / "invocations.jsonl"
argv_log.parent.mkdir(parents=True, exist_ok=True)

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.171.0-mock")
    sys.exit(0)

is_resume = len(args) >= 2 and args[0] == "exec" and "resume" in args
resume_sid = ""
if is_resume and len(args) >= 4:
    resume_sid = args[-2]
cwd = os.getcwd()
out_file = ""
i = 0
while i < len(args):
    if args[i] == "-C" and i + 1 < len(args):
        cwd = args[i + 1]
        i += 2
    elif args[i] == "-o" and i + 1 < len(args):
        out_file = args[i + 1]
        i += 2
    else:
        i += 1

prompt = args[-1] if args else ""
cfg_text = (codex_home / "config.toml").read_text() if (codex_home / "config.toml").exists() else ""
m_prov = re.search(r'(?m)^\\s*model_provider\\s*=\\s*["\\\']([^"\\\']+)["\\\']', cfg_text)
provider_tag = m_prov.group(1) if m_prov else "official"
behavior_file = home / ".codex-mock" / "behavior.json"
behavior = json.loads(behavior_file.read_text()) if behavior_file.exists() else {}

with argv_log.open("a") as fh:
    fh.write(json.dumps({
        "args": args,
        "is_resume": is_resume,
        "provider_tag": provider_tag,
        "codex_home": str(codex_home),
        "openai_env_leaked": bool(os.environ.get("OPENAI_API_KEY")),
        "prompt_head": prompt[:160],
    }) + "\\n")

sid = resume_sid or str(uuid.uuid4())
print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)

sess_dir = codex_home / "sessions"
sess_dir.mkdir(parents=True, exist_ok=True)
rollout = sess_dir / f"rollout-2026-11-24T18-00-00-{sid}.jsonl"
if not rollout.exists():
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": str(Path(cwd).resolve())}}) + "\\n")

mode = behavior.get(provider_tag, "succeed")
if isinstance(mode, dict):
    delay = float(mode.get("delay", 0))
    if delay > 0:
        time.sleep(delay)
    action = mode.get("resume_action" if is_resume else "fresh_action", "succeed")
else:
    action = mode

if action == "sleep_hang":
    time.sleep(15)
    sys.exit(0)

if action == "fail_primary":
    with rollout.open("a") as fh:
        fh.write(json.dumps({"type": "event_msg", "timestamp": now_utc_ms(), "payload": {"type": "turn_aborted"}}) + "\\n")
    print("Upstream relay failed 503", file=sys.stderr, flush=True)
    sys.exit(1)

if action == "reject_resume_400":
    print("API Error: HTTP 400 invalid_request_error: invalid signature in thinking block", file=sys.stderr, flush=True)
    with rollout.open("a") as fh:
        fh.write(json.dumps({"type": "event_msg", "timestamp": now_utc_ms(), "payload": {"type": "turn_aborted"}}) + "\\n")
    sys.exit(1)

if action == "fail_401":
    print("HTTP 401 unauthorized invalid api key", file=sys.stderr, flush=True)
    sys.exit(1)

# succeed
msg = f"Completed on {provider_tag} (resume={is_resume})."
if out_file:
    Path(out_file).write_text(msg + "\\n")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}), flush=True)
with rollout.open("a") as fh:
    ts = now_utc_ms()
    fh.write(json.dumps({"type": "response_item", "timestamp": ts, "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": msg}]}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "timestamp": ts, "payload": {"type": "task_complete", "last_agent_message": msg}}) + "\\n")
sys.exit(0)
""",
        encoding="utf-8",
    )
    os.chmod(shim, 0o755)
    return shim


class ProviderFailoverTests(unittest.TestCase):
    def test_cc_switch_v26_readonly_list_resolve_and_zero_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = fake_home / ".cc-switch" / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)

            env = dict(os.environ, HOME=str(fake_home), HARNESS_LOOP_CC_SWITCH_DB=str(db_path))
            res = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "list", "--harness", "claude", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            _assert_no_secrets_in_text(self, res.stdout + res.stderr, "providers list")
            data = json.loads(res.stdout)
            self.assertEqual(data["count"], 3)
            self.assertEqual([p["name"] for p in data["providers"]], ["Gateway Primary", "DeepSeek Official", "Kimi Plan"])
            self.assertEqual(data["providers"][1]["auth_kind"], "api_key")
            self.assertEqual(data["providers"][2]["auth_kind"], "auth_token")

            # Test @queue expansion excludes current provider
            expanded = pf.expand_fallback_specs("claude", "@queue", exclude_ids=["prov-gw-primary"], db_path=db_path)
            self.assertEqual([p["name"] for p in expanded], ["DeepSeek Official", "Kimi Plan"])

            # Unique substring + exact resolution
            hit = pf.resolve_provider("claude", "DeepSeek", db_path=db_path)
            self.assertEqual(hit["id"], "prov-ds-official")
            with self.assertRaises(ValueError):
                pf.resolve_provider("codex", "Backup", db_path=db_path)

    def test_claude_runtime_isolation_and_0600_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = fake_home / ".cc-switch" / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtime"

            user_settings = fake_home / ".claude" / "settings.json"
            user_settings.parent.mkdir(parents=True, exist_ok=True)
            user_settings.write_text(
                json.dumps(
                    {
                        "model": "legacy-user-model",
                        "language": "Chinese",
                        "permissions": {"defaultMode": "bypassPermissions"},
                        "env": {
                            "ANTHROPIC_API_KEY": "sk-fake-opencode-secret-111",
                            "ANTHROPIC_BASE_URL": "https://relay.example.invalid/go",
                            "ANTHROPIC_MODEL": "deepseek-v4.1-flash[1M]",
                            "HTTP_PROXY": "http://127.0.0.1:7897",
                        },
                    }
                ),
                encoding="utf-8",
            )

            rt_ds = pf.materialize_claude_runtime(
                "prov-ds-official",
                "demo-run",
                "job-1",
                db_path=db_path,
                user_settings_path=user_settings,
                runtime_root=rt_root,
            )
            ds_path = Path(rt_ds["settings_file"])
            self.assertEqual(stat.S_IMODE(ds_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(ds_path.parent.stat().st_mode), 0o700)
            ds_cfg = json.loads(ds_path.read_text(encoding="utf-8"))
            self.assertEqual(ds_cfg["model"], "deepseek-v4-flash[1M]")
            self.assertEqual(ds_cfg["env"]["ANTHROPIC_API_KEY"], "sk-fake-deepseek-secret-222")
            self.assertEqual(ds_cfg["env"]["HTTP_PROXY"], "http://127.0.0.1:7897")
            self.assertEqual(ds_cfg["permissions"]["defaultMode"], "bypassPermissions")

            rt_kimi = pf.materialize_claude_runtime(
                "prov-kimi-plan",
                "demo-run",
                "job-2",
                db_path=db_path,
                user_settings_path=user_settings,
                runtime_root=rt_root,
            )
            kimi_cfg = json.loads(Path(rt_kimi["settings_file"]).read_text(encoding="utf-8"))
            self.assertEqual(kimi_cfg["env"].get("ANTHROPIC_AUTH_TOKEN"), "sk-fake-kimi-secret-333")
            self.assertNotIn("ANTHROPIC_API_KEY", kimi_cfg["env"])
            self.assertEqual(kimi_cfg["model"], "kimi-for-coding")

            _assert_no_secrets_in_text(self, json.dumps(rt_ds), "rt_ds metadata")
            # Active lease protects runtime dir until explicitly released!
            self.assertFalse(pf.cleanup_runtime_dir(rt_ds["runtime_dir"], runtime_root=rt_root))
            self.assertTrue(ds_path.exists())
            pf.release_runtime_lease(rt_ds["runtime_dir"], job_id="job-1")
            self.assertTrue(pf.cleanup_runtime_dir(rt_ds["runtime_dir"], runtime_root=rt_root))
            self.assertFalse(ds_path.exists())

    def test_codex_runtime_isolation_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = fake_home / ".cc-switch" / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtime"
            workdir = root / "repo"
            workdir.mkdir()

            base_codex = fake_home / ".codex"
            (base_codex / "sessions").mkdir(parents=True)
            (base_codex / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
            (base_codex / "auth.json").write_text('{"tokens": {"access": "oauth-demo"}}\n', encoding="utf-8")

            rt_a = pf.materialize_codex_runtime(
                "codex-backup-a",
                "demo-run",
                "job-codex-a",
                workdir,
                db_path=db_path,
                base_codex_home=base_codex,
                runtime_root=rt_root,
            )
            ch = Path(rt_a["codex_home"])
            self.assertEqual(stat.S_IMODE(ch.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((ch / "auth.json").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((ch / "config.toml").stat().st_mode), 0o600)
            self.assertIn(f'[projects."{workdir.resolve()}"]', (ch / "config.toml").read_text(encoding="utf-8"))
            self.assertTrue((ch / "sessions").is_symlink())
            self.assertTrue((ch / "AGENTS.md").is_symlink())
            self.assertIn("OPENAI_API_KEY", rt_a["env_unset"])
            _assert_no_secrets_in_text(self, json.dumps(rt_a), "rt_codex metadata")

            # Empty auth provider falls back cleanly to symlinked base auth.json
            rt_off = pf.materialize_codex_runtime(
                "codex-official",
                "demo-run",
                "job-codex-off",
                workdir,
                db_path=db_path,
                base_codex_home=base_codex,
                runtime_root=rt_root,
            )
            self.assertTrue((Path(rt_off["codex_home"]) / "auth.json").is_symlink())

    def test_checkpoint_builder_captures_git_and_jsonl_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "app.py").write_text("print('base')\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: base"], cwd=repo, check=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True).strip()

            (repo / "app.py").write_text("print('step1')\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-q", "-am", "feat: step 1"], cwd=repo, check=True)
            (repo / "app.py").write_text("print('wip')\n", encoding="utf-8")
            (repo / "notes.txt").write_text("pending work\n", encoding="utf-8")

            cp = pf.build_session_checkpoint(
                job_id="claude-exec-001",
                harness="claude",
                workdir=repo,
                branch="main",
                base_commit=base_sha,
                session_id="sid-1234",
                from_provider="Gateway Primary",
                to_provider="DeepSeek Official",
                reason="Relay latency too high",
                original_prompt_text="Implement step 2 with token sk-fake-opencode-secret-111 redacted",
                recent_turns=[
                    {"role": "assistant", "timestamp": "2026-11-24T18:00:00Z", "tools": ["Edit"], "text": "Bearer abcdefghijklmnop should be scrubbed"}
                ],
                stdout_tail="Error with sk-fake-deepseek-secret-222",
            )
            md = pf.render_checkpoint_markdown(cp)
            self.assertIn("feat: step 1", md)
            self.assertIn("M app.py", md)
            self.assertIn("?? notes.txt", md)
            self.assertIn("app.py |", md)
            _assert_no_secrets_in_text(self, md, "checkpoint markdown")

    def test_manual_failover_tier1_native_resume_and_tier2_auto_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = fake_home / ".cc-switch" / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtime"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _write_fake_claude_shim(bin_dir)
            _write_fake_codex_shim(bin_dir)

            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".claude" / "settings.json").write_text(
                json.dumps({"language": "Chinese", "env": {"ANTHROPIC_API_KEY": "sk-fake-opencode-secret-111"}}),
                encoding="utf-8",
            )
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")

            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "README.md").write_text("demo\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            env = dict(
                os.environ,
                HOME=str(fake_home),
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
                ANTHROPIC_API_KEY="sk-fake-opencode-secret-111",
                OPENAI_API_KEY="sk-fake-opencode-secret-111",
            )

            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "fo-demo", "--json"],
                    env=env, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # Part A: Claude hot-switch Gateway Primary -> DeepSeek Official via Tier-1 --resume
            d_cc = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "claude",
                        "--provider", "Gateway Primary", "--label", "cc-ui",
                        "--no-ultracode", "--prompt", "build component", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertTrue(d_cc["ok"])
            old_cc_job_id = d_cc["job_id"]

            fo_cc = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "failover",
                        "--repo", str(repo), "--job-id", old_cc_job_id,
                        "--to-provider", "DeepSeek Official",
                        "--reason", "Gateway too slow", "--resume-probe-seconds", "1.5", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertTrue(fo_cc["ok"])
            self.assertEqual(fo_cc["recovery_mode"], "native_resume")
            self.assertFalse(fo_cc["downgraded_from_resume"])
            self.assertTrue(Path(fo_cc["checkpoint_md"]).exists())
            invocations = [json.loads(l) for l in (fake_home / ".claude-mock" / "invocations.jsonl").read_text().splitlines()]
            self.assertEqual(invocations[-1]["api_key_used"], "sk-fake-deepseek-secret-222")
            self.assertEqual(invocations[-1]["env_anthropic_key"], "")
            self.assertEqual(invocations[-1]["setting_sources"], "project,local")
            self.assertEqual(invocations[-1]["resume_sid"], "11111111-2222-3333-4444-555555555555")

            # Part B: Codex Tier-1 400 signature mismatch -> automatic Tier-2 checkpoint handoff on same provider
            mock_behavior = fake_home / ".codex-mock" / "behavior.json"
            mock_behavior.parent.mkdir(parents=True, exist_ok=True)
            mock_behavior.write_text(
                json.dumps(
                    {
                        "official": "sleep_hang",
                        "relay_a": {"resume_action": "reject_resume_400", "fresh_action": "succeed"},
                    }
                ),
                encoding="utf-8",
            )
            d_cx = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "codex",
                        "--provider", "OpenAI Official", "--label", "cx-api",
                        "--prompt", "build backend module", "--json",
                    ],
                    env=env, text=True,
                )
            )
            # Wait until fake codex emits thread.started with session_id before failover
            cx_stdout = Path(d_cx["job"]["stdout_jsonl"])
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if cx_stdout.exists() and "thread.started" in cx_stdout.read_text(encoding="utf-8", errors="replace"):
                    break
                time.sleep(0.05)
            self.assertIn("thread.started", cx_stdout.read_text(encoding="utf-8", errors="replace"))
            fo_cx = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "failover",
                        "--repo", str(repo), "--job-id", d_cx["job_id"],
                        "--to-provider", "Backup Relay A",
                        "--reason", "Primary slow", "--recovery-mode", "auto",
                        "--resume-probe-seconds", "3.0", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertTrue(fo_cx["ok"])
            self.assertEqual(fo_cx["recovery_mode"], "checkpoint_handoff")
            self.assertTrue(fo_cx["downgraded_from_resume"])
            self.assertIn("watch_cmd", fo_cx)
            self.assertIn("--run-id", fo_cx["watch_cmd"])
            self.assertIn("do NOT set schedule timers", fo_cx["wait_protocol"])
            new_rt_dir = Path(fo_cx["new_job"]["runtime_dir"])
            self.assertTrue(new_rt_dir.exists())

            w_cx = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "watch",
                        "--repo", str(repo), "--job-id", fo_cx["new_job"]["job_id"],
                        "--interval", "0.2", "--settle-seconds", "0.1", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(w_cx["reason"], "COMPLETED")
            self.assertFalse(new_rt_dir.exists())
            cx_invocations = [json.loads(l) for l in (fake_home / ".codex-mock" / "invocations.jsonl").read_text().splitlines()]
            self.assertFalse(any(row["openai_env_leaked"] for row in cx_invocations))
            self.assertTrue(any(row["is_resume"] and row["provider_tag"] == "relay_a" for row in cx_invocations))
            self.assertTrue(any((not row["is_resume"]) and row["provider_tag"] == "relay_a" and "断点恢复" in row["prompt_head"] for row in cx_invocations))

            # Ensure zero fake secrets leaked anywhere inside repo ledger/checkpoints/CLI output
            for p in (run_dir / "manifest.json", run_dir / "events.jsonl", run_dir / "DIALOGUE.md", Path(fo_cx["checkpoint_md"])):
                _assert_no_secrets_in_text(self, p.read_text(encoding="utf-8"), p.name)
            _assert_no_secrets_in_text(self, json.dumps(fo_cc) + json.dumps(fo_cx) + json.dumps(w_cx), "cli json")

    def test_watch_auto_failover_tier1_downgrade_and_signoff_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = fake_home / ".cc-switch" / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtime"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _write_fake_codex_shim(bin_dir)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")

            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "lib.rs").write_text("fn main() {}\n", encoding="utf-8")
            subprocess.run(["git", "add", "lib.rs"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            env = dict(
                os.environ,
                HOME=str(fake_home),
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
            )

            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "auto-fo", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "providers", "set-fallback",
                    "--repo", str(repo), "--harness", "codex",
                    "--primary", "OpenAI Official", "--providers", "Backup Relay A,Backup Relay B",
                    "--max-failovers", "3", "--json",
                ],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )

            # Delayed 400 on relay_a --resume ensures _attempt_watch_failover inside watch
            # catches the failure asynchronously and downgrades relay_a to Tier-2 checkpoint!
            mock_behavior = fake_home / ".codex-mock" / "behavior.json"
            mock_behavior.parent.mkdir(parents=True, exist_ok=True)
            mock_behavior.write_text(
                json.dumps(
                    {
                        "official": "fail_primary",
                        "relay_a": {"delay": 0.6, "resume_action": "reject_resume_400", "fresh_action": "succeed"},
                        "relay_b": "succeed",
                    }
                ),
                encoding="utf-8",
            )

            d_out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "codex",
                        "--label", "auto-task", "--prompt", "implement feature", "--json",
                    ],
                    env=env, text=True,
                )
            )
            w_out = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "watch",
                        "--repo", str(repo), "--job-id", d_out["job_id"],
                        "--auto-failover", "--resume-probe-seconds", "0.2",
                        "--interval", "0.15", "--settle-seconds", "0.1", "--json",
                    ],
                    env=env, text=True,
                )
            )
            self.assertEqual(w_out["reason"], "COMPLETED")
            self.assertTrue(w_out["synced_to_ledger"])
            self.assertEqual(len(w_out["failover_history"]), 2)
            self.assertEqual(w_out["failover_history"][0]["recovery_mode"], "native_resume")
            self.assertEqual(w_out["failover_history"][1]["recovery_mode"], "checkpoint_handoff")

            # Old FAILOVER_SWITCHED jobs must not block signoff once recovered job COMPLETED!
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "ok", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "signoff", "--skip-ux", "--summary", "done", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            st_done = json.loads(
                subprocess.check_output([sys.executable, "-B", str(LOOPCTL_PATH), "status", "--repo", str(repo)], env=env, text=True)
            )
            self.assertEqual(st_done["phase"], "DONE")

            # Test max_failovers exhaustion cleanly stops without infinite loop
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "exhaust-fo", "--json"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            mock_behavior.write_text(
                json.dumps({"official": "fail_primary", "relay_a": "fail_401", "relay_b": "fail_401"}),
                encoding="utf-8",
            )
            d_ex = json.loads(
                subprocess.check_output(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                        "--repo", str(repo), "--from", "agy", "--to", "codex",
                        "--provider", "OpenAI Official", "--label", "ex-task",
                        "--prompt", "will exhaust", "--json",
                    ],
                    env=env, text=True,
                )
            )
            w_ex = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "watch",
                    "--repo", str(repo), "--job-id", d_ex["job_id"],
                    "--auto-failover", "--fallback", "Backup Relay A", "--max-failovers", "1",
                    "--resume-probe-seconds", "0.1", "--interval", "0.15", "--settle-seconds", "0.1", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(w_ex.returncode, 1)
            ex_data = json.loads(w_ex.stdout)
            self.assertTrue(ex_data.get("failover_exhausted"))

    def test_failover_transaction_rollback_monotonic_status_and_cleanup_skip_active(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = fake_home / ".cc-switch" / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtime"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _write_fake_codex_shim(bin_dir)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")

            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "lib.rs").write_text("fn main() {}\n", encoding="utf-8")
            subprocess.run(["git", "add", "lib.rs"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            env = dict(
                os.environ,
                HOME=str(fake_home),
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
            )
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "tx-fo", "--json"],
                    env=env, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # 1. Dynamic ANTHROPIC_* env unset
            dyn_unset = pf.collect_claude_env_unset({"ANTHROPIC_CUSTOM_FOO": "bar", "PATH": "/usr/bin"})
            self.assertIn("ANTHROPIC_CUSTOM_FOO", dyn_unset)
            self.assertNotIn("PATH", dyn_unset)

            # 2. Checkpoint reports git error explicitly instead of faking clean worktree
            non_git = root / "not-a-git-dir"
            non_git.mkdir()
            cp_err = pf.build_session_checkpoint(
                job_id="j-err", harness="codex", workdir=non_git, branch="", base_commit="abc",
                session_id="", from_provider="A", to_provider="B", reason="test",
            )
            self.assertTrue(cp_err["git_errors"])
            self.assertIn("Git 状态读取失败", pf.render_checkpoint_markdown(cp_err))

            # 3. Monotonic status: stale watcher cannot overwrite FAILOVER_SWITCHED
            import loopctl as lc
            m = lc.load_manifest(run_dir)
            active_rt = pf.materialize_codex_runtime("codex-backup-a", m["run_id"], "j-active", repo, db_path=db_path, base_codex_home=fake_home / ".codex", runtime_root=rt_root)
            stale_rt = pf.materialize_codex_runtime("codex-backup-b", m["run_id"], "j-done", repo, db_path=db_path, base_codex_home=fake_home / ".codex", runtime_root=rt_root)
            m["jobs"] = [
                {"job_id": "j-sw", "status": "FAILOVER_SWITCHED", "replaced_by_job_id": "j-active"},
                {"job_id": "j-active", "status": "RUNNING", "pid": os.getpid(), "runtime_dir": active_rt["runtime_dir"]},
                {"job_id": "j-done", "status": "COMPLETED", "pid": 0, "runtime_dir": stale_rt["runtime_dir"]},
            ]
            lc.save_manifest(run_dir, m)
            lc._update_job_terminal_state(repo, run_dir, "j-sw", reason="STALLED", sid="", log_path=None)
            m2 = lc.load_manifest(run_dir)
            self.assertEqual(next(j for j in m2["jobs"] if j["job_id"] == "j-sw")["status"], "FAILOVER_SWITCHED")

            # 4. providers cleanup respects global leases (protects unreleased STARTING lease, cleans RELEASED ones)
            pf.release_runtime_lease(stale_rt["runtime_dir"], job_id="j-done")
            c_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "cleanup", "--repo", str(repo), "--json"],
                    env=env, text=True,
                )
            )
            self.assertTrue(Path(active_rt["runtime_dir"]).exists())
            self.assertFalse(Path(stale_rt["runtime_dir"]).exists())
            self.assertIn(active_rt["runtime_dir"], c_out["skipped_active"])

            # 5. AGY provider switching is explicitly rejected instead of silently ignored
            agy_p = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "providers", "list",
                    "--harness", "agy", "--json",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(agy_p.returncode, 0)

    def test_failover_hardening_consult_block_toml_emoji_redaction_rollback_and_global_lease(self) -> None:
        """Real behavior tests for consult failover block, emoji TOML, tmux env strip, JSON secret redaction, real rollback, and cross-repo lease."""
        import tomllib
        import loopctl as lc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            db_path = root / "cc-switch.db"
            rt_root = root / "runtime"
            _create_synthetic_cc_switch_db(db_path)

            def _mk_git(p: Path) -> None:
                p.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "-b", "main", "-q"], cwd=p, check=True)
                subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=p, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=p, check=True)
                (p / "app.py").write_text("print(1)\n", encoding="utf-8")
                subprocess.run(["git", "add", "app.py"], cwd=p, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=p, check=True)

            # 1. TOML basic string with quotes, backslash, CJK, and emoji parses cleanly via tomllib!
            weird_dir = root / 'proj "🚀" 中文'
            weird_dir.mkdir()
            codex_rt = pf.materialize_codex_runtime(
                "codex-backup-a", "emoji-run", "j-emoji", weird_dir,
                db_path=db_path, base_codex_home=fake_home / ".codex", runtime_root=rt_root,
            )
            toml_text = (Path(codex_rt["codex_home"]) / "config.toml").read_text(encoding="utf-8")
            parsed_toml = tomllib.loads(toml_text)
            self.assertEqual(parsed_toml["projects"][str(weird_dir.resolve())]["trust_level"], "trusted")

            # 2. Exec-boundary env_unset_prefixes strips tmux-server-only ANTHROPIC_* vars!
            spec_env = root / "env-strip.spec.json"
            out_env = root / "env-strip.jsonl"
            spec_env.write_text(
                json.dumps(
                    {
                        "job_id": "j-env",
                        "harness": "claude",
                        "workdir": str(root),
                        "argv": [sys.executable, "-c", "import os, json; print(json.dumps({k:v for k,v in os.environ.items() if k.startswith('ANTHROPIC_')}))"],
                        "env_unset": ["ANTHROPIC_API_KEY"],
                        "env_unset_prefixes": ["ANTHROPIC_"],
                        "env_overrides": {},
                        "stdout_jsonl": str(out_env),
                        "exit_file": str(root / "env-strip.exit.json"),
                        "quiet_console": True,
                    }
                ),
                encoding="utf-8",
            )
            env_dirty = dict(os.environ, ANTHROPIC_CUSTOM_HEADERS="x-secret: leaked-999", ANTHROPIC_EXTRA_FOO="bar")
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec_env)],
                cwd=root, env=env_dirty, check=True, stdout=subprocess.DEVNULL,
            )
            self.assertEqual(json.loads(out_env.read_text(encoding="utf-8").strip()), {})

            # 3. Deep secret redaction catches quoted JSON tokens, reason, checkpoint -> handoff prompt!
            raw_json_err = '{"error": "bad", "ANTHROPIC_AUTH_TOKEN": "tok-super-secret-xyz987"}'
            redacted = pf.redact_secret_like_strings(raw_json_err)
            self.assertNotIn("tok-super-secret-xyz987", redacted)
            self.assertIn("<REDACTED>", redacted)

            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            _mk_git(repo_a)
            _mk_git(repo_b)
            cp = pf.build_session_checkpoint(
                job_id="j-red", harness="codex", workdir=repo_a, branch="main", base_commit="abc",
                session_id="s1", from_provider="A", to_provider="B",
                reason=raw_json_err, stdout_tail=raw_json_err,
            )
            self.assertNotIn("tok-super-secret-xyz987", cp["reason"])
            self.assertNotIn("tok-super-secret-xyz987", pf.render_checkpoint_markdown(cp))
            self.assertNotIn("tok-super-secret-xyz987", pf.render_native_resume_prompt(cp, "/tmp/cp.md"))

            # 4. Global cross-repo runtime lease protects repo B active runtime from `providers cleanup --all --repo A`!
            env_sub = dict(
                os.environ,
                HOME=str(fake_home),
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
            )
            rt_b = pf.materialize_codex_runtime(
                "codex-backup-a", "run-repo-b", "j-repo-b", repo_b,
                db_path=db_path, base_codex_home=fake_home / ".codex", runtime_root=rt_root,
                lease_meta={"repo": str(repo_b.resolve()), "run_id": "run-repo-b"},
            )
            clean_all_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "cleanup", "--all", "--repo", str(repo_a), "--json"],
                    env=env_sub, text=True,
                )
            )
            self.assertTrue(Path(rt_b["runtime_dir"]).exists(), clean_all_out)
            self.assertIn(str(Path(rt_b["runtime_dir"]).resolve()), clean_all_out["skipped_active"])
            pf.release_runtime_lease(rt_b["runtime_dir"], job_id="j-repo-b")
            subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "providers", "cleanup", "--all", "--repo", str(repo_a), "--json"],
                env=env_sub, check=True, stdout=subprocess.DEVNULL,
            )
            self.assertFalse(Path(rt_b["runtime_dir"]).exists())

            # 5. Consult job failover MUST be blocked (no privilege escalation into write delegate)!
            init_a = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo_a), "--slug", "fo-sec", "--json"],
                    env=env_sub, text=True,
                )
            )
            run_dir_a = Path(init_a["run_dir"])
            m_a = lc.load_manifest(run_dir_a)
            m_a["jobs"] = [
                {"job_id": "consult-codex-1", "harness": "codex", "mode": "consult", "sandbox": "read-only", "workdir": str(repo_a), "status": "RUNNING"},
                {"job_id": "write-codex-1", "harness": "codex", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo_a), "status": "STALLED", "pid": 0},
            ]
            lc.save_manifest(run_dir_a, m_a)

            fo_consult = subprocess.run(
                [
                    sys.executable, "-B", str(LOOPCTL_PATH), "failover",
                    "--repo", str(repo_a), "--job-id", "consult-codex-1",
                    "--to-provider", "Backup Relay A", "--dry-run", "--json",
                ],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(fo_consult.returncode, 0)
            self.assertEqual(json.loads(fo_consult.stdout)["reason"], "consult_failover_forbidden")

            # 6. Real failover rollback on injected checkpoint write failure clears IN_PROGRESS (retryable!)
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            old_rt = os.environ.get(pf.RUNTIME_DIR_ENV)
            os.environ[pf.CC_SWITCH_DB_ENV] = str(db_path)
            os.environ[pf.RUNTIME_DIR_ENV] = str(rt_root)
            orig_atomic = lc._atomic_write_text
            try:
                def _boom_on_cp(path: Path, text: str) -> None:
                    if "CHECKPOINT-" in path.name:
                        raise OSError("injected disk full on checkpoint")
                    orig_atomic(path, text)

                lc._atomic_write_text = _boom_on_cp
                with self.assertRaisesRegex(OSError, "injected disk full on checkpoint"):
                    lc._execute_failover(
                        repo=repo_a,
                        run_dir=run_dir_a,
                        manifest=lc.load_manifest(run_dir_a),
                        old_job=lc.load_manifest(run_dir_a)["jobs"][1],
                        harness="codex",
                        workdir=repo_a,
                        session_id="",
                        to_provider_spec="Backup Relay A",
                        reason="injected failure test",
                    )
                m_after = lc.load_manifest(run_dir_a)
                j_after = next(j for j in m_after["jobs"] if j["job_id"] == "write-codex-1")
                self.assertEqual(j_after.get("failover_state"), "")
                self.assertEqual(j_after.get("failover_token"), "")

                # 7. Zero-write failover --dry-run does not touch .git/index!
                lc._atomic_write_text = orig_atomic
                idx_path = repo_a / ".git" / "index"
                idx_before = idx_path.read_bytes()
                idx_mtime_before = idx_path.stat().st_mtime_ns
                dry_fo = subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "failover",
                        "--repo", str(repo_a), "--job-id", "write-codex-1",
                        "--to-provider", "Backup Relay A", "--dry-run", "--json",
                    ],
                    env=env_sub, capture_output=True, text=True, check=False,
                )
                self.assertEqual(dry_fo.returncode, 0, dry_fo.stdout + dry_fo.stderr)
                self.assertEqual(idx_path.read_bytes(), idx_before)
                self.assertEqual(idx_path.stat().st_mtime_ns, idx_mtime_before)

                # 8. Claude Tier-1 `--bg --resume` non-zero incompatible exit downgrades cleanly to Tier-2 (no UnboundLocalError!)
                fake_bin_c = root / "fake_claude_tier1_err"
                fake_bin_c.mkdir()
                fake_cc = fake_bin_c / "claude"
                fake_cc.write_text(
                    "#!/usr/bin/env python3\n"
                    "import sys, json\n"
                    "args = sys.argv[1:]\n"
                    "if args and args[0] == 'agents':\n"
                    "    print('[]'); sys.exit(0)\n"
                    "if args and args[0] == 'stop':\n"
                    "    sys.exit(0)\n"
                    "if '--resume' in args:\n"
                    "    sys.stderr.write('HTTP 400 invalid_request_error: thinking signature mismatch\\n')\n"
                    "    sys.exit(1)\n"
                    "print('Started background agent a1b2c3d4')\n"
                    "sys.exit(0)\n",
                    encoding="utf-8",
                )
                fake_cc.chmod(0o755)
                m_cc = lc.load_manifest(run_dir_a)
                m_cc["jobs"].append(
                    {"job_id": "write-cc-t1", "harness": "claude", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo_a), "status": "STALLED", "session_id": "old-cc-sid", "bg_id": "dead0001"}
                )
                lc.save_manifest(run_dir_a, m_cc)
                env_cc_fo = dict(env_sub, PATH=f"{fake_bin_c}:{os.environ['PATH']}", HARNESS_LOOP_NO_TMUX="1")
                cc_fo_proc = subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "failover",
                        "--repo", str(repo_a), "--job-id", "write-cc-t1",
                        "--to-provider", "DeepSeek Official", "--no-tmux", "--json",
                    ],
                    env=env_cc_fo, capture_output=True, text=True, check=False,
                )
                self.assertEqual(cc_fo_proc.returncode, 0, cc_fo_proc.stdout + cc_fo_proc.stderr)
                cc_fo_data = json.loads(cc_fo_proc.stdout)
                self.assertTrue(cc_fo_data["ok"])
                self.assertTrue(cc_fo_data["downgraded_from_resume"])
                self.assertEqual(cc_fo_data["recovery_mode"], "checkpoint_handoff")
            finally:
                lc._atomic_write_text = orig_atomic
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db
                if old_rt is None:
                    os.environ.pop(pf.RUNTIME_DIR_ENV, None)
                else:
                    os.environ[pf.RUNTIME_DIR_ENV] = old_rt

    def test_r2_failover_selectors_post_launch_rollback_py310_toml_lease_cas_and_redaction(self) -> None:
        """R2 #4, #5, #7, #8, #9 + Suggestion #1: consult SID block, post-launch attach/stop failure, render outside commit, py310 TOML, lease CAS, nested/last_msg redaction."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = root / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtimes"
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            env_sub = dict(
                os.environ,
                HOME=str(fake_home),
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
                HARNESS_LOOP_NO_TMUX="1",
            )
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r2-fo", "--json"],
                    env=env_sub, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # 1. R2 #5: consult-only session_id, unknown session_id, and conflicting --job-id/--session-id MUST all be rejected!
            m = lc.load_manifest(run_dir)
            m["jobs"] = [
                {"job_id": "consult-1", "harness": "codex", "mode": "consult", "sandbox": "read-only", "workdir": str(repo), "session_id": "sid-consult-only", "status": "COMPLETED"},
            ]
            lc.save_manifest(run_dir, m)
            p_csid = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "failover", "--repo", str(repo), "--harness", "codex", "--session-id", "sid-consult-only", "--to-provider", "Backup Relay A", "--dry-run", "--json"],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_csid.returncode, 0)
            self.assertEqual(json.loads(p_csid.stdout)["reason"], "consult_failover_forbidden")

            p_unk = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "failover", "--repo", str(repo), "--harness", "codex", "--session-id", "sid-untracked", "--to-provider", "Backup Relay A", "--dry-run", "--json"],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_unk.returncode, 0)
            self.assertEqual(json.loads(p_unk.stdout)["reason"], "unverified_failover_source")

            # Even when a write job exists, passing a conflicting --session-id MUST be rejected!
            m["jobs"].append(
                {"job_id": "write-1", "harness": "codex", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "session_id": "sid-write-1", "status": "STALLED", "pid": 0}
            )
            lc.save_manifest(run_dir, m)
            p_conf = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "failover", "--repo", str(repo), "--job-id", "write-1", "--session-id", "sid-consult-only", "--to-provider", "Backup Relay A", "--dry-run", "--json"],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_conf.returncode, 0)
            self.assertEqual(json.loads(p_conf.stdout)["reason"], "consult_failover_forbidden")

            # Watch auto-failover with job_meta=None MUST refuse!
            dummy_tr = lc._WatchTarget(
                repo=repo, workdir=repo, harness="codex", sid="sid-consult-only", bg_id="", tracked_pid=0,
                effective_since=time.time(), job_meta=None, settle_sec=0.1, stall_timeout=10,
            )
            ns_fo = type("NS", (), {"auto_failover": True})()
            nt, exh = lc._attempt_watch_failover(
                repo=repo, run_dir=run_dir, tracker=dummy_tr, res={"reason": "STALLED"}, commits_since_base=[], args=ns_fo, failover_history=[],
            )
            self.assertIsNone(nt)
            self.assertFalse(exh)

            # 2. R3 #7: Without a full TOML 1.0 parser (tomllib=None), validate_codex_toml MUST fail closed
            #    even for valid-looking TOML; with real tomllib, duplicate keys & bad bare values fail while
            #    quoted strings containing '[' pass cleanly!
            orig_tomllib = pf.tomllib
            pf.tomllib = None
            try:
                with self.assertRaises(ValueError):
                    pf.validate_codex_toml('[bad header\nkey = "unterminated\n', context="py310-test")
                with self.assertRaises(ValueError):
                    pf.validate_codex_toml('model = "gpt-6.2-sol"\n', context="py310-fail-closed")
            finally:
                pf.tomllib = orig_tomllib
            with self.assertRaises(ValueError):
                pf.validate_codex_toml('model = "a"\nmodel = "b"\n', context="dup-key")
            with self.assertRaises(ValueError):
                pf.validate_codex_toml('model = bare_unquoted\n', context="bad-bare")
            pf.validate_codex_toml('model = "deepseek[1M]"\n[projects."/tmp/a"]\ntrust_level = "trusted"\n', context="quoted-bracket-ok")

            # 3. R2 #7: Lease-version CAS skips deletion if lease changed during probe, AND RELEASED with live worker_pgid is protected!
            bg_p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            try:
                rt_live = pf.materialize_codex_runtime("codex-backup-a", "r2-lease", "j-live-pg", repo, db_path=db_path, runtime_root=rt_root)
                pf.update_runtime_lease(rt_live["runtime_dir"], state="RUNNING", worker_pid=bg_p.pid, worker_pgid=bg_p.pid)
                pf.release_runtime_lease(rt_live["runtime_dir"], job_id="j-live-pg")
                # Even though state == RELEASED, live worker_pgid MUST protect directory from cleanup!
                res_cl = pf.cleanup_run_runtimes_detailed(run_slug="r2-lease", runtime_root=rt_root)
                self.assertIn(str(Path(rt_live["runtime_dir"]).resolve()), res_cl["skipped"])
                self.assertTrue(Path(rt_live["runtime_dir"]).exists())

                # Lease-version CAS race: mutate lease version during is_dir_active_fn -> MUST skip deletion!
                rt_cas = pf.materialize_codex_runtime("codex-backup-a", "r2-cas", "j-cas-rt", repo, db_path=db_path, runtime_root=rt_root)
                pf.release_runtime_lease(rt_cas["runtime_dir"], job_id="j-cas-rt")

                def _mutate_during_probe(job_dir: Path, lease: dict | None) -> bool:
                    if job_dir.name == "j-cas-rt":
                        pf.update_runtime_lease(job_dir, state="RUNNING", owner_pid=os.getpid())
                    return False

                res_cas = pf.cleanup_run_runtimes_detailed(
                    run_slug="r2-cas", runtime_root=rt_root, is_dir_active_fn=_mutate_during_probe,
                )
                self.assertIn(str(Path(rt_cas["runtime_dir"]).resolve()), res_cas["skipped"])
                self.assertTrue(Path(rt_cas["runtime_dir"]).exists())
            finally:
                try:
                    os.killpg(bg_p.pid, signal.SIGKILL)
                except OSError:
                    pass
                bg_p.wait(timeout=3)

            # 4. R2 #9: Escaped nested JSON secret in JSONL + Codex `-o` native last_msg_file MUST be redacted!
            secret_tok = "sk-ant-nested-escaped-998877665544"
            nested_line = json.dumps({"type": "item.completed", "text": json.dumps({"ANTHROPIC_AUTH_TOKEN": secret_tok})})
            redacted_line = pf.redact_json_or_text_line(nested_line)
            self.assertNotIn(secret_tok, redacted_line)
            self.assertIn("<REDACTED>", redacted_line)

            lm_file = root / "codex-last.md"
            lm_file.write_text(f"Result ok; leaked token ANTHROPIC_AUTH_TOKEN={secret_tok}\n", encoding="utf-8")
            rep_txt, _ = lc.extract_reply_and_session("codex", "", reply_file=lm_file)
            self.assertNotIn(secret_tok, rep_txt)
            syn = lc._synthesize_codex_rollout_from_job({"last_msg_file": str(lm_file)}, "sid-x", time.time() - 60)
            self.assertIsNotNone(syn)
            self.assertNotIn(secret_tok, syn["last_assistant_message"]["text"])

            # 5. R2 #4 + Suggestion #1: Post-launch tmux attach failure with stubborn alive Claude agent MUST KEEP claim & runtime!
            #    AND post-commit render_dialogue failure MUST NOT stop the already-committed replacement worker!
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            old_rt = os.environ.get(pf.RUNTIME_DIR_ENV)
            old_path = os.environ.get("PATH", "")
            fake_bin = root / "fake_cc_stubborn"
            fake_bin.mkdir()
            fake_cc = fake_bin / "claude"
            fake_cc.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, json\n"
                "args = sys.argv[1:]\n"
                "if args and args[0] == 'agents':\n"
                "    print(json.dumps([{'id': 'dead9999', 'sessionId': 'sid-stubborn', 'state': 'running', 'status': 'busy'}]))\n"
                "    sys.exit(0)\n"
                "if args and args[0] == 'stop':\n"
                "    sys.exit(1)\n"
                "print('Started background agent dead9999')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_cc.chmod(0o755)
            os.environ[pf.CC_SWITCH_DB_ENV] = str(db_path)
            os.environ[pf.RUNTIME_DIR_ENV] = str(rt_root)
            os.environ["PATH"] = f"{fake_bin}:{old_path}"
            orig_launch_tmux = lc._launch_in_tmux
            orig_render = lc.render_dialogue
            try:
                m_f = lc.load_manifest(run_dir)
                m_f["jobs"].append(
                    {"job_id": "write-cc-attach", "harness": "claude", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "status": "STALLED", "bg_id": "gone0000", "session_id": "sid-old-gone"}
                )
                lc.save_manifest(run_dir, m_f)

                # Simulate tmux attach throwing AFTER `claude --bg` launched stubborn agent `dead9999`
                lc._launch_in_tmux = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("injected tmux attach failure"))
                # Pre-set claude_agents_checked in handoff by making old job non-busy while launched agent is stubborn
                orig_q_chk = lc.query_claude_agents_checked
                call_n = [0]

                def _q_checked_seq(wd):
                    call_n[0] += 1
                    if call_n[0] <= 2:
                        return True, [], ""
                    return True, [{"id": "dead9999", "sessionId": "sid-stubborn", "state": "running", "status": "busy"}], ""

                lc.query_claude_agents_checked = _q_checked_seq
                try:
                    with self.assertRaisesRegex(RuntimeError, "injected tmux attach failure"):
                        lc._execute_failover(
                            repo=repo,
                            run_dir=run_dir,
                            manifest=lc.load_manifest(run_dir),
                            old_job=lc.load_manifest(run_dir)["jobs"][-1],
                            harness="claude",
                            workdir=repo,
                            session_id="",
                            to_provider_spec="DeepSeek Official",
                            reason="attach crash test",
                            recovery_mode="checkpoint",
                            use_tmux=True,
                        )
                    # Claim MUST STILL EXIST because stubborn agent dead9999 could not be confirmed stopped!
                    self.assertTrue(lc._writer_claim_path(repo, repo).exists())
                    m_after_crash = lc.load_manifest(run_dir)
                    failed_new = [j for j in m_after_crash["jobs"] if j.get("status") == "STOP_FAILED"]
                    self.assertTrue(failed_new, m_after_crash["jobs"])
                    # Runtime dir of still-running worker MUST NOT be deleted!
                    self.assertTrue(Path(failed_new[-1]["runtime_dir"]).exists())
                    # Clean up claim manually for next subtest
                    lc._writer_claim_path(repo, repo).unlink(missing_ok=True)
                finally:
                    lc.query_claude_agents_checked = orig_q_chk
                    lc._launch_in_tmux = orig_launch_tmux

                # Render failure AFTER commit MUST NOT roll back or stop the committed Codex replacement!
                fake_codex = fake_bin / "codex"
                fake_codex.write_text("#!/bin/sh\nsleep 0.2\necho '{\"type\":\"thread.started\",\"thread_id\":\"sid-post-render\"}'\n", encoding="utf-8")
                fake_codex.chmod(0o755)
                m_r = lc.load_manifest(run_dir)
                m_r["jobs"].append(
                    {"job_id": "write-codex-render", "harness": "codex", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "status": "STALLED", "pid": 0}
                )
                lc.save_manifest(run_dir, m_r)
                render_boom = [False]

                def _boom_after_commit(r_p: Path, rd_p: Path):
                    cur_j = next((j for j in lc.load_manifest(rd_p)["jobs"] if j.get("job_id") == "write-codex-render"), {})
                    if cur_j.get("status") == "FAILOVER_SWITCHED":
                        render_boom[0] = True
                        raise OSError("injected dialogue render failure")
                    return orig_render(r_p, rd_p)

                lc.render_dialogue = _boom_after_commit
                fo_res = lc._execute_failover(
                    repo=repo,
                    run_dir=run_dir,
                    manifest=lc.load_manifest(run_dir),
                    old_job=lc.load_manifest(run_dir)["jobs"][-1],
                    harness="codex",
                    workdir=repo,
                    session_id="",
                    to_provider_spec="Backup Relay A",
                    reason="render fail outside commit test",
                    recovery_mode="checkpoint",
                    use_tmux=False,
                )
                self.assertTrue(fo_res["ok"], fo_res)
                self.assertTrue(render_boom[0])
                m_done_r = lc.load_manifest(run_dir)
                old_j_r = next(j for j in m_done_r["jobs"] if j["job_id"] == "write-codex-render")
                new_j_r = next(j for j in m_done_r["jobs"] if j["job_id"] == fo_res["new_job"]["job_id"])
                self.assertEqual(old_j_r["status"], "FAILOVER_SWITCHED")
                self.assertEqual(new_j_r["status"], "RUNNING")
                # Cleanly stop the short-lived fake codex child before tempdir cleanup
                lc._stop_job_worker_checked(new_j_r, "codex", repo, "")
            finally:
                lc._launch_in_tmux = orig_launch_tmux
                lc.render_dialogue = orig_render
                os.environ["PATH"] = old_path
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db
                if old_rt is None:
                    os.environ.pop(pf.RUNTIME_DIR_ENV, None)
                else:
                    os.environ[pf.RUNTIME_DIR_ENV] = old_rt

    def test_r3_failover_starting_race_previous_holder_selectors_lease_redaction_and_atomic_gen(self) -> None:
        """R3 #3, #5, #6, #7, #8, #10: STARTING source failover, handoff previous_holder, no-SID write + consult/other SID,
        watch --session-id across Tier-2 failover, linked worktree Claude lease protection, tomllib=None fail-closed before stop,
        Codex -o private temp redaction, and atomic delivery_generation bump on failover commit even if append_event fails."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
            db_path = root / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtimes"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _write_fake_codex_shim(bin_dir)

            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            wt_dir = root / "wt-linked"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-feat", str(wt_dir)], cwd=repo, check=True)

            env_sub = dict(
                os.environ,
                HOME=str(fake_home),
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
                HARNESS_LOOP_NO_TMUX="1",
            )
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r3-fo", "--json"],
                    env=env_sub, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # 1. R3 #5: --job-id <no-SID write job> paired with consult SID OR arbitrary SID MUST be rejected!
            m = lc.load_manifest(run_dir)
            m["jobs"] = [
                {"job_id": "consult-ro-1", "harness": "codex", "mode": "consult", "sandbox": "read-only", "workdir": str(repo), "session_id": "sid-ro-secret", "status": "COMPLETED"},
                {"job_id": "write-nosid-1", "harness": "codex", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "session_id": "", "status": "STALLED", "pid": 0},
            ]
            lc.save_manifest(run_dir, m)

            p_ro = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "failover", "--repo", str(repo), "--job-id", "write-nosid-1", "--session-id", "sid-ro-secret", "--to-provider", "Backup Relay A", "--dry-run", "--json"],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_ro.returncode, 0)
            self.assertEqual(json.loads(p_ro.stdout)["reason"], "consult_failover_forbidden")

            p_other = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "failover", "--repo", str(repo), "--job-id", "write-nosid-1", "--session-id", "sid-some-other", "--to-provider", "Backup Relay A", "--dry-run", "--json"],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_other.returncode, 0)
            self.assertEqual(json.loads(p_other.stdout)["reason"], "conflicting_failover_selectors")

            # 2. R3 #3: Failover targeting a STARTING source job with live launcher_pid MUST reject (source_job_still_starting)!
            #    Handoff claim with dead owner_pid MUST still protect live previous_holder worker!
            #    Late _commit_started_job after FAILOVER_SWITCHED / lost claim MUST reject!
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            old_rt = os.environ.get(pf.RUNTIME_DIR_ENV)
            os.environ[pf.CC_SWITCH_DB_ENV] = str(db_path)
            os.environ[pf.RUNTIME_DIR_ENV] = str(rt_root)
            try:
                m3 = lc.load_manifest(run_dir)
                m3["jobs"].append(
                    {
                        "job_id": "write-starting-live",
                        "harness": "codex",
                        "backend": "wrapper",
                        "mode": "write",
                        "sandbox": "workspace-write",
                        "workdir": str(repo),
                        "status": "STARTING",
                        "launcher_pid": sleeper.pid,
                        "pid": 0,
                    }
                )
                lc.save_manifest(run_dir, m3)
                fo_st = lc._execute_failover(
                    repo=repo,
                    run_dir=run_dir,
                    manifest=m3,
                    old_job=m3["jobs"][-1],
                    harness="codex",
                    workdir=repo,
                    session_id="",
                    to_provider_spec="Backup Relay A",
                    reason="race test",
                )
                self.assertFalse(fo_st["ok"])
                self.assertEqual(fo_st["reason"], "source_job_still_starting")

                # Handoff claim with dead owner_pid + live previous_holder MUST block new writer!
                claim_dead_ho = {
                    "job_id": "failover-handoff-dead",
                    "harness": "codex",
                    "backend": "wrapper",
                    "workdir": str(repo.resolve()),
                    "state": "STARTING",
                    "owner_pid": 99999999,
                    "previous_holder": {
                        "job_id": "old-live-worker",
                        "harness": "codex",
                        "backend": "wrapper",
                        "workdir": str(repo.resolve()),
                        "state": "RUNNING",
                        "pid": sleeper.pid,
                        "pgid": sleeper.pid,
                    },
                }
                lv_ho, _ = lc._probe_writer_claim_state(claim_dead_ho)
                self.assertEqual(lv_ho, "ALIVE")

                # Late _commit_started_job on FAILOVER_SWITCHED slot MUST return False!
                m3_c = lc.load_manifest(run_dir)
                m3_c["jobs"].append(
                    {"job_id": "late-commit-j", "harness": "codex", "mode": "write", "workdir": str(repo), "status": "FAILOVER_SWITCHED", "spawn_token": "tok-late"}
                )
                lc.save_manifest(run_dir, m3_c)
                ok_late, _ = lc._commit_started_job(
                    repo, run_dir,
                    {"job_id": "late-commit-j", "harness": "codex", "mode": "write", "workdir": str(repo), "status": "RUNNING"},
                    harness="codex", spawn_token="tok-late",
                )
                self.assertFalse(ok_late)

                # 3. R3 #6: Linked worktree Claude unindexed lease (STARTING and RUNNING) protected from cleanup --all
                #    AND single cleanup_runtime_dir refuses to delete active lease without force=True!
                rt_wt = pf.materialize_claude_runtime(
                    "prov-ds-official", "wt-run", "j-wt-cc",
                    db_path=db_path, runtime_root=rt_root,
                    lease_meta={"repo": str(repo.resolve()), "workdir": str(wt_dir.resolve()), "run_id": "wt-run", "backend": "claude_bg"},
                )
                self.assertFalse(pf.cleanup_runtime_dir(rt_wt["runtime_dir"], runtime_root=rt_root))
                self.assertTrue(Path(rt_wt["runtime_dir"]).exists())
                # Mark RUNNING with dead owner_pid and verify busy agent in wt_dir (linked worktree, NOT main repo!) protects lease
                pf.update_runtime_lease(rt_wt["runtime_dir"], state="RUNNING", owner_pid=99999999)
                wt_agents_chk = (
                    True,
                    [{"id": "wt112233", "sessionId": "sid-wt-cc", "cwd": str(wt_dir.resolve()), "status": "busy", "state": "running"}],
                    "",
                )
                self.assertTrue(
                    lc._is_runtime_lease_active_global(
                        Path(rt_wt["runtime_dir"]),
                        pf.read_runtime_lease(rt_wt["runtime_dir"]),
                        claude_all_checked=wt_agents_chk,
                    )
                )
                # Also verify STARTING state with dead owner_pid + busy agent in wt_dir stays protected!
                pf.update_runtime_lease(rt_wt["runtime_dir"], state="STARTING", owner_pid=99999999)
                self.assertTrue(
                    lc._is_runtime_lease_active_global(
                        Path(rt_wt["runtime_dir"]),
                        pf.read_runtime_lease(rt_wt["runtime_dir"]),
                        claude_all_checked=wt_agents_chk,
                    )
                )
                pf.release_runtime_lease(rt_wt["runtime_dir"], job_id="j-wt-cc")
                self.assertTrue(pf.cleanup_runtime_dir(rt_wt["runtime_dir"], runtime_root=rt_root))

                # 4. R3 #7: tomllib=None fails closed BEFORE stopping old worker!
                orig_tl = pf.tomllib
                pf.tomllib = None
                try:
                    m_tl = lc.load_manifest(run_dir)
                    m_tl["jobs"].append(
                        {"job_id": "write-alive-tl", "harness": "codex", "backend": "wrapper", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "status": "RUNNING", "pid": sleeper.pid, "child_pgid": sleeper.pid}
                    )
                    lc.save_manifest(run_dir, m_tl)
                    with self.assertRaises(ValueError):
                        lc._execute_failover(
                            repo=repo, run_dir=run_dir, manifest=m_tl, old_job=m_tl["jobs"][-1],
                            harness="codex", workdir=repo, session_id="", to_provider_spec="Backup Relay A", reason="toml fail-closed test",
                        )
                    # Old worker MUST still be alive!
                    self.assertIsNone(sleeper.poll())
                finally:
                    pf.tomllib = orig_tl

                # 5. R3 #8: Async _run-job Codex -o private raw temp file is redacted to public reply_file & deleted!
                raw_tmp = root / ".j-sec-last.raw.tmp"
                pub_out = root / "j-sec-last.md"
                exit_sec = root / "j-sec.exit.json"
                spec_sec = root / "j-sec.spec.json"
                spec_sec.write_text(
                    json.dumps({
                        "job_id": "j-sec",
                        "harness": "codex",
                        "workdir": str(repo),
                        "argv": [
                            sys.executable, "-c",
                            f"from pathlib import Path; Path({str(raw_tmp)!r}).write_text('Done; secret=sk-fake-codex-backup-a-444\\n', encoding='utf-8')",
                        ],
                        "raw_reply_file": str(raw_tmp),
                        "last_msg_file": str(pub_out),
                        "exit_file": str(exit_sec),
                        "quiet_console": True,
                    }),
                    encoding="utf-8",
                )
                subprocess.run([sys.executable, "-B", str(LOOPCTL_PATH), "_run-job", "--spec", str(spec_sec)], check=True, stdout=subprocess.DEVNULL)
                self.assertFalse(raw_tmp.exists(), "Raw unredacted Codex -o temp file MUST be deleted!")
                self.assertTrue(pub_out.exists())
                pub_txt = pub_out.read_text(encoding="utf-8")
                self.assertNotIn("sk-fake-codex-backup-a-444", pub_txt)
                self.assertIn("<REDACTED>", pub_txt)

                # 6. R3 #10: Failover commit bumps delivery_generation & clears PASS/UX even when post-commit append_event fails!
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "verifier_audit", "--verdict", "PASS", "--summary", "pre-fo pass", "--json"],
                    env=env_sub, check=True, stdout=subprocess.DEVNULL,
                )
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "record", "--repo", str(repo), "--role", "agy", "--event", "ux_walkthrough", "--summary", "pre-fo ux", "--json"],
                    env=env_sub, check=True, stdout=subprocess.DEVNULL,
                )
                gen_before = int(lc.load_manifest(run_dir).get("delivery_generation") or 0)
                m_gen = lc.load_manifest(run_dir)
                m_gen["jobs"].append(
                    {"job_id": "write-gen-fo", "harness": "codex", "backend": "wrapper", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "status": "STALLED", "pid": 0}
                )
                lc.save_manifest(run_dir, m_gen)
                orig_append = lc.append_event
                lc.append_event = lambda *a, **kw: (_ for _ in ()).throw(OSError("injected append_event disk full"))
                old_path_r3 = os.environ.get("PATH", "")
                os.environ["PATH"] = f"{bin_dir}:{old_path_r3}"
                try:
                    fo_gen = lc._execute_failover(
                        repo=repo, run_dir=run_dir, manifest=lc.load_manifest(run_dir),
                        old_job=lc.load_manifest(run_dir)["jobs"][-1],
                        harness="codex", workdir=repo, session_id="", to_provider_spec="Backup Relay A",
                        reason="atomic gen bump test", recovery_mode="checkpoint", use_tmux=False,
                    )
                    self.assertTrue(fo_gen["ok"], fo_gen)
                    m_after_fo = lc.load_manifest(run_dir)
                    self.assertGreater(int(m_after_fo.get("delivery_generation") or 0), gen_before)
                    self.assertNotEqual(m_after_fo.get("verdict"), "PASS")
                    ok_sg, _, det_sg = lc._evaluate_signoff_gate(m_after_fo, lc.load_events(run_dir), repo=repo, skip_ux=False)
                    self.assertFalse(ok_sg)
                    self.assertFalse(det_sg["has_verifier_pass_event"])
                    self.assertFalse(det_sg["has_ux_walkthrough"])
                    lc._stop_job_worker_checked(fo_gen["new_job"], "codex", repo, "")
                finally:
                    lc.append_event = orig_append
                    os.environ["PATH"] = old_path_r3

                # 7. R3 #5 (watch --session-id across Tier-2 failover): watch initiated by old --session-id MUST NOT crash
                #    when failover produces a replacement job with a brand-new session_id!
                subprocess.run(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r3-watch-sid", "--json"],
                    env=env_sub, check=True, stdout=subprocess.DEVNULL,
                )
                subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "providers", "set-fallback",
                        "--repo", str(repo), "--harness", "codex",
                        "--primary", "OpenAI Official", "--providers", "Backup Relay A",
                        "--recovery-mode", "checkpoint", "--max-failovers", "2", "--json",
                    ],
                    env=env_sub, check=True, stdout=subprocess.DEVNULL,
                )
                mock_beh = fake_home / ".codex-mock" / "behavior.json"
                mock_beh.parent.mkdir(parents=True, exist_ok=True)
                mock_beh.write_text(json.dumps({"official": "fail_primary", "relay_a": "succeed"}), encoding="utf-8")
                d_sid = json.loads(
                    subprocess.check_output(
                        [
                            sys.executable, "-B", str(LOOPCTL_PATH), "delegate",
                            "--repo", str(repo), "--from", "agy", "--to", "codex",
                            "--provider", "OpenAI Official", "--label", "sid-fo",
                            "--prompt", "run task", "--json",
                        ],
                        env=env_sub, text=True,
                    )
                )
                # Wait for initial thread.started so old_sid is recorded, then persist it onto manifest job
                s_jl = Path(d_sid["job"]["stdout_jsonl"])
                dl_s = time.monotonic() + 3.0
                old_sid_w = ""
                while time.monotonic() < dl_s:
                    if s_jl.exists():
                        _, old_sid_w = lc.extract_reply_and_session("codex", s_jl.read_text(encoding="utf-8", errors="replace"))
                        if old_sid_w:
                            break
                    time.sleep(0.05)
                self.assertTrue(old_sid_w)
                rd_sid = lc.resolve_run_dir(repo, None)
                m_ws = lc.load_manifest(rd_sid)
                for jw in m_ws["jobs"]:
                    if jw.get("job_id") == d_sid["job_id"]:
                        jw["session_id"] = old_sid_w
                lc.save_manifest(rd_sid, m_ws)

                w_sid = subprocess.run(
                    [
                        sys.executable, "-B", str(LOOPCTL_PATH), "watch",
                        "--repo", str(repo), "--harness", "codex", "--session-id", old_sid_w,
                        "--auto-failover", "--recovery-mode", "checkpoint",
                        "--interval", "0.15", "--settle-seconds", "0.1", "--json",
                    ],
                    env=env_sub, capture_output=True, text=True, check=False,
                )
                self.assertEqual(w_sid.returncode, 0, w_sid.stdout + w_sid.stderr)
                w_sid_data = json.loads(w_sid.stdout)
                self.assertEqual(w_sid_data["reason"], "COMPLETED")
                self.assertEqual(len(w_sid_data.get("failover_history") or []), 1)
                self.assertNotEqual(w_sid_data["session_id"], old_sid_w)
            finally:
                try:
                    os.killpg(sleeper.pid, signal.SIGKILL)
                except OSError:
                    pass
                sleeper.wait(timeout=3)
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db
                if old_rt is None:
                    os.environ.pop(pf.RUNTIME_DIR_ENV, None)
                else:
                    os.environ[pf.RUNTIME_DIR_ENV] = old_rt

    def test_r4_cleanup_fresh_claude_probe_and_implicit_consult_sid_and_workdir_guard(self) -> None:
        """R4 #2 & #5: cleanup probes Claude agents FRESH per lease (never stale pre-loop snapshot);
        implicit failover blocks consult SID attached to write job, watch does not leak consult SID,
        and --workdir mismatch against source job is rejected."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            db_path = root / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            rt_root = root / "runtimes"
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "chore: init"], cwd=repo, check=True)

            other_wd = root / "other-wd"
            other_wd.mkdir()

            env_sub = dict(
                os.environ,
                HOME=str(fake_home),
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
                HARNESS_LOOP_NO_TMUX="1",
            )
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r4-fo", "--json"],
                    env=env_sub, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # #2: providers cleanup --all MUST probe Claude agents FRESH after reading lease!
            rt_new = pf.materialize_claude_runtime(
                "prov-ds-official", "r4-clean", "j-fresh-cc",
                db_path=db_path, runtime_root=rt_root,
                lease_meta={"repo": str(repo.resolve()), "workdir": str(repo.resolve()), "run_id": "r4-clean", "backend": "claude_bg"},
            )
            pf.update_runtime_lease(rt_new["runtime_dir"], state="RUNNING", owner_pid=99999999, bg_id="newcc888", session_id="sid-new-cc")

            old_rt = os.environ.get(pf.RUNTIME_DIR_ENV)
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            orig_q_chk = lc.query_claude_agents_checked
            probe_calls = [0]

            def _fresh_agents_on_second_call(wd=None):
                probe_calls[0] += 1
                # Call 1 (during _collect_active_runtime_dirs): empty list (new job hadn't started yet!)
                # Call 2 (fresh per-lease probe during cleanup_run_runtimes_detailed): new job IS busy!
                if probe_calls[0] == 1:
                    return True, [], ""
                return True, [{"id": "newcc888", "sessionId": "sid-new-cc", "cwd": str(repo.resolve()), "status": "busy", "state": "running"}], ""

            os.environ[pf.RUNTIME_DIR_ENV] = str(rt_root)
            os.environ[pf.CC_SWITCH_DB_ENV] = str(db_path)
            lc.query_claude_agents_checked = _fresh_agents_on_second_call
            try:
                rc_cl = lc.cmd_providers(
                    lc.argparse.Namespace(providers_cmd="cleanup", all=True, repo=str(repo), run_id=None, json=True)
                )
                self.assertEqual(rc_cl, 0)
                self.assertTrue(Path(rt_new["runtime_dir"]).exists(), "Freshly started Claude job runtime MUST NOT be deleted using stale pre-loop agent list!")
                self.assertGreaterEqual(probe_calls[0], 2)
            finally:
                lc.query_claude_agents_checked = orig_q_chk
                pf.release_runtime_lease(rt_new["runtime_dir"], job_id="j-fresh-cc")
                pf.cleanup_runtime_dir(rt_new["runtime_dir"], runtime_root=rt_root)
                if old_rt is None:
                    os.environ.pop(pf.RUNTIME_DIR_ENV, None)
                else:
                    os.environ[pf.RUNTIME_DIR_ENV] = old_rt
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db

            # #5a: Consult job MUST NOT overwrite global sessions[codex], and implicit failover on a write job
            #      carrying a consult SID MUST still be blocked with consult_failover_forbidden!
            lc._record_job_in_manifest(
                repo, run_dir,
                {"job_id": "consult-a", "harness": "codex", "backend": "wrapper", "mode": "consult", "sandbox": "read-only", "workdir": str(repo), "session_id": "sid-consult-a", "status": "COMPLETED"},
                harness="codex", session_id="sid-consult-a",
            )
            m_c = lc.load_manifest(run_dir)
            self.assertNotEqual(str(((m_c.get("sessions") or {}).get("codex") or {}).get("session_id") or ""), "sid-consult-a")

            # Even if a write job somehow got stamped with consult SID, IMPLICIT failover (no --session-id) MUST reject!
            m_c["jobs"].append(
                {"job_id": "write-tainted", "harness": "codex", "backend": "wrapper", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "session_id": "sid-consult-a", "status": "STALLED", "pid": 0}
            )
            lc.save_manifest(run_dir, m_c)
            p_imp = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "failover", "--repo", str(repo), "--job-id", "write-tainted", "--to-provider", "Backup Relay A", "--dry-run", "--json"],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_imp.returncode, 0)
            self.assertEqual(json.loads(p_imp.stdout)["reason"], "consult_failover_forbidden")

            # #5b: --workdir mismatch against source job MUST be rejected with conflicting_failover_selectors!
            m_c["jobs"].append(
                {"job_id": "write-clean", "harness": "codex", "backend": "wrapper", "mode": "write", "sandbox": "workspace-write", "workdir": str(repo), "session_id": "", "status": "STALLED", "pid": 0}
            )
            lc.save_manifest(run_dir, m_c)
            p_wd = subprocess.run(
                [sys.executable, "-B", str(LOOPCTL_PATH), "failover", "--repo", str(repo), "--job-id", "write-clean", "--workdir", str(other_wd), "--to-provider", "Backup Relay A", "--dry-run", "--json"],
                env=env_sub, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_wd.returncode, 0)
            self.assertEqual(json.loads(p_wd.stdout)["reason"], "conflicting_failover_selectors")

    def test_r5_r6_runtime_lease_pre_popen_cas_worktree_watch_and_escalated_failover(self) -> None:
        """R5/R6 #2, #5, #6: pre-Popen lease version bump stops cleanup CAS; watch binds worktree workdir & failover rejects mismatch; ESCALATED blocks failover commit."""
        import importlib
        import loopctl as lc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            fake_home = root / "home"
            fake_home.mkdir()
            db_path = fake_home / ".cc-switch" / "cc-switch.db"
            _create_synthetic_cc_switch_db(db_path)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
            rt_root = root / "runtimes"
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            (repo / "a.txt").write_text("1\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            wt_dir = root / "wt-sub"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat-sub", str(wt_dir)], cwd=repo, check=True)

            env_sub = dict(
                os.environ,
                HOME=str(fake_home),
                HARNESS_LOOP_NO_TMUX="1",
                HARNESS_LOOP_CC_SWITCH_DB=str(db_path),
                HARNESS_LOOP_RUNTIME_DIR=str(rt_root),
            )
            init_out = json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", str(LOOPCTL_PATH), "init", "--repo", str(repo), "--slug", "r6-fo", "--json"],
                    env=env_sub, text=True,
                )
            )
            run_dir = Path(init_out["run_dir"])

            # ── #2: Starting wrapper bumps runtime lease version BEFORE Popen so paused cleanup CAS fails! ──
            pid_file_2 = run_dir / "jobs" / "j-r6-2.pid.json"
            pid_file_2.parent.mkdir(parents=True, exist_ok=True)
            rt_2 = pf.materialize_codex_runtime(
                "codex-official", run_dir.name, "j-r6-2", repo,
                db_path=db_path, base_codex_home=fake_home / ".codex", runtime_root=rt_root,
                lease_meta={"pid_file": str(pid_file_2), "backend": "wrapper"},
            )
            rt_dir_2 = Path(rt_2["runtime_dir"])
            # Simulate launcher already exited (dead owner_pid) while wrapper has not yet written pid_file
            lease_path_2 = rt_dir_2 / pf.RUNTIME_LEASE_FILE
            lease_obj = json.loads(lease_path_2.read_text(encoding="utf-8"))
            lease_obj["owner_pid"] = 999999999
            lease_path_2.write_text(json.dumps(lease_obj), encoding="utf-8")

            # Intercept cleanup right after outside-lock probe (before lock re-verification):
            # wrapper starts, publishes early pid_file, AND bumps runtime lease version BEFORE Popen!
            orig_lock = pf._runtime_cleanup_lock
            bumped = [False]
            live_wrap = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            try:
                @lc.contextmanager
                def _racing_lock(r: Path):
                    if not bumped[0]:
                        bumped[0] = True
                        pid_file_2.write_text(
                            json.dumps({"wrapper_pid": live_wrap.pid, "child_pid": 0, "child_pgid": live_wrap.pid}),
                            encoding="utf-8",
                        )
                        ok_upd = pf.update_runtime_lease(
                            rt_dir_2,
                            expected_job_id="j-r6-2",
                            require_unreleased=True,
                            state="RUNNING",
                            wrapper_pid=live_wrap.pid,
                            worker_pgid=live_wrap.pid,
                            pid_file=str(pid_file_2),
                        )
                        self.assertTrue(ok_upd)
                    with orig_lock(r):
                        yield

                pf._runtime_cleanup_lock = _racing_lock
                res_cl = pf.cleanup_run_runtimes_detailed(clean_all=True, runtime_root=rt_root)
                self.assertTrue(bumped[0])
                self.assertEqual(res_cl["removed"], [], "Cleanup CAS MUST reject deleting newly activated wrapper runtime!")
                self.assertTrue(rt_dir_2.exists())
                # Verify update_runtime_lease fails closed after release
                pf.release_runtime_lease(rt_dir_2, job_id="j-r6-2")
                self.assertFalse(
                    pf.update_runtime_lease(rt_dir_2, expected_job_id="j-r6-2", require_unreleased=True, state="RUNNING"),
                    "update_runtime_lease(require_unreleased=True) MUST fail closed on RELEASED lease!",
                )
            finally:
                pf._runtime_cleanup_lock = orig_lock
                if live_wrap.poll() is None:
                    os.killpg(live_wrap.pid, signal.SIGKILL)
                    live_wrap.wait(timeout=3)
                pf.cleanup_runtime_dir(rt_dir_2, runtime_root=rt_root, force=True)

            # ── #5: Worktree job watched via --repo <main> --harness codex --session-id <sid> binds wt_dir & rejects mismatch! ──
            m_5 = lc.load_manifest(run_dir)
            wt_job = {
                "job_id": "codex-wt-5",
                "harness": "codex",
                "backend": "wrapper",
                "mode": "write",
                "sandbox": "workspace-write",
                "workdir": str(wt_dir),
                "branch": "feat-sub",
                "session_id": "sid-wt-5555",
                "delivery_commit_full": lc.git_head_full(wt_dir),
                "status": "STALLED",
                "pid": 0,
            }
            m_5["jobs"].append(wt_job)
            lc.save_manifest(run_dir, m_5)

            # Direct shared failover entrypoint MUST reject main-repo workdir for a worktree source job!
            old_db = os.environ.get(pf.CC_SWITCH_DB_ENV)
            old_rt = os.environ.get(pf.RUNTIME_DIR_ENV)
            os.environ[pf.CC_SWITCH_DB_ENV] = str(db_path)
            os.environ[pf.RUNTIME_DIR_ENV] = str(rt_root)
            try:
                fo_bad = lc._execute_failover(
                    repo=repo, run_dir=run_dir, manifest=lc.load_manifest(run_dir), old_job=wt_job,
                    harness="codex", workdir=repo, session_id="sid-wt-5555",
                    to_provider_spec="Backup Relay A", reason="stall", dry_run=True,
                )
                self.assertFalse(fo_bad["ok"])
                self.assertEqual(fo_bad["reason"], "conflicting_failover_selectors")

                # _build_tracker_from_job MUST reject conflicting explicit --workdir
                with self.assertRaises(ValueError):
                    lc._build_tracker_from_job(
                        repo, m_5, wt_job,
                        lc.argparse.Namespace(harness="codex", workdir=str(repo), session_id="", pid=0, since_epoch=0, settle_seconds=0.1, stall_timeout=60),
                    )
                # Without explicit --workdir, _build_tracker_from_job binds wt_dir
                tr_ok = lc._build_tracker_from_job(
                    repo, m_5, wt_job,
                    lc.argparse.Namespace(harness="codex", workdir="", session_id="", pid=0, since_epoch=0, settle_seconds=0.1, stall_timeout=60),
                )
                self.assertEqual(tr_ok.workdir, wt_dir.resolve())

                # cmd_watch non-job-id path (`--repo <main> --harness codex --session-id sid-wt-5555`) binds tracker.workdir to wt_dir!
                captured_wd: list[Path] = []
                orig_wt_cls = lc._WatchTarget
                class _SpyWatchTarget(orig_wt_cls):
                    def __init__(self, *a: Any, **kw: Any) -> None:
                        super().__init__(*a, **kw)
                        captured_wd.append(self.workdir)
                    def poll_once(self) -> dict[str, Any]:
                        return {"reason": "COMPLETED", "exit_code": 0, "sid": self.sid, "log_path": None, "last_msg": None, "diagnostic": {}}
                try:
                    lc._WatchTarget = _SpyWatchTarget
                    rc_w5 = lc.cmd_watch(
                        lc.argparse.Namespace(
                            repo=str(repo), run_id=run_dir.name, job_id="", jobs="", wave="", all_active=False,
                            harness="codex", workdir="", session_id="sid-wt-5555", pid=0, since_epoch=0,
                            interval=0.2, settle_seconds=0.1, stall_timeout=60, timeout=5,
                            sync_ledger=False, auto_failover=False, json=True,
                        )
                    )
                    self.assertEqual(rc_w5, 0)
                    self.assertEqual(captured_wd, [wt_dir.resolve()], "Non-job-id watch MUST bind matched worktree job's workdir!")
                finally:
                    lc._WatchTarget = orig_wt_cls

                # ── #6 (failover): ESCALATED run blocks failover entry unless --force ──
                lc.append_event(
                    repo, run_dir, role="agy", event="escalate", summary="cap", body="", phase="ESCALATED", terminal_reason="cap",
                )
                fo_esc = lc._execute_failover(
                    repo=repo, run_dir=run_dir, manifest=lc.load_manifest(run_dir), old_job=wt_job,
                    harness="codex", workdir=wt_dir, session_id="sid-wt-5555",
                    to_provider_spec="Backup Relay A", reason="stall", dry_run=True, force=False,
                )
                self.assertFalse(fo_esc["ok"])
                self.assertEqual(fo_esc["reason"], "run_already_terminal")

                # ── R25 Suggestion #1: parsed TOML table detection handles spaced `[projects . "/path"]` without duplicate header! ──
                spaced_db = root / "spaced-cc-switch.db"
                _create_synthetic_cc_switch_db(spaced_db)
                conn_sp = sqlite3.connect(spaced_db)
                try:
                    wd_res_str = str(repo.resolve())
                    spaced_cfg = json.dumps({
                        "auth": {"OPENAI_API_KEY": "sk-test-spaced"},
                        "config": f'model = "gpt-6.2-sol"\n\n[projects . "{wd_res_str}"]\ntrust_level = "trusted"\n',
                    })
                    conn_sp.execute("UPDATE providers SET settings_config = ? WHERE id = 'codex-backup-a'", (spaced_cfg,))
                    conn_sp.commit()
                finally:
                    conn_sp.close()
                rt_sp = pf.materialize_codex_runtime(
                    "codex-backup-a",
                    "r25-spaced-run",
                    "j-spaced-1",
                    repo,
                    db_path=spaced_db,
                    base_codex_home=fake_home / ".codex",
                    runtime_root=rt_root,
                )
                cfg_written = (Path(rt_sp["codex_home"]) / "config.toml").read_text(encoding="utf-8")
                parsed_cfg = pf.validate_codex_toml(cfg_written)
                self.assertIn(wd_res_str, parsed_cfg.get("projects", {}))
                self.assertEqual(cfg_written.count("trust_level"), 1, "Spaced [projects . path] MUST NOT append duplicate trust header!")
            finally:
                if old_db is None:
                    os.environ.pop(pf.CC_SWITCH_DB_ENV, None)
                else:
                    os.environ[pf.CC_SWITCH_DB_ENV] = old_db
                if old_rt is None:
                    os.environ.pop(pf.RUNTIME_DIR_ENV, None)
                else:
                    os.environ[pf.RUNTIME_DIR_ENV] = old_rt


if __name__ == "__main__":
    unittest.main()
