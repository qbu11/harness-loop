#!/usr/bin/env python3
"""Unit & real-behavior integration tests for Phase 3 (100x speed & efficiency engine)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import acp_bridge as acp_mod  # noqa: E402
import loopctl as lc  # noqa: E402
import loopd as ld  # noqa: E402
import perf_engine as perf  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class PerfEngineTests(unittest.TestCase):
    def test_01_fast_git_snapshot_equivalence_across_git_states(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hl-gitfast-") as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test")

            # 1. Unborn branch (zero commits)
            snap0 = perf.fast_git_snapshot(repo)
            self.assertTrue(snap0["ok"])
            self.assertEqual(snap0["head_short"], "NO_COMMITS")
            self.assertEqual(snap0["branch"], "main")

            # 2. Normal commit
            (repo / "a.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-m", "init")
            real_full = _git(repo, "rev-parse", "HEAD")
            snap1 = perf.fast_git_snapshot(repo)
            self.assertTrue(snap1["ok"])
            self.assertEqual(snap1["head_full"], real_full)
            self.assertEqual(snap1["head_short"], real_full[:7])
            self.assertEqual(snap1["branch"], "main")

            # 3. Branch switch + second commit
            _git(repo, "checkout", "-b", "feat/fast")
            (repo / "b.txt").write_text("v2\n", encoding="utf-8")
            _git(repo, "add", "b.txt")
            _git(repo, "commit", "-m", "second")
            real_full2 = _git(repo, "rev-parse", "HEAD")
            snap2 = perf.fast_git_snapshot(repo)
            self.assertEqual(snap2["head_full"], real_full2)
            self.assertEqual(snap2["branch"], "feat/fast")

            # 4. Packed refs (`git gc` removes loose refs)
            _git(repo, "gc", "--aggressive")
            snap_packed = perf.fast_git_snapshot(repo)
            self.assertTrue(snap_packed["ok"])
            self.assertEqual(snap_packed["head_full"], real_full2)

            # 5. Linked worktree (`.git` file + `commondir`)
            wt = Path(td) / "wt1"
            _git(repo, "worktree", "add", "-b", "wt-branch", str(wt))
            wt_real = _git(wt, "rev-parse", "HEAD")
            snap_wt = perf.fast_git_snapshot(wt)
            self.assertTrue(snap_wt["ok"])
            self.assertEqual(snap_wt["head_full"], wt_real)
            self.assertEqual(snap_wt["branch"], "wt-branch")

            # 6. Detached HEAD
            _git(repo, "checkout", "--detach", real_full)
            snap_det = perf.fast_git_snapshot(repo)
            self.assertTrue(snap_det["ok"])
            self.assertEqual(snap_det["head_full"], real_full)
            self.assertEqual(snap_det["branch"], "HEAD")

            # 7. Reftable sentinel forces clean fallback (`ok=False`)
            rt_dir = repo / ".git" / "reftable"
            rt_dir.mkdir(exist_ok=True)
            (repo / ".git" / "HEAD").write_text("ref: refs/heads/.invalid\n", encoding="utf-8")
            snap_rt = perf.fast_git_snapshot(repo)
            self.assertFalse(snap_rt["ok"])

    def test_02_kqueue_waiter_instant_wakeup_vnode_and_proc(self) -> None:
        if not perf.kqueue_available():
            self.skipTest("kqueue not available on this OS")

        with tempfile.TemporaryDirectory(prefix="hl-kq-") as td:
            d = Path(td)
            target = d / "job.exit.json"

            def _writer() -> None:
                time.sleep(0.06)
                tmp = d / "job.exit.json.tmp"
                tmp.write_text('{"exit_code":0}\n', encoding="utf-8")
                os.replace(tmp, target)

            t = threading.Thread(target=_writer, daemon=True)
            t.start()
            t0 = time.monotonic()
            with perf.KQueueWaiter() as w:
                while not target.exists():
                    w.wait(5.0, paths=[d], post_subscribe_ready_fn=lambda: target.exists())
            elapsed = time.monotonic() - t0
            t.join(timeout=1.0)
            self.assertLess(elapsed, 0.4, f"kqueue VNODE wakeup took {elapsed:.3f}s (expected <0.4s vs 5s timeout)")

            # Process exit wakeup (EVFILT_PROC)
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.06)"])
            t0 = time.monotonic()
            with perf.KQueueWaiter() as w:
                trigs = w.wait(5.0, pids=[proc.pid])
            elapsed_p = time.monotonic() - t0
            proc.wait(timeout=2.0)
            self.assertTrue(trigs, "expected proc_exit trigger")
            self.assertLess(elapsed_p, 0.4, f"kqueue PROC wakeup took {elapsed_p:.3f}s")

    def test_03_incremental_cursor_savings_rotation_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hl-cur-") as td:
            log_p = Path(td) / "stream.jsonl"
            cur = perf.IncrementalFileCursor(log_p)
            line_payload = json.dumps({"event": "tick", "pad": "x" * 2048})
            total_lines = 0
            naive_bytes = 0

            # Append 40 chunks (5 lines per chunk -> ~400KB total; naive re-read = ~8.2MB)
            for chunk_idx in range(40):
                with log_p.open("ab") as fh:
                    for i in range(5):
                        fh.write((line_payload + "\n").encode("utf-8"))
                naive_bytes += log_p.stat().st_size
                got = cur.read_new_lines()
                self.assertEqual(len(got), 5)
                total_lines += len(got)

            self.assertEqual(total_lines, 200)
            self.assertEqual(cur.total_bytes_read, log_p.stat().st_size)
            self.assertGreater(naive_bytes / max(cur.total_bytes_read, 1), 15.0)

            # Partial trailing line buffering
            with log_p.open("ab") as fh:
                fh.write(b'{"partial":')
            self.assertEqual(cur.read_new_lines(), [])
            with log_p.open("ab") as fh:
                fh.write(b'true}\n')
            self.assertEqual(cur.read_new_lines(), ['{"partial":true}'])

            # Atomic rotation (os.replace -> new inode)
            rot = Path(td) / "stream.jsonl.new"
            rot.write_text('{"rotated":1}\n', encoding="utf-8")
            os.replace(rot, log_p)
            self.assertEqual(cur.read_new_lines(), ['{"rotated":1}'])

            # In-place truncation (size < offset)
            log_p.write_text('{"t":2}\n', encoding="utf-8")
            self.assertEqual(cur.read_new_lines(), ['{"t":2}'])

    def test_04_dirty_checked_render_dialogue_and_compact_delta(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hl-diag-") as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@example.com")
            _git(repo, "config", "user.name", "T")
            (repo / "f.txt").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", "f.txt")
            _git(repo, "commit", "-m", "init")

            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "init", "--repo", str(repo), "--slug", "perf-test", "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            init_data = json.loads(proc.stdout)
            run_dir = Path(init_data["run_dir"])
            dlg = run_dir / "DIALOGUE.md"
            self.assertTrue(dlg.exists())

            # First explicit render creates `.dialogue.sig`; second render must skip disk write!
            lc.render_dialogue(repo, run_dir)
            st1 = dlg.stat()
            lc.render_dialogue(repo, run_dir)
            st2 = dlg.stat()
            self.assertEqual(st1.st_ino, st2.st_ino)
            self.assertEqual(st1.st_mtime_ns, st2.st_mtime_ns)

            # Append 20 events -> invalidates dirty guard and tests compact delta savings!
            for idx in range(20):
                lc.append_event(
                    repo,
                    run_dir,
                    role="agy",
                    event="note",
                    summary=f"milestone event {idx}",
                    body="detailed analysis payload " * 12,
                )
            st3 = dlg.stat()
            self.assertNotEqual((st1.st_ino, st1.st_size), (st3.st_ino, st3.st_size))

            full_p = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "status", "--repo", str(repo), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            comp_p = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "status", "--repo", str(repo), "--compact", "--since", "ev:19"],
                capture_output=True,
                text=True,
                check=True,
            )
            comp_obj = json.loads(comp_p.stdout)
            self.assertTrue(comp_obj["compact"])
            self.assertEqual(comp_obj["cursor"], f"ev:{json.loads(full_p.stdout)['event_count']}")
            self.assertLess(len(comp_p.stdout), len(full_p.stdout) / 4.0)

            view_p = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "view", "--repo", str(repo), "--compact", "--since", "ev:19"],
                capture_output=True,
                text=True,
                check=True,
            )
            view_obj = json.loads(view_p.stdout)
            self.assertEqual(len(view_obj["events"]), view_obj["total_events"] - 19)

    def test_05_loopd_and_compiled_loopctl_fast_end_to_end(self) -> None:
        fast_bin = SCRIPTS_DIR / "bin" / "loopctl-fast"
        if not fast_bin.exists():
            subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "build-fast", "--json"],
                check=True,
                capture_output=True,
            )
        self.assertTrue(fast_bin.exists())

        with tempfile.TemporaryDirectory(prefix="hl-daemon-") as td:
            td_p = Path(td)
            repo = td_p / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@example.com")
            _git(repo, "config", "user.name", "T")
            (repo / "x.txt").write_text("1\n", encoding="utf-8")
            _git(repo, "add", "x.txt")
            _git(repo, "commit", "-m", "init")
            subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "init", "--repo", str(repo), "--slug", "daemon-t", "--json"],
                check=True,
                capture_output=True,
            )

            sock = td_p / "loopd.sock"
            env = dict(os.environ)
            env[ld.DAEMON_SOCK_ENV] = str(sock)

            # 1. With daemon stopped, loopctl-fast transparently falls back to Python
            fb = subprocess.run(
                [str(fast_bin), "status", "--repo", str(repo), "--compact"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(fb.stdout)["compact"])

            # 2. Start isolated daemon
            st_res = ld.start_daemon_background(idle_timeout=60.0, sock_path=sock)
            self.assertTrue(st_res.get("ok"), st_res)
            try:
                # Warm once, then measure fast path latency
                subprocess.run([str(fast_bin), "status", "--repo", str(repo), "--json"], env=env, check=True, capture_output=True)
                t0 = time.monotonic()
                p_fast = subprocess.run(
                    [str(fast_bin), "status", "--repo", str(repo), "--compact", "--since", "ev:0"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                fast_ms = (time.monotonic() - t0) * 1000.0
                d1 = json.loads(p_fast.stdout)
                self.assertTrue(d1["compact"])
                self.assertLess(fast_ms, 50.0, f"loopctl-fast took {fast_ms:.2f}ms")

                # Relative `--repo .` from repo cwd resolves properly!
                p_rel = subprocess.run(
                    [str(fast_bin), "status", "--repo", ".", "--compact"],
                    cwd=str(repo),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(json.loads(p_rel.stdout)["run_id"], d1["run_id"])

                # Zero staleness: append event & immediately query -> must see new event!
                run_dir = repo / ".agent-loop" / d1["run_id"]
                lc.append_event(repo, run_dir, role="agy", event="note", summary="fresh-note-xyz", body="body")
                p_after = subprocess.run(
                    [str(fast_bin), "status", "--repo", str(repo), "--compact", "--since", d1["cursor"]],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                d2 = json.loads(p_after.stdout)
                self.assertTrue(any("fresh-note-xyz" in e["s"] for e in d2["new_events"]))

                # Error path MUST fall back to Python and exit non-zero!
                p_err = subprocess.run(
                    [str(fast_bin), "status", "--repo", str(td_p / "nonexistent"), "--json"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(p_err.returncode, 0)

                # Verify daemon served cache hits
                ping = ld.query_daemon("ping", sock_path=sock)
                self.assertTrue(ping and ping.get("ok"))
                self.assertGreaterEqual(int(ping.get("requests_served") or 0), 3)
            finally:
                ld.stop_daemon(sock_path=sock)
                self.assertFalse(sock.exists())

    def test_06_parallel_blind_fanout_and_kqueue_watch_speed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hl-fan-") as td:
            td_p = Path(td)
            repo = td_p / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@example.com")
            _git(repo, "config", "user.name", "T")
            (repo / "f.txt").write_text("ok\n", encoding="utf-8")
            _git(repo, "add", "f.txt")
            _git(repo, "commit", "-m", "init")

            # Create two mock slow harnesses (sleep 0.35s each) in isolated user config
            bin_dir = td_p / "bin"
            bin_dir.mkdir()
            for name in ("mock_a", "mock_b"):
                sc = bin_dir / name
                sc.write_text(
                    f"#!/usr/bin/env python3\nimport sys, time\ntime.sleep(0.35)\nprint('{name}:' + sys.argv[-1])\n",
                    encoding="utf-8",
                )
                sc.chmod(0o755)

            cfg_dir = td_p / "cfg"
            cfg_dir.mkdir()
            cfg_file = cfg_dir / "harnesses.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "harnesses": {
                            "mock_a": {
                                "executables": ["mock_a"],
                                "readonly_tier": "cli_enforced",
                                "transports": ["native_cli"],
                                "default_transport": "native_cli",
                                "custom_consult_argv": ["{prompt}"],
                                "custom_delegate_argv": ["{prompt}"],
                            },
                            "mock_b": {
                                "executables": ["mock_b"],
                                "readonly_tier": "cli_enforced",
                                "transports": ["native_cli"],
                                "default_transport": "native_cli",
                                "custom_consult_argv": ["{prompt}"],
                                "custom_delegate_argv": ["{prompt}"],
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["HARNESS_LOOP_USER_CONFIG"] = str(cfg_file)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env["HARNESS_LOOP_CACHE_DIR"] = str(td_p / "cache")

            init_p = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "init", "--repo", str(repo), "--slug", "fan-t", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            run_dir = Path(json.loads(init_p.stdout)["run_dir"])

            # Blind-isolation guardrails
            bad_sid = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "mock_a,mock_b",
                    "--session-id", "sid-1", "--prompt", "hi", "--dry-run",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_sid.returncode, 0)

            bad_pool = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "gemini",
                    "--pool", "--prompt", "hi", "--dry-run",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_pool.returncode, 0)

            # Real parallel fanout via `consult --to mock_a,mock_b`
            fan_p = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "consult",
                    "--repo", str(repo), "--from", "agy", "--to", "mock_a,mock_b",
                    "--prompt", "ping123", "--no-tmux", "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            fan = json.loads(fan_p.stdout)
            self.assertTrue(fan["ok"])
            self.assertTrue(fan["blind_isolated"])
            self.assertEqual(fan["succeeded_count"], 2)
            self.assertGreater(fan["parallel_speedup"], 1.15)
            replies = {r["to"]: r["reply"] for r in fan["results"]}
            self.assertIn("mock_a:ping123", replies["mock_a"])
            self.assertIn("mock_b:ping123", replies["mock_b"])

            # Real kqueue `watch` wakeup speed vs 5.0s poll interval + 2.0s settle!
            jobs_dir = run_dir / "jobs"
            jobs_dir.mkdir(exist_ok=True)
            ex_file = jobs_dir / "j-kq.exit.json"
            jl_file = jobs_dir / "j-kq.jsonl"
            m = lc.load_manifest(run_dir)
            m.setdefault("jobs", []).append(
                {
                    "job_id": "j-kq",
                    "harness": "agy",
                    "backend": "wrapper",
                    "mode": "consult",
                    "workdir": str(repo.resolve()),
                    "status": "RUNNING",
                    "stdout_jsonl": str(jl_file.resolve()),
                    "exit_file": str(ex_file.resolve()),
                    "started_at": lc.now_iso(),
                }
            )
            lc.save_manifest(run_dir, m)

            def _complete_job() -> None:
                time.sleep(0.12)
                jl_file.write_text(json.dumps({"type": "result", "result": "done-fast"}) + "\n", encoding="utf-8")
                tmp_e = jobs_dir / "j-kq.exit.json.tmp"
                tmp_e.write_text(json.dumps({"exit_code": 0, "group_stopped": True, "finished_at": lc.now_iso()}), encoding="utf-8")
                os.replace(tmp_e, ex_file)

            th = threading.Thread(target=_complete_job, daemon=True)
            th.start()
            t0 = time.monotonic()
            wp = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "watch",
                    "--repo", str(repo), "--job-id", "j-kq",
                    "--interval", "5.0", "--settle-seconds", "2.0", "--timeout", "15",
                    "--no-sync-ledger", "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            w_elapsed = time.monotonic() - t0
            th.join(timeout=2.0)
            w_out = json.loads(wp.stdout)
            self.assertEqual(w_out["reason"], "COMPLETED")
            # Would have taken ~7.0s (5s interval + 2s settle) without kqueue + instant wrapper exit!
            self.assertLess(w_elapsed, 1.5, f"kqueue watch took {w_elapsed:.3f}s (expected <1.5s)")

    def test_07_r1_daemon_security_blind_isolation_sig_safety_and_cli_parity(self) -> None:
        """Real-behavior regressions for Codex R1 #3, #7, #10, #11, #12, #13."""
        fast_bin = SCRIPTS_DIR / "bin" / "loopctl-fast"
        self.assertTrue(fast_bin.exists())
        with tempfile.TemporaryDirectory(prefix="hl-r1-perf-") as td:
            td_p = Path(td).resolve()
            repo = td_p / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@e.c")
            _git(repo, "config", "user.name", "T")
            (repo / "f.txt").write_text("ok\n", encoding="utf-8")
            _git(repo, "add", "f.txt")
            _git(repo, "commit", "-m", "init")
            init_p = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "init", "--repo", str(repo), "--slug", "r1-sec", "--json"],
                capture_output=True, text=True, check=True,
            )
            run_dir = Path(json.loads(init_p.stdout)["run_dir"])

            # R1 #13: Symlinked `.dialogue.sig` MUST NOT truncate target file; invalid UTF-8 sig treated as miss!
            victim = td_p / "victim.txt"
            victim.write_text("KEEP_INTACT\n", encoding="utf-8")
            sig_p = run_dir / ".dialogue.sig"
            if sig_p.exists() or os.path.islink(str(sig_p)):
                os.unlink(str(sig_p))
            os.symlink(str(victim), str(sig_p))
            lc.render_dialogue(repo, run_dir)
            self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP_INTACT\n")
            self.assertFalse(os.path.islink(str(sig_p)))
            sig_p.write_bytes(b"\xff\xfe\xfd")
            self.assertFalse(perf.dialogue_is_clean(run_dir, run_dir / "DIALOGUE.md", repo / ".agent-loop" / "LATEST.md", "abc"))

            # R1 #10: Daemon MUST refuse to overwrite pre-existing regular file at `--socket`!
            fake_sock = td_p / "precious.txt"
            fake_sock.write_text("DO_NOT_DELETE\n", encoding="utf-8")
            bad_start = ld.start_daemon_background(idle_timeout=30.0, sock_path=fake_sock)
            self.assertFalse(bad_start["ok"])
            self.assertEqual(fake_sock.read_text(encoding="utf-8"), "DO_NOT_DELETE\n")

            # R1 #3, #11, #12: Auth token on shutdown/acp_pool_turn, readonly=False refused, WAL parity, `--since` & `--no-daemon` parity!
            sock = td_p / "daemon" / "loopd.sock"
            st_d = ld.start_daemon_background(idle_timeout=60.0, sock_path=sock)
            self.assertTrue(st_d.get("ok"), st_d)
            env = dict(os.environ)
            env[ld.DAEMON_SOCK_ENV] = str(sock)
            try:
                # Unauthenticated shutdown & writable acp_pool_turn MUST be rejected!
                import socket as _sock
                s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
                s.connect(str(sock))
                s.sendall(b'{"cmd":"shutdown","args":{}}\n')
                r_unauth = json.loads(s.recv(4096).decode("utf-8"))
                s.close()
                self.assertFalse(r_unauth["ok"])
                self.assertEqual(r_unauth["error"], "auth_token_required")

                # Authenticated writable acp_pool_turn MUST be rejected!
                r_wr = ld.query_daemon("acp_pool_turn", {"readonly": False, "harness": "gemini", "session_id": "s1", "prompt": "x"}, sock_path=sock)
                self.assertIsNotNone(r_wr)
                self.assertFalse(r_wr["ok"])

                # R1 #12: `loopctl-fast status --json --since ev:0` matches Python compact delta (has `cursor` & `new_events`)!
                p_since = subprocess.run(
                    [str(fast_bin), "status", "--repo", str(repo), "--json", "--since", "ev:0"],
                    env=env, capture_output=True, text=True, check=True,
                )
                d_since = json.loads(p_since.stdout)
                self.assertIn("cursor", d_since)
                self.assertIn("new_events", d_since)

                # R1 #12: `loopctl-fast status --repo <r> --json` (full) includes `cc_commands` & `harness_commands`!
                p_full = subprocess.run(
                    [str(fast_bin), "status", "--repo", str(repo), "--json"],
                    env=env, capture_output=True, text=True, check=True,
                )
                d_full = json.loads(p_full.stdout)
                self.assertIn("cc_commands", d_full)
                self.assertIn("harness_commands", d_full)

                # R1 #12: `--no-daemon` MUST work cleanly without argparse error!
                p_nd = subprocess.run(
                    [str(fast_bin), "status", "--repo", str(repo), "--no-daemon", "--compact"],
                    env=env, capture_output=True, text=True, check=True,
                )
                self.assertTrue(json.loads(p_nd.stdout)["compact"])

                # R1 #11: Daemon status & view_events see WAL `pending_committed_events` even if unflushed to events.jsonl!
                m_wal = lc.load_manifest(run_dir)
                m_wal["pending_committed_events"] = [{
                    "timestamp": lc.now_iso(), "role": "agy", "event": "signoff",
                    "summary": "wal-unflushed-signoff-marker", "body": "",
                }]
                lc.save_manifest(run_dir, m_wal)
                p_wal = subprocess.run(
                    [str(fast_bin), "view", "--repo", str(repo), "--compact", "--since", "ev:0"],
                    env=env, capture_output=True, text=True, check=True,
                )
                d_wal = json.loads(p_wal.stdout)
                self.assertTrue(any("wal-unflushed-signoff-marker" in e["s"] for e in d_wal["events"]))
            finally:
                ld.stop_daemon(sock_path=sock)

            # R1 #7: True blind fanout isolation under `--concurrency 1`: target B MUST NOT see target A's secret in ledger!
            bin_dir = td_p / "b_bin"
            bin_dir.mkdir()
            spy_a = bin_dir / "blind_a"
            spy_a.write_text("#!/usr/bin/env python3\nprint('SECRET_ALPHA_999')\n", encoding="utf-8")
            spy_a.chmod(0o755)
            spy_b = bin_dir / "blind_b"
            spy_b.write_text(
                "#!/usr/bin/env python3\nimport os, pathlib\n"
                "loop = pathlib.Path(os.getcwd()) / '.agent-loop'\n"
                "leaked = any('SECRET_ALPHA_999' in p.read_text(errors='ignore') for p in loop.rglob('*') if p.is_file())\n"
                "print('LEAKED' if leaked else 'BLIND_CLEAN_OK')\n",
                encoding="utf-8",
            )
            spy_b.chmod(0o755)
            ucfg = td_p / "ucfg.json"
            ucfg.write_text(
                json.dumps({"harnesses": {
                    "blind_a": {"executables": ["blind_a"], "readonly_tier": "cli_enforced", "transports": ["native_cli"], "custom_consult_argv": ["{prompt}"]},
                    "blind_b": {"executables": ["blind_b"], "readonly_tier": "cli_enforced", "transports": ["native_cli"], "custom_consult_argv": ["{prompt}"]},
                }}),
                encoding="utf-8",
            )
            env_b = dict(os.environ)
            env_b["HARNESS_LOOP_USER_CONFIG"] = str(ucfg)
            env_b["PATH"] = f"{bin_dir}:{env_b.get('PATH', '')}"
            env_b["HARNESS_LOOP_CACHE_DIR"] = str(td_p / "b_cache")
            fp = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "fanout",
                    "--repo", str(repo), "--from", "agy", "--to", "blind_a,blind_b",
                    "--concurrency", "1", "--prompt", "check blind", "--no-tmux", "--json",
                ],
                env=env_b, capture_output=True, text=True, check=True,
            )
            f_out = json.loads(fp.stdout)
            replies_b = {r["to"]: r["reply"] for r in f_out["results"]}
            self.assertEqual(replies_b["blind_a"].strip(), "SECRET_ALPHA_999")
            self.assertEqual(replies_b["blind_b"].strip(), "BLIND_CLEAN_OK")
            # And AFTER barrier, both replies ARE committed to ledger!
            ev_after = lc.load_events(run_dir)
            self.assertTrue(any("SECRET_ALPHA_999" in str(e.get("body", "")) for e in ev_after))
            self.assertTrue(any("BLIND_CLEAN_OK" in str(e.get("body", "")) for e in ev_after))

            # R2 #13: `view --since` forward-paginates without skipping unseen events when >limit arrive!
            for idx in range(12):
                lc.append_event(repo, run_dir, role="agy", event="note", summary=f"pg-ev-{idx}", body="b")
            pg1 = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "view", "--repo", str(repo), "--since", "ev:0", "--last", "5"],
                capture_output=True, text=True, check=True,
            )
            d_pg1 = json.loads(pg1.stdout)
            self.assertEqual(len(d_pg1["events"]), 5)
            self.assertEqual(d_pg1["cursor"], "ev:5")
            self.assertTrue(d_pg1["has_more"])
            pg2 = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "view", "--repo", str(repo), "--since", d_pg1["cursor"], "--last", "5"],
                capture_output=True, text=True, check=True,
            )
            d_pg2 = json.loads(pg2.stdout)
            self.assertEqual(d_pg2["events"][0]["i"], 5)
            self.assertEqual(d_pg2["cursor"], "ev:10")

            # R2 #12: `loopctl-fast status --repo '' --compact` resolves from client cwd, NEVER daemon cwd!
            repo_b = td_p / "repo_b"
            repo_b.mkdir()
            _git(repo_b, "init", "-b", "main")
            _git(repo_b, "config", "user.email", "t@e.c")
            _git(repo_b, "config", "user.name", "T")
            (repo_b / "b.txt").write_text("b\n", encoding="utf-8")
            _git(repo_b, "add", "b.txt")
            _git(repo_b, "commit", "-m", "init-b")
            ib = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "init", "--repo", str(repo_b), "--slug", "repo-b-run", "--json"],
                capture_output=True, text=True, check=True,
            )
            rb_run_id = json.loads(ib.stdout)["run_id"]
            sock2 = td_p / "daemon2" / "loopd.sock"
            st_d2 = ld.start_daemon_background(idle_timeout=60.0, sock_path=sock2)
            self.assertTrue(st_d2.get("ok"), st_d2)
            try:
                env2 = dict(os.environ)
                env2[ld.DAEMON_SOCK_ENV] = str(sock2)
                p_empty_repo = subprocess.run(
                    [str(fast_bin), "status", "--repo", "", "--compact"],
                    cwd=str(repo_b), env=env2, capture_output=True, text=True, check=True,
                )
                self.assertEqual(json.loads(p_empty_repo.stdout)["run_id"], rb_run_id)
            finally:
                ld.stop_daemon(sock_path=sock2)

            # R3-6: Pre-existing `.lock` + unrelated `.pid` MUST NOT be overwritten on custom socket!
            cdir = td_p / "custom_sock_dir"
            cdir.mkdir()
            csock = cdir / "app.sock"
            (cdir / "app.lock").write_text("", encoding="utf-8")
            (cdir / "app.pid").write_text("UNRELATED_USER_DATA\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "ownership header"):
                ld.LoopDaemon(csock, idle_timeout=15.0).serve_forever()
            self.assertEqual((cdir / "app.pid").read_text(encoding="utf-8"), "UNRELATED_USER_DATA\n")

            # R3-5: Blind fanout timeout preserves partial created session_id provenance!
            slow_sid_bin = td_p / "slow_sid_bin"
            slow_sid_bin.mkdir()
            slow_exe = slow_sid_bin / "slow_h"
            slow_exe.write_text(
                "#!/usr/bin/env python3\nimport json, sys, time\n"
                "sys.stdout.write(json.dumps({'type':'init','session_id':'ro-timeout-sid-777'}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "time.sleep(10)\n",
                encoding="utf-8",
            )
            slow_exe.chmod(0o755)
            scfg = td_p / "scfg.json"
            scfg.write_text(
                json.dumps({"harnesses": {
                    "slow_h": {"executables": ["slow_h"], "readonly_tier": "cli_enforced", "transports": ["native_cli"], "custom_consult_argv": ["{prompt}"]},
                }}),
                encoding="utf-8",
            )
            env_s = dict(os.environ)
            env_s["HARNESS_LOOP_USER_CONFIG"] = str(scfg)
            env_s["PATH"] = f"{slow_sid_bin}:{env_s.get('PATH', '')}"
            env_s["HARNESS_LOOP_CACHE_DIR"] = str(td_p / "s_cache")
            fp_to = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "fanout",
                    "--repo", str(repo), "--from", "agy", "--to", "slow_h",
                    "--timeout", "1", "--prompt", "hi", "--no-tmux", "--json",
                ],
                env=env_s, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(fp_to.returncode, 0)
            to_data = json.loads(fp_to.stdout)
            self.assertEqual(to_data["results"][0]["session_id"], "ro-timeout-sid-777")
            self.assertTrue(lc._is_consult_session_id(run_dir, lc.load_manifest(run_dir), "ro-timeout-sid-777"))

    def test_08_codex_r4_hardening_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td).resolve()

            # R4-1 & R4-2: JSONL active_sockets registry handles `|` & spaces losslessly, supports legacy single-path,
            # protects .sock/.token/.pid/.lock literally in Seatbelt & ACP, and NEVER false-positives on repo `notes.token`!
            weird_dir = td_p / "dir|with spaces "
            weird_dir.mkdir()
            weird_sock = weird_dir / "custom.sock"
            line_json = json.dumps(
                {
                    "sock": str(weird_sock),
                    "token": str(weird_dir / "custom.token"),
                    "pid": str(weird_dir / "custom.pid"),
                    "lock": str(weird_dir / "custom.lock"),
                },
                separators=(",", ":"),
            )
            parsed_j = acp_mod._parse_active_socket_line(line_json)
            self.assertIsNotNone(parsed_j)
            assert parsed_j is not None
            self.assertEqual(parsed_j[0], weird_sock)
            self.assertEqual(
                {p.name for p in parsed_j[1]},
                {"custom.token", "custom.pid", "custom.lock"},
            )
            parsed_legacy_single = acp_mod._parse_active_socket_line("/tmp/legacy_daemon/old.sock")
            self.assertIsNotNone(parsed_legacy_single)
            assert parsed_legacy_single is not None
            self.assertEqual(parsed_legacy_single[0], Path("/tmp/legacy_daemon/old.sock"))
            self.assertEqual(len(parsed_legacy_single[1]), 3)

            cache_dir = td_p / "cache_r4"
            canon_dd = cache_dir / "daemon"
            canon_dd.mkdir(parents=True)
            (canon_dd / "active_sockets.txt").write_text(line_json + "\n", encoding="utf-8")
            old_cache = os.environ.get("HARNESS_LOOP_CACHE_DIR")
            os.environ["HARNESS_LOOP_CACHE_DIR"] = str(cache_dir)
            try:
                sbpl = acp_mod.build_readonly_sbpl_profile(td_p)
                for suffix in ("custom.sock", "custom.token", "custom.pid", "custom.lock"):
                    self.assertIn(f'(literal "{weird_dir / suffix}")', sbpl)
                # Verify ACP fs/read_text_file allows reading unrelated `notes.token` in workdir!
                notes_tok = td_p / "notes.token"
                notes_tok.write_text("user-notes-ok", encoding="utf-8")
                client_ro = acp_mod.ACPClient(["/usr/bin/true"], td_p, readonly=True, use_sandbox=False)
                sent_msgs: list[dict[str, object]] = []
                client_ro._send_json = lambda obj, timeout=10.0: sent_msgs.append(obj)  # type: ignore[method-assign]
                client_ro._handle_server_request(1, "fs/read_text_file", {"path": str(notes_tok)})
                self.assertEqual(sent_msgs[-1]["result"]["content"], "user-notes-ok")  # type: ignore[index]
                # While registered custom daemon `.pid` & `.lock` & `.token` ARE denied!
                (weird_dir / "custom.pid").write_text("12345\n", encoding="utf-8")
                client_ro._handle_server_request(2, "fs/read_text_file", {"path": str(weird_dir / "custom.pid")})
                self.assertIn("error", sent_msgs[-1])

                # R5 #1: Long-lived ACPClient dynamically picks up newly registered daemon endpoints after __init__!
                late_sock = td_p / "late_daemon.sock"
                late_tok = td_p / "late_daemon.token"
                late_tok.write_text("LATE_SECRET\n", encoding="utf-8")
                (canon_dd / "active_sockets.txt").write_text(
                    line_json + "\n" + json.dumps({"sock": str(late_sock), "token": str(late_tok)}) + "\n",
                    encoding="utf-8",
                )
                client_ro._handle_server_request(3, "fs/read_text_file", {"path": str(late_tok)})
                self.assertIn("error", sent_msgs[-1])

                # R4-3 & R5 #3: Custom socket inside canon_dir enforces ownership headers on non-empty foreign files,
                # leaves ZERO leftover `.lock` on refusal, and seamlessly adopts empty 0-byte legacy `.lock` files!
                canon_custom_sock = canon_dd / "foreign.sock"
                canon_custom_tok = canon_dd / "foreign.token"
                canon_custom_tok.write_text("do-not-overwrite\n", encoding="utf-8")
                d_foreign = ld.LoopDaemon(canon_custom_sock, idle_timeout=15.0)
                with self.assertRaises(RuntimeError):
                    d_foreign.serve_forever()
                self.assertEqual(canon_custom_tok.read_text(encoding="utf-8"), "do-not-overwrite\n")
                self.assertFalse((canon_dd / "foreign.lock").exists())

                empty_lk_sock = td_p / "legacy_empty.sock"
                empty_lk_file = td_p / "legacy_empty.lock"
                empty_lk_file.write_text("", encoding="utf-8")
                d_legacy = ld.LoopDaemon(empty_lk_sock, idle_timeout=15.0)
                th_leg = threading.Thread(target=d_legacy.serve_forever, daemon=True)
                th_leg.start()
                try:
                    dl_leg = time.monotonic() + 4.0
                    pong_leg = None
                    while time.monotonic() < dl_leg:
                        pong_leg = ld.query_daemon("ping", sock_path=empty_lk_sock, timeout=0.5)
                        if pong_leg and pong_leg.get("ok"):
                            break
                        time.sleep(0.05)
                    self.assertTrue(pong_leg and pong_leg.get("ok"), "daemon failed to adopt 0-byte legacy .lock")
                finally:
                    ld.stop_daemon(sock_path=empty_lk_sock)
                    th_leg.join(timeout=3.0)
            finally:
                if old_cache is None:
                    os.environ.pop("HARNESS_LOOP_CACHE_DIR", None)
                else:
                    os.environ["HARNESS_LOOP_CACHE_DIR"] = old_cache

            # R4-4: ACPClient.close() finishes within strict budget even if an independent-PGID grandchild holds stdout open!
            orphan_pid_f = td_p / "orphan_acp.pid"
            orphan_srv = td_p / "orphan_acp_srv.py"
            orphan_srv.write_text(
                "#!/usr/bin/env python3\n"
                "import os, subprocess, sys, time\n"
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True, stdout=sys.stdout, stderr=sys.stderr)\n"
                f"open({str(orphan_pid_f)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(20)\n",
                encoding="utf-8",
            )
            os.chmod(str(orphan_srv), 0o755)
            c_orph = acp_mod.ACPClient([sys.executable, str(orphan_srv)], td_p, readonly=False, use_sandbox=False)
            c_orph.start()
            dl_wait = time.monotonic() + 3.0
            while not orphan_pid_f.exists() and time.monotonic() < dl_wait:
                time.sleep(0.03)
            t_close0 = time.monotonic()
            c_orph.close(grace_sec=0.25, total_budget_sec=0.5)
            close_elapsed = time.monotonic() - t_close0
            try:
                if orphan_pid_f.exists():
                    os.kill(int(orphan_pid_f.read_text().strip()), signal.SIGKILL)
            except OSError:
                pass
            self.assertLess(close_elapsed, 1.0, f"ACPClient.close hung with external-PGID pipe holder: {close_elapsed:.2f}s")

            # R4-5, R4-6 & NON-BLOCKING: blind_in_memory reaps same-PGID helper holding stdout after leader exit,
            # fanout --dry-run omits Codex `-o`, fanout --tmux is rejected, and manifest primary provider writes ZERO temp files!
            repo = td_p / "r4_repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@t.local")
            _git(repo, "config", "user.name", "T")
            (repo / "a.txt").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            init_r4 = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "init", "--repo", str(repo), "--slug", "r4", "--json"],
                capture_output=True, text=True, check=True,
            )
            run_dir = Path(json.loads(init_r4.stdout)["run_dir"])
            helper_pid_f = td_p / "same_pgid_helper.pid"
            h_bin = td_p / "r4_bin"
            h_bin.mkdir()
            helper_cli = h_bin / "helper_cli"
            helper_cli.write_text(
                "#!/usr/bin/env python3\n"
                "import json, subprocess, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('helper_cli 1.0')\n"
                "    sys.exit(0)\n"
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], stdout=sys.stdout, stderr=sys.stderr)\n"
                f"open({str(helper_pid_f)!r}, 'w').write(str(p.pid))\n"
                "print(json.dumps({'type':'result','session_id':'helper-sid-1','result':'leader-done'}), flush=True)\n",
                encoding="utf-8",
            )
            os.chmod(str(helper_cli), 0o755)
            subprocess.run([str(helper_cli), "--version"], check=True, capture_output=True)
            h_cfg = td_p / "r4_harnesses.json"
            h_cfg.write_text(
                json.dumps(
                    {
                        "harnesses": {
                            "helper_h": {
                                "display_name": "HelperH",
                                "executables": ["helper_cli"],
                                "transports": ["native_cli"],
                                "readonly_tier": "cli_enforced",
                                "custom_consult_argv": ["{prompt}"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Configure a fake primary provider in manifest to prove blind fanout creates ZERO runtime files!
            mf_r4 = lc.load_manifest(run_dir)
            mf_r4["failover"] = {"claude": {"primary": {"id": "nonexistent-provider", "name": "nonexistent"}}}
            lc.save_manifest(run_dir, mf_r4)
            rt_root_r4 = td_p / "rt_r4_must_stay_empty"
            env_r4 = dict(os.environ)
            env_r4["HARNESS_LOOP_USER_CONFIG"] = str(h_cfg)
            env_r4["HARNESS_LOOP_RUNTIME_DIR"] = str(rt_root_r4)
            env_r4["HARNESS_LOOP_CACHE_DIR"] = str(td_p / "r4_cache")
            env_r4["PATH"] = f"{h_bin}:{env_r4.get('PATH', '')}"

            t_f0 = time.monotonic()
            fp_h = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "fanout",
                    "--repo", str(repo), "--from", "agy", "--to", "helper_h",
                    "--timeout", "10", "--prompt", "hi", "--json",
                ],
                env=env_r4, capture_output=True, text=True, check=False,
            )
            f_elapsed = time.monotonic() - t_f0
            self.assertEqual(fp_h.returncode, 0, fp_h.stderr)
            self.assertLess(f_elapsed, 6.5, f"fanout hung on same-PGID pipe holder: {f_elapsed:.2f}s")
            self.assertEqual(json.loads(fp_h.stdout)["results"][0]["session_id"], "helper-sid-1")
            if helper_pid_f.exists():
                hpid = int(helper_pid_f.read_text().strip())
                with self.assertRaises(ProcessLookupError):
                    os.kill(hpid, 0)

            # Fanout dry-run on codex & claude: omits `-o` for codex, skips manifest failover provider for claude, creates ZERO runtime dir!
            fp_dr = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "fanout",
                    "--repo", str(repo), "--from", "agy", "--to", "codex,claude",
                    "--prompt", "dry", "--dry-run", "--json",
                ],
                env=env_r4, capture_output=True, text=True, check=False,
            )
            self.assertEqual(fp_dr.returncode, 0, fp_dr.stderr)
            dr_res = {r["to"]: r for r in json.loads(fp_dr.stdout)["results"]}
            self.assertNotIn("-o", dr_res["codex"]["argv"])
            self.assertFalse(rt_root_r4.exists())

            # Fanout --tmux must be rejected cleanly
            fp_tm = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "loopctl.py"), "fanout",
                    "--repo", str(repo), "--from", "agy", "--to", "codex",
                    "--prompt", "x", "--tmux", "--dry-run", "--json",
                ],
                env=env_r4, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(fp_tm.returncode, 0)

            # R4-7: Compact ACP JSONL (acp_session + acp_update without acp_result) extracts SID even for codex!
            compact_acp = (
                '{"type":"acp_session","session_id":"codex-acp-sid-42"}\n'
                '{"type":"acp_update","sessionUpdate":"agent_message_chunk","update":{"content":{"text":"hi"}}}\n'
            )
            _, ext_codex_sid = lc.extract_reply_and_session("codex", compact_acp, reply_file=None)
            self.assertEqual(ext_codex_sid, "codex-acp-sid-42")

            # R4-7b: run_acp_turn emits acp_session BEFORE failing on unsupported model config!
            acp_fail_cfg = td_p / "acp_fail_cfg.py"
            acp_fail_cfg.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    m = json.loads(line)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'agentInfo':{'name':'t'}}}), flush=True)\n"
                "    elif meth == 'session/new':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'early-sid-88','configOptions':[]}}), flush=True)\n",
                encoding="utf-8",
            )
            os.chmod(str(acp_fail_cfg), 0o755)
            bp_fail = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "acp_bridge.py"),
                    "--workdir", str(td_p), "--stream-jsonl", "--model", "nonexistent-m",
                    "--cmd-json", json.dumps([sys.executable, str(acp_fail_cfg)]),
                    "--prompt", "hi",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(bp_fail.returncode, 0)
            _, early_sid = lc.extract_reply_and_session("codex", bp_fail.stdout, reply_file=None)
            self.assertEqual(early_sid, "early-sid-88")

            # R4-8: run_acpx_turn preserves discovered sessionId on timeout AND reaps PGID!
            mock_acpx = td_p / "mock_acpx.sh"
            mock_acpx.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "--warmup" ]; then exit 0; fi\n'
                "printf '{\"sessionId\":\"acpx-timeout-sid-55\"}\\n'\n"
                "exec sleep 20\n",
                encoding="utf-8",
            )
            os.chmod(str(mock_acpx), 0o755)
            # Clear macOS syspolicyd first-exec scan latency on fresh temp scripts before testing 0.6s timeout.
            subprocess.run([str(mock_acpx), "--warmup"], check=True, capture_output=True)
            acpx_res = acp_mod.run_acpx_turn(
                str(mock_acpx), "codex", td_p, "hello", readonly=False, timeout=0.6
            )
            self.assertFalse(acpx_res["ok"])
            self.assertTrue(acpx_res.get("timed_out"))
            self.assertEqual(acpx_res["session_id"], "acpx-timeout-sid-55")

            # R5 #7: When acpx rotates to a NEW sessionId, newly discovered ID MUST override old initial_sid!
            _, rot_sid, _, _, _ = acp_mod._parse_acpx_lines(['{"sessionId":"acpx-rotated-99"}'], initial_sid="old-sid-1")
            self.assertEqual(rot_sid, "acpx-rotated-99")

            # R5 #8: ACPClient.call deducts _send_json latency from q.get() wait budget!
            c_budget = acp_mod.ACPClient(["/usr/bin/true"], td_p, readonly=False, use_sandbox=False)
            c_budget.proc = object()  # type: ignore[assignment]
            c_budget._send_json = lambda obj, timeout=10.0: time.sleep(0.35)  # type: ignore[method-assign]
            t_b0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                c_budget.call("session/prompt", {}, timeout=0.45)
            self.assertLess(time.monotonic() - t_b0, 0.65)

            # R4-9: ACPPool.run_pooled_turn obeys ONE single end-to-end deadline across initialize + open_session + prompt!
            slow_pool_srv = td_p / "slow_pool_srv.py"
            slow_pool_srv.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys, time\n"
                "for line in sys.stdin:\n"
                "    m = json.loads(line)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        time.sleep(0.6)\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'agentCapabilities':{'loadSession':True}}}), flush=True)\n"
                "    elif meth in ('session/load', 'session/new'):\n"
                "        time.sleep(0.6)\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'pool-slow-sid'}}), flush=True)\n"
                "    elif meth == 'session/prompt':\n"
                "        time.sleep(5.0)\n",
                encoding="utf-8",
            )
            os.chmod(str(slow_pool_srv), 0o755)
            pool = acp_mod.ACPPool(idle_ttl_sec=30.0, max_workers=2)
            try:
                t_p0 = time.monotonic()
                p_res = pool.run_pooled_turn(
                    harness="codex",
                    argv=[sys.executable, str(slow_pool_srv)],
                    workdir=td_p,
                    session_id="req-sid-1",
                    prompt_text="hi",
                    readonly=True,
                    timeout=1.0,
                )
                p_elapsed = time.monotonic() - t_p0
                self.assertFalse(p_res["ok"])
                self.assertLess(p_elapsed, 2.2, f"ACPPool exceeded single end-to-end deadline: {p_elapsed:.2f}s")
            finally:
                pool.close_all()


if __name__ == "__main__":
    unittest.main(verbosity=2)
