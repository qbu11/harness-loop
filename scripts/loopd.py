#!/usr/bin/env python3
"""Stateless fingerprint-validated read-only query daemon (`loopd`) + opt-in warm ACPPool.

Serves hot read-only CLI queries over a user-private 0700 Unix domain socket in ~1-2ms
(when paired with `scripts/bin/loopctl-fast` C thin client or thin socket client),
achieving genuine >100x CLI latency speedup with ZERO staleness:
- Every request checks real `os.stat()` `(mtime_ns, ino, size)` fingerprints of all
  relevant files (`manifest.json`, `events.jsonl`, `latest_run.txt`, `.git/HEAD` + ref,
  harness binaries & configs) in <0.1ms and recomputes immediately on any drift.
- `--fresh` / `--no-cache` always bypasses cache.
- Same-UID peer verification (macOS `LOCAL_PEERCRED` / `SO_PEERCRED` + 0700 socket dir).
- Automatic idle shutdown so no orphaned daemon lingers indefinitely.
- NEVER serves write mutations, signoff, audit_commits, or lock acquisition.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import acp_bridge as acp_mod  # noqa: E402
import exit_policy as ep_mod  # noqa: E402
import harness_adapters as hadapt  # noqa: E402
import harness_registry as hreg  # noqa: E402
import perf_engine as perf  # noqa: E402

DAEMON_SOCK_ENV = "HARNESS_LOOP_DAEMON_SOCK"
DEFAULT_IDLE_TIMEOUT = 300.0
MAX_REQ_BYTES = 1024 * 1024


def get_daemon_dir() -> Path:
    d = hreg.get_cache_dir() / "daemon"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(d), 0o700)
    except OSError:
        pass
    return d


def get_daemon_socket_path() -> Path:
    raw = (os.environ.get(DAEMON_SOCK_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return get_daemon_dir() / "loopd.sock"


def get_daemon_pid_path() -> Path:
    sock = get_daemon_socket_path()
    return sock.parent / f"{sock.stem}.pid"


def _stat_sig(path: Path | None) -> str:
    if path is None:
        return "none"
    try:
        st = os.stat(str(path))
        return f"{st.st_mtime_ns}:{st.st_size}:{st.st_ino}"
    except OSError:
        return "missing"


def _verify_peer_same_uid(conn: socket.socket) -> bool:
    """Verify connecting Unix socket peer belongs to our exact UID (defense in depth over 0700 dir)."""
    my_uid = os.getuid()
    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            # macOS LOCAL_PEERCRED (level=0 SOL_LOCAL, opt=0x001) -> struct xucred { u_int cr_version; uid_t cr_uid; ... }
            raw = conn.getsockopt(0, 0x001, 76)
            if len(raw) >= 8:
                _ver, peer_uid = struct.unpack("II", raw[:8])
                return peer_uid == my_uid
        elif sys_name == "Linux" and hasattr(socket, "SO_PEERCRED"):
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if len(raw) >= 12:
                _pid, peer_uid, _gid = struct.unpack("iii", raw[:12])
                return peer_uid == my_uid
    except OSError:
        return False
    return True


def _resolve_run_dir_fast(repo: Path, run_id: str | None) -> Path:
    loop_dir = repo / ".agent-loop"
    if run_id:
        rd = loop_dir / run_id
        if not (rd / "manifest.json").exists():
            raise FileNotFoundError(f"Run not found: {rd}")
        return rd
    latest_f = loop_dir / "latest_run.txt"
    if latest_f.is_file():
        rid = latest_f.read_text(encoding="utf-8", errors="replace").strip()
        if rid and (loop_dir / rid / "manifest.json").exists():
            return loop_dir / rid
    raise FileNotFoundError(f"No active harness-loop run in {repo}")


def _load_events_fast(events_path: Path) -> list[dict[str, Any]]:
    if not events_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw in events_path.read_text(encoding="utf-8", errors="replace").split("\n"):
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


class LoopDaemon:
    """In-memory fingerprint-validated read-only query server + warm ACPPool host."""

    def __init__(self, sock_path: Path, *, idle_timeout: float = DEFAULT_IDLE_TIMEOUT) -> None:
        self.sock_path = sock_path
        self.pid_path = sock_path.parent / f"{sock_path.stem}.pid"
        self.idle_timeout = max(float(idle_timeout), 10.0)
        self.started_at = time.time()
        self.last_activity = time.monotonic()
        self.requests_served = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self._stop_event = threading.Event()
        self._cache_lock = threading.Lock()
        self._cache: dict[str, tuple[str, Any, bytes]] = {}  # key -> (fingerprint, payload, preencoded_line)
        self.acp_pool = acp_mod.ACPPool(idle_ttl_sec=180.0, max_workers=4)

    def _get_cached_bytes(self, key: str, fp: str, *, fresh: bool) -> bytes | None:
        if fresh:
            return None
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is not None and entry[0] == fp:
                self.cache_hits += 1
                return entry[2]
        return None

    def _get_cached(self, key: str, fp: str, *, fresh: bool) -> tuple[bool, Any]:
        if fresh:
            return False, None
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is not None and entry[0] == fp:
                self.cache_hits += 1
                return True, entry[1]
        return False, None

    def _put_cached(self, key: str, fp: str, val: Any) -> bytes:
        encoded = (json.dumps(val, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._cache_lock:
            if len(self._cache) > 256:
                self._cache.clear()
            self._cache[key] = (fp, val, encoded)
            self.cache_misses += 1
        return encoded

    def _handle_status(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any]:
        repo = Path(str(args.get("repo") or ".")).resolve()
        run_id = args.get("run_id") or None
        compact = bool(args.get("compact", False))
        since = perf.parse_since_cursor(args.get("since"))
        run_dir = _resolve_run_dir_fast(repo, run_id)
        m_path = run_dir / "manifest.json"
        e_path = run_dir / "events.jsonl"
        git_snap = perf.fast_git_snapshot(repo)
        fp = "|".join([
            _stat_sig(m_path),
            _stat_sig(e_path),
            str(git_snap.get("fingerprint") or ""),
            f"c={int(compact)}:s={since}",
        ])
        ck = f"status:{run_dir}:{compact}:{since}"
        hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
        if hit_b is not None:
            return hit_b

        manifest = json.loads(m_path.read_text(encoding="utf-8"))
        events = _load_events_fast(e_path)
        cur_head = str(git_snap.get("head_short") or "NO_GIT")
        if compact:
            out = perf.format_compact_status(manifest, events, cur_head=cur_head, since_cursor=since)
        else:
            out = {
                "run_id": manifest.get("run_id"),
                "slug": manifest.get("slug"),
                "complexity": manifest.get("complexity"),
                "phase": manifest.get("phase"),
                "verdict": manifest.get("verdict"),
                "delivery_generation": manifest.get("delivery_generation", 0),
                "signed_off_head_full": manifest.get("signed_off_head_full", ""),
                "round": manifest.get("round"),
                "max_rounds": manifest.get("max_rounds", 2),
                "terminal_reason": manifest.get("terminal_reason", ""),
                "base_commit": manifest.get("base_commit"),
                "current_head": cur_head,
                "tmux_session": manifest.get("tmux_session") or "",
                "roster": manifest.get("roster"),
                "failover": manifest.get("failover") or {},
                "sessions": manifest.get("sessions"),
                "jobs": manifest.get("jobs"),
                "agy_conversation_id": manifest.get("agy_conversation_id"),
                "cc_session_id": manifest.get("cc_session_id"),
                "dialogue_md": str(run_dir / "DIALOGUE.md"),
                "latest_md": str(repo / ".agent-loop" / "LATEST.md"),
                "event_count": len(events),
                "last_event": events[-1] if events else None,
                "exit_policy": ep_mod.ensure_exit_policy(manifest),
            }
        return self._put_cached(ck, fp, out)

    def _harnesses_fingerprint(self, repo_arg: str | None, *, trust_repo: bool, include_presets: bool) -> str:
        parts = [
            _stat_sig(hreg.get_user_config_path()),
            _stat_sig(hreg.get_synced_registry_path()),
            _stat_sig(hreg.get_probe_cache_path()),
            f"tr={int(trust_repo)}:pr={int(include_presets)}",
        ]
        if repo_arg:
            parts.append(_stat_sig(Path(repo_arg).resolve() / ".agent-loop" / "harnesses.json"))
        # Include live stat of every builtin executable path in PATH
        env_p = os.environ.get("PATH", "")
        parts.append(f"PATH={hash(env_p)}")
        for spec in hreg.BUILTIN_HARNESS_SPECS:
            bp = hreg.find_executable_for_spec(spec, env_path=env_p)
            parts.append(f"{spec.id}:{_stat_sig(Path(bp) if bp else None)}")
        return "|".join(parts)

    def _check_client_path(self, args: dict[str, Any]) -> dict[str, Any] | None:
        cpath = args.get("env_path")
        if isinstance(cpath, str) and cpath != "" and cpath != os.environ.get("PATH", ""):
            return {"ok": False, "fallback": True, "error": "env_path_mismatch"}
        return None

    def _handle_harnesses_list(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any]:
        mismatch = self._check_client_path(args)
        if mismatch is not None:
            return mismatch
        repo_arg = args.get("repo") or None
        trust_repo = bool(args.get("trust_repo", False))
        include_presets = not bool(args.get("builtin_only", False))
        installed_only = bool(args.get("installed_only", False))
        compact = bool(args.get("compact", False))
        fp = self._harnesses_fingerprint(repo_arg, trust_repo=trust_repo, include_presets=include_presets)
        ck = f"hlist:{repo_arg}:{trust_repo}:{include_presets}:{installed_only}:{compact}"
        hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
        if hit_b is not None:
            return hit_b
        rows = hreg.probe_harnesses(repo=repo_arg, trust_repo=trust_repo, include_presets=include_presets, fresh=fresh)
        if installed_only:
            rows = [r for r in rows if r.get("installed")]
        out = perf.format_compact_harnesses(rows) if compact else {"ok": True, "count": len(rows), "harnesses": rows}
        return self._put_cached(ck, fp, out)

    def _handle_doctor(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any]:
        mismatch = self._check_client_path(args)
        if mismatch is not None:
            return mismatch
        repo_arg = args.get("repo") or None
        trust_repo = bool(args.get("trust_repo", False))
        compact = bool(args.get("compact", False))
        fp = self._harnesses_fingerprint(repo_arg, trust_repo=trust_repo, include_presets=True)
        ck = f"doctor:{repo_arg}:{trust_repo}:{compact}"
        hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
        if hit_b is not None:
            return hit_b
        rows = hreg.probe_harnesses(repo=repo_arg, trust_repo=trust_repo, include_presets=True, fresh=fresh)
        installed = [r["id"] for r in rows if r.get("installed")]
        if compact:
            out = {
                "ok": True,
                "compact": True,
                "installed_harnesses": installed,
                "acp_harnesses": [r["id"] for r in rows if r.get("installed") and r.get("acp_supported")],
                "sandbox_exec": acp_mod.sandbox_exec_available(),
                "acpx": bool(hreg.detect_acpx_binary()),
            }
        else:
            binaries = {
                r["id"]: {
                    "installed": bool(r.get("installed")),
                    "path": r.get("path") or "",
                    "version": r.get("version") or "",
                    "acp_supported": bool(r.get("acp_supported")),
                    "readonly_tier": r.get("readonly_tier") or "",
                    "cached": bool(r.get("cached")),
                }
                for r in rows
                if r.get("origin") == "builtin"
            }
            out = {
                "ok": True,
                "python_version": sys.version.split()[0],
                "skill_root": str(SCRIPTS_DIR.parent),
                "installed_harnesses": installed,
                "harnesses_count": len(rows),
                "harnesses": rows,
                "binaries": binaries,
                "sandbox_exec": acp_mod.sandbox_exec_available(),
                "acpx_installed": bool(hreg.detect_acpx_binary()),
            }
        return self._put_cached(ck, fp, out)

    def _handle_view_events(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any]:
        repo = Path(str(args.get("repo") or ".")).resolve()
        run_id = args.get("run_id") or None
        since = perf.parse_since_cursor(args.get("since"))
        raw_last = args.get("last")
        last_n = 10 if (raw_last is None or raw_last == "") else max(int(raw_last), 0)
        run_dir = _resolve_run_dir_fast(repo, run_id)
        e_path = run_dir / "events.jsonl"
        fp = f"{_stat_sig(e_path)}:s={since}:l={last_n}"
        ck = f"view_ev:{run_dir}:{since}:{last_n}"
        hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
        if hit_b is not None:
            return hit_b
        events = _load_events_fast(e_path)
        out = perf.format_compact_events(events, since_cursor=since, limit=last_n)
        return self._put_cached(ck, fp, out)

    def _handle_dry_run(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        mismatch = self._check_client_path(args)
        if mismatch is not None:
            return mismatch
        repo = Path(str(args.get("repo") or ".")).resolve()
        workdir = Path(str(args.get("workdir") or repo)).resolve()
        if not workdir.exists():
            raise FileNotFoundError(f"Workdir not found: {workdir}")
        from_role = str(args.get("from_role") or "").strip().lower()
        if from_role and from_role != "user" and not hreg.is_valid_harness_id(from_role):
            raise ValueError(f"Invalid --from role: {from_role!r}")
        to_h = str(args.get("to") or "").strip().lower()
        prompt = str(args.get("prompt") or "")
        if not prompt.strip():
            raise ValueError("empty prompt")
        trust_repo = bool(args.get("trust_repo", False))
        # Verify an active run exists to match `loopctl.py consult --dry-run` preconditions!
        _resolve_run_dir_fast(repo, args.get("run_id") or None)
        spec = hreg.resolve_harness_spec(to_h, repo=repo, trust_repo=trust_repo)
        binary = hreg.find_executable_for_spec(spec) or (spec.executables[0] if spec.executables else to_h)
        if kind == "consult_dry_run":
            if to_h in ("agy", "claude", "codex") and str(args.get("transport") or "auto") in ("", "auto", "native_cli"):
                # Keep fast zero-import preview for trio too
                if to_h == "codex":
                    argv = [binary, "exec", "-C", str(workdir), "-s", "read-only", "--json", prompt]
                elif to_h == "claude":
                    argv = [binary, "-p", "--permission-mode", "plan", "--output-format", "stream-json", "--verbose", prompt]
                else:
                    argv = [binary, "--mode", "plan", "--sandbox", "--output-format", "stream-json"]
                    if prompt.startswith("-"):
                        argv.append(f"--print={prompt}")
                    else:
                        argv.extend(["-p", prompt])
                return {"ok": True, "dry_run": True, "to": to_h, "transport": "native_cli", "readonly_enforcement": "cli_enforced", "argv": argv}
            plan = hadapt.build_consult_invocation(
                spec,
                binary,
                workdir,
                prompt,
                model=str(args.get("model") or ""),
                session_id=str(args.get("session_id") or ""),
                reasoning_effort=str(args.get("reasoning_effort") or ""),
                transport=str(args.get("transport") or ""),
                allow_cooperative_readonly=bool(args.get("allow_cooperative_readonly", False)),
            )
            return {
                "ok": True,
                "dry_run": True,
                "to": spec.id,
                "transport": plan.transport,
                "readonly_enforcement": plan.readonly_enforcement,
                "argv": plan.argv,
            }
        plan = hadapt.build_delegate_invocation(
            spec,
            binary,
            workdir,
            prompt,
            model=str(args.get("model") or ""),
            session_id=str(args.get("session_id") or ""),
            reasoning_effort=str(args.get("reasoning_effort") or ""),
            sandbox=str(args.get("sandbox") or "workspace-write"),
            transport=str(args.get("transport") or ""),
        )
        return {"ok": True, "dry_run": True, "to": spec.id, "transport": plan.transport, "argv": plan.argv}

    def _handle_acp_pool_turn(self, args: dict[str, Any]) -> dict[str, Any]:
        repo = Path(str(args.get("repo") or ".")).resolve()
        workdir = Path(str(args.get("workdir") or repo)).resolve()
        h_id = str(args.get("harness") or "").strip().lower()
        sid = str(args.get("session_id") or "").strip()
        if not sid:
            raise ValueError("ACPPool requires an explicit non-empty --session-id (never shared for blind calls)")
        prompt = str(args.get("prompt") or "")
        trust_repo = bool(args.get("trust_repo", False))
        readonly = bool(args.get("readonly", True))
        allow_coop = bool(args.get("allow_cooperative_readonly", False))
        spec = hreg.resolve_harness_spec(h_id, repo=repo, trust_repo=trust_repo)
        if "acp" not in spec.transports:
            raise ValueError(f"Harness {h_id!r} does not support ACP pooling")
        if readonly and spec.readonly_tier == "cooperative_only" and not allow_coop:
            raise ValueError(f"Harness {h_id!r} is cooperative-only read-only; pass allow_cooperative_readonly=True")
        binary = hreg.find_executable_for_spec(spec)
        if not binary:
            raise FileNotFoundError(f"Binary not found for {h_id!r}")
        return self.acp_pool.run_pooled_turn(
            harness=spec.id,
            argv=[binary, *spec.acp_argv],
            workdir=workdir,
            session_id=sid,
            prompt_text=prompt,
            readonly=readonly,
            readonly_modes=spec.acp_readonly_modes,
            model=str(args.get("model") or ""),
            reasoning_effort=str(args.get("reasoning_effort") or ""),
            timeout=float(args.get("timeout") or 300.0),
            allow_cooperative_readonly=allow_coop,
        )

    def dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        self.last_activity = time.monotonic()
        self.requests_served += 1
        cmd = str(req.get("cmd") or "").strip()
        args = req.get("args") if isinstance(req.get("args"), dict) else {}
        fresh = bool(req.get("fresh") or args.get("fresh") or args.get("no_cache"))

        if cmd == "ping":
            return {
                "ok": True,
                "pid": os.getpid(),
                "socket": str(self.sock_path),
                "uptime_sec": round(time.time() - self.started_at, 2),
                "requests_served": self.requests_served,
                "cache_hits": self.cache_hits,
                "cache_misses": self.cache_misses,
                "acp_pool": self.acp_pool.status(),
            }
        if cmd == "shutdown":
            self._stop_event.set()
            return {"ok": True, "stopping": True, "pid": os.getpid()}
        if cmd == "status":
            return self._handle_status(args, fresh=fresh)
        if cmd == "harnesses_list" or cmd == "harnesses_probe":
            return self._handle_harnesses_list(args, fresh=fresh)
        if cmd == "doctor":
            return self._handle_doctor(args, fresh=fresh)
        if cmd == "view_events":
            return self._handle_view_events(args, fresh=fresh)
        if cmd in ("consult_dry_run", "delegate_dry_run"):
            return self._handle_dry_run(cmd, args)
        if cmd == "acp_pool_turn":
            return self._handle_acp_pool_turn(args)
        if cmd == "acp_pool_status":
            return {"ok": True, "acp_pool": self.acp_pool.status()}
        return {"ok": False, "fallback": True, "error": f"unsupported_daemon_cmd:{cmd}"}

    def _finish_client_request(self, conn: socket.socket, req: dict[str, Any]) -> None:
        try:
            try:
                resp = self.dispatch(req)
            except Exception as exc:
                resp = {"ok": False, "error": str(exc)}
            if isinstance(resp, bytes):
                payload = resp
            else:
                payload = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            conn.sendall(payload)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve_client(self, conn: socket.socket) -> None:
        handed_off = False
        try:
            conn.settimeout(5.0)
            if not _verify_peer_same_uid(conn):
                conn.sendall(b'{"ok":false,"error":"uid_mismatch"}\n')
                return
            buf = bytearray()
            while len(buf) < MAX_REQ_BYTES:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
            raw_line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
            if not raw_line:
                return
            try:
                req = json.loads(raw_line)
                if not isinstance(req, dict):
                    raise ValueError("request must be JSON object")
            except Exception as exc:
                payload = (json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                conn.sendall(payload)
                return
            # Offload potentially long-running pooled ACP turns to a background thread so fast
            # read-only queries (`status`, `doctor`, `ping`, `shutdown`) stay sub-millisecond!
            if str(req.get("cmd") or "").strip() == "acp_pool_turn":
                conn.settimeout(None)
                t = threading.Thread(target=self._finish_client_request, args=(conn, req), daemon=True)
                t.start()
                handed_off = True
                return
            self._finish_client_request(conn, req)
            handed_off = True
        except OSError:
            pass
        finally:
            if not handed_off:
                try:
                    conn.close()
                except OSError:
                    pass

    def serve_forever(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(str(self.sock_path.parent), 0o700)
        except OSError:
            pass
        if self.sock_path.exists():
            try:
                os.unlink(str(self.sock_path))
            except OSError:
                pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        os.chmod(str(self.sock_path), 0o600)
        srv.listen(32)
        srv.settimeout(0.5)

        self.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        try:
            os.chmod(str(self.pid_path), 0o600)
        except OSError:
            pass

        def _on_term(_signum: int, _frame: Any) -> None:
            self._stop_event.set()

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _on_term)
            signal.signal(signal.SIGINT, _on_term)

        try:
            while not self._stop_event.is_set():
                if time.monotonic() - self.last_activity >= self.idle_timeout:
                    break
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    self.acp_pool.reap_expired()
                    continue
                except OSError:
                    break
                # Handle fast read-only queries inline for sub-millisecond latency (no thread spawn overhead!),
                # and offload long-running `acp_pool_turn` if needed inside _serve_client.
                self._serve_client(conn)
        finally:
            self.acp_pool.close_all()
            try:
                srv.close()
            except OSError:
                pass
            for p in (self.sock_path, self.pid_path):
                try:
                    if p.exists():
                        os.unlink(str(p))
                except OSError:
                    pass


def query_daemon(
    cmd: str,
    args: dict[str, Any] | None = None,
    *,
    fresh: bool = False,
    sock_path: Path | None = None,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Send one JSON request to `loopd` over Unix domain socket; returns None if daemon unavailable."""
    sp = sock_path or get_daemon_socket_path()
    if not sp.exists():
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sp))
        req = {"cmd": cmd, "args": args or {}, "fresh": bool(fresh)}
        s.sendall((json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass


def start_daemon_background(*, idle_timeout: float = DEFAULT_IDLE_TIMEOUT, sock_path: Path | None = None) -> dict[str, Any]:
    sp = sock_path or get_daemon_socket_path()
    existing = query_daemon("ping", sock_path=sp, timeout=0.5)
    if existing and existing.get("ok"):
        return {"ok": True, "already_running": True, **existing}
    env = dict(os.environ)
    env[DAEMON_SOCK_ENV] = str(sp)
    cmd = [sys.executable, str(Path(__file__).resolve()), "serve", "--socket", str(sp), "--idle-timeout", str(idle_timeout)]
    if hasattr(os, "posix_spawn"):
        # Detach without keeping a Python Popen object alive (zero ResourceWarning + faster launch).
        devnull_fd = os.open(os.devnull, os.O_RDWR)
        try:
            file_actions = [
                (os.POSIX_SPAWN_DUP2, devnull_fd, 0),
                (os.POSIX_SPAWN_DUP2, devnull_fd, 1),
                (os.POSIX_SPAWN_DUP2, devnull_fd, 2),
                (os.POSIX_SPAWN_CLOSE, devnull_fd),
            ]
            os.posix_spawn(cmd[0], cmd, env, file_actions=file_actions, setsid=True)
        finally:
            os.close(devnull_fd)
    else:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        proc.returncode = 0  # detached daemon; avoid GC ResourceWarning
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        info = query_daemon("ping", sock_path=sp, timeout=0.3)
        if info and info.get("ok"):
            return {"ok": True, "started": True, **info}
        time.sleep(0.03)
    return {"ok": False, "error": f"loopd failed to become ready at {sp}"}


def stop_daemon(*, sock_path: Path | None = None) -> dict[str, Any]:
    sp = sock_path or get_daemon_socket_path()
    resp = query_daemon("shutdown", sock_path=sp, timeout=1.0)
    if resp and resp.get("ok"):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and sp.exists():
            time.sleep(0.02)
        return {"ok": True, "stopped": True, "pid": resp.get("pid")}
    pid_p = sp.parent / f"{sp.stem}.pid"
    if pid_p.exists():
        try:
            pid = int(pid_p.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            return {"ok": True, "stopped": True, "pid": pid}
        except (OSError, ValueError):
            pass
    return {"ok": True, "stopped": False, "detail": "not_running"}


def daemon_status(*, sock_path: Path | None = None) -> dict[str, Any]:
    sp = sock_path or get_daemon_socket_path()
    info = query_daemon("ping", sock_path=sp, timeout=0.5)
    if info and info.get("ok"):
        return {"ok": True, "running": True, **info}
    return {"ok": True, "running": False, "socket": str(sp)}


def main() -> int:
    parser = argparse.ArgumentParser(description="harness-loop read-only query daemon (`loopd`)")
    sub = parser.add_subparsers(dest="action", required=True)
    p_srv = sub.add_parser("serve", help="Run daemon in foreground")
    p_srv.add_argument("--socket", default="")
    p_srv.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT)
    p_st = sub.add_parser("start", help="Start daemon in background")
    p_st.add_argument("--socket", default="")
    p_st.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT)
    p_sp = sub.add_parser("stop", help="Stop running daemon")
    p_sp.add_argument("--socket", default="")
    p_stat = sub.add_parser("status", help="Show daemon status")
    p_stat.add_argument("--socket", default="")
    args = parser.parse_args()

    sp = Path(args.socket).expanduser().resolve() if args.socket else get_daemon_socket_path()
    if args.action == "serve":
        LoopDaemon(sp, idle_timeout=args.idle_timeout).serve_forever()
        return 0
    if args.action == "start":
        res = start_daemon_background(idle_timeout=args.idle_timeout, sock_path=sp)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.action == "stop":
        res = stop_daemon(sock_path=sp)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    res = daemon_status(sock_path=sp)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
