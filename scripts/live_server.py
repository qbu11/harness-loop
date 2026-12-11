#!/usr/bin/env python3
"""Zero-dependency Loopback Agent Hook receiver (Bearer auth + 250ms debounce, Orca pattern),
lightweight local Web Dashboard, and event notification dispatcher (macOS + Webhook/Lark).

Pure Python 3.9+ standard library. Binds strictly to 127.0.0.1.
"""

from __future__ import annotations

import datetime
import hmac
import http.server
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

import workflow_board as wb
import workspace_ops as wops


LIVE_HOOKS_FILE = "live-hooks.json"
LIVE_SERVER_FILE = "live-server.json"
HOOK_STORE_VERSION = 2
MAX_RECENT_EVENTS = 200
HYDRATE_MAX_AGE_SECONDS = 7 * 24 * 3600
DEBOUNCE_SECONDS = 0.25


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _write_json_atomic(path: Path, data: Any, *, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".hl-live-", suffix=".json", dir=str(path.parent))
    try:
        if mode is not None and os.name == "posix":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


# ---------- Event Notification Dispatcher (macOS + Webhook / Lark) ----------


def dispatch_notification(
    title: str,
    message: str,
    *,
    level: str = "info",
    event: str = "status",
    webhook_url: str = "",
    enable_macos: bool = False,
    meta: Optional[dict[str, Any]] = None,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Send non-blocking/bounded notifications; failures degrade cleanly without throwing."""
    results: dict[str, Any] = {"ok": True, "channels": {}}
    url = (webhook_url or os.environ.get("HARNESS_LOOP_NOTIFY_WEBHOOK") or "").strip()

    if enable_macos and sys.platform == "darwin" and shutil.which("osascript"):
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')[:240]
        script = f'display notification "{safe_msg}" with title "{safe_title}"'
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            results["channels"]["macos"] = {"ok": proc.returncode == 0, "rc": proc.returncode}
        except Exception as exc:
            results["channels"]["macos"] = {"ok": False, "error": str(exc)[:200]}

    if url:
        low = url.lower()
        if "feishu.cn" in low or "larksuite.com" in low or "larkoffice.com" in low:
            payload: dict[str, Any] = {
                "msg_type": "text",
                "content": {"text": f"[{level.upper()}] {title}\n{message}"},
            }
        else:
            payload = {
                "title": title,
                "message": message,
                "text": f"[{level.upper()}] {title}: {message}",
                "level": level,
                "event": event,
                "timestamp": _now_iso(),
                "meta": meta or {},
            }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "harness-loop/2.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                results["channels"]["webhook"] = {"ok": 200 <= resp.status < 300, "status": resp.status}
        except Exception as exc:
            results["channels"]["webhook"] = {"ok": False, "error": str(exc)[:200]}
            results["ok"] = False

    return results


# ---------- Hook State Store (Versioned + Trailing-Edge Debounce + 7d Hydration Expiry) ----------


class HookStateStore:
    def __init__(self, run_dir: Path, debounce_sec: float = DEBOUNCE_SECONDS) -> None:
        self.run_dir = run_dir
        self.store_path = run_dir / LIVE_HOOKS_FILE
        self.debounce_sec = max(0.0, float(debounce_sec))
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self._state = self._hydrate()

    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": HOOK_STORE_VERSION,
            "updated_at": _now_iso(),
            "sessions": {},
            "recent_events": [],
        }

    def _hydrate(self) -> dict[str, Any]:
        if not self.store_path.exists():
            return self._empty_state()
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty_state()
        if not isinstance(raw, dict) or raw.get("version") != HOOK_STORE_VERSION:
            return self._empty_state()
        now_ts = time.time()
        sessions: dict[str, Any] = {}
        for sid, entry in (raw.get("sessions") or {}).items():
            if isinstance(entry, dict) and (now_ts - float(entry.get("received_epoch", 0.0))) <= HYDRATE_MAX_AGE_SECONDS:
                sessions[sid] = entry
        events = [
            ev
            for ev in (raw.get("recent_events") or [])
            if isinstance(ev, dict) and (now_ts - float(ev.get("received_epoch", 0.0))) <= HYDRATE_MAX_AGE_SECONDS
        ][-MAX_RECENT_EVENTS:]
        return {
            "version": HOOK_STORE_VERSION,
            "updated_at": str(raw.get("updated_at") or _now_iso()),
            "sessions": sessions,
            "recent_events": events,
        }

    def ingest(self, payload: dict[str, Any]) -> dict[str, Any]:
        now_epoch = time.time()
        now_iso = _now_iso()
        harness = str(payload.get("harness") or "unknown").strip()
        session_id = str(payload.get("session_id") or payload.get("job_id") or f"{harness}:default").strip()
        event_type = str(payload.get("event_type") or payload.get("hook_event_name") or "activity").strip()
        tool_name = str(payload.get("tool_name") or "").strip()
        status = str(payload.get("status") or _infer_status(event_type)).strip()
        message = str(payload.get("message") or payload.get("summary") or "").strip()[:400]

        entry = {
            "harness": harness,
            "session_id": session_id,
            "job_id": str(payload.get("job_id") or "").strip(),
            "event_type": event_type,
            "tool_name": tool_name,
            "status": status,
            "message": message,
            "received_at": now_iso,
            "received_epoch": now_epoch,
        }
        with self._lock:
            prev = self._state["sessions"].get(session_id) or {}
            state_started = prev.get("state_started_at") if prev.get("status") == status else now_iso
            entry["state_started_at"] = state_started or now_iso
            self._state["sessions"][session_id] = entry
            self._state["recent_events"].append(entry)
            if len(self._state["recent_events"]) > MAX_RECENT_EVENTS:
                self._state["recent_events"] = self._state["recent_events"][-MAX_RECENT_EVENTS:]
            self._state["updated_at"] = now_iso
            self._schedule_flush_locked()
        return entry

    def _schedule_flush_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self.debounce_sec <= 0:
            self._flush_now_locked()
            return
        self._timer = threading.Timer(self.debounce_sec, self.flush)
        self._timer.daemon = True
        self._timer.start()

    def _flush_now_locked(self) -> None:
        _write_json_atomic(self.store_path, self._state)

    def flush(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._flush_now_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state, ensure_ascii=False))


def _infer_status(event_type: str) -> str:
    low = (event_type or "").lower()
    if any(k in low for k in ("permission", "approval", "question", "wait")):
        return "waiting_input"
    if any(k in low for k in ("stop", "complete", "done", "idle")):
        return "idle"
    if any(k in low for k in ("error", "fail", "block")):
        return "error"
    return "running"


# ---------- Hook Setup Snippets (1.5s Dead-Endpoint Backstop) ----------


def generate_hook_snippets(endpoint_url: str, token: str) -> dict[str, Any]:
    curl_tpl = (
        f'curl -sS --max-time 1.5 -X POST "{endpoint_url}" '
        f'-H "Authorization: Bearer {token}" '
        f'-H "Content-Type: application/json" '
        f'-d \'{{"harness":"$HARNESS","event_type":"$EVENT","session_id":"$SID"}}\' >/dev/null 2>&1 || true'
    )
    claude_hook = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "timeout": 5,
                            "command": (
                                f'curl -sS --max-time 1.5 -X POST "{endpoint_url}" '
                                f'-H "Authorization: Bearer {token}" -H "Content-Type: application/json" '
                                f'-d \'{{"harness":"claude","event_type":"PreToolUse"}}\' >/dev/null 2>&1 || true'
                            ),
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "timeout": 5,
                            "command": (
                                f'curl -sS --max-time 1.5 -X POST "{endpoint_url}" '
                                f'-H "Authorization: Bearer {token}" -H "Content-Type: application/json" '
                                f'-d \'{{"harness":"claude","event_type":"Stop","status":"idle"}}\' >/dev/null 2>&1 || true'
                            ),
                        }
                    ]
                }
            ],
        }
    }
    codex_notify = (
        f'notify = ["sh", "-c", "curl -sS --max-time 1.5 -X POST {endpoint_url} '
        f"-H 'Authorization: Bearer {token}' -H 'Content-Type: application/json' "
        f'-d \'{{\\"harness\\":\\"codex\\",\\"event_type\\":\\"notify\\",\\"status\\":\\"idle\\"}}\' >/dev/null 2>&1 || true"]'
    )
    return {
        "endpoint_url": endpoint_url,
        "generic_shell": curl_tpl,
        "claude_settings_json": claude_hook,
        "codex_config_toml": codex_notify,
    }


# ---------- Dashboard State Builder & Single-File Zero-Dependency HTML ----------


def collect_dashboard_state(repo: Path, run_dir: Path, hook_store: Optional[HookStateStore] = None) -> dict[str, Any]:
    manifest_path = run_dir / "manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}

    board = wb.list_board(run_dir)
    try:
        worktrees = wops.list_worktrees(repo)["worktrees"]
    except wops.WorkspaceError:
        worktrees = []
    try:
        checkpoints = wops.list_checkpoints(repo, run_id=str(manifest.get("run_id") or ""))["checkpoints"][:15]
    except wops.WorkspaceError:
        checkpoints = []

    hooks = hook_store.snapshot() if hook_store is not None else {}
    latest_md = ""
    latest_path = repo / ".agent-loop" / "LATEST.md"
    if latest_path.exists():
        try:
            latest_md = latest_path.read_text(encoding="utf-8", errors="replace")[:12000]
        except OSError:
            pass

    return {
        "ok": True,
        "generated_at": _now_iso(),
        "repo": str(repo),
        "run_id": manifest.get("run_id", run_dir.name),
        "slug": manifest.get("slug", repo.name),
        "phase": manifest.get("phase", "UNKNOWN"),
        "round": manifest.get("round", 0),
        "max_rounds": manifest.get("max_rounds", 2),
        "jobs": manifest.get("jobs") or [],
        "exit_policy": manifest.get("exit_policy") or {},
        "board": board,
        "worktrees": worktrees,
        "checkpoints": checkpoints,
        "hooks": hooks,
        "latest_md_preview": latest_md,
    }


DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>harness-loop 实时控制台</title>
<style>
  :root {
    --bg: #f6f3ec; --panel: #fffdf8; --ink: #1f2328; --muted: #5c636a;
    --line: #dcd5c7; --accent: #1d5b4c; --warn: #b45309; --danger: #b91c1c;
    --ok: #15803d; --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--ink); line-height: 1.5; }
  header { display: flex; justify-content: space-between; align-items: center; padding: 14px 20px; background: var(--panel); border-bottom: 1px solid var(--line); }
  header h1 { font-size: 16px; margin: 0; font-weight: 700; }
  .pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid var(--line); background: var(--bg); }
  .pill.ok { color: var(--ok); border-color: var(--ok); }
  .pill.warn { color: var(--warn); border-color: var(--warn); }
  .pill.danger { color: var(--danger); border-color: var(--danger); }
  main { max-width: 1280px; margin: 0 auto; padding: 16px 20px 40px; display: grid; gap: 16px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 16px; }
  section { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px 16px; }
  h2 { margin: 0 0 10px; font-size: 14px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
  code, pre { font-family: var(--mono); font-size: 12px; }
  pre { background: var(--bg); padding: 10px; border-radius: 6px; overflow-x: auto; max-height: 320px; margin: 0; white-space: pre-wrap; }
  .cols { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; }
  .col { background: var(--bg); border: 1px solid var(--line); border-radius: 6px; padding: 8px; }
  .col h3 { margin: 0 0 6px; font-size: 12px; color: var(--muted); }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 4px; padding: 6px; margin-bottom: 6px; font-size: 12px; }
  .meta { color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
<header>
  <div>
    <h1 id="title">harness-loop 实时控制台</h1>
    <div class="meta" id="subtitle">加载中...</div>
  </div>
  <div id="badges"></div>
</header>
<main>
  <div class="grid-2">
    <section>
      <h2>并行作业与状态</h2>
      <table><thead><tr><th>Job</th><th>Harness</th><th>Wave</th><th>状态</th></tr></thead><tbody id="jobs-body"></tbody></table>
    </section>
    <section>
      <h2>实时 Hook 活动流</h2>
      <table><thead><tr><th>时间</th><th>Harness</th><th>事件</th><th>状态</th></tr></thead><tbody id="hooks-body"></tbody></table>
    </section>
  </div>
  <section>
    <h2>任务板 DAG（Task Board）</h2>
    <div class="cols" id="board-cols"></div>
  </section>
  <div class="grid-2">
    <section>
      <h2>Worktrees &amp; Checkpoints</h2>
      <div id="wt-list" class="meta"></div>
      <hr style="border:none;border-top:1px solid var(--line);margin:10px 0">
      <div id="chk-list" class="meta"></div>
    </section>
    <section>
      <h2>审查项（Findings）与台账预览</h2>
      <div id="findings-list" class="meta" style="margin-bottom:10px"></div>
      <pre id="latest-preview"></pre>
    </section>
  </div>
</main>
<script>
const esc = s => String(s || '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function refresh() {
  try {
    const r = await fetch('/api/state');
    const d = await r.json();
    document.getElementById('title').textContent = `harness-loop · ${d.slug} (${d.run_id})`;
    document.getElementById('subtitle').textContent = `仓库: ${d.repo} · 更新于 ${d.generated_at}`;
    const cb = ((d.exit_policy || {}).circuit_breaker || {}).state || 'CLOSED';
    const cbCls = cb === 'CLOSED' ? 'ok' : (cb === 'HALF_OPEN' ? 'warn' : 'danger');
    const phCls = d.phase === 'DONE' ? 'ok' : (d.phase === 'ESCALATED' ? 'danger' : '');
    document.getElementById('badges').innerHTML =
      `<span class="pill ${phCls}">Phase: ${esc(d.phase)}</span> ` +
      `<span class="pill ${cbCls}">Circuit: ${esc(cb)}</span> ` +
      `<span class="pill">Round: ${esc(d.round)}/${esc(d.max_rounds)}</span>`;

    document.getElementById('jobs-body').innerHTML = (d.jobs || []).slice(-12).reverse().map(j =>
      `<tr><td><code>${esc(j.job_id)}</code></td><td>${esc(j.harness)}</td><td>${esc(j.wave || '-')}</td><td>${esc(j.status)}</td></tr>`
    ).join('') || '<tr><td colspan="4" class="meta">暂无作业</td></tr>';

    const evs = ((d.hooks || {}).recent_events || []).slice(-10).reverse();
    document.getElementById('hooks-body').innerHTML = evs.map(e =>
      `<tr><td>${esc((e.received_at || '').slice(11, 19))}</td><td>${esc(e.harness)}</td><td>${esc(e.event_type)} ${esc(e.tool_name)}</td><td>${esc(e.status)}</td></tr>`
    ).join('') || '<tr><td colspan="4" class="meta">尚未收到 Hook 事件</td></tr>';

    const byCol = (d.board || {}).by_column || {};
    const order = ['todo','in_progress','in_review','rework','blocked','done'];
    document.getElementById('board-cols').innerHTML = order.map(c => {
      const items = byCol[c] || [];
      return `<div class="col"><h3>${esc(c)} (${items.length})</h3>` +
        items.map(t => `<div class="card"><strong>${esc(t.id)}</strong> ${esc(t.title)}<div class="meta">${esc(t.assignee || '未指派')}</div></div>`).join('') +
        `</div>`;
    }).join('');

    document.getElementById('wt-list').innerHTML = '<strong>Worktrees:</strong> ' +
      ((d.worktrees || []).map(w => `<code>${esc(w.name)}</code> (${esc(w.branch || 'detached')}, dirty=${w.dirty_files})`).join(' · ') || '无');
    document.getElementById('chk-list').innerHTML = '<strong>Recent Checkpoints:</strong> ' +
      ((d.checkpoints || []).slice(0, 6).map(c => `<code>${esc(c.ref.split('/').pop())}</code>`).join(' · ') || '无');

    const openB = (d.board || {}).open_blocking_findings || 0;
    const totalF = (d.board || {}).findings_total || 0;
    document.getElementById('findings-list').innerHTML = `总审查项: <strong>${totalF}</strong> · 未闭环 BLOCKING: <strong style="color:${openB ? 'var(--danger)' : 'var(--ok)'}">${openB}</strong>`;
    document.getElementById('latest-preview').textContent = d.latest_md_preview || '暂无 LATEST.md';
  } catch (e) {
    document.getElementById('subtitle').textContent = '刷新失败: ' + e;
  }
}
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


class LiveServer:
    """Thread-safe loopback HTTP server for Agent Hooks + Live Web Dashboard."""

    def __init__(
        self,
        repo: Path,
        run_dir: Path,
        *,
        port: int = 0,
        token: str = "",
        debounce_sec: float = DEBOUNCE_SECONDS,
    ) -> None:
        self.repo = repo.resolve()
        self.run_dir = run_dir.resolve()
        self.token = token.strip() or secrets.token_urlsafe(24)
        self.store = HookStateStore(self.run_dir, debounce_sec=debounce_sec)
        self._httpd = self._build_httpd(port)
        self.host, self.port = self._httpd.server_address[:2]
        self._thread: Optional[threading.Thread] = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def hook_url(self) -> str:
        return f"{self.base_url}/api/hooks/event"

    def _build_httpd(self, port: int) -> http.server.ThreadingHTTPServer:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, code: int, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path in ("/", "/index.html"):
                    self._send_html(200, DASHBOARD_HTML)
                    return
                if path == "/api/health":
                    self._send_json(200, {"ok": True, "run_dir": str(parent.run_dir), "ts": _now_iso()})
                    return
                if path == "/api/state":
                    self._send_json(200, collect_dashboard_state(parent.repo, parent.run_dir, parent.store))
                    return
                if path == "/api/hooks":
                    self._send_json(200, parent.store.snapshot())
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path != "/api/hooks/event":
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return
                auth = self.headers.get("Authorization") or ""
                expected = f"Bearer {parent.token}"
                if not hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8")):
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0 or length > 262144:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"ok": False, "error": "payload_must_be_object"})
                    return
                entry = parent.store.ingest(payload)
                self._send_json(200, {"ok": True, "entry": entry})

        return http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)

    def write_runtime_metadata(self) -> Path:
        meta_path = self.run_dir / LIVE_SERVER_FILE
        _write_json_atomic(
            meta_path,
            {
                "pid": os.getpid(),
                "host": self.host,
                "port": self.port,
                "dashboard_url": self.base_url,
                "hook_url": self.hook_url,
                "token": self.token,
                "started_at": _now_iso(),
            },
            mode=0o600,
        )
        return meta_path

    def start_background(self) -> dict[str, Any]:
        meta_path = self.write_runtime_metadata()
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._thread.start()
        return {
            "ok": True,
            "dashboard_url": self.base_url,
            "hook_url": self.hook_url,
            "token": self.token,
            "metadata_file": str(meta_path),
        }

    def serve_forever(self) -> None:
        self.write_runtime_metadata()
        try:
            self._httpd.serve_forever(poll_interval=0.25)
        finally:
            self.stop()

    def stop(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except OSError:
            pass
        self.store.flush()
