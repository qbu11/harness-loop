#!/usr/bin/env python3
"""Stateless fingerprint-validated read-only query daemon (`loopd`) + opt-in warm ACPPool.

Serves hot read-only CLI queries over a user-private 0700 Unix domain socket in ~1-3ms
(when paired with `scripts/bin/loopctl-fast` C thin client), achieving genuine >100x
orchestrator speedup with ZERO staleness and strict security invariants:
- Transactional parity: reads `manifest.json` & `events.jsonl` (incl. WAL committed events)
  under the exact same shared `_manifest_lock(readonly=True)` as `loopctl.py`.
- Fail-closed peer UID verification (macOS `LOCAL_PEERCRED` / Linux `SO_PEERCRED`),
  plus per-instance 0600 auth token for control/pool RPCs (`shutdown`, `acp_pool_turn`).
- Strictly read-only & zero trust elevation: NEVER executes writable turns or `--trust-repo`
  configs over the daemon socket.
- Owned endpoints: exclusive `<sock>.lock` prevents concurrent bind races; symlink-safe
  `O_NOFOLLOW` atomic PID/token writes; inode-verified socket cleanup; verified PID stop.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hmac
import json
import os
import platform
import secrets
import signal
import socket
import stat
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
_PRIVILEGED_CMDS = frozenset({"shutdown", "acp_pool_turn"})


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


def get_daemon_pid_path(sock_path: Path | None = None) -> Path:
    sock = sock_path or get_daemon_socket_path()
    return sock.parent / f"{sock.stem}.pid"


def get_daemon_token_path(sock_path: Path | None = None) -> Path:
    sock = sock_path or get_daemon_socket_path()
    return sock.parent / f"{sock.stem}.token"


def get_daemon_lock_path(sock_path: Path | None = None) -> Path:
    sock = sock_path or get_daemon_socket_path()
    return sock.parent / f"{sock.stem}.lock"


def _stat_sig(path: Path | None) -> str:
    if path is None:
        return "none"
    try:
        st = os.stat(str(path))
        return f"{st.st_mtime_ns}:{st.st_size}:{st.st_ino}"
    except OSError:
        return "missing"


def _atomic_write_private_text(path: Path, text: str) -> None:
    """Atomically write 0600 file using O_CREAT|O_EXCL|O_NOFOLLOW (never follows symlinks)."""
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        try:
            _write_all_fd(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            if os.path.lexists(str(tmp)):
                os.unlink(str(tmp))
        except OSError:
            pass
        raise


_PID_MAGIC_PREFIX = "# harness-loop-loopd-pid:"
_TOKEN_MAGIC_PREFIX = "# harness-loop-loopd-token:"
_LOCK_MAGIC_PREFIX = "# harness-loop-loopd-lock:"


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    sent = 0
    while sent < len(data):
        n = os.write(fd, view[sent:])
        if n <= 0:
            raise OSError("short write to private loopd sidecar")
        sent += n


def _write_owned_sidecar_exclusively(
    path: Path,
    text: str,
    magic_prefix: str,
    sock_real: str,
    *,
    require_ownership: bool,
) -> tuple[int, int]:
    """Create or update a 0600 sidecar WITHOUT TOCTOU races or overwriting unrelated files.

    1. Attempts atomic `O_CREAT|O_EXCL|O_NOFOLLOW` creation (zero race window if file does not exist).
    2. If file already exists, opens that exact inode with `O_RDWR|O_NOFOLLOW`, verifies `S_ISREG` + UID +
       magic ownership header on the open file descriptor itself, and rewrites that verified inode in place.
    """
    payload = text.encode("utf-8")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
    except FileExistsError:
        fd = os.open(str(path), os.O_RDWR | nofollow)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise RuntimeError(f"Refusing to overwrite symlinked or unowned sidecar: {path}")
            head = os.read(fd, 4096).decode("utf-8", errors="replace")
            first_line = head.splitlines()[0].rstrip("\r") if head.splitlines() else ""
            if require_ownership and first_line != f"{magic_prefix}{sock_real}":
                raise RuntimeError(
                    f"Refusing to overwrite unrelated pre-existing file {path} (missing loopd ownership header)"
                )
            os.fchmod(fd, 0o600)
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            _write_all_fd(fd, payload)
            return int(st.st_dev), int(st.st_ino)
        finally:
            os.close(fd)
    else:
        st_new = os.fstat(fd)
        try:
            os.fchmod(fd, 0o600)
            _write_all_fd(fd, payload)
            return int(st_new.st_dev), int(st_new.st_ino)
        except BaseException:
            # Never leave a half-written newly created sidecar behind on ENOSPC/error!
            try:
                st_cur = os.lstat(str(path))
                if (int(st_cur.st_dev), int(st_cur.st_ino)) == (int(st_new.st_dev), int(st_new.st_ino)):
                    os.unlink(str(path))
            except OSError:
                pass
            raise
        finally:
            os.close(fd)


def _read_owned_token(sock_path: Path) -> str:
    tp = get_daemon_token_path(sock_path)
    try:
        st = os.lstat(str(tp))
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return ""
        lines = [l.strip() for l in tp.read_text(encoding="utf-8").splitlines() if l.strip()]
        if not lines:
            return ""
        if lines[0].startswith(_TOKEN_MAGIC_PREFIX):
            return lines[1] if len(lines) >= 2 else ""
        return lines[0]
    except (OSError, UnicodeDecodeError):
        return ""


def _read_owned_pid(pid_path: Path) -> int | None:
    try:
        st = os.lstat(str(pid_path))
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        lines = [l.strip() for l in pid_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        if not lines:
            return None
        raw_pid = lines[1] if (lines[0].startswith(_PID_MAGIC_PREFIX) and len(lines) >= 2) else lines[0]
        return int(raw_pid)
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _sidecar_is_owned_by_loopd(path: Path, expected_magic_prefix: str, sock_real: str) -> bool:
    try:
        st = os.lstat(str(path))
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return False
        lines = path.read_text(encoding="utf-8").splitlines()
        first_line = lines[0].rstrip("\r") if lines else ""
        return first_line == f"{expected_magic_prefix}{sock_real}"
    except (OSError, IndexError, UnicodeDecodeError):
        return False


def _verify_socket_endpoint_owned(sock_path: Path) -> bool:
    """Ensure `sock_path` is an actual Unix socket owned by our UID (never a symlink or foreign file)."""
    try:
        st = os.lstat(str(sock_path))
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid()


def _verify_peer_same_uid(conn: socket.socket) -> bool:
    """Fail-closed peer UID verification (macOS LOCAL_PEERCRED / Linux SO_PEERCRED)."""
    my_uid = os.getuid()
    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            raw = conn.getsockopt(0, 0x001, 76)
            if len(raw) >= 8:
                _ver, peer_uid = struct.unpack("II", raw[:8])
                return peer_uid == my_uid
            return False
        if sys_name == "Linux" and hasattr(socket, "SO_PEERCRED"):
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if len(raw) >= 12:
                _pid, peer_uid, _gid = struct.unpack("iii", raw[:12])
                return peer_uid == my_uid
            return False
    except OSError:
        return False
    # Fail closed on unsupported platforms where peer UID cannot be proven!
    return False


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


class LoopDaemon:
    """In-memory fingerprint-validated read-only query server + authenticated read-only ACPPool host."""

    def __init__(self, sock_path: Path, *, idle_timeout: float = DEFAULT_IDLE_TIMEOUT) -> None:
        self.sock_path = sock_path
        self.pid_path = get_daemon_pid_path(sock_path)
        self.token_path = get_daemon_token_path(sock_path)
        self.lock_path = get_daemon_lock_path(sock_path)
        self.auth_token = secrets.token_hex(32)
        self.idle_timeout = max(float(idle_timeout), 10.0)
        self.started_at = time.time()
        self.last_activity = time.monotonic()
        self.requests_served = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self._stop_event = threading.Event()
        self._cache_lock = threading.Lock()
        self._cache: dict[str, tuple[str, Any, bytes]] = {}
        self._turn_lock = threading.Lock()
        self._active_turns = 0
        self._bound_sock_id: tuple[int, int] | None = None
        self._wrote_pid_id: tuple[int, int] | None = None
        self._wrote_token_id: tuple[int, int] | None = None
        self._lc_mod: Any = None
        self.acp_pool = acp_mod.ACPPool(idle_ttl_sec=180.0, max_workers=4)

    def _lc(self) -> Any:
        """Lazily import `loopctl` once per daemon process for transactional & schema single-source-of-truth."""
        if self._lc_mod is None:
            import loopctl as lc  # noqa: E402
            self._lc_mod = lc
        return self._lc_mod

    def _get_cached_bytes(self, key: str, fp: str, *, fresh: bool) -> bytes | None:
        if fresh:
            return None
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is not None and entry[0] == fp:
                self.cache_hits += 1
                return entry[2]
        return None

    def _put_cached(self, key: str, fp: str, val: Any) -> bytes:
        encoded = (json.dumps(val, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._cache_lock:
            if len(self._cache) > 256:
                self._cache.clear()
            self._cache[key] = (fp, val, encoded)
            self.cache_misses += 1
        return encoded

    def _check_client_path(self, args: dict[str, Any]) -> dict[str, Any] | None:
        cpath = args.get("env_path")
        if isinstance(cpath, str) and cpath != "" and cpath != os.environ.get("PATH", ""):
            return {"ok": False, "fallback": True, "error": "env_path_mismatch"}
        return None

    def _handle_status(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any] | bytes:
        lc = self._lc()
        raw_repo = str(args.get("repo") or "").strip()
        if not raw_repo or not os.path.isabs(raw_repo):
            return {"ok": False, "fallback": True, "error": "repo_must_be_absolute"}
        repo = Path(raw_repo).resolve()
        run_id = args.get("run_id") or None
        raw_since = str(args.get("since") or "").strip()
        # Match `loopctl.py cmd_status`: passing `--since` automatically selects compact delta format!
        compact = bool(args.get("compact", False)) or bool(raw_since)
        since = perf.parse_since_cursor(raw_since)
        run_dir = _resolve_run_dir_fast(repo, run_id)
        m_path = run_dir / "manifest.json"
        e_path = run_dir / "events.jsonl"
        git_snap = perf.fast_git_snapshot(repo)
        if not git_snap.get("ok"):
            return {"ok": False, "fallback": True, "error": "git_snapshot_fallback"}
        cur_head = str(git_snap.get("head_short") or "NO_GIT")

        # Transactional parity: read stat fingerprints AND data under shared `_manifest_lock(readonly=True)`
        # so daemon NEVER observes uncommitted `SIGNING_OFF` or misses WAL `pending_committed_events`!
        ck = f"status:{run_dir}:{compact}:{since}"
        with lc._manifest_lock(run_dir, readonly=True):
            fp = "|".join([
                _stat_sig(m_path),
                _stat_sig(e_path),
                str(git_snap.get("fingerprint") or ""),
                f"c={int(compact)}:s={since}",
            ])
            hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
            if hit_b is not None:
                return hit_b
            manifest = lc.load_manifest(run_dir)
            events = lc.load_events(run_dir)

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
                "max_rounds": manifest.get("max_rounds", lc.DEFAULT_MAX_ROUNDS),
                "terminal_reason": manifest.get("terminal_reason", ""),
                "base_commit": manifest.get("base_commit"),
                "current_head": cur_head,
                "tmux_session": lc.default_tmux_session_name(manifest, repo),
                "roster": manifest.get("roster"),
                "failover": manifest.get("failover") or {},
                "sessions": manifest.get("sessions"),
                "jobs": manifest.get("jobs"),
                "agy_conversation_id": manifest.get("agy_conversation_id"),
                "cc_session_id": manifest.get("cc_session_id"),
                "cc_commands": lc.format_cc_commands(manifest),
                "harness_commands": lc.format_all_harness_commands(manifest),
                "dialogue_md": str(run_dir / lc.DIALOGUE_FILE),
                "latest_md": str(repo / lc.LOOP_DIR_NAME / lc.LATEST_MD_FILE),
                "event_count": len(events),
                "last_event": events[-1] if events else None,
                "exit_policy": ep_mod.ensure_exit_policy(manifest),
            }
        # Never cache transient mid-signoff states
        if str(manifest.get("phase") or "") == "SIGNING_OFF":
            return out
        return self._put_cached(ck, fp, out)

    def _harnesses_fingerprint(self, repo_arg: str | None, *, include_presets: bool) -> str:
        parts = [
            _stat_sig(hreg.get_user_config_path()),
            _stat_sig(hreg.get_synced_registry_path()),
            _stat_sig(hreg.get_probe_cache_path()),
            f"pr={int(include_presets)}",
        ]
        if repo_arg:
            parts.append(_stat_sig(Path(repo_arg).resolve() / ".agent-loop" / "harnesses.json"))
        env_p = os.environ.get("PATH", "")
        parts.append(f"PATH={hash(env_p)}")
        # Fingerprint ALL loaded specs (builtin + user + presets + untrusted repo entries), NEVER inheriting env trust!
        reg = hreg.load_harness_registry(
            repo=repo_arg, trust_repo=False, allow_env_trust=False, include_presets=include_presets
        )
        for spec in reg.values():
            cands = hreg.find_all_executables_for_spec(spec, env_path=env_p)
            cand_sigs = ",".join(_stat_sig(Path(c)) for c in cands[:3])
            parts.append(f"{spec.id}:{int(spec.trusted)}:{cand_sigs}")
        return "|".join(parts)

    def _handle_harnesses_list(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any] | bytes:
        mismatch = self._check_client_path(args)
        if mismatch is not None:
            return mismatch
        if bool(args.get("trust_repo", False)):
            # Trust elevation MUST execute directly in the caller's CLI process, never via daemon!
            return {"ok": False, "fallback": True, "error": "trust_repo_must_run_in_cli"}
        repo_arg = args.get("repo") or None
        include_presets = not bool(args.get("builtin_only", False))
        installed_only = bool(args.get("installed_only", False))
        compact = bool(args.get("compact", False))
        fp = self._harnesses_fingerprint(repo_arg, include_presets=include_presets)
        ck = f"hlist:{repo_arg}:{include_presets}:{installed_only}:{compact}"
        hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
        if hit_b is not None:
            return hit_b
        rows = hreg.probe_harnesses(
            repo=repo_arg, trust_repo=False, allow_env_trust=False, include_presets=include_presets, fresh=fresh
        )
        if installed_only:
            rows = [r for r in rows if r.get("installed")]
        out = perf.format_compact_harnesses(rows) if compact else {"ok": True, "count": len(rows), "harnesses": rows}
        return self._put_cached(ck, fp, out)

    def _handle_doctor(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any] | bytes:
        mismatch = self._check_client_path(args)
        if mismatch is not None:
            return mismatch
        if bool(args.get("trust_repo", False)):
            return {"ok": False, "fallback": True, "error": "trust_repo_must_run_in_cli"}
        repo_arg = args.get("repo") or None
        compact = bool(args.get("compact", False))
        # Only compact doctor runs through daemon fast-path; full doctor has skill mounts/brain checks matching CLI
        if not compact:
            return {"ok": False, "fallback": True, "error": "doctor_full_uses_cli"}
        fp = self._harnesses_fingerprint(repo_arg, include_presets=True)
        ck = f"doctor:{repo_arg}:compact"
        hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
        if hit_b is not None:
            return hit_b
        rows = hreg.probe_harnesses(
            repo=repo_arg, trust_repo=False, allow_env_trust=False, include_presets=True, fresh=fresh
        )
        installed = [r["id"] for r in rows if r.get("installed")]
        out = {
            "ok": True,
            "compact": True,
            "installed_harnesses": installed,
            "acp_harnesses": [r["id"] for r in rows if r.get("installed") and r.get("acp_supported")],
            "sandbox_exec": acp_mod.sandbox_exec_available(),
            "acpx": bool(hreg.detect_acpx_binary()),
        }
        return self._put_cached(ck, fp, out)

    def _handle_view_events(self, args: dict[str, Any], *, fresh: bool) -> dict[str, Any] | bytes:
        lc = self._lc()
        raw_repo = str(args.get("repo") or "").strip()
        if not raw_repo or not os.path.isabs(raw_repo):
            return {"ok": False, "fallback": True, "error": "repo_must_be_absolute"}
        repo = Path(raw_repo).resolve()
        run_id = args.get("run_id") or None
        raw_since = str(args.get("since") or "").strip()
        since = perf.parse_since_cursor(raw_since)
        raw_last = args.get("last")
        last_n = 10 if (raw_last is None or raw_last == "") else max(int(raw_last), 0)
        run_dir = _resolve_run_dir_fast(repo, run_id)
        m_path = run_dir / "manifest.json"
        e_path = run_dir / "events.jsonl"
        ck = f"view_ev:{run_dir}:{raw_since}:{last_n}"
        with lc._manifest_lock(run_dir, readonly=True):
            fp = f"{_stat_sig(m_path)}|{_stat_sig(e_path)}:s={raw_since}:l={last_n}"
            hit_b = self._get_cached_bytes(ck, fp, fresh=fresh)
            if hit_b is not None:
                return hit_b
            events = lc.load_events(run_dir)
        out = perf.format_compact_events(
            events, since_cursor=since, limit=last_n, forward_paginate=bool(raw_since)
        )
        return self._put_cached(ck, fp, out)

    def _handle_dry_run(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        mismatch = self._check_client_path(args)
        if mismatch is not None:
            return mismatch
        if bool(args.get("trust_repo", False)):
            return {"ok": False, "fallback": True, "error": "trust_repo_must_run_in_cli"}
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
        _resolve_run_dir_fast(repo, args.get("run_id") or None)
        spec = hreg.resolve_harness_spec(to_h, repo=repo, trust_repo=False, allow_env_trust=False)
        if not spec.trusted:
            raise PermissionError(f"Untrusted repo harness {to_h!r}")
        # Identity-verified executable resolution (NEVER launches mismatched aliases like `agent`->`grok` as `cursor`)!
        binary = hreg.resolve_verified_executable(spec) or (spec.executables[0] if spec.executables else to_h)
        extra_deny = [repo] if os.path.realpath(str(repo)) != os.path.realpath(str(workdir)) else None
        if kind == "consult_dry_run":
            if to_h in ("agy", "claude", "codex") and str(args.get("transport") or "auto") in ("", "auto", "native_cli"):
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
                extra_deny_write_paths=extra_deny,
            )
            return {
                "ok": True,
                "dry_run": True,
                "to": spec.id,
                "transport": plan.transport,
                "readonly_enforcement": plan.readonly_enforcement,
                "argv": plan.argv,
            }
        return {"ok": False, "fallback": True, "error": "delegate_dry_run_uses_cli"}

    def _handle_acp_pool_turn(self, args: dict[str, Any]) -> dict[str, Any]:
        # Hard security invariant: daemon ACPPool is STRICTLY read-only and NEVER executes repo-defined harnesses!
        if args.get("readonly") is False:
            raise PermissionError("loopd ACPPool strictly forbids writable (readonly=False) execution")
        if bool(args.get("trust_repo", False)):
            raise PermissionError("loopd ACPPool strictly forbids trust_repo execution")
        repo = Path(str(args.get("repo") or ".")).resolve()
        workdir = Path(str(args.get("workdir") or repo)).resolve()
        h_id = str(args.get("harness") or "").strip().lower()
        sid = str(args.get("session_id") or "").strip()
        if not sid:
            raise ValueError("ACPPool requires an explicit non-empty --session-id (never shared for blind calls)")
        prompt = str(args.get("prompt") or "")
        allow_coop = bool(args.get("allow_cooperative_readonly", False))
        spec = hreg.resolve_harness_spec(h_id, repo=None, trust_repo=False, allow_env_trust=False)
        if not spec.trusted or spec.origin == "repo_config":
            raise PermissionError(f"Refusing untrusted/repo-defined harness {h_id!r} in loopd ACPPool")
        if "acp" not in spec.transports:
            raise ValueError(f"Harness {h_id!r} does not support ACP pooling")
        if spec.readonly_tier == "cooperative_only" and not allow_coop:
            raise ValueError(f"Harness {h_id!r} is cooperative-only read-only; pass allow_cooperative_readonly=True")
        binary = hreg.resolve_verified_executable(spec)
        if not binary:
            raise FileNotFoundError(f"Verified executable not found for {h_id!r}")
        extra_deny = [repo] if os.path.realpath(str(repo)) != os.path.realpath(str(workdir)) else None
        return self.acp_pool.run_pooled_turn(
            harness=spec.id,
            argv=[binary, *spec.acp_argv],
            workdir=workdir,
            session_id=sid,
            prompt_text=prompt,
            readonly=True,
            readonly_modes=spec.acp_readonly_modes,
            model=str(args.get("model") or ""),
            reasoning_effort=str(args.get("reasoning_effort") or ""),
            timeout=float(args.get("timeout") or 300.0),
            allow_cooperative_readonly=allow_coop,
            extra_deny_write_paths=extra_deny,
        )

    def dispatch(self, req: dict[str, Any]) -> dict[str, Any] | bytes:
        self.last_activity = time.monotonic()
        self.requests_served += 1
        cmd = str(req.get("cmd") or "").strip()
        args = req.get("args") if isinstance(req.get("args"), dict) else {}
        fresh = bool(req.get("fresh") or args.get("fresh") or args.get("no_cache"))

        # Privileged control/process-spawning RPCs require per-daemon 0600 auth token!
        if cmd in _PRIVILEGED_CMDS:
            tok = str(req.get("token") or "")
            if not tok or not hmac.compare_digest(tok, self.auth_token):
                return {"ok": False, "error": "auth_token_required"}

        if cmd == "ping":
            return {
                "ok": True,
                "running": True,
                "pid": os.getpid(),
                "socket": str(self.sock_path),
                "uptime_sec": round(time.time() - self.started_at, 2),
                "requests_served": self.requests_served,
                "cache_hits": self.cache_hits,
                "cache_misses": self.cache_misses,
                "active_turns": self._active_turns,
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
        if cmd == "consult_dry_run":
            return self._handle_dry_run(cmd, args)
        if cmd == "acp_pool_turn":
            return self._handle_acp_pool_turn(args)
        if cmd == "acp_pool_status":
            return {"ok": True, "acp_pool": self.acp_pool.status()}
        return {"ok": False, "fallback": True, "error": f"unsupported_daemon_cmd:{cmd}"}

    def _finish_client_request(self, conn: socket.socket, req: dict[str, Any], *, is_turn: bool = False) -> None:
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
            if is_turn:
                with self._turn_lock:
                    self._active_turns = max(self._active_turns - 1, 0)
                self.last_activity = time.monotonic()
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
            if str(req.get("cmd") or "").strip() == "acp_pool_turn":
                with self._turn_lock:
                    if self._stop_event.is_set():
                        conn.sendall(b'{"ok":false,"error":"daemon_stopping"}\n')
                        return
                    self._active_turns += 1
                conn.settimeout(None)
                t = threading.Thread(target=self._finish_client_request, args=(conn, req), kwargs={"is_turn": True}, daemon=True)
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

    def _register_active_socket_endpoint(self, add: bool) -> None:
        """Record/remove exact JSONL `{sock, token, pid, lock}` in canonical 0600 registry."""
        canon_dir = get_daemon_dir()
        parent_real = os.path.realpath(str(self.sock_path.parent))
        if parent_real == os.path.realpath(str(canon_dir)):
            return
        sock_real = os.path.join(parent_real, self.sock_path.name)
        tok_real = os.path.join(parent_real, self.token_path.name)
        pid_real = os.path.join(parent_real, self.pid_path.name)
        lock_real = os.path.join(parent_real, self.lock_path.name)
        reg_file = canon_dir / "active_sockets.txt"
        reg_lock = canon_dir / ".active_sockets.lock"
        entry = json.dumps(
            {"sock": sock_real, "token": tok_real, "pid": pid_real, "lock": lock_real},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        lock_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            lfd = os.open(str(reg_lock), lock_flags, 0o600)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX)
                existing: list[str] = []
                if reg_file.is_file() and not os.path.islink(str(reg_file)):
                    for raw_line in reg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        line = raw_line.rstrip("\r\n")
                        if not line:
                            continue
                        parsed = acp_mod._parse_active_socket_line(line)
                        if parsed is not None and os.path.realpath(str(parsed[0])) == sock_real:
                            continue
                        existing.append(line)
                if add:
                    existing.append(entry)
                _atomic_write_private_text(reg_file, ("\n".join(existing) + "\n") if existing else "")
            finally:
                try:
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                finally:
                    os.close(lfd)
        except OSError:
            if add:
                raise

    def serve_forever(self) -> None:
        # Defense in depth: daemon process NEVER inherits repo trust elevation from environment!
        os.environ.pop(hreg.TRUST_REPO_ENV, None)
        parent = self.sock_path.parent
        existed_before = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        canon_dir = get_daemon_dir()
        canon_dir_real = os.path.realpath(str(canon_dir))
        parent_real = os.path.realpath(str(parent))
        in_canon_dir = parent_real == canon_dir_real
        if (not existed_before) or in_canon_dir:
            try:
                os.chmod(str(parent), 0o700)
            except OSError:
                pass

        sock_real_expected = os.path.join(parent_real, self.sock_path.name)
        default_canon_sock_real = os.path.join(canon_dir_real, "loopd.sock")
        # Require loopd ownership headers for EVERY non-default socket path (even custom names inside canon_dir!)
        require_ownership = sock_real_expected != default_canon_sock_real

        # Step 1: Acquire exclusive non-blocking endpoint lock FIRST before verifying/touching any sidecars!
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        created_lock = False
        try:
            lock_fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
            created_lock = True
        except FileExistsError:
            lock_fd = os.open(str(self.lock_path), os.O_RDWR | nofollow)
        st_lk = None
        lock_acquired = False
        adopted_empty_lock = False
        try:
            st_lk = os.fstat(lock_fd)
            if not stat.S_ISREG(st_lk.st_mode) or st_lk.st_uid != os.getuid():
                raise RuntimeError(f"Refusing to use symlinked or unowned lock file: {self.lock_path}")
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError(f"Another loopd instance already owns {self.sock_path}") from exc
            lock_acquired = True
            if require_ownership:
                if created_lock:
                    os.fchmod(lock_fd, 0o600)
                    os.lseek(lock_fd, 0, os.SEEK_SET)
                    _write_all_fd(lock_fd, f"{_LOCK_MAGIC_PREFIX}{sock_real_expected}\n".encode("utf-8"))
                else:
                    lock_head = os.read(lock_fd, 4096).decode("utf-8", errors="replace")
                    if lock_head:
                        first_lk = lock_head.splitlines()[0].rstrip("\r")
                        if first_lk != f"{_LOCK_MAGIC_PREFIX}{sock_real_expected}":
                            raise RuntimeError(
                                f"Refusing to use unrelated pre-existing lock file {self.lock_path} (missing loopd ownership header)"
                            )
                    else:
                        # Adopt empty 0-byte stale `.lock` from an earlier daemon version without risking user data loss.
                        adopted_empty_lock = True
                        os.fchmod(lock_fd, 0o600)
                        os.lseek(lock_fd, 0, os.SEEK_SET)
                        _write_all_fd(lock_fd, f"{_LOCK_MAGIC_PREFIX}{sock_real_expected}\n".encode("utf-8"))
        except BaseException:
            if adopted_empty_lock:
                try:
                    os.ftruncate(lock_fd, 0)
                except OSError:
                    pass
            if created_lock and lock_acquired and st_lk is not None and os.path.lexists(str(self.lock_path)):
                try:
                    st_lk_err = os.lstat(str(self.lock_path))
                    if (int(st_lk_err.st_dev), int(st_lk_err.st_ino)) == (int(st_lk.st_dev), int(st_lk.st_ino)):
                        os.unlink(str(self.lock_path))
                except OSError:
                    pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
            raise

        srv: socket.socket | None = None
        registered_endpoint = False
        listening = False
        try:
            # Step 2 (under exclusive lock): verify pre-existing socket & sidecars BEFORE binding!
            if os.path.lexists(str(self.sock_path)):
                if not _verify_socket_endpoint_owned(self.sock_path):
                    raise RuntimeError(f"Refusing to overwrite non-socket or unowned path: {self.sock_path}")
                # Probe whether ANY live listener (even non-loopd!) is active on this socket BEFORE unlinking!
                probe_s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe_s.settimeout(0.3)
                try:
                    probe_s.connect(str(self.sock_path))
                    raise RuntimeError(f"Refusing to unlink live Unix socket with active listener: {self.sock_path}")
                except OSError as exc:
                    if exc.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                        raise RuntimeError(f"Cannot confirm socket {self.sock_path} is stale ({exc})") from exc
                finally:
                    probe_s.close()

            for sidecar, magic_pfx in (
                (self.pid_path, _PID_MAGIC_PREFIX),
                (self.token_path, _TOKEN_MAGIC_PREFIX),
            ):
                if os.path.lexists(str(sidecar)):
                    st_sc = os.lstat(str(sidecar))
                    if not stat.S_ISREG(st_sc.st_mode) or st_sc.st_uid != os.getuid():
                        raise RuntimeError(f"Refusing to overwrite symlinked or unowned sidecar: {sidecar}")
                    if require_ownership and (not _sidecar_is_owned_by_loopd(sidecar, magic_pfx, sock_real_expected)):
                        raise RuntimeError(
                            f"Refusing to overwrite unrelated pre-existing file {sidecar} (missing loopd ownership header)"
                        )

            if os.path.lexists(str(self.sock_path)):
                os.unlink(str(self.sock_path))

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.sock_path))
            os.chmod(str(self.sock_path), 0o600)
            st_bound = os.lstat(str(self.sock_path))
            self._bound_sock_id = (int(st_bound.st_dev), int(st_bound.st_ino))

            sock_real_bound = os.path.realpath(str(self.sock_path))
            # Atomic non-clobbering write (O_CREAT|O_EXCL|O_NOFOLLOW or verified-inode rewrite) BEFORE srv.listen()!
            self._wrote_token_id = _write_owned_sidecar_exclusively(
                self.token_path,
                f"{_TOKEN_MAGIC_PREFIX}{sock_real_bound}\n{self.auth_token}\n",
                _TOKEN_MAGIC_PREFIX,
                sock_real_bound,
                require_ownership=require_ownership,
            )
            self._wrote_pid_id = _write_owned_sidecar_exclusively(
                self.pid_path,
                f"{_PID_MAGIC_PREFIX}{sock_real_bound}\n{os.getpid()}\n",
                _PID_MAGIC_PREFIX,
                sock_real_bound,
                require_ownership=require_ownership,
            )
            self._register_active_socket_endpoint(add=True)
            registered_endpoint = True
            srv.listen(32)
            srv.settimeout(0.5)
            listening = True

            def _on_term(_signum: int, _frame: Any) -> None:
                self._stop_event.set()

            if threading.current_thread() is threading.main_thread():
                signal.signal(signal.SIGTERM, _on_term)
                signal.signal(signal.SIGINT, _on_term)

            while not self._stop_event.is_set():
                with self._turn_lock:
                    busy = self._active_turns > 0
                if (not busy) and (time.monotonic() - self.last_activity >= self.idle_timeout):
                    break
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    self.acp_pool.reap_expired()
                    continue
                except OSError:
                    break
                self._serve_client(conn)
        finally:
            self._stop_event.set()
            self.acp_pool.close_all()
            if srv is not None:
                try:
                    srv.close()
                except OSError:
                    pass
            # Only unlink endpoints/sidecars whose exact (dev, ino) matches what THIS instance wrote!
            for p, owned_id in (
                (self.sock_path, self._bound_sock_id),
                (self.pid_path, self._wrote_pid_id),
                (self.token_path, self._wrote_token_id),
            ):
                if owned_id is not None and os.path.lexists(str(p)):
                    try:
                        st_now = os.lstat(str(p))
                        if (int(st_now.st_dev), int(st_now.st_ino)) == owned_id:
                            os.unlink(str(p))
                    except OSError:
                        pass
            if registered_endpoint:
                self._register_active_socket_endpoint(add=False)
            if created_lock and (not listening) and os.path.lexists(str(self.lock_path)):
                try:
                    st_lk_now = os.lstat(str(self.lock_path))
                    if (int(st_lk_now.st_dev), int(st_lk_now.st_ino)) == (int(st_lk.st_dev), int(st_lk.st_ino)):
                        os.unlink(str(self.lock_path))
                except OSError:
                    pass
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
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
    """Send one JSON request to `loopd` over an owned Unix socket; returns None if unavailable."""
    sp = sock_path or get_daemon_socket_path()
    if not _verify_socket_endpoint_owned(sp):
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sp))
        req: dict[str, Any] = {"cmd": cmd, "args": args or {}, "fresh": bool(fresh)}
        if cmd in _PRIVILEGED_CMDS:
            tok = _read_owned_token(sp)
            if not tok:
                return None
            req["token"] = tok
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
    # Refuse non-socket pre-existing path upfront before spawning!
    if os.path.lexists(str(sp)) and not _verify_socket_endpoint_owned(sp):
        return {"ok": False, "error": f"Refusing non-socket or unowned endpoint path: {sp}"}
    existing = query_daemon("ping", sock_path=sp, timeout=0.5)
    if existing and existing.get("ok"):
        return {"ok": True, "already_running": True, **existing}
    env = dict(os.environ)
    env.pop(hreg.TRUST_REPO_ENV, None)
    env[DAEMON_SOCK_ENV] = str(sp)
    cmd = [sys.executable, str(Path(__file__).resolve()), "serve", "--socket", str(sp), "--idle-timeout", str(idle_timeout)]
    if hasattr(os, "posix_spawn"):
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
        proc.returncode = 0
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        info = query_daemon("ping", sock_path=sp, timeout=0.3)
        if info and info.get("ok"):
            return {"ok": True, "started": True, **info}
        time.sleep(0.03)
    return {"ok": False, "error": f"loopd failed to become ready at {sp}"}


def _pid_matches_loopd_socket(pid: int, sock_path: Path) -> bool:
    """Verify via `ps` that `pid` is actually our `loopd.py serve --socket <sock_path>` process."""
    if pid <= 1:
        return False
    try:
        proc = subprocess.run(
            ["ps", "-o", "uid=,args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return False
        line = proc.stdout.strip()
        if not line:
            return False
        parts = line.split(None, 1)
        if len(parts) < 2 or int(parts[0]) != os.getuid():
            return False
        cmdline = parts[1]
        return ("loopd.py" in cmdline) and ("serve" in cmdline) and (str(sock_path) in cmdline)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def stop_daemon(*, sock_path: Path | None = None) -> dict[str, Any]:
    sp = sock_path or get_daemon_socket_path()
    resp = query_daemon("shutdown", sock_path=sp, timeout=1.0)
    if resp and resp.get("ok"):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and os.path.lexists(str(sp)):
            time.sleep(0.02)
        return {"ok": True, "stopped": True, "pid": resp.get("pid")}
    pid_p = get_daemon_pid_path(sp)
    pid = _read_owned_pid(pid_p)
    if pid is not None and _pid_matches_loopd_socket(pid, sp):
        try:
            os.kill(pid, signal.SIGTERM)
            return {"ok": True, "stopped": True, "pid": pid}
        except OSError:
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
