#!/usr/bin/env python3
"""Zero-dependency interactive Web Workbench SPA for harness-loop.

Pure Python 3.9+ stdlib. Zero external npm/pip/CDN/font/script/CSS URLs;
all HTML, CSS, and vanilla ES6+ JavaScript are inlined in WORKBENCH_HTML.
"""

from __future__ import annotations

import json

WORKBENCH_TITLE = "harness-loop 实时控制台"

WORKBENCH_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>harness-loop 实时控制台</title>
<style>
  :root {
    --bg: #0b0f15;
    --bg-elev: #121822;
    --panel: #151d29;
    --card: #1a2433;
    --card-hover: #202c3e;
    --line: #273347;
    --line-strong: #374761;
    --ink: #e8eef7;
    --muted: #8b9bb2;
    --accent: #2dd4bf;
    --accent-dim: rgba(45, 212, 191, 0.14);
    --sky: #38bdf8;
    --sky-dim: rgba(56, 189, 248, 0.14);
    --ok: #22c55e;
    --ok-dim: rgba(34, 197, 94, 0.14);
    --warn: #f59e0b;
    --warn-dim: rgba(245, 158, 11, 0.15);
    --danger: #ef4444;
    --danger-dim: rgba(239, 68, 68, 0.16);
    --purple: #a78bfa;
    --purple-dim: rgba(167, 139, 250, 0.15);
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", sans-serif;
    --radius: 8px;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: var(--sans);
    font-size: 13px;
    line-height: 1.5;
    display: flex;
    flex-direction: column;
  }
  a { color: var(--sky); text-decoration: none; }
  code, pre, .mono { font-family: var(--mono); font-size: 12px; }
  pre {
    background: #090d12;
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 10px 12px;
    margin: 0;
    overflow: auto;
    white-space: pre-wrap;
    word-break: break-word;
    max-height: 360px;
  }
  button, input, select, textarea {
    font-family: inherit;
    font-size: 12px;
    color: var(--ink);
    background: var(--bg-elev);
    border: 1px solid var(--line-strong);
    border-radius: 6px;
    padding: 6px 10px;
    outline: none;
  }
  input:focus, select:focus, textarea:focus {
    border-color: var(--accent);
    box-shadow: 0 0 0 2px var(--accent-dim);
  }
  textarea { resize: vertical; min-height: 68px; line-height: 1.45; }
  button {
    cursor: pointer;
    background: var(--card);
    font-weight: 600;
    transition: background 0.12s, border-color 0.12s;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
  }
  button:hover:not(:disabled) { background: var(--card-hover); border-color: #4b6182; }
  button:disabled { opacity: 0.48; cursor: not-allowed; }
  button.primary { background: #134e4a; border-color: #14b8a6; color: #ccfbf1; }
  button.primary:hover:not(:disabled) { background: #115e59; }
  button.sky { background: #0c4a6e; border-color: #38bdf8; color: #e0f2fe; }
  button.sky:hover:not(:disabled) { background: #075985; }
  button.warn { background: #451a03; border-color: #f59e0b; color: #fef3c7; }
  button.danger { background: #450a0a; border-color: #ef4444; color: #fee2e2; }
  button.sm { padding: 3px 8px; font-size: 11px; }
  label.chk { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); cursor: pointer; }
  label.chk input { width: auto; padding: 0; margin: 0; }

  .pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    border: 1px solid var(--line-strong);
    background: var(--bg-elev);
    color: var(--muted);
    white-space: nowrap;
  }
  .pill.ok { color: var(--ok); border-color: rgba(34,197,94,0.45); background: var(--ok-dim); }
  .pill.warn { color: var(--warn); border-color: rgba(245,158,11,0.45); background: var(--warn-dim); }
  .pill.danger { color: var(--danger); border-color: rgba(239,68,68,0.45); background: var(--danger-dim); }
  .pill.sky { color: var(--sky); border-color: rgba(56,189,248,0.45); background: var(--sky-dim); }
  .pill.accent { color: var(--accent); border-color: rgba(45,212,191,0.45); background: var(--accent-dim); }
  .pill.purple { color: var(--purple); border-color: rgba(167,139,250,0.45); background: var(--purple-dim); }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }

  /* Header & Tabs */
  .topbar {
    background: var(--bg-elev);
    border-bottom: 1px solid var(--line);
    padding: 10px 16px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    position: sticky;
    top: 0;
    z-index: 40;
  }
  .brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .brand h1 { margin: 0; font-size: 15px; font-weight: 700; letter-spacing: 0.01em; }
  .brand .sub { font-size: 11px; color: var(--muted); font-family: var(--mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 360px; }
  .top-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }
  .top-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }

  .tabbar {
    background: var(--bg-elev);
    border-bottom: 1px solid var(--line);
    padding: 0 16px;
    display: flex;
    align-items: center;
    gap: 4px;
    overflow-x: auto;
  }
  .tab-btn {
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    border-radius: 0;
    padding: 9px 13px;
    color: var(--muted);
    font-size: 12px;
    font-weight: 600;
  }
  .tab-btn:hover { color: var(--ink); background: rgba(255,255,255,0.03); }
  .tab-btn.active { color: var(--accent); border-bottom-color: var(--accent); }
  .tab-badge {
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 999px;
    padding: 0 6px;
    font-size: 10px;
    color: var(--muted);
  }

  /* Layout */
  .workspace {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-height: 0;
    padding: 14px 16px 28px;
    max-width: 1640px;
    width: 100%;
    margin: 0 auto;
    gap: 14px;
  }
  .tab-pane { display: none; flex-direction: column; gap: 14px; }
  .tab-pane.active { display: flex; }

  .panel {
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    padding: 12px 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .panel-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    border-bottom: 1px solid var(--line);
    padding-bottom: 8px;
  }
  .panel-head h2 { margin: 0; font-size: 13px; font-weight: 700; color: var(--ink); }
  .panel-head .hint { font-size: 11px; color: var(--muted); }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 14px; }
  .grid-threads { display: grid; grid-template-columns: 310px 1fr; gap: 14px; align-items: start; }
  .grid-diff { display: grid; grid-template-columns: 270px 1fr 340px; gap: 14px; align-items: start; }
  @media (max-width: 1100px) {
    .grid-threads { grid-template-columns: 1fr; }
    .grid-diff { grid-template-columns: 1fr; }
  }

  .form-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: flex-end; }
  .field { display: flex; flex-direction: column; gap: 3px; min-width: 110px; flex: 1; }
  .field.sm { flex: 0 0 120px; }
  .field.md { flex: 0 0 180px; }
  .field label { font-size: 11px; color: var(--muted); font-weight: 600; }
  .muted { color: var(--muted); font-size: 12px; }

  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
  th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.03em; }
  tr:hover td { background: rgba(255,255,255,0.02); }

  /* Inline banners & toasts */
  .toast-stack {
    position: fixed;
    right: 16px;
    bottom: 16px;
    z-index: 100;
    display: flex;
    flex-direction: column;
    gap: 8px;
    max-width: 420px;
    pointer-events: none;
  }
  .toast {
    pointer-events: auto;
    background: var(--card);
    border: 1px solid var(--line-strong);
    border-left: 4px solid var(--accent);
    border-radius: 6px;
    padding: 9px 12px;
    font-size: 12px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45);
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 10px;
  }
  .toast.ok { border-left-color: var(--ok); }
  .toast.warn { border-left-color: var(--warn); }
  .toast.danger { border-left-color: var(--danger); }

  .inline-alert {
    padding: 9px 12px;
    border-radius: 6px;
    border: 1px solid var(--danger);
    background: var(--danger-dim);
    color: #fecaca;
    font-size: 12px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .inline-alert.warn { border-color: var(--warn); background: var(--warn-dim); color: #fde68a; }
  .inline-alert.ok { border-color: var(--ok); background: var(--ok-dim); color: #bbf7d0; }
  .hidden { display: none !important; }

  /* Threads & Logs */
  .thread-list { display: flex; flex-direction: column; gap: 6px; max-height: 540px; overflow-y: auto; }
  .thread-item {
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 8px 10px;
    cursor: pointer;
    display: flex;
    flex-direction: column;
    gap: 4px;
    text-align: left;
    width: 100%;
    font-weight: 400;
  }
  .thread-item:hover { background: var(--card-hover); }
  .thread-item.selected { border-color: var(--accent); background: rgba(45, 212, 191, 0.08); }
  .thread-item .top { display: flex; justify-content: space-between; align-items: center; gap: 6px; width: 100%; }
  .log-pane {
    background: #080b10;
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 10px;
    font-family: var(--mono);
    font-size: 12px;
    max-height: 400px;
    min-height: 180px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .log-line { white-space: pre-wrap; word-break: break-word; padding: 2px 4px; border-radius: 3px; }
  .log-line.tool { color: var(--sky); background: rgba(56, 189, 248, 0.07); }
  .log-line.err { color: #fca5a5; background: rgba(239, 68, 68, 0.09); }
  .log-line.sys { color: var(--accent); }

  /* Diff Viewer */
  .diff-files { display: flex; flex-direction: column; gap: 4px; max-height: 620px; overflow-y: auto; }
  .diff-file-btn {
    width: 100%;
    justify-content: space-between;
    text-align: left;
    background: var(--card);
    border: 1px solid var(--line);
    font-weight: 500;
    padding: 6px 8px;
  }
  .diff-file-btn.active { border-color: var(--sky); background: var(--sky-dim); }
  .diff-viewer { display: flex; flex-direction: column; gap: 12px; max-height: 660px; overflow-y: auto; }
  .diff-file-block { border: 1px solid var(--line); border-radius: 6px; overflow: hidden; background: #090d13; }
  .diff-file-header {
    background: var(--card);
    padding: 7px 10px;
    border-bottom: 1px solid var(--line);
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-family: var(--mono);
    font-size: 12px;
    font-weight: 600;
  }
  .hunk-hdr { background: rgba(56, 189, 248, 0.1); color: var(--sky); padding: 4px 10px; font-family: var(--mono); font-size: 11px; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); }
  .diff-line {
    display: grid;
    grid-template-columns: 44px 44px 18px 1fr;
    font-family: var(--mono);
    font-size: 12px;
    line-height: 1.45;
    cursor: pointer;
    border-bottom: 1px solid rgba(255,255,255,0.02);
  }
  .diff-line:hover { filter: brightness(1.18); background: rgba(255,255,255,0.04); }
  .diff-line.add { background: rgba(34, 197, 94, 0.12); color: #bbf7d0; }
  .diff-line.del { background: rgba(239, 68, 68, 0.13); color: #fecaca; }
  .diff-line.ctx { color: #cbd5e1; }
  .diff-ln { color: var(--muted); text-align: right; padding: 1px 6px; user-select: none; border-right: 1px solid var(--line); font-size: 11px; }
  .diff-sign { text-align: center; user-select: none; }
  .diff-txt { padding: 1px 8px; white-space: pre-wrap; word-break: break-all; }
  .inline-comment-box {
    background: var(--bg-elev);
    border-top: 1px solid var(--accent);
    border-bottom: 1px solid var(--accent);
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  /* Kanban Board */
  .kanban-cols {
    display: grid;
    grid-template-columns: repeat(7, minmax(190px, 1fr));
    gap: 10px;
    overflow-x: auto;
    padding-bottom: 4px;
  }
  .kanban-col {
    background: var(--bg-elev);
    border: 1px solid var(--line);
    border-radius: 7px;
    padding: 8px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-height: 220px;
  }
  .kanban-col-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding-bottom: 5px;
    border-bottom: 1px solid var(--line);
    font-size: 11px;
    font-weight: 700;
    color: var(--muted);
  }
  .task-card {
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 8px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .task-card .task-title { font-weight: 600; font-size: 12px; color: var(--ink); }
  .task-badges { display: flex; flex-wrap: wrap; gap: 4px; }

  /* SSE Drawer */
  .sse-drawer {
    position: fixed;
    left: 16px;
    right: 16px;
    bottom: 16px;
    max-width: 900px;
    background: var(--bg-elev);
    border: 1px solid var(--line-strong);
    border-radius: 8px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.6);
    z-index: 60;
    display: flex;
    flex-direction: column;
  }
  .sse-drawer-head {
    padding: 8px 12px;
    border-bottom: 1px solid var(--line);
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .sse-drawer-body {
    max-height: 240px;
    overflow-y: auto;
    padding: 8px 12px;
    font-family: var(--mono);
    font-size: 11px;
    display: flex;
    flex-direction: column;
    gap: 3px;
  }

  /* Modal / Inline Panel */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(5, 8, 12, 0.72);
    z-index: 80;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 16px;
  }
  .modal-card {
    background: var(--panel);
    border: 1px solid var(--line-strong);
    border-radius: 10px;
    padding: 16px;
    width: 100%;
    max-width: 520px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    box-shadow: 0 16px 40px rgba(0,0,0,0.6);
  }
  .confirm-inline {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    background: var(--danger-dim);
    border: 1px solid var(--danger);
    border-radius: 6px;
    padding: 2px 6px;
  }
</style>
</head>
<body>
<header class="topbar" data-testid="topbar">
  <div class="brand">
    <div>
      <h1 id="wb-title">harness-loop 实时控制台</h1>
      <div class="sub" id="wb-repo" data-testid="repo-path">加载仓库中...</div>
    </div>
    <select id="run-switcher" data-testid="run-switcher" title="当前 / 历史 Run"></select>
    <span class="pill warn hidden" id="standalone-badge" data-testid="standalone-badge">未初始化 Run</span>
    <button class="primary sm hidden" id="quick-init-btn" data-testid="quick-init-run-btn" type="button">快速初始化 Run</button>
  </div>
  <div class="top-meta">
    <span class="pill" id="phase-pill" data-testid="phase-pill">Phase: -</span>
    <span class="pill" id="round-pill" data-testid="round-pill">Round: -</span>
    <span class="pill" id="cb-pill" data-testid="circuit-pill">Circuit: CLOSED</span>
    <span class="pill sky" id="host-slot-pill" data-testid="host-slot-pill">宿主: - · Slots: -</span>
    <span class="pill warn" id="sse-status" data-testid="sse-status"><span class="dot"></span><span id="sse-status-text">重连中</span></span>
  </div>
  <div class="top-actions">
    <button class="primary sm" id="btn-open-init" data-testid="btn-init-run" type="button">Init Run</button>
    <button class="sm" id="btn-refresh" data-testid="btn-refresh" type="button">Refresh</button>
    <button class="sm" id="btn-notify-shortcut" data-testid="btn-notify-config" type="button">Notify Config</button>
    <button class="sm" id="btn-toggle-sse" data-testid="toggle-sse-drawer" type="button">实时事件流 <span id="sse-count-badge" class="tab-badge">0</span></button>
  </div>
</header>

<nav class="tabbar" data-testid="tabbar">
  <button class="tab-btn active" data-tab="threads" data-testid="tab-threads" type="button">线程与派发 Threads &amp; Cast <span class="tab-badge" id="badge-threads">0</span></button>
  <button class="tab-btn" data-tab="diff" data-testid="tab-diff" type="button">变更与审查 Diff &amp; Review <span class="tab-badge" id="badge-findings">0</span></button>
  <button class="tab-btn" data-tab="board" data-testid="tab-board" type="button">任务 DAG 与决策 Board &amp; Decisions <span class="tab-badge" id="badge-decisions">0</span></button>
  <button class="tab-btn" data-tab="workspace" data-testid="tab-workspace" type="button">工作树与快照 Worktrees &amp; Checkpoints <span class="tab-badge" id="badge-worktrees">0</span></button>
  <button class="tab-btn" data-tab="coordinator" data-testid="tab-coordinator" type="button">协调器与模型 Coordinator &amp; Harnesses</button>
</nav>

<main class="workspace">
  <div id="global-alert" class="inline-alert hidden" role="alert" data-testid="global-alert">
    <span id="global-alert-text"></span>
    <button class="sm" id="global-alert-close" type="button">关闭</button>
  </div>

  <!-- TAB 1: THREADS & CAST -->
  <section class="tab-pane active" data-tab="threads" data-testid="pane-threads">
    <div class="grid-threads">
      <div class="panel" data-testid="threads-rail">
        <div class="panel-head">
          <h2>活跃与历史线程</h2>
          <span class="hint" id="threads-summary">0 项</span>
        </div>
        <div class="thread-list" id="thread-list" data-testid="thread-list">
          <div class="muted">暂无线程，右侧可发起 Cast 或 Delegate。</div>
        </div>
      </div>

      <div style="display:flex;flex-direction:column;gap:14px;min-width:0;">
        <div class="panel" data-testid="thread-composer">
          <div class="panel-head">
            <h2>发起协作任务（Cast / Delegate）</h2>
            <div style="display:flex;gap:6px;">
              <button class="sm primary" id="mode-cast-btn" data-testid="composer-mode-cast" type="button">场景派发 Cast</button>
              <button class="sm" id="mode-delegate-btn" data-testid="composer-mode-delegate" type="button">任务委派 Delegate</button>
            </div>
          </div>

          <form id="cast-form" data-testid="cast-form">
            <div class="form-row">
              <div class="field md">
                <label for="cast-scene">场景 (scene)</label>
                <select id="cast-scene" data-testid="cast-scene"></select>
              </div>
              <div class="field md">
                <label for="cast-to">目标成员 (to)</label>
                <select id="cast-to" data-testid="cast-to"></select>
              </div>
              <div class="field sm">
                <label for="cast-effort">推理强度 (effort)</label>
                <select id="cast-effort" data-testid="cast-effort">
                  <option value="">默认</option>
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                  <option value="xhigh">xhigh</option>
                  <option value="max">max</option>
                </select>
              </div>
              <div class="field">
                <label for="cast-model">模型覆盖 (model，可选)</label>
                <input id="cast-model" data-testid="cast-model" placeholder="留空沿用场景/成员默认">
              </div>
            </div>
            <div class="form-row" style="margin-top:8px;">
              <div class="field">
                <label for="cast-workdir">工作目录 (workdir，可选)</label>
                <input id="cast-workdir" data-testid="cast-workdir" placeholder="默认主仓库目录">
              </div>
              <div class="field sm">
                <label for="cast-diff-base">diff_base</label>
                <input id="cast-diff-base" data-testid="cast-diff-base" placeholder="如 HEAD~1">
              </div>
            </div>
            <div class="field" style="margin-top:8px;">
              <label for="cast-task">任务说明 (task)</label>
              <textarea id="cast-task" data-testid="cast-task" placeholder="输入清晰的任务描述或待审问题..."></textarea>
            </div>
            <div class="form-row" style="margin-top:8px;justify-content:space-between;align-items:center;">
              <div style="display:flex;flex-wrap:wrap;gap:12px;">
                <label class="chk"><input type="checkbox" id="cast-allow-dirty" data-testid="cast-allow-dirty"> allow_dirty</label>
                <label class="chk"><input type="checkbox" id="cast-with-learnings" data-testid="cast-with-learnings"> with_learnings</label>
                <label class="chk"><input type="checkbox" id="cast-force" data-testid="cast-force"> force</label>
              </div>
              <button class="primary" id="cast-submit" data-testid="cast-submit" type="submit">执行 Cast</button>
            </div>
          </form>

          <form id="delegate-form" class="hidden" data-testid="delegate-form">
            <div class="form-row">
              <div class="field md">
                <label for="delegate-to">目标 Harness (to)</label>
                <select id="delegate-to" data-testid="delegate-to"></select>
              </div>
              <div class="field sm">
                <label for="delegate-effort">reasoning_effort</label>
                <select id="delegate-effort" data-testid="delegate-effort">
                  <option value="">默认</option>
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                  <option value="xhigh">xhigh</option>
                  <option value="max">max</option>
                </select>
              </div>
              <div class="field">
                <label for="delegate-model">model（可选）</label>
                <input id="delegate-model" data-testid="delegate-model" placeholder="留空使用默认模型">
              </div>
            </div>
            <div class="form-row" style="margin-top:8px;">
              <div class="field">
                <label for="delegate-workdir">workdir（可选）</label>
                <input id="delegate-workdir" data-testid="delegate-workdir" placeholder="默认主仓库或指定 worktree 路径">
              </div>
              <div class="field sm">
                <label for="delegate-wave">wave</label>
                <input id="delegate-wave" data-testid="delegate-wave" placeholder="W1">
              </div>
              <div class="field sm">
                <label for="delegate-label">label</label>
                <input id="delegate-label" data-testid="delegate-label" placeholder="worker-a">
              </div>
            </div>
            <div class="field" style="margin-top:8px;">
              <label for="delegate-prompt">委派提示词 (prompt)</label>
              <textarea id="delegate-prompt" data-testid="delegate-prompt" placeholder="输入委派给 worker 的指令..."></textarea>
            </div>
            <div class="form-row" style="margin-top:8px;justify-content:space-between;align-items:center;">
              <div style="display:flex;flex-wrap:wrap;gap:12px;">
                <label class="chk"><input type="checkbox" id="delegate-with-learnings" data-testid="delegate-with-learnings"> with_learnings</label>
                <label class="chk"><input type="checkbox" id="delegate-force" data-testid="delegate-force"> force</label>
              </div>
              <button class="sky" id="delegate-submit" data-testid="delegate-submit" type="submit">派发 Delegate</button>
            </div>
          </form>
        </div>

        <div class="panel" data-testid="thread-detail">
          <div class="panel-head">
            <div>
              <h2 id="selected-thread-title">未选择线程</h2>
              <div class="hint" id="selected-thread-meta">点击左侧线程查看实时输出日志、Tool Calls、续聊或切换模型</div>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:6px;">
              <button class="sm" id="btn-reload-logs" data-testid="reload-logs-btn" type="button">刷新日志</button>
              <button class="sm warn" id="btn-toggle-switch" data-testid="thread-switch-toggle" type="button">Switch / Handoff</button>
              <button class="sm danger" id="btn-cancel-thread" data-testid="thread-cancel-btn" type="button">取消 Cancel</button>
            </div>
          </div>

          <div class="log-pane" id="thread-logs" data-testid="thread-logs">
            <div class="muted">等待选择线程或实时 SSE 输出...</div>
          </div>

          <div class="form-row" style="align-items:stretch;">
            <textarea id="thread-reply-input" data-testid="thread-reply-input" style="flex:1;min-height:54px;" placeholder="继续追问 / Reply（支持恢复可写 job 或 cast 会话）..."></textarea>
            <button class="primary" id="thread-reply-btn" data-testid="thread-reply-btn" type="button">Reply / 继续</button>
          </div>

          <div id="thread-switch-panel" class="panel hidden" style="background:var(--bg-elev);" data-testid="thread-switch-panel">
            <div class="panel-head">
              <h2>跨 Harness Switch / Failover / Handoff</h2>
              <button class="sm" id="btn-close-switch" type="button">收起</button>
            </div>
            <div class="form-row">
              <div class="field sm">
                <label for="switch-mode">mode</label>
                <select id="switch-mode" data-testid="switch-mode">
                  <option value="handoff">handoff</option>
                  <option value="failover">failover</option>
                </select>
              </div>
              <div class="field md">
                <label for="switch-to-harness">to_harness</label>
                <select id="switch-to-harness" data-testid="switch-to-harness"></select>
              </div>
              <div class="field md">
                <label for="switch-to-provider">to_provider (failover)</label>
                <input id="switch-to-provider" data-testid="switch-to-provider" placeholder="如 third_party / official">
              </div>
              <div class="field sm">
                <label for="switch-budget">token_budget</label>
                <input id="switch-budget" data-testid="switch-budget" type="number" value="16000">
              </div>
            </div>
            <div class="field">
              <label for="switch-instruction">交接指令 (instruction)</label>
              <textarea id="switch-instruction" data-testid="switch-instruction" placeholder="写明接手后要继续完成的目标与验收条件..."></textarea>
            </div>
            <div class="form-row" style="justify-content:space-between;align-items:center;">
              <label class="chk"><input type="checkbox" id="switch-dispatch" data-testid="switch-dispatch"> 生成后立即派发 (dispatch)</label>
              <div style="display:flex;gap:8px;">
                <button class="sm sky" id="btn-run-switch" data-testid="switch-submit-btn" type="button">对当前线程执行 Switch</button>
                <button class="sm primary" id="btn-run-handoff" data-testid="standalone-handoff-btn" type="button">生成通用 Handoff</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB 2: DIFF & REVIEW -->
  <section class="tab-pane" data-tab="diff" data-testid="pane-diff">
    <div class="panel">
      <div class="form-row">
        <div class="field sm">
          <label for="diff-scope">范围 (scope)</label>
          <select id="diff-scope" data-testid="diff-scope">
            <option value="workspace">workspace</option>
            <option value="worktree">worktree</option>
            <option value="checkpoint">checkpoint</option>
          </select>
        </div>
        <div class="field md hidden" id="diff-wt-wrap">
          <label for="diff-wt-name">Worktree</label>
          <select id="diff-wt-name" data-testid="diff-wt-name"></select>
        </div>
        <div class="field md hidden" id="diff-from-wrap">
          <label for="diff-from-ref">From Checkpoint</label>
          <select id="diff-from-ref" data-testid="diff-from-ref"></select>
        </div>
        <div class="field md hidden" id="diff-to-wrap">
          <label for="diff-to-ref">To Checkpoint</label>
          <select id="diff-to-ref" data-testid="diff-to-ref"></select>
        </div>
        <div class="field md" id="diff-base-wrap">
          <label for="diff-base">Base Ref（可选）</label>
          <input id="diff-base" data-testid="diff-base" placeholder="如 HEAD~1 或 main">
        </div>
        <div class="field" id="diff-workdir-wrap">
          <label for="diff-workdir">Workdir（可选）</label>
          <input id="diff-workdir" data-testid="diff-workdir" placeholder="默认主仓库">
        </div>
        <button class="primary" id="diff-load-btn" data-testid="diff-load-btn" type="button">加载 Diff</button>
      </div>
      <div class="muted" id="diff-meta">点击任意代码行可在行内提交 <code>file:line</code> 审查项。</div>
    </div>

    <div class="grid-diff">
      <div class="panel" data-testid="diff-file-list-panel">
        <div class="panel-head">
          <h2>变更文件</h2>
          <span class="hint" id="diff-file-count">0 个文件</span>
        </div>
        <div class="diff-files" id="diff-file-list" data-testid="diff-file-list">
          <div class="muted">暂无 Diff</div>
        </div>
      </div>

      <div class="panel" data-testid="diff-viewer-panel" style="min-width:0;">
        <div class="panel-head">
          <h2>Unified Diff 视图</h2>
          <span class="hint" id="diff-bytes-info">0 bytes</span>
        </div>
        <div class="diff-viewer" id="diff-viewer" data-testid="diff-viewer">
          <div class="muted">点击“加载 Diff”查看工作区、Worktree 或 Checkpoint 变更。</div>
        </div>
      </div>

      <div class="panel" data-testid="findings-panel">
        <div class="panel-head">
          <h2>审查项 (Findings)</h2>
          <select id="findings-filter" data-testid="findings-filter" style="padding:2px 6px;">
            <option value="all">全部</option>
            <option value="open">未闭环 (open)</option>
            <option value="resolved">已处理</option>
          </select>
        </div>
        <div id="findings-list" data-testid="findings-list" style="display:flex;flex-direction:column;gap:8px;max-height:380px;overflow-y:auto;">
          <div class="muted">暂无审查项</div>
        </div>

        <div style="border-top:1px solid var(--line);padding-top:10px;display:flex;flex-direction:column;gap:8px;" data-testid="rework-brief-panel">
          <div style="font-weight:700;font-size:12px;">定向返工清单 (Rework Brief)</div>
          <div class="form-row">
            <div class="field">
              <label for="rework-task-id">task_id（可选）</label>
              <input id="rework-task-id" data-testid="rework-task-id" placeholder="全部任务">
            </div>
            <div class="field">
              <label for="rework-to-harness">to_harness</label>
              <select id="rework-to-harness" data-testid="rework-to-harness"></select>
            </div>
          </div>
          <div class="form-row" style="justify-content:space-between;align-items:center;">
            <div style="display:flex;gap:10px;">
              <label class="chk"><input type="checkbox" id="rework-dispatch" data-testid="rework-dispatch"> dispatch</label>
              <label class="chk"><input type="checkbox" id="rework-force" data-testid="rework-force"> force</label>
            </div>
            <button class="warn sm" id="build-rework-brief-btn" data-testid="build-rework-brief-btn" type="button">生成 / 派发返工</button>
          </div>
          <pre id="rework-brief-output" class="hidden" data-testid="rework-brief-output"></pre>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB 3: TASK DAG & DECISIONS -->
  <section class="tab-pane" data-tab="board" data-testid="pane-board">
    <div id="board-alert" class="inline-alert hidden" role="alert" data-testid="board-alert-banner">
      <span id="board-alert-text"></span>
      <div style="display:flex;gap:6px;">
        <button class="sm warn hidden" id="board-force-retry-btn" data-testid="board-force-retry-btn" type="button">强制移动 (force)</button>
        <button class="sm" id="board-alert-close" type="button">关闭</button>
      </div>
    </div>

    <div class="panel" data-testid="add-task-panel">
      <div class="panel-head">
        <h2>新增 DAG 任务节点</h2>
        <span class="hint" id="board-stats-hint">0 个任务 · 0 个未闭环 BLOCKING</span>
      </div>
      <form id="add-task-form" data-testid="add-task-form">
        <div class="form-row">
          <div class="field" style="flex:2;">
            <label for="task-title">任务标题 (title)</label>
            <input id="task-title" data-testid="task-title" placeholder="例如：实现 SSE 重连与心跳检测" required>
          </div>
          <div class="field sm">
            <label for="task-id">task_id (可选)</label>
            <input id="task-id" data-testid="task-id" placeholder="T-001">
          </div>
          <div class="field md">
            <label for="task-depends-on">前置依赖 (depends_on)</label>
            <input id="task-depends-on" data-testid="task-depends-on" placeholder="逗号分隔，如 T-001,T-002">
          </div>
          <div class="field sm">
            <label for="task-assignee">负责人 (assignee)</label>
            <input id="task-assignee" data-testid="task-assignee" placeholder="claude / codex">
          </div>
          <div class="field sm">
            <label for="task-column">初始列 (column)</label>
            <select id="task-column" data-testid="task-column">
              <option value="backlog">backlog</option>
              <option value="todo" selected>todo</option>
              <option value="in_progress">in_progress</option>
              <option value="in_review">in_review</option>
              <option value="rework">rework</option>
              <option value="blocked">blocked</option>
              <option value="done">done</option>
            </select>
          </div>
          <button class="primary" id="add-task-btn" data-testid="add-task-btn" type="submit">添加任务</button>
        </div>
      </form>
    </div>

    <div class="panel" data-testid="kanban-panel">
      <div class="panel-head">
        <h2>7 列任务看板（Task DAG Kanban）</h2>
        <span class="hint">受 DAG 依赖与 BLOCKING 审查项门禁保护</span>
      </div>
      <div class="kanban-cols" id="kanban-board" data-testid="kanban-board"></div>
    </div>

    <div class="grid-2">
      <div class="panel" data-testid="decisions-panel">
        <div class="panel-head">
          <h2>人工决策队列 (Human Decisions)</h2>
          <span class="hint" id="decisions-count-hint">0 待决策</span>
        </div>
        <form id="add-decision-form" data-testid="add-decision-form">
          <div class="form-row">
            <div class="field" style="flex:2;">
              <label for="decision-question">待决策问题 (question)</label>
              <input id="decision-question" data-testid="decision-question" placeholder="例如：默认采用方案 A 还是方案 B？">
            </div>
            <div class="field md">
              <label for="decision-task-id">关联 task_id</label>
              <input id="decision-task-id" data-testid="decision-task-id" placeholder="可选">
            </div>
          </div>
          <div class="form-row" style="margin-top:6px;">
            <div class="field" style="flex:2;">
              <label for="decision-options">选项（逗号或换行分隔）</label>
              <input id="decision-options" data-testid="decision-options" placeholder="方案A, 方案B">
            </div>
            <div class="field md">
              <label for="decision-recommended">推荐选项</label>
              <input id="decision-recommended" data-testid="decision-recommended" placeholder="默认首项">
            </div>
            <button class="sky" id="add-decision-btn" data-testid="add-decision-btn" type="submit">创建决策</button>
          </div>
        </form>
        <div id="decisions-list" data-testid="decisions-list" style="display:flex;flex-direction:column;gap:8px;max-height:320px;overflow-y:auto;"></div>
      </div>

      <div class="panel" data-testid="learnings-panel">
        <div class="panel-head">
          <h2>复盘经验库 (Learnings &amp; Retro)</h2>
          <span class="hint" id="learnings-count-hint">0 条</span>
        </div>
        <div class="form-row">
          <div class="field" style="flex:2;">
            <label for="retro-lessons">补充手工经验（每行一条，可选）</label>
            <input id="retro-lessons" data-testid="retro-lessons" placeholder="标题: 具体经验教训">
          </div>
          <div class="field sm">
            <label for="retro-tags">tags</label>
            <input id="retro-tags" data-testid="retro-tags" placeholder="sse,auth">
          </div>
          <button class="primary" id="run-retro-btn" data-testid="run-retro-btn" type="button">运行 Retro 提取</button>
        </div>
        <div id="learnings-list" data-testid="learnings-list" style="display:flex;flex-direction:column;gap:6px;max-height:320px;overflow-y:auto;"></div>
      </div>
    </div>
  </section>

  <!-- TAB 4: WORKTREES & CHECKPOINTS -->
  <section class="tab-pane" data-tab="workspace" data-testid="pane-workspace">
    <div class="panel" data-testid="worktrees-section">
      <div class="panel-head">
        <h2>Git Worktrees 与 Arena 多方案对比</h2>
        <span class="hint">支持并行隔离开发、自动执行检查命令并对比差异</span>
      </div>
      <form id="create-wt-form" data-testid="create-wt-form">
        <div class="form-row">
          <div class="field md">
            <label for="wt-name">Worktree 名称 (name)</label>
            <input id="wt-name" data-testid="wt-name" placeholder="如 impl-a">
          </div>
          <div class="field sm">
            <label for="wt-base-ref">base_ref</label>
            <input id="wt-base-ref" data-testid="wt-base-ref" value="HEAD">
          </div>
          <div class="field md">
            <label for="wt-branch">分支名（可选）</label>
            <input id="wt-branch" data-testid="wt-branch" placeholder="自动生成 hl/... 分支">
          </div>
          <button class="primary" id="wt-create-btn" data-testid="wt-create-btn" type="submit">创建 Worktree</button>
        </div>
      </form>

      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>对比</th>
              <th>名称</th>
              <th>分支</th>
              <th>路径</th>
              <th>Dirty</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="worktrees-tbody" data-testid="worktrees-tbody"></tbody>
        </table>
      </div>

      <div class="panel" style="background:var(--bg-elev);" data-testid="arena-compare-panel">
        <div class="form-row">
          <div class="field sm">
            <label for="arena-base-ref">对比基准 (base_ref)</label>
            <input id="arena-base-ref" data-testid="arena-base-ref" placeholder="默认当前 HEAD">
          </div>
          <div class="field" style="flex:2;">
            <label for="arena-check-cmd">验收命令 check_cmd（可选）</label>
            <input id="arena-check-cmd" data-testid="arena-check-cmd" placeholder="例如：python3 -m unittest ...">
          </div>
          <button class="sky" id="arena-compare-btn" data-testid="arena-compare-btn" type="button">Arena Compare 对比所选</button>
        </div>
        <div id="arena-result" data-testid="arena-result"></div>
      </div>
    </div>

    <div class="panel" data-testid="checkpoints-section">
      <div class="panel-head">
        <h2>隐藏 Ref 检查点 (Checkpoints)</h2>
        <span class="hint">不污染 Git 提交历史，支持双点 Diff 与安全回滚</span>
      </div>
      <div class="form-row">
        <div class="field md">
          <label for="chk-label">检查点标签 (label)</label>
          <input id="chk-label" data-testid="chk-label" placeholder="如 before-refactor">
        </div>
        <div class="field">
          <label for="chk-workdir">workdir（可选）</label>
          <input id="chk-workdir" data-testid="chk-workdir" placeholder="默认主仓库">
        </div>
        <button class="primary" id="chk-save-btn" data-testid="chk-save-btn" type="button">保存 Checkpoint</button>
      </div>

      <div class="form-row" style="background:var(--bg-elev);padding:8px 10px;border-radius:6px;border:1px solid var(--line);">
        <div class="field">
          <label for="chk-from-select">From Checkpoint</label>
          <select id="chk-from-select" data-testid="chk-from-select"></select>
        </div>
        <div class="field">
          <label for="chk-to-select">To Checkpoint</label>
          <select id="chk-to-select" data-testid="chk-to-select"></select>
        </div>
        <button class="sky" id="chk-diff-btn" data-testid="chk-diff-btn" type="button">对比两个 Checkpoint</button>
      </div>

      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Ref</th>
              <th>标签</th>
              <th>SHA</th>
              <th>创建时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="checkpoints-tbody" data-testid="checkpoints-tbody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- TAB 5: COORDINATOR, HOOKS & HARNESSES -->
  <section class="tab-pane" data-tab="coordinator" data-testid="pane-coordinator">
    <div class="grid-2">
      <div class="panel" data-testid="context-budget-section">
        <div class="panel-head">
          <h2>上下文预算监控 (Context Budget)</h2>
          <span class="hint">250k 阶段轮换提醒 · 400k 强制轮换红线</span>
        </div>
        <div class="form-row">
          <div class="field sm">
            <label for="ctx-hours">回溯小时 (hours)</label>
            <input id="ctx-hours" data-testid="ctx-hours" type="number" step="0.5" value="3">
          </div>
          <div class="field sm">
            <label for="ctx-over">阈值过滤 (over)</label>
            <input id="ctx-over" data-testid="ctx-over" type="number" placeholder="可选 tokens">
          </div>
          <button class="primary" id="ctx-scan-btn" data-testid="ctx-scan-btn" type="button">扫描 Context</button>
        </div>
        <div style="overflow-x:auto;">
          <table>
            <thead><tr><th>Harness</th><th>Session</th><th>目录</th><th>Context</th><th>建议</th><th>时间</th></tr></thead>
            <tbody id="ctx-tbody" data-testid="ctx-tbody"><tr><td colspan="6" class="muted">点击“扫描 Context”查看会话上下文占用</td></tr></tbody>
          </table>
        </div>
      </div>

      <div class="panel" data-testid="slots-section">
        <div class="panel-head">
          <h2>重型任务互斥槽位 (Heavy-Work Slots)</h2>
          <span class="hint" id="slots-summary-hint">Capacity: -</span>
        </div>
        <div class="form-row">
          <div class="field md">
            <label for="slot-owner">Owner</label>
            <input id="slot-owner" data-testid="slot-owner" placeholder="worker-a">
          </div>
          <div class="field">
            <label for="slot-command">命令 (command)</label>
            <input id="slot-command" data-testid="slot-command" placeholder="cargo test / e2e">
          </div>
          <div class="field sm">
            <label for="slot-ttl">ttl_sec</label>
            <input id="slot-ttl" data-testid="slot-ttl" type="number" value="1800">
          </div>
          <button class="primary" id="slot-request-btn" data-testid="slot-request-btn" type="button">申请 Slot</button>
        </div>
        <div id="slots-list" data-testid="slots-list" style="display:flex;flex-direction:column;gap:6px;"></div>
      </div>
    </div>

    <div class="grid-2">
      <div class="panel" data-testid="coordinator-ops-section">
        <div class="panel-head">
          <h2>协调器自交接与收口检查 (Handover &amp; Wrapup)</h2>
        </div>
        <div class="form-row">
          <div class="field" style="flex:2;">
            <label for="coord-doing-now">当前进展 (doing_now)</label>
            <input id="coord-doing-now" data-testid="coord-doing-now" placeholder="说明当前波次进度...">
          </div>
          <div class="field sm">
            <label for="coord-from-window">from_window</label>
            <input id="coord-from-window" data-testid="coord-from-window" value="coordinator">
          </div>
          <button class="sky" id="coord-handoff-btn" data-testid="coord-handoff-btn" type="button">生成 Handover</button>
        </div>
        <pre id="coord-handoff-output" class="hidden" data-testid="coord-handoff-output"></pre>

        <div class="form-row" style="border-top:1px solid var(--line);padding-top:10px;">
          <div class="field">
            <label for="wrapup-workdir">Wrapup workdir</label>
            <input id="wrapup-workdir" data-testid="wrapup-workdir" placeholder="默认主仓库">
          </div>
          <div class="field sm">
            <label for="wrapup-base">base_ref</label>
            <input id="wrapup-base" data-testid="wrapup-base" placeholder="main">
          </div>
          <div class="field">
            <label for="wrapup-allow">allowlist（逗号分隔）</label>
            <input id="wrapup-allow" data-testid="wrapup-allow" placeholder="scripts/,src/">
          </div>
          <button class="primary" id="coord-wrapup-btn" data-testid="coord-wrapup-btn" type="button">运行 Wrapup 检查</button>
        </div>
        <pre id="coord-wrapup-output" class="hidden" data-testid="coord-wrapup-output"></pre>

        <div style="border-top:1px solid var(--line);padding-top:10px;display:flex;flex-direction:column;gap:8px;">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;">
            <strong>退出策略与熔断器 (Exit Policy)</strong>
            <div style="display:flex;gap:8px;align-items:center;">
              <label class="chk"><input type="checkbox" id="exit-sample-progress" data-testid="exit-sample-progress"> sample_progress</label>
              <button class="sm sky" id="exit-evaluate-btn" data-testid="exit-evaluate-btn" type="button">Evaluate Exit</button>
            </div>
          </div>
          <div class="form-row">
            <div class="field sm">
              <label for="exit-category">category</label>
              <select id="exit-category" data-testid="exit-category">
                <option value="">(选填或使用 supersede)</option>
                <option value="ci_failed">ci_failed</option>
                <option value="review_changes_requested">review_changes_requested</option>
                <option value="verifier_needs_fix">verifier_needs_fix</option>
                <option value="merge_conflict">merge_conflict</option>
                <option value="contract_failed">contract_failed</option>
                <option value="rate_limit_429">rate_limit_429</option>
                <option value="provider_failover">provider_failover</option>
                <option value="network_error">network_error</option>
                <option value="worker_stalled">worker_stalled</option>
                <option value="worker_timeout">worker_timeout</option>
                <option value="capability_boundary">capability_boundary</option>
                <option value="missing_credentials">missing_credentials</option>
                <option value="contract_conflict">contract_conflict</option>
              </select>
            </div>
            <div class="field sm">
              <label for="exit-supersede">supersede</label>
              <select id="exit-supersede" data-testid="exit-supersede">
                <option value="">(无)</option>
                <option value="ci_recovery">ci_recovery</option>
                <option value="contract_passed">contract_passed</option>
                <option value="verifier_pass">verifier_pass</option>
                <option value="merge_ready">merge_ready</option>
                <option value="worker_recovered">worker_recovered</option>
                <option value="delivery_completed">delivery_completed</option>
              </select>
            </div>
            <div class="field">
              <label for="exit-summary">summary</label>
              <input id="exit-summary" data-testid="exit-summary" placeholder="反应事件摘要">
            </div>
            <button class="sm warn" id="exit-react-btn" data-testid="exit-react-btn" type="button">React</button>
          </div>
          <pre id="exit-output" class="hidden" data-testid="exit-output"></pre>
        </div>
      </div>

      <div class="panel" data-testid="harnesses-section">
        <div class="panel-head">
          <h2>已注册模型与成员 (Harnesses)</h2>
          <div style="display:flex;gap:6px;">
            <button class="sm primary" id="harness-scan-btn" data-testid="harness-scan-btn" type="button">Scan</button>
            <button class="sm sky" id="harness-test-btn" data-testid="harness-test-btn" type="button">Probe / Test</button>
            <button class="sm" id="harness-reset-all-btn" data-testid="harness-reset-all-cooldown-btn" type="button">清除全部冷却</button>
          </div>
        </div>
        <div style="overflow-x:auto;">
          <table>
            <thead><tr><th>成员</th><th>类型</th><th>探针状态</th><th>冷却</th><th>操作</th></tr></thead>
            <tbody id="harnesses-tbody" data-testid="harnesses-tbody"></tbody>
          </table>
        </div>
        <pre id="harness-models-output" class="hidden" data-testid="harness-models-output"></pre>
      </div>
    </div>

    <div class="panel" data-testid="hooks-notify-section">
      <div class="panel-head">
        <h2>Hooks 遥测流、配置片段与实时通知 (Hooks &amp; Notifications)</h2>
        <button class="sm sky" id="fetch-hook-snippets-btn" data-testid="fetch-hook-snippets-btn" type="button">获取 Hook Snippets</button>
      </div>
      <div class="grid-2">
        <div>
          <h3 style="margin:0 0 6px;font-size:12px;color:var(--muted);">实时 Hook 事件</h3>
          <div style="max-height:240px;overflow-y:auto;">
            <table>
              <thead><tr><th>时间</th><th>Harness</th><th>事件 / 工具</th><th>状态</th><th>摘要</th></tr></thead>
              <tbody id="hooks-tbody" data-testid="hooks-tbody"></tbody>
            </table>
          </div>
          <pre id="hook-snippets-output" class="hidden" style="margin-top:8px;" data-testid="hook-snippets-output"></pre>
        </div>

        <div style="display:flex;flex-direction:column;gap:8px;">
          <h3 style="margin:0;font-size:12px;color:var(--muted);">实时通知配置 (Notify Config)</h3>
          <div class="form-row">
            <div class="field" style="flex:2;">
              <label for="notify-webhook">webhook_url (Feishu / Lark / Generic)</label>
              <input id="notify-webhook" data-testid="notify-webhook" placeholder="Webhook / Feishu / Lark URL（留空用环境变量）">
            </div>
            <label class="chk" style="padding-bottom:6px;"><input type="checkbox" id="notify-macos" data-testid="notify-macos"> macOS 通知</label>
          </div>
          <div class="form-row">
            <div class="field">
              <label for="notify-events">on_events（逗号分隔）</label>
              <input id="notify-events" data-testid="notify-events" value="run_event,hook_event,ESCALATED">
            </div>
            <button class="primary sm" id="notify-save-btn" data-testid="notify-save-btn" type="button">保存通知配置</button>
          </div>
          <div class="form-row" style="border-top:1px solid var(--line);padding-top:8px;">
            <div class="field md">
              <label for="notify-test-title">测试标题</label>
              <input id="notify-test-title" data-testid="notify-test-title" value="harness-loop 测试通知">
            </div>
            <div class="field">
              <label for="notify-test-msg">测试内容</label>
              <input id="notify-test-msg" data-testid="notify-test-msg" value="来自实时控制台的连通性测试">
            </div>
            <button class="sky sm" id="notify-test-btn" data-testid="notify-test-btn" type="button">发送测试通知</button>
          </div>
        </div>
      </div>
    </div>
  </section>
</main>

<!-- SSE Live Stream Drawer -->
<aside class="sse-drawer hidden" id="sse-drawer" data-testid="sse-drawer">
  <div class="sse-drawer-head">
    <div style="display:flex;align-items:center;gap:8px;">
      <strong>SSE 实时事件流</strong>
      <span class="muted" id="sse-heartbeat" data-testid="sse-heartbeat">等待心跳...</span>
    </div>
    <div style="display:flex;gap:6px;">
      <button class="sm" id="sse-reconnect-btn" data-testid="sse-reconnect-btn" type="button">重连</button>
      <button class="sm" id="sse-clear-btn" type="button">清空</button>
      <button class="sm" id="sse-close-btn" type="button">收起</button>
    </div>
  </div>
  <div class="sse-drawer-body" id="sse-log-drawer" data-testid="sse-log-drawer"></div>
</aside>

<!-- Init Run Modal (Non-blocking inline overlay) -->
<div class="modal-backdrop hidden" id="init-modal" data-testid="init-modal">
  <div class="modal-card">
    <div class="panel-head">
      <h2>初始化协作 Run</h2>
      <button class="sm" id="init-modal-close" type="button">关闭</button>
    </div>
    <form id="init-run-form" data-testid="init-run-form">
      <div class="form-row">
        <div class="field">
          <label for="init-slug">slug (必填)</label>
          <input id="init-slug" data-testid="init-slug" value="workbench-run" required>
        </div>
        <div class="field">
          <label for="init-title">title (可选)</label>
          <input id="init-title" data-testid="init-title" placeholder="任务标题">
        </div>
      </div>
      <div class="form-row" style="margin-top:8px;">
        <div class="field sm">
          <label for="init-complexity">complexity</label>
          <select id="init-complexity" data-testid="init-complexity">
            <option value="simple">simple</option>
            <option value="complex" selected>complex</option>
          </select>
        </div>
        <div class="field sm">
          <label for="init-max-rounds">max_rounds</label>
          <input id="init-max-rounds" data-testid="init-max-rounds" type="number" value="3">
        </div>
      </div>
      <div class="form-row" style="margin-top:8px;">
        <div class="field sm">
          <label for="init-architect">architect</label>
          <input id="init-architect" data-testid="init-architect" placeholder="agy">
        </div>
        <div class="field sm">
          <label for="init-executor">executor</label>
          <input id="init-executor" data-testid="init-executor" placeholder="claude">
        </div>
        <div class="field sm">
          <label for="init-verifier">verifier</label>
          <input id="init-verifier" data-testid="init-verifier" placeholder="codex">
        </div>
      </div>
      <div class="form-row" style="margin-top:12px;justify-content:flex-end;">
        <button class="sm" id="init-cancel-btn" type="button">取消</button>
        <button class="primary" id="init-submit-btn" data-testid="init-submit-btn" type="submit">创建 Run</button>
      </div>
    </form>
  </div>
</div>

<div class="toast-stack" id="toast-stack" data-testid="toast-stack"></div>

<script>
window.__HL_TOKEN__ = __HL_UI_TOKEN__;

(function () {
  "use strict";

  const COLUMNS = ["backlog", "todo", "in_progress", "in_review", "rework", "blocked", "done"];
  const COLUMN_LABELS = {
    backlog: "待规划 backlog",
    todo: "待开始 todo",
    in_progress: "进行中 in_progress",
    in_review: "待审查 in_review",
    rework: "返工中 rework",
    blocked: "已阻塞 blocked",
    done: "已完成 done"
  };

  const state = {
    tab: "threads",
    composerMode: "cast",
    selectedJobId: "",
    liveLogs: {},
    diffData: null,
    activeDiffFile: "",
    inlineCommentTarget: null,
    pendingConfirm: "",
    pendingForceMove: null,
    prevTaskColumns: {},
    refreshSeq: 0,
    sseCount: 0,
    sseSource: null,
    refreshTimer: null,
    data: {
      has_active_run: false,
      repo: "",
      run_id: "",
      slug: "",
      phase: "STANDALONE",
      round: 0,
      max_rounds: 0,
      jobs: [],
      live_runs: [],
      runs: [],
      scenes: [],
      harnesses: { me: "", members: {}, tested: {}, cooldowns: {} },
      board: { tasks: [], by_column: {}, findings: [], decisions: [] },
      worktrees: [],
      checkpoints: [],
      hooks: { sessions: {}, recent_events: [] },
      slots: { capacity: 1, holders: [], queue: [] },
      learnings: [],
      exit_policy: {},
      notify_config: {}
    }
  };

  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v === undefined || v === null ? "" : v).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"
  }[c]));

  function toList(val) {
    if (Array.isArray(val)) return val;
    if (val && typeof val === "object") return Object.values(val);
    return [];
  }

  function notifyToast(msg, kind) {
    const stack = $("toast-stack");
    const node = document.createElement("div");
    node.className = "toast " + (kind || "ok");
    const txt = document.createElement("span");
    txt.textContent = String(msg || "");
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "sm";
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", () => node.remove());
    node.appendChild(txt);
    node.appendChild(closeBtn);
    stack.appendChild(node);
    setTimeout(() => { if (node.parentNode) node.remove(); }, 5500);
  }

  function showGlobalAlert(msg, kind) {
    const box = $("global-alert");
    $("global-alert-text").textContent = String(msg || "");
    box.className = "inline-alert " + (kind || "");
  }

  function hideGlobalAlert() {
    $("global-alert").classList.add("hidden");
  }

  async function apiFetch(url, opts) {
    const options = Object.assign({ method: "GET" }, opts || {});
    const headers = Object.assign({}, options.headers || {});
    const method = (options.method || "GET").toUpperCase();
    if (method !== "GET" || url.indexOf("/api/hooks/snippets") === 0) {
      headers["X-HL-Token"] = window.__HL_TOKEN__;
    }
    if (options.body !== undefined && typeof options.body !== "string") {
      headers["Content-Type"] = "application/json; charset=utf-8";
      options.body = JSON.stringify(options.body);
    }
    options.headers = headers;
    const res = await fetch(url, options);
    let data = null;
    const raw = await res.text();
    try {
      data = raw ? JSON.parse(raw) : {};
    } catch (_e) {
      data = { ok: res.ok, raw: raw };
    }
    if (!res.ok || (data && data.ok === false)) {
      const err = new Error((data && data.error) || ("HTTP " + res.status));
      err.status = res.status;
      err.code = data && data.code ? data.code : "";
      err.data = data;
      throw err;
    }
    return data || {};
  }

  function switchTab(tabName) {
    state.tab = tabName;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-pane").forEach((p) => {
      p.classList.toggle("active", p.dataset.tab === tabName);
    });
  }

  function setSseStatus(label, cls) {
    const pill = $("sse-status");
    pill.className = "pill " + cls;
    $("sse-status-text").textContent = label;
  }

  function appendSseDrawer(eventType, payload) {
    state.sseCount += 1;
    $("sse-count-badge").textContent = String(state.sseCount);
    const drawer = $("sse-log-drawer");
    const row = document.createElement("div");
    const ts = (payload && payload.ts) ? String(payload.ts).slice(11, 19) : new Date().toTimeString().slice(0, 8);
    let summary = "";
    if (eventType === "run_event") {
      summary = `[${payload.subtype || "run"}] ${payload.job_id || ""} ${payload.harness || ""} ${payload.status || ""} ${payload.line || ""}`;
    } else if (eventType === "hook_event") {
      const e = payload.entry || payload;
      summary = `[hook] ${e.harness || ""} ${e.event_type || ""} ${e.tool_name || ""} -> ${e.status || ""}`;
    } else if (eventType === "board_event") {
      summary = `[board] ${payload.action || "updated"}`;
    } else if (eventType === "coordinator_event") {
      summary = `[coord] ${payload.action || "updated"}`;
    } else {
      summary = `[${eventType}]`;
    }
    row.textContent = `${ts} ${summary}`;
    drawer.appendChild(row);
    while (drawer.childElementCount > 120) {
      drawer.removeChild(drawer.firstChild);
    }
    drawer.scrollTop = drawer.scrollHeight;
  }

  function snapshotDrafts(container) {
    const drafts = { byId: {}, arenaChecked: new Set(), activeId: "", selStart: null, selEnd: null };
    if (!container) return drafts;
    const active = document.activeElement;
    if (active && container.contains(active) && active.id) {
      drafts.activeId = active.id;
      if (typeof active.selectionStart === "number") {
        drafts.selStart = active.selectionStart;
        drafts.selEnd = active.selectionEnd;
      }
    }
    container.querySelectorAll("select[id], input[id], textarea[id]").forEach((el) => {
      if (el.type === "checkbox" || el.type === "radio") {
        drafts.byId[el.id] = { checked: el.checked };
      } else {
        drafts.byId[el.id] = { value: el.value };
      }
    });
    container.querySelectorAll(".arena-wt-chk").forEach((el) => {
      if (el.checked && el.value) drafts.arenaChecked.add(el.value);
    });
    return drafts;
  }

  function restoreDrafts(container, drafts, skipIds) {
    if (!container || !drafts) return;
    const skip = skipIds || new Set();
    Object.keys(drafts.byId).forEach((id) => {
      if (skip.has(id)) return;
      const el = document.getElementById(id);
      if (!el || !container.contains(el)) return;
      const saved = drafts.byId[id];
      if (el.type === "checkbox" || el.type === "radio") {
        if (saved.checked !== undefined) el.checked = Boolean(saved.checked);
      } else if (el.tagName === "SELECT") {
        if (saved.value !== undefined && Array.from(el.options).some((o) => o.value === saved.value)) {
          el.value = saved.value;
        }
      } else if (saved.value !== undefined) {
        el.value = saved.value;
      }
    });
    if (drafts.arenaChecked && drafts.arenaChecked.size > 0) {
      container.querySelectorAll(".arena-wt-chk").forEach((el) => {
        if (drafts.arenaChecked.has(el.value)) el.checked = true;
      });
    }
    if (drafts.activeId && !skip.has(drafts.activeId)) {
      const focusEl = document.getElementById(drafts.activeId);
      if (focusEl && container.contains(focusEl)) {
        focusEl.focus();
        if (typeof drafts.selStart === "number" && typeof focusEl.setSelectionRange === "function") {
          try { focusEl.setSelectionRange(drafts.selStart, drafts.selEnd); } catch (_e) {}
        }
      }
    }
  }

  function scheduleRefresh() {
    if (state.refreshTimer) return;
    state.refreshTimer = setTimeout(() => {
      state.refreshTimer = null;
      refreshState().catch(() => {});
    }, 250);
  }

  async function refreshState() {
    const seq = ++state.refreshSeq;
    const data = await apiFetch("/api/state");
    if (seq !== state.refreshSeq) return;
    applyState(data);
  }

  function applyState(data) {
    if (!data || typeof data !== "object") return;
    state.data = Object.assign({}, state.data, data);
    renderAll();
  }

  function renderAll() {
    renderHeader();
    renderThreads();
    renderComposerSelectors();
    renderDiffSelectors();
    renderFindings();
    renderBoard();
    renderWorktrees();
    renderCheckpoints();
    renderCoordinator();
    renderHarnesses();
    renderHooksAndNotify();
  }

  function renderHeader() {
    const d = state.data;
    $("wb-repo").textContent = d.repo || "(未指定仓库)";
    const active = d.has_active_run !== false && Boolean(d.run_id);
    $("standalone-badge").classList.toggle("hidden", active);
    $("quick-init-btn").classList.toggle("hidden", active);

    const runSw = $("run-switcher");
    const prevRun = runSw.value;
    const runs = toList(d.runs);
    const runOpts = [];
    if (active) {
      runOpts.push(`<option value="${esc(d.run_id)}">${esc(d.slug || d.run_id)} (${esc(d.run_id)})</option>`);
    } else {
      runOpts.push(`<option value="">未初始化 Run (Standalone)</option>`);
    }
    runs.forEach((r) => {
      const rid = typeof r === "string" ? r : (r.run_id || "");
      if (!rid || rid === d.run_id) return;
      const lbl = typeof r === "string" ? r : `${r.slug || rid} (${rid}) · ${r.phase || ""}`;
      runOpts.push(`<option value="${esc(rid)}">${esc(lbl)}</option>`);
    });
    runSw.innerHTML = runOpts.join("");
    if (prevRun && Array.from(runSw.options).some((o) => o.value === prevRun)) runSw.value = prevRun;

    const ph = d.phase || (active ? "ACTIVE" : "STANDALONE");
    const phPill = $("phase-pill");
    phPill.textContent = "Phase: " + ph;
    phPill.className = "pill " + (ph === "DONE" ? "ok" : (ph === "ESCALATED" || ph === "ABORTED" ? "danger" : "sky"));

    $("round-pill").textContent = active ? `Round: ${d.round || 0}/${d.max_rounds || 0}` : "Round: -";
    const cb = ((d.exit_policy || {}).circuit_breaker || {}).state || "CLOSED";
    const cbPill = $("cb-pill");
    cbPill.textContent = "Circuit: " + cb;
    cbPill.className = "pill " + (cb === "CLOSED" ? "ok" : (cb === "HALF_OPEN" ? "warn" : "danger"));

    const hMe = ((d.harnesses || {}).me) || "local";
    const sl = (d.slots && d.slots.state) ? d.slots.state : (d.slots || {});
    const holders = (sl.holders || []).length;
    const cap = sl.capacity || 1;
    $("host-slot-pill").textContent = `宿主: ${hMe} · Slots: ${holders}/${cap}`;
  }

  function combinedThreads() {
    const d = state.data;
    const map = new Map();
    toList(d.jobs).forEach((j) => {
      const id = String(j.job_id || j.run_key || "");
      if (!id) return;
      map.set(id, Object.assign({ _source: "job" }, j, { id: id }));
    });
    toList(d.live_runs).forEach((lr) => {
      const id = String(lr.run_key || lr.job_id || "");
      if (!id) return;
      const prev = map.get(id) || {};
      map.set(id, Object.assign(prev, { _source: "live_run" }, lr, { id: id }));
    });
    return Array.from(map.values()).reverse();
  }

  function statusClass(st) {
    const u = String(st || "").toUpperCase();
    if (u === "COMPLETED" || u === "OK" || u === "DONE") return "ok";
    if (u === "RUNNING" || u === "STARTING" || u === "ACTIVE") return "accent";
    if (u === "CANCELLED" || u === "TIMEOUT" || u === "STALLED") return "warn";
    if (u === "FAILED" || u === "ERROR") return "danger";
    return "";
  }

  function renderThreads() {
    const items = combinedThreads();
    $("badge-threads").textContent = String(items.length);
    $("threads-summary").textContent = items.length + " 项";
    const list = $("thread-list");
    if (!items.length) {
      list.innerHTML = '<div class="muted">暂无线程，右侧可发起 Cast 或 Delegate。</div>';
    } else {
      list.innerHTML = items.map((t) => {
        const sel = t.id === state.selectedJobId ? " selected" : "";
        const st = t.status || "UNKNOWN";
        const badge = t.scene ? `cast:${t.scene}` : (t.harness || t.kind || "worker");
        const target = Array.isArray(t.targets) ? t.targets.join(",") : (t.harness || t.to || "");
        return `<button type="button" class="thread-item${sel}" data-action="select-thread" data-job-id="${esc(t.id)}" data-testid="thread-item-${esc(t.id)}">
          <div class="top">
            <code style="overflow:hidden;text-overflow:ellipsis;">${esc(t.id)}</code>
            <span class="pill ${statusClass(st)}">${esc(st)}</span>
          </div>
          <div class="muted" style="display:flex;justify-content:space-between;width:100%;font-size:11px;">
            <span>${esc(badge)}${target ? " → " + esc(target) : ""}</span>
            <span>${esc(t.wave || t.label || "")}</span>
          </div>
        </button>`;
      }).join("");
    }
    renderSelectedThread();
  }

  function renderSelectedThread() {
    const id = state.selectedJobId;
    const item = combinedThreads().find((t) => t.id === id);
    if (!id || !item) {
      $("selected-thread-title").textContent = "未选择线程";
      $("selected-thread-meta").textContent = "点击左侧线程查看实时输出日志、Tool Calls、续聊或切换模型";
      return;
    }
    $("selected-thread-title").textContent = `${id} (${item.status || "-"})`;
    $("selected-thread-meta").textContent = `harness=${item.harness || (item.targets || []).join(",") || "-"} · mode=${item.mode || item.scene || "-"} · workdir=${item.workdir || item.folder || "-"}`;
    const logsEl = $("thread-logs");
    const lines = state.liveLogs[id] || [];
    if (!lines.length) {
      logsEl.innerHTML = '<div class="muted">暂无输出日志（运行中任务将通过 SSE 实时推送）。</div>';
    } else {
      logsEl.innerHTML = lines.map((entry) => {
        const text = typeof entry === "string" ? entry : (entry.line || entry.text || JSON.stringify(entry));
        const kind = (typeof entry === "object" && entry) ? String(entry.kind || entry.subtype || entry.stream || "") : "";
        const cls = kind.indexOf("tool") >= 0 || text.indexOf("[acp:tool]") >= 0 ? "tool"
          : (kind.indexOf("err") >= 0 || kind.indexOf("fail") >= 0 ? "err"
          : (kind.indexOf("cast") >= 0 || kind.indexOf("job") >= 0 ? "sys" : ""));
        return `<div class="log-line ${cls}">${esc(text)}</div>`;
      }).join("");
      logsEl.scrollTop = logsEl.scrollHeight;
    }
  }

  async function selectThread(jobId) {
    state.selectedJobId = jobId;
    renderThreads();
    try {
      const res = await apiFetch(`/api/runs/${encodeURIComponent(jobId)}/logs?tail=200`);
      const buf = [];
      toList(res.entries).forEach((e) => buf.push(e));
      if (res.reply) buf.push({ kind: "sys", text: "[reply]\n" + res.reply });
      if (res.dialogue_tail) buf.push({ kind: "sys", text: "[dialogue_tail]\n" + res.dialogue_tail });
      state.liveLogs[jobId] = buf;
      renderSelectedThread();
    } catch (err) {
      notifyToast("加载日志失败: " + err.message, "warn");
    }
  }

  function renderComposerSelectors() {
    const d = state.data;
    const scenes = toList(d.scenes);
    const sceneSel = $("cast-scene");
    const prevScene = sceneSel.value;
    const fallbackScenes = ["plan", "check", "work", "review", "ask"];
    const sceneList = scenes.length ? scenes : fallbackScenes.map((s) => ({ id: s, name: s }));
    sceneSel.innerHTML = sceneList.map((s) => `<option value="${esc(s.id)}">${esc(s.id)} · ${esc(s.name || s.id)}</option>`).join("");
    if (prevScene && sceneList.some((s) => s.id === prevScene)) sceneSel.value = prevScene;

    const membersObj = (d.harnesses && d.harnesses.members) ? d.harnesses.members : {};
    const names = Object.keys(membersObj);
    const allTargets = names.length ? names : ["claude", "codex", "agy"];

    const fillSelect = (el, includeAuto) => {
      const prev = el.value;
      const opts = includeAuto ? ['<option value="">自动路由 (按场景默认)</option>'] : [];
      allTargets.forEach((m) => opts.push(`<option value="${esc(m)}">${esc(m)}</option>`));
      el.innerHTML = opts.join("");
      if (prev && (allTargets.includes(prev) || (includeAuto && prev === ""))) el.value = prev;
    };
    fillSelect($("cast-to"), true);
    fillSelect($("delegate-to"), false);
    fillSelect($("switch-to-harness"), false);
    fillSelect($("rework-to-harness"), true);
  }

  function renderDiffSelectors() {
    const d = state.data;
    const wtSel = $("diff-wt-name");
    const prevWt = wtSel.value;
    const wts = toList(d.worktrees);
    wtSel.innerHTML = wts.map((w) => `<option value="${esc(w.name)}">${esc(w.name)} (${esc(w.branch || "detached")})</option>`).join("") || '<option value="">无 worktree</option>';
    if (prevWt && wts.some((w) => w.name === prevWt)) wtSel.value = prevWt;

    const chks = toList(d.checkpoints);
    const chkOpts = chks.map((c) => {
      const lbl = (c.meta && c.meta.label) ? c.meta.label : c.ref.split("/").pop();
      return `<option value="${esc(c.ref)}">${esc(lbl)} (${esc((c.sha || "").slice(0, 7))})</option>`;
    }).join("") || '<option value="">无 checkpoint</option>';
    ["diff-from-ref", "diff-to-ref", "chk-from-select", "chk-to-select"].forEach((id) => {
      const el = $(id);
      const prev = el.value;
      el.innerHTML = chkOpts;
      if (prev && chks.some((c) => c.ref === prev)) el.value = prev;
    });
    if (chks.length >= 2 && !$("chk-from-select").dataset.initDone) {
      $("chk-from-select").value = chks[1].ref;
      $("chk-to-select").value = chks[0].ref;
      $("chk-from-select").dataset.initDone = "1";
    }
    syncDiffScopeFields();
  }

  function syncDiffScopeFields() {
    const sc = $("diff-scope").value;
    $("diff-wt-wrap").classList.toggle("hidden", sc !== "worktree");
    $("diff-from-wrap").classList.toggle("hidden", sc !== "checkpoint");
    $("diff-to-wrap").classList.toggle("hidden", sc !== "checkpoint");
    $("diff-base-wrap").classList.toggle("hidden", sc === "checkpoint");
    $("diff-workdir-wrap").classList.toggle("hidden", sc !== "workspace");
  }

  async function loadDiff() {
    const sc = $("diff-scope").value;
    const params = new URLSearchParams();
    params.set("scope", sc);
    if (sc === "worktree") {
      if ($("diff-wt-name").value) params.set("name", $("diff-wt-name").value);
      if ($("diff-base").value.trim()) params.set("base", $("diff-base").value.trim());
    } else if (sc === "checkpoint") {
      if ($("diff-from-ref").value) params.set("from_ref", $("diff-from-ref").value);
      if ($("diff-to-ref").value) params.set("to_ref", $("diff-to-ref").value);
    } else {
      if ($("diff-base").value.trim()) params.set("base", $("diff-base").value.trim());
      if ($("diff-workdir").value.trim()) params.set("workdir", $("diff-workdir").value.trim());
    }
    const res = await apiFetch("/api/diff?" + params.toString());
    state.diffData = res;
    state.inlineCommentTarget = null;
    renderDiff();
  }

  function renderDiff() {
    const d = state.diffData;
    const filesEl = $("diff-file-list");
    const viewEl = $("diff-viewer");
    if (!d) return;
    const files = toList(d.files);
    $("diff-file-count").textContent = `${files.length} 个文件`;
    $("diff-bytes-info").textContent = `${d.bytes || 0} bytes${d.truncated ? " (已截断)" : ""}`;
    if (!files.length) {
      filesEl.innerHTML = '<div class="muted">当前范围无文件变更</div>';
      viewEl.innerHTML = '<div class="muted">暂无 Diff 内容</div>';
      return;
    }
    if (!state.activeDiffFile || !files.some((f) => f.path === state.activeDiffFile)) {
      state.activeDiffFile = files[0].path;
    }
    filesEl.innerHTML = files.map((f) => {
      const act = f.path === state.activeDiffFile ? " active" : "";
      const tag = f.is_untracked ? "UNTRACKED" : (f.status || "M");
      return `<button type="button" class="diff-file-btn${act}" data-action="jump-diff-file" data-file="${esc(f.path)}">
        <span class="mono" style="overflow:hidden;text-overflow:ellipsis;">${esc(f.path)}</span>
        <span class="pill">${esc(tag)}</span>
      </button>`;
    }).join("");

    const tasks = toList((state.data.board || {}).tasks);
    const taskOpts = ['<option value="">不关联任务</option>']
      .concat(tasks.map((t) => `<option value="${esc(t.id)}">${esc(t.id)} · ${esc(t.title)}</option>`))
      .join("");

    viewEl.innerHTML = files.map((f) => {
      const hunks = toList(f.hunks);
      const hunksHtml = hunks.map((h, hIdx) => {
        const linesHtml = toList(h.lines).map((ln, lIdx) => {
          const t = ln.type || "ctx";
          const sign = t === "add" ? "+" : (t === "del" ? "-" : " ");
          const targetLine = ln.new_line || ln.old_line || 0;
          let inlineHtml = "";
          if (
            state.inlineCommentTarget &&
            state.inlineCommentTarget.file === f.path &&
            Number(state.inlineCommentTarget.hunkIdx) === hIdx &&
            Number(state.inlineCommentTarget.lineIdx) === lIdx
          ) {
            inlineHtml = `<div class="inline-comment-box" data-testid="inline-finding-form">
              <div style="display:flex;justify-content:space-between;align-items:center;">
                <strong>行内审查批注：<code>${esc(f.path)}:${esc(targetLine)}</code></strong>
                <button class="sm" type="button" data-action="close-inline-finding">取消</button>
              </div>
              <div class="form-row">
                <div class="field sm">
                  <label>severity</label>
                  <select id="inline-finding-severity" data-testid="finding-severity">
                    <option value="BLOCKING">BLOCKING</option>
                    <option value="NON-BLOCKING">NON-BLOCKING</option>
                    <option value="TECH-DEBT">TECH-DEBT</option>
                  </select>
                </div>
                <div class="field">
                  <label>root_cause</label>
                  <input id="inline-finding-rc" data-testid="finding-root-cause" placeholder="例如：missing_validation">
                </div>
                <div class="field">
                  <label>task_id</label>
                  <select id="inline-finding-task" data-testid="finding-task-id">${taskOpts}</select>
                </div>
              </div>
              <div class="field">
                <label>审查说明 (summary)</label>
                <textarea id="inline-finding-summary" data-testid="finding-summary" placeholder="描述具体缺陷与修改建议..."></textarea>
              </div>
              <div style="display:flex;justify-content:flex-end;gap:8px;">
                <button class="primary sm" type="button" data-action="submit-inline-finding" data-testid="finding-submit">提交 Finding</button>
              </div>
            </div>`;
          }
          return `<div class="diff-line ${esc(t)}" data-action="open-diff-comment" data-file="${esc(f.path)}" data-line="${esc(targetLine)}" data-hunk-idx="${hIdx}" data-line-idx="${lIdx}" data-line-type="${esc(t)}" data-testid="diff-line-${esc(targetLine)}">
            <span class="diff-ln">${ln.old_line || ""}</span>
            <span class="diff-ln">${ln.new_line || ""}</span>
            <span class="diff-sign">${sign}</span>
            <span class="diff-txt">${esc(ln.text || "")}</span>
          </div>${inlineHtml}`;
        }).join("");
        return `<div class="hunk-hdr">${esc(h.header || "@@")}</div>${linesHtml}`;
      }).join("") || '<div class="muted" style="padding:8px;">(二进制或空内容)</div>';

      return `<div class="diff-file-block" id="diff-file-${esc(f.path)}" data-diff-file-block="${esc(f.path)}">
        <div class="diff-file-header">
          <span>${esc(f.path)}</span>
          <span class="pill">${esc(f.is_untracked ? "untracked" : (f.status || "modified"))}</span>
        </div>
        ${hunksHtml}
      </div>`;
    }).join("");
  }

  function renderFindings() {
    const board = state.data.board || {};
    const findings = toList(board.findings);
    const openBlocking = board.open_blocking_findings || 0;
    $("badge-findings").textContent = String(openBlocking || findings.filter((f) => f.status === "open").length);

    const filter = $("findings-filter").value;
    const filtered = findings.filter((f) => {
      if (filter === "open") return f.status === "open";
      if (filter === "resolved") return f.status !== "open";
      return true;
    });
    const list = $("findings-list");
    const drafts = snapshotDrafts(list);
    if (!filtered.length) {
      list.innerHTML = '<div class="muted">暂无符合条件的审查项</div>';
      return;
    }
    list.innerHTML = filtered.map((f) => {
      const sevCls = f.severity === "BLOCKING" ? "danger" : (f.severity === "NON-BLOCKING" ? "warn" : "purple");
      const stCls = f.status === "open" ? "warn" : "ok";
      const resolveBox = f.status === "open" ? `
        <div class="form-row" style="margin-top:4px;">
          <select id="res-status-${esc(f.id)}" style="padding:3px 6px;">
            <option value="fixed">fixed</option>
            <option value="wontfix">wontfix</option>
            <option value="deferred">deferred</option>
          </select>
          <input id="res-note-${esc(f.id)}" style="flex:1;padding:3px 6px;" placeholder="解决说明 (可选)">
          <button class="primary sm" type="button" data-action="resolve-finding" data-finding-id="${esc(f.id)}" data-testid="resolve-finding-${esc(f.id)}">Resolve</button>
        </div>` : `<div class="muted">处理结果: ${esc(f.resolution || f.status)}</div>`;
      return `<div class="task-card" data-testid="finding-card-${esc(f.id)}">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:4px;">
          <code>${esc(f.id)}</code>
          <div style="display:flex;gap:4px;">
            <span class="pill ${sevCls}">${esc(f.severity)}</span>
            <span class="pill ${stCls}">${esc(f.status)}</span>
          </div>
        </div>
        <div class="mono" style="font-size:11px;color:var(--sky);">${esc(f.file)}:${esc(f.line || 0)}</div>
        <div>${esc(f.summary)}</div>
        <div class="muted" style="font-size:11px;">根因: <code>${esc(f.root_cause || "unspecified")}</code>${f.task_id ? " · 任务: " + esc(f.task_id) : ""}</div>
        ${resolveBox}
      </div>`;
    }).join("");
    restoreDrafts(list, drafts);
  }

  function showBoardAlert(msg, taskId, toCol) {
    const box = $("board-alert");
    $("board-alert-text").textContent = msg;
    const retryBtn = $("board-force-retry-btn");
    if (taskId && toCol) {
      state.pendingForceMove = { taskId: taskId, toCol: toCol };
      retryBtn.classList.remove("hidden");
    } else {
      state.pendingForceMove = null;
      retryBtn.classList.add("hidden");
    }
    box.classList.remove("hidden");
  }

  function renderBoard() {
    const board = state.data.board || {};
    const tasks = toList(board.tasks);
    const findings = toList(board.findings);
    const byCol = board.by_column || {};
    const taskStatus = {};
    tasks.forEach((t) => { taskStatus[t.id] = t.column; });

    $("board-stats-hint").textContent = `${tasks.length} 个任务 · ${board.open_blocking_findings || 0} 个未闭环 BLOCKING`;

    const colKeys = COLUMNS.slice();
    Object.keys(byCol).forEach((k) => { if (!colKeys.includes(k)) colKeys.push(k); });

    const boardEl = $("kanban-board");
    const boardDrafts = snapshotDrafts(boardEl);
    const skipMoveIds = new Set();
    tasks.forEach((t) => {
      if (state.prevTaskColumns[t.id] !== undefined && state.prevTaskColumns[t.id] !== t.column) {
        skipMoveIds.add("move-select-" + t.id);
      }
    });

    boardEl.innerHTML = colKeys.map((col) => {
      const colTasks = toList(byCol[col] || tasks.filter((t) => t.column === col));
      const cardsHtml = colTasks.map((t) => {
        const deps = toList(t.depends_on);
        const depsBadges = deps.map((dep) => {
          const met = taskStatus[dep] === "done";
          return `<span class="pill ${met ? "ok" : "warn"}" title="前置依赖">${met ? "✓" : "⏳"} ${esc(dep)}</span>`;
        }).join("");
        const openF = findings.filter((f) => f.task_id === t.id && f.status === "open");
        const openB = openF.filter((f) => f.severity === "BLOCKING").length;
        const findingBadge = openF.length
          ? `<span class="pill ${openB ? "danger" : "warn"}">Findings: ${openF.length}${openB ? ` (${openB} BLOCKING)` : ""}</span>`
          : "";
        const moveOpts = colKeys.map((c) => `<option value="${esc(c)}"${c === col ? " selected" : ""}>${esc(c)}</option>`).join("");
        return `<div class="task-card" data-testid="task-card-${esc(t.id)}">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <code>${esc(t.id)}</code>
            <span class="muted" style="font-size:11px;">${esc(t.assignee || "未指派")}</span>
          </div>
          <div class="task-title">${esc(t.title)}</div>
          <div class="task-badges">${depsBadges}${findingBadge}</div>
          <div style="display:flex;gap:4px;margin-top:4px;">
            <select id="move-select-${esc(t.id)}" data-testid="move-select-${esc(t.id)}" style="flex:1;padding:3px 5px;font-size:11px;">${moveOpts}</select>
            <button class="sm sky" type="button" data-action="move-task" data-task-id="${esc(t.id)}" data-testid="move-btn-${esc(t.id)}">移动</button>
          </div>
        </div>`;
      }).join("") || '<div class="muted" style="font-size:11px;">空</div>';

      return `<div class="kanban-col" data-column="${esc(col)}" data-testid="board-col-${esc(col)}">
        <div class="kanban-col-head">
          <span>${esc(COLUMN_LABELS[col] || col)}</span>
          <span class="tab-badge">${colTasks.length}</span>
        </div>
        ${cardsHtml}
      </div>`;
    }).join("");
    restoreDrafts(boardEl, boardDrafts, skipMoveIds);
    const nextCols = {};
    tasks.forEach((t) => { nextCols[t.id] = t.column; });
    state.prevTaskColumns = nextCols;

    // Decisions
    const decisions = toList(board.decisions);
    const pendingDecs = decisions.filter((d) => d.status === "pending");
    $("badge-decisions").textContent = String(pendingDecs.length);
    $("decisions-count-hint").textContent = `${pendingDecs.length} 待决策 / ${decisions.length} 总计`;
    $("decisions-list").innerHTML = decisions.map((dec) => {
      const isPending = dec.status === "pending";
      const optsHtml = isPending ? toList(dec.options).map((opt, idx) => {
        const isRec = opt === dec.recommended;
        return `<button type="button" class="sm ${isRec ? "primary" : ""}" data-action="resolve-decision" data-decision-id="${esc(dec.id)}" data-choice="${esc(opt)}" data-testid="resolve-decision-${esc(dec.id)}-${idx}">${isRec ? "★ " : ""}${esc(opt)}</button>`;
      }).join("") : `<span class="pill ok">已决策: ${esc(dec.choice)}</span>`;
      return `<div class="task-card" data-testid="decision-card-${esc(dec.id)}">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <code>${esc(dec.id)}</code>
          <span class="pill ${isPending ? "warn" : "ok"}">${esc(dec.status)}</span>
        </div>
        <div style="font-weight:600;">${esc(dec.question)}</div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:4px;">${optsHtml}</div>
      </div>`;
    }).join("") || '<div class="muted">暂无待决策项</div>';

    // Learnings
    const learnings = toList(state.data.learnings);
    $("learnings-count-hint").textContent = `${learnings.length} 条`;
    $("learnings-list").innerHTML = learnings.slice().reverse().map((lr) => {
      const tags = toList(lr.tags).map((tg) => `<span class="pill">${esc(tg)}</span>`).join("");
      return `<div class="task-card">
        <div style="display:flex;justify-content:space-between;gap:6px;">
          <strong><code>${esc(lr.id || "-")}</code> ${esc(lr.title || "")}</strong>
          <span class="muted" style="font-size:11px;">${esc(lr.run_id || "")}</span>
        </div>
        <div>${esc(lr.lesson || "")}</div>
        <div class="task-badges">${tags}</div>
      </div>`;
    }).join("") || '<div class="muted">暂无复盘经验记录</div>';
  }

  function renderWorktrees() {
    const wts = toList(state.data.worktrees);
    $("badge-worktrees").textContent = String(wts.length);
    const tbody = $("worktrees-tbody");
    const drafts = snapshotDrafts(tbody);
    if (!wts.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="muted">暂无 Git Worktree</td></tr>';
      return;
    }
    tbody.innerHTML = wts.map((w) => {
      const isMain = Boolean(w.is_main);
      const dirty = Number(w.dirty_files || 0);
      const confirmKey = "wt-clean:" + w.name;
      const cleanUi = state.pendingConfirm === confirmKey
        ? `<span class="confirm-inline">
             <button type="button" class="sm danger" data-action="confirm-cleanup-wt" data-name="${esc(w.name)}" data-testid="wt-cleanup-confirm-${esc(w.name)}">确认清理</button>
             <button type="button" class="sm" data-action="cancel-confirm">取消</button>
           </span>`
        : `<button type="button" class="sm danger" data-action="ask-cleanup-wt" data-name="${esc(w.name)}" data-testid="wt-cleanup-${esc(w.name)}">Cleanup</button>`;
      return `<tr>
        <td><input type="checkbox" class="arena-wt-chk" value="${esc(w.name)}" data-testid="wt-select-${esc(w.name)}"></td>
        <td><code>${esc(w.name)}</code> ${isMain ? '<span class="pill accent">main</span>' : ""}</td>
        <td><code>${esc(w.branch || "detached")}</code></td>
        <td class="mono" style="font-size:11px;">${esc(w.path)}</td>
        <td><span class="pill ${dirty > 0 ? "warn" : "ok"}">${dirty}</span></td>
        <td>
          <div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center;">
            <button type="button" class="sm sky" data-action="inspect-wt-diff" data-name="${esc(w.name)}" data-testid="wt-diff-${esc(w.name)}">Diff</button>
            ${isMain ? "" : `
              <select id="wt-merge-strat-${esc(w.name)}" style="padding:2px 5px;font-size:11px;">
                <option value="merge">merge</option>
                <option value="ff-only">ff-only</option>
                <option value="no-ff">no-ff</option>
              </select>
              <button type="button" class="sm primary" data-action="merge-wt" data-name="${esc(w.name)}" data-testid="wt-merge-${esc(w.name)}">Merge</button>
              ${cleanUi}
            `}
          </div>
        </td>
      </tr>`;
    }).join("");
    restoreDrafts(tbody, drafts);
  }

  function renderCheckpoints() {
    const chks = toList(state.data.checkpoints);
    const tbody = $("checkpoints-tbody");
    const drafts = snapshotDrafts(tbody);
    if (!chks.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="muted">暂无 Checkpoint</td></tr>';
      return;
    }
    tbody.innerHTML = chks.map((c, idx) => {
      const lbl = (c.meta && c.meta.label) ? c.meta.label : c.ref.split("/").pop();
      const confirmKey = "chk-restore:" + c.ref;
      const restoreUi = state.pendingConfirm === confirmKey
        ? `<span class="confirm-inline">
             <button type="button" class="sm warn" data-action="confirm-restore-chk" data-ref="${esc(c.ref)}" data-testid="chk-restore-confirm-${idx}">确认恢复</button>
             <button type="button" class="sm" data-action="cancel-confirm">取消</button>
           </span>`
        : `<button type="button" class="sm warn" data-action="ask-restore-chk" data-ref="${esc(c.ref)}" data-testid="chk-restore-${idx}">Restore</button>`;
      return `<tr data-testid="chk-row-${idx}">
        <td><code>${esc(c.ref)}</code></td>
        <td>${esc(lbl)}</td>
        <td><code>${esc((c.sha || "").slice(0, 10))}</code></td>
        <td class="muted">${esc(c.created_at || "")}</td>
        <td>${restoreUi}</td>
      </tr>`;
    }).join("");
    restoreDrafts(tbody, drafts);
  }

  function renderCoordinator() {
    const sl = (state.data.slots && state.data.slots.state) ? state.data.slots.state : (state.data.slots || {});
    const holders = toList(sl.holders);
    const queued = toList(sl.queue);
    $("slots-summary-hint").textContent = `Capacity: ${sl.capacity || 1} · Holders: ${holders.length} · Queued: ${queued.length}`;
    const listEl = $("slots-list");
    const items = [];
    holders.forEach((h) => {
      items.push(`<div class="task-card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <div><span class="pill accent">HOLDER</span> <code>${esc(h.owner)}</code> <span class="muted">${esc(h.command || "")}</span></div>
          <button type="button" class="sm warn" data-action="release-slot" data-owner="${esc(h.owner)}" data-testid="slot-release-${esc(h.owner)}">释放 Release</button>
        </div>
      </div>`);
    });
    queued.forEach((q, idx) => {
      items.push(`<div class="task-card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <div><span class="pill warn">QUEUED #${idx + 1}</span> <code>${esc(q.owner)}</code> <span class="muted">${esc(q.command || "")}</span></div>
          <button type="button" class="sm" data-action="release-slot" data-owner="${esc(q.owner)}">取消排队</button>
        </div>
      </div>`);
    });
    listEl.innerHTML = items.join("") || '<div class="muted">当前无活跃或排队的重型任务槽位</div>';
  }

  function renderHarnesses() {
    const h = state.data.harnesses || {};
    const members = h.members || {};
    const tested = h.tested || {};
    const cooldowns = h.cooldowns || {};
    const names = Object.keys(members);
    const tbody = $("harnesses-tbody");
    if (!names.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="muted">未发现已注册成员，点击 Scan 扫描本机</td></tr>';
      return;
    }
    tbody.innerHTML = names.map((name) => {
      const m = members[name] || {};
      const t = tested[name];
      const tPill = !t ? '<span class="pill">未探测</span>'
        : (t.answers ? `<span class="pill ok">answers${t.writes ? "+writes" : ""}</span>` : `<span class="pill danger">失败</span>`);
      const cd = cooldowns[name];
      const cdHtml = cd ? `<span class="pill danger">${esc(cd.remaining_sec || cd.why || "cooldown")}s</span>` : '<span class="pill ok">正常</span>';
      return `<tr>
        <td><strong><code>${esc(name)}</code></strong><div class="muted" style="font-size:11px;">${esc(m.label || m.short || "")}</div></td>
        <td><code>${esc(m.kind || "")}</code></td>
        <td>${tPill}</td>
        <td>${cdHtml}</td>
        <td>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <button type="button" class="sm sky" data-action="query-models" data-member="${esc(name)}" data-testid="harness-models-${esc(name)}">Models</button>
            <button type="button" class="sm" data-action="reset-cooldown" data-member="${esc(name)}" data-testid="harness-reset-cooldown-${esc(name)}">清冷却</button>
          </div>
        </td>
      </tr>`;
    }).join("");
  }

  function renderHooksAndNotify() {
    const hooks = state.data.hooks || {};
    const evs = toList(hooks.recent_events || hooks.recent).slice(-25).reverse();
    const tbody = $("hooks-tbody");
    tbody.innerHTML = evs.map((e) => `<tr>
      <td class="mono">${esc((e.received_at || "").slice(11, 19))}</td>
      <td><code>${esc(e.harness || "")}</code></td>
      <td>${esc(e.event_type || "")} ${esc(e.tool_name || "")}</td>
      <td><span class="pill">${esc(e.status || "")}</span></td>
      <td class="muted">${esc(e.message || "")}</td>
    </tr>`).join("") || '<tr><td colspan="5" class="muted">暂无 Hook 遥测事件</td></tr>';

    const nc = state.data.notify_config || {};
    if (document.activeElement !== $("notify-webhook") && nc.webhook_url !== undefined) {
      $("notify-webhook").value = nc.webhook_url || "";
    }
    if (nc.enable_macos !== undefined && !$("notify-macos").dataset.dirty) {
      $("notify-macos").checked = Boolean(nc.enable_macos);
    }
    if (nc.on_events && document.activeElement !== $("notify-events")) {
      $("notify-events").value = Array.isArray(nc.on_events) ? nc.on_events.join(",") : String(nc.on_events);
    }
  }

  function connectSSE() {
    if (state.sseSource) {
      try { state.sseSource.close(); } catch (_e) {}
    }
    setSseStatus("重连中", "warn");
    const es = new EventSource("/api/events");
    state.sseSource = es;

    es.addEventListener("open", () => {
      setSseStatus("已连接", "ok");
    });

    es.addEventListener("snapshot", (ev) => {
      setSseStatus("已连接", "ok");
      try {
        const data = JSON.parse(ev.data);
        state.refreshSeq += 1;
        applyState(data);
      } catch (_e) {}
    });

    es.addEventListener("run_event", (ev) => {
      setSseStatus("已连接", "ok");
      try {
        const p = JSON.parse(ev.data);
        appendSseDrawer("run_event", p);
        const jid = String(p.job_id || "");
        if (jid) {
          if (!state.liveLogs[jid]) state.liveLogs[jid] = [];
          const txt = p.line || (p.item ? JSON.stringify(p.item) : `[${p.subtype || "event"}] ${p.status || ""}`);
          state.liveLogs[jid].push({ kind: p.subtype || "run", line: txt });
          if (state.liveLogs[jid].length > 500) state.liveLogs[jid].shift();
          if (!state.selectedJobId) state.selectedJobId = jid;
          if (state.selectedJobId === jid) renderSelectedThread();
        }
        scheduleRefresh();
      } catch (_e) {}
    });

    es.addEventListener("hook_event", (ev) => {
      setSseStatus("已连接", "ok");
      try {
        const p = JSON.parse(ev.data);
        appendSseDrawer("hook_event", p);
        if (p.entry) {
          const hk = state.data.hooks || { sessions: {}, recent_events: [] };
          const list = toList(hk.recent_events || hk.recent);
          list.push(p.entry);
          hk.recent_events = list.slice(-200);
          if (p.sessions) hk.sessions = p.sessions;
          state.data.hooks = hk;
          renderHooksAndNotify();
        }
      } catch (_e) {}
    });

    es.addEventListener("board_event", (ev) => {
      setSseStatus("已连接", "ok");
      try {
        const p = JSON.parse(ev.data);
        appendSseDrawer("board_event", p);
        if (p.board) {
          state.refreshSeq += 1;
          state.data.board = p.board;
          renderFindings();
          renderBoard();
        } else {
          scheduleRefresh();
        }
      } catch (_e) {}
    });

    es.addEventListener("coordinator_event", (ev) => {
      setSseStatus("已连接", "ok");
      try {
        const p = JSON.parse(ev.data);
        appendSseDrawer("coordinator_event", p);
        scheduleRefresh();
      } catch (_e) {}
    });

    es.addEventListener("heartbeat", (ev) => {
      setSseStatus("已连接", "ok");
      try {
        const p = JSON.parse(ev.data);
        $("sse-heartbeat").textContent = "心跳 " + String(p.ts || "").slice(11, 19);
      } catch (_e) {}
    });

    es.addEventListener("error", () => {
      if (es.readyState === EventSource.CLOSED) {
        setSseStatus("离线", "danger");
      } else {
        setSseStatus("重连中", "warn");
      }
    });
  }

  // Event Wiring
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("global-alert-close").addEventListener("click", hideGlobalAlert);
  $("board-alert-close").addEventListener("click", () => $("board-alert").classList.add("hidden"));
  $("board-force-retry-btn").addEventListener("click", async () => {
    const pm = state.pendingForceMove;
    if (!pm) return;
    try {
      await apiFetch(`/api/board/tasks/${encodeURIComponent(pm.taskId)}/move`, {
        method: "POST",
        body: { to_column: pm.toCol, force: true }
      });
      $("board-alert").classList.add("hidden");
      notifyToast(`已强制移动 ${pm.taskId} -> ${pm.toCol}`, "ok");
      await refreshState();
    } catch (err) {
      showBoardAlert("强制移动失败: " + err.message);
    }
  });

  $("btn-refresh").addEventListener("click", async () => {
    try {
      await refreshState();
      notifyToast("状态已刷新", "ok");
    } catch (err) {
      notifyToast("刷新失败: " + err.message, "danger");
    }
  });

  $("btn-notify-shortcut").addEventListener("click", () => {
    switchTab("coordinator");
    $("hooks-notify-section") && $("hooks-notify-section").scrollIntoView({ behavior: "smooth" });
  });

  $("btn-toggle-sse").addEventListener("click", () => $("sse-drawer").classList.toggle("hidden"));
  $("sse-close-btn").addEventListener("click", () => $("sse-drawer").classList.add("hidden"));
  $("sse-clear-btn").addEventListener("click", () => {
    $("sse-log-drawer").innerHTML = "";
    state.sseCount = 0;
    $("sse-count-badge").textContent = "0";
  });
  $("sse-reconnect-btn").addEventListener("click", connectSSE);

  // Init Run Modal
  const openInitModal = () => $("init-modal").classList.remove("hidden");
  const closeInitModal = () => $("init-modal").classList.add("hidden");
  $("btn-open-init").addEventListener("click", openInitModal);
  $("quick-init-btn").addEventListener("click", openInitModal);
  $("init-modal-close").addEventListener("click", closeInitModal);
  $("init-cancel-btn").addEventListener("click", closeInitModal);
  $("init-run-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const payload = {
        slug: $("init-slug").value.trim() || "workbench-run",
        title: $("init-title").value.trim(),
        complexity: $("init-complexity").value,
        max_rounds: Number($("init-max-rounds").value || 3)
      };
      if ($("init-architect").value.trim()) payload.architect = $("init-architect").value.trim();
      if ($("init-executor").value.trim()) payload.executor = $("init-executor").value.trim();
      if ($("init-verifier").value.trim()) payload.verifier = $("init-verifier").value.trim();
      const res = await apiFetch("/api/run/init", { method: "POST", body: payload });
      closeInitModal();
      notifyToast("Run 已初始化: " + (res.run_id || payload.slug), "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("初始化 Run 失败: " + err.message);
    }
  });

  // Tab 1: Composer & Thread Actions
  $("mode-cast-btn").addEventListener("click", () => {
    state.composerMode = "cast";
    $("cast-form").classList.remove("hidden");
    $("delegate-form").classList.add("hidden");
    $("mode-cast-btn").className = "sm primary";
    $("mode-delegate-btn").className = "sm";
  });
  $("mode-delegate-btn").addEventListener("click", () => {
    state.composerMode = "delegate";
    $("cast-form").classList.add("hidden");
    $("delegate-form").classList.remove("hidden");
    $("mode-cast-btn").className = "sm";
    $("mode-delegate-btn").className = "sm sky";
  });

  $("cast-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const task = $("cast-task").value.trim();
    if (!task) { notifyToast("请输入 task 描述", "warn"); return; }
    try {
      const body = {
        scene: $("cast-scene").value,
        task: task,
        to: $("cast-to").value || undefined,
        effort: $("cast-effort").value || undefined,
        model: $("cast-model").value.trim() || undefined,
        workdir: $("cast-workdir").value.trim() || undefined,
        diff_base: $("cast-diff-base").value.trim() || undefined,
        allow_dirty: $("cast-allow-dirty").checked,
        with_learnings: $("cast-with-learnings").checked,
        force: $("cast-force").checked
      };
      const res = await apiFetch("/api/cast", { method: "POST", body: body });
      const key = res.run_key || res.job_id || "";
      if (key) {
        state.selectedJobId = key;
        state.liveLogs[key] = [{ kind: "sys", line: `[cast] 已启动 ${key} (scene=${body.scene})` }];
      }
      notifyToast("Cast 已启动: " + (key || body.scene), "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("Cast 启动失败: " + err.message);
    }
  });

  $("delegate-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const prompt = $("delegate-prompt").value.trim();
    if (!prompt) { notifyToast("请输入委派 prompt", "warn"); return; }
    try {
      const body = {
        to: $("delegate-to").value,
        prompt: prompt,
        reasoning_effort: $("delegate-effort").value || undefined,
        model: $("delegate-model").value.trim() || undefined,
        workdir: $("delegate-workdir").value.trim() || undefined,
        wave: $("delegate-wave").value.trim() || undefined,
        label: $("delegate-label").value.trim() || undefined,
        with_learnings: $("delegate-with-learnings").checked,
        force: $("delegate-force").checked
      };
      const res = await apiFetch("/api/jobs/delegate", { method: "POST", body: body });
      const key = res.run_key || res.job_id || "";
      if (key) {
        state.selectedJobId = key;
        state.liveLogs[key] = [{ kind: "sys", line: `[delegate] 已派发 ${key} -> ${body.to}` }];
      }
      notifyToast("已派发任务: " + key, "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("Delegate 失败: " + err.message);
    }
  });

  $("btn-reload-logs").addEventListener("click", () => {
    if (state.selectedJobId) selectThread(state.selectedJobId);
  });

  $("thread-reply-btn").addEventListener("click", async () => {
    const jid = state.selectedJobId;
    const prompt = $("thread-reply-input").value.trim();
    if (!jid) { notifyToast("请先选择一个线程", "warn"); return; }
    if (!prompt) { notifyToast("请输入 Reply 内容", "warn"); return; }
    try {
      await apiFetch(`/api/jobs/${encodeURIComponent(jid)}/reply`, { method: "POST", body: { prompt: prompt } });
      $("thread-reply-input").value = "";
      notifyToast("已发送 Reply", "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("Reply 失败: " + err.message);
    }
  });

  $("btn-cancel-thread").addEventListener("click", async () => {
    const jid = state.selectedJobId;
    if (!jid) { notifyToast("请先选择一个线程", "warn"); return; }
    try {
      await apiFetch(`/api/jobs/${encodeURIComponent(jid)}/cancel`, { method: "POST", body: {} });
      notifyToast("已发送取消请求: " + jid, "warn");
      await refreshState();
    } catch (err) {
      showGlobalAlert("取消失败: " + err.message);
    }
  });

  $("btn-toggle-switch").addEventListener("click", () => $("thread-switch-panel").classList.toggle("hidden"));
  $("btn-close-switch").addEventListener("click", () => $("thread-switch-panel").classList.add("hidden"));

  $("btn-run-switch").addEventListener("click", async () => {
    const jid = state.selectedJobId;
    if (!jid) { notifyToast("请先在左侧选择目标线程", "warn"); return; }
    try {
      const res = await apiFetch(`/api/jobs/${encodeURIComponent(jid)}/switch`, {
        method: "POST",
        body: {
          mode: $("switch-mode").value,
          to_harness: $("switch-to-harness").value,
          to_provider: $("switch-to-provider").value.trim() || undefined,
          instruction: $("switch-instruction").value.trim(),
          token_budget: Number($("switch-budget").value || 16000),
          dispatch: $("switch-dispatch").checked
        }
      });
      notifyToast("Switch 完成: " + (res.handoff_file || res.job_id || "ok"), "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("Switch 失败: " + err.message);
    }
  });

  $("btn-run-handoff").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/handoff", {
        method: "POST",
        body: {
          from_job_id: state.selectedJobId || undefined,
          to_harness: $("switch-to-harness").value,
          instruction: $("switch-instruction").value.trim(),
          token_budget: Number($("switch-budget").value || 16000),
          dispatch: $("switch-dispatch").checked
        }
      });
      notifyToast("Handoff 已生成: " + (res.handoff_file || "ok"), "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("Handoff 失败: " + err.message);
    }
  });

  // Tab 2: Diff & Review
  $("diff-scope").addEventListener("change", syncDiffScopeFields);
  $("diff-load-btn").addEventListener("click", async () => {
    try {
      await loadDiff();
      notifyToast("Diff 已加载", "ok");
    } catch (err) {
      showGlobalAlert("加载 Diff 失败: " + err.message);
    }
  });
  $("findings-filter").addEventListener("change", renderFindings);

  $("build-rework-brief-btn").addEventListener("click", async () => {
    try {
      const body = {
        task_id: $("rework-task-id").value.trim() || undefined,
        dispatch: $("rework-dispatch").checked,
        to_harness: $("rework-to-harness").value || undefined,
        force: $("rework-force").checked
      };
      const res = await apiFetch("/api/board/rework-brief", { method: "POST", body: body });
      const out = $("rework-brief-output");
      out.textContent = res.brief || JSON.stringify(res, null, 2);
      out.classList.remove("hidden");
      notifyToast(`返工清单已生成（未闭环 ${res.open_count || 0} 项）`, "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("生成/派发返工失败: " + err.message);
    }
  });

  // Tab 3: Board, Decisions & Retro
  $("add-task-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const title = $("task-title").value.trim();
    if (!title) return;
    const deps = $("task-depends-on").value.split(",").map((s) => s.trim()).filter(Boolean);
    try {
      await apiFetch("/api/board/tasks", {
        method: "POST",
        body: {
          title: title,
          task_id: $("task-id").value.trim() || undefined,
          depends_on: deps,
          assignee: $("task-assignee").value.trim(),
          column: $("task-column").value
        }
      });
      $("task-title").value = "";
      $("task-id").value = "";
      $("task-depends-on").value = "";
      notifyToast("任务已添加", "ok");
      await refreshState();
    } catch (err) {
      showBoardAlert("添加任务失败: " + err.message);
    }
  });

  $("add-decision-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = $("decision-question").value.trim();
    const opts = $("decision-options").value.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean);
    if (!q || !opts.length) { notifyToast("请填写问题与至少一个选项", "warn"); return; }
    try {
      await apiFetch("/api/board/decisions", {
        method: "POST",
        body: {
          question: q,
          options: opts,
          recommended: $("decision-recommended").value.trim() || opts[0],
          task_id: $("decision-task-id").value.trim()
        }
      });
      $("decision-question").value = "";
      $("decision-options").value = "";
      $("decision-recommended").value = "";
      notifyToast("人工决策已入队", "ok");
      await refreshState();
    } catch (err) {
      showBoardAlert("创建决策失败: " + err.message);
    }
  });

  $("run-retro-btn").addEventListener("click", async () => {
    const manual = $("retro-lessons").value.split("\n").map((s) => s.trim()).filter(Boolean);
    const tags = $("retro-tags").value.split(",").map((s) => s.trim()).filter(Boolean);
    try {
      const res = await apiFetch("/api/board/retro", {
        method: "POST",
        body: { manual_lessons: manual, tags: tags }
      });
      $("retro-lessons").value = "";
      notifyToast(`Retro 完成：新增 ${res.added_count || 0} 条经验`, "ok");
      await refreshState();
    } catch (err) {
      showBoardAlert("Retro 失败: " + err.message);
    }
  });

  // Tab 4: Worktrees & Checkpoints
  $("create-wt-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = $("wt-name").value.trim();
    if (!name) { notifyToast("请输入 Worktree 名称", "warn"); return; }
    try {
      await apiFetch("/api/worktrees/create", {
        method: "POST",
        body: {
          name: name,
          base_ref: $("wt-base-ref").value.trim() || "HEAD",
          branch: $("wt-branch").value.trim() || undefined
        }
      });
      $("wt-name").value = "";
      $("wt-branch").value = "";
      notifyToast("Worktree 已创建: " + name, "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("创建 Worktree 失败: " + err.message);
    }
  });

  $("arena-compare-btn").addEventListener("click", async () => {
    const names = Array.from(document.querySelectorAll(".arena-wt-chk:checked")).map((c) => c.value);
    if (!names.length) { notifyToast("请勾选至少一个 Worktree 进行对比", "warn"); return; }
    try {
      const res = await apiFetch("/api/worktrees/compare", {
        method: "POST",
        body: {
          names: names,
          base_ref: $("arena-base-ref").value.trim() || undefined,
          check_cmd: $("arena-check-cmd").value.trim() || undefined
        }
      });
      const cands = toList(res.candidates);
      const shared = toList(res.shared_files);
      $("arena-result").innerHTML = `
        <table>
          <thead><tr><th>Worktree</th><th>Branch</th><th>Commits</th><th>Files (+Untracked)</th><th>+/- Lines</th><th>Check</th></tr></thead>
          <tbody>${cands.map((c) => {
            const chk = c.check ? `<span class="pill ${c.check.passed ? "ok" : "danger"}">${c.check.passed ? "PASS" : "FAIL"} (${esc(c.check.duration_sec)}s)</span>` : "-";
            return `<tr>
              <td><code>${esc(c.name)}</code></td>
              <td><code>${esc(c.branch)}</code></td>
              <td>${esc(c.commit_count)}</td>
              <td>${toList(c.changed_files).length} (+${toList(c.untracked_files).length})</td>
              <td>+${esc(c.added_lines)}/-${esc(c.deleted_lines)}</td>
              <td>${chk}</td>
            </tr>`;
          }).join("")}</tbody>
        </table>
        ${shared.length ? `<div class="muted" style="margin-top:6px;">重叠改动文件: <code>${esc(shared.join(", "))}</code></div>` : ""}
      `;
      notifyToast("Arena 对比完成", "ok");
    } catch (err) {
      showGlobalAlert("Arena 对比失败: " + err.message);
    }
  });

  $("chk-save-btn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/checkpoints/save", {
        method: "POST",
        body: {
          label: $("chk-label").value.trim() || "manual",
          workdir: $("chk-workdir").value.trim() || undefined
        }
      });
      $("chk-label").value = "";
      notifyToast("Checkpoint 已保存: " + (res.ref || ""), "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("保存 Checkpoint 失败: " + err.message);
    }
  });

  $("chk-diff-btn").addEventListener("click", async () => {
    const fRef = $("chk-from-select").value;
    const tRef = $("chk-to-select").value;
    if (!fRef || !tRef) { notifyToast("请选择两个 Checkpoint", "warn"); return; }
    $("diff-scope").value = "checkpoint";
    syncDiffScopeFields();
    $("diff-from-ref").value = fRef;
    $("diff-to-ref").value = tRef;
    switchTab("diff");
    try {
      await loadDiff();
      notifyToast("已加载 Checkpoint Diff", "ok");
    } catch (err) {
      showGlobalAlert("Checkpoint Diff 失败: " + err.message);
    }
  });

  // Tab 5: Coordinator, Exit Policy, Harnesses & Hooks
  $("ctx-scan-btn").addEventListener("click", async () => {
    try {
      const p = new URLSearchParams();
      p.set("hours", $("ctx-hours").value || "3");
      if ($("ctx-over").value.trim()) p.set("over", $("ctx-over").value.trim());
      const res = await apiFetch("/api/coordinator/context?" + p.toString());
      const rows = toList(res.sessions);
      $("ctx-tbody").innerHTML = rows.map((s) => {
        const adv = s.advice || "OK";
        const cls = adv === "ROTATE_NOW" ? "danger" : (adv === "ROTATE_AT_STAGE" ? "warn" : "ok");
        return `<tr>
          <td><code>${esc(s.harness)}</code></td>
          <td><code>${esc(s.session_short || s.session_id)}</code></td>
          <td>${esc(s.where || s.workdir || "")}</td>
          <td><strong>${esc(s.context_k)}k</strong></td>
          <td><span class="pill ${cls}">${esc(adv)}</span></td>
          <td class="muted">${esc(s.last_change || "")}</td>
        </tr>`;
      }).join("") || '<tr><td colspan="6" class="muted">近期无匹配会话</td></tr>';
      notifyToast(`已扫描 ${rows.length} 个会话`, "ok");
    } catch (err) {
      showGlobalAlert("扫描 Context 失败: " + err.message);
    }
  });

  $("slot-request-btn").addEventListener("click", async () => {
    const owner = $("slot-owner").value.trim();
    if (!owner) { notifyToast("请填写 slot owner", "warn"); return; }
    try {
      const res = await apiFetch("/api/coordinator/slots/request", {
        method: "POST",
        body: {
          owner: owner,
          command: $("slot-command").value.trim(),
          ttl_sec: Number($("slot-ttl").value || 1800)
        }
      });
      notifyToast(res.granted ? `已获得 Slot: ${owner}` : `已排队 #${res.queue_position || "?"}`, res.granted ? "ok" : "warn");
      await refreshState();
    } catch (err) {
      showGlobalAlert("申请 Slot 失败: " + err.message);
    }
  });

  $("coord-handoff-btn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/coordinator/handoff", {
        method: "POST",
        body: {
          doing_now: $("coord-doing-now").value.trim(),
          from_window: $("coord-from-window").value.trim() || "coordinator"
        }
      });
      const out = $("coord-handoff-output");
      out.textContent = JSON.stringify(res, null, 2);
      out.classList.remove("hidden");
      notifyToast("已生成 Coordinator Handover", "ok");
    } catch (err) {
      showGlobalAlert("Handover 生成失败: " + err.message);
    }
  });

  $("coord-wrapup-btn").addEventListener("click", async () => {
    try {
      const allow = $("wrapup-allow").value.split(",").map((s) => s.trim()).filter(Boolean);
      const res = await apiFetch("/api/coordinator/wrapup", {
        method: "POST",
        body: {
          workdir: $("wrapup-workdir").value.trim() || undefined,
          base_ref: $("wrapup-base").value.trim() || undefined,
          allowlist: allow.length ? allow : undefined
        }
      });
      const out = $("coord-wrapup-output");
      out.textContent = JSON.stringify(res, null, 2);
      out.classList.remove("hidden");
      notifyToast(res.ok ? "Wrapup 检查通过" : "Wrapup 存在阻塞项", res.ok ? "ok" : "warn");
    } catch (err) {
      showGlobalAlert("Wrapup 检查失败: " + err.message);
    }
  });

  $("exit-evaluate-btn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/exit/evaluate", {
        method: "POST",
        body: { sample_progress: $("exit-sample-progress").checked }
      });
      const out = $("exit-output");
      out.textContent = JSON.stringify(res, null, 2);
      out.classList.remove("hidden");
      notifyToast("退出策略评估完成", "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("评估 Exit Policy 失败: " + err.message);
    }
  });

  $("exit-react-btn").addEventListener("click", async () => {
    const cat = $("exit-category").value;
    const sup = $("exit-supersede").value;
    if (!cat && !sup) { notifyToast("请选择 category 或 supersede", "warn"); return; }
    try {
      const res = await apiFetch("/api/exit/react", {
        method: "POST",
        body: {
          category: cat || undefined,
          supersede: sup || undefined,
          summary: $("exit-summary").value.trim() || undefined
        }
      });
      const out = $("exit-output");
      out.textContent = JSON.stringify(res, null, 2);
      out.classList.remove("hidden");
      notifyToast("已记录 Reaction", "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("React 失败: " + err.message);
    }
  });

  $("harness-scan-btn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/harnesses/scan", { method: "POST", body: {} });
      notifyToast(`扫描完成：发现 ${(res.discovered || []).length} 个新成员`, "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("扫描 Harnesses 失败: " + err.message);
    }
  });

  $("harness-test-btn").addEventListener("click", async () => {
    try {
      await apiFetch("/api/harnesses/test", { method: "POST", body: {} });
      notifyToast("已启动后台能力探针 Probe", "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("Probe 启动失败: " + err.message);
    }
  });

  $("harness-reset-all-btn").addEventListener("click", async () => {
    try {
      await apiFetch("/api/harnesses/reset-cooldown", { method: "POST", body: {} });
      notifyToast("已清除所有成员冷却", "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("清除冷却失败: " + err.message);
    }
  });

  $("fetch-hook-snippets-btn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/hooks/snippets");
      const out = $("hook-snippets-output");
      out.textContent = JSON.stringify(res, null, 2);
      out.classList.remove("hidden");
      notifyToast("已获取 Hook Snippets", "ok");
    } catch (err) {
      showGlobalAlert("获取 Hook Snippets 失败: " + err.message);
    }
  });

  $("notify-macos").addEventListener("change", () => { $("notify-macos").dataset.dirty = "1"; });
  $("notify-save-btn").addEventListener("click", async () => {
    try {
      const evs = $("notify-events").value.split(",").map((s) => s.trim()).filter(Boolean);
      await apiFetch("/api/notify/config", {
        method: "POST",
        body: {
          webhook_url: $("notify-webhook").value.trim(),
          enable_macos: $("notify-macos").checked,
          on_events: evs
        }
      });
      notifyToast("实时通知配置已保存", "ok");
      await refreshState();
    } catch (err) {
      showGlobalAlert("保存通知配置失败: " + err.message);
    }
  });

  $("notify-test-btn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/notify/test", {
        method: "POST",
        body: {
          title: $("notify-test-title").value.trim() || "harness-loop 测试通知",
          message: $("notify-test-msg").value.trim() || "连通性测试",
          webhook_url: $("notify-webhook").value.trim() || undefined,
          macos: $("notify-macos").checked
        }
      });
      notifyToast(res.ok ? "测试通知已发送" : "测试通知部分通道失败", res.ok ? "ok" : "warn");
    } catch (err) {
      showGlobalAlert("发送测试通知失败: " + err.message);
    }
  });

  // Delegated click handler for dynamically rendered items (XSS-safe, zero inline onclick)
  document.addEventListener("click", async (e) => {
    const target = e.target.closest("[data-action]");
    if (!target) return;
    const action = target.dataset.action;

    if (action === "select-thread") {
      await selectThread(target.dataset.jobId);
      return;
    }
    if (action === "jump-diff-file") {
      state.activeDiffFile = target.dataset.file;
      renderDiff();
      const blk = document.getElementById("diff-file-" + target.dataset.file);
      if (blk) blk.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    if (action === "open-diff-comment") {
      state.inlineCommentTarget = {
        file: target.dataset.file,
        line: Number(target.dataset.line || 0),
        hunkIdx: Number(target.dataset.hunkIdx),
        lineIdx: Number(target.dataset.lineIdx),
        lineType: target.dataset.lineType || ""
      };
      renderDiff();
      return;
    }
    if (action === "close-inline-finding") {
      state.inlineCommentTarget = null;
      renderDiff();
      return;
    }
    if (action === "submit-inline-finding") {
      if (!state.inlineCommentTarget) return;
      const summary = ($("inline-finding-summary") && $("inline-finding-summary").value.trim()) || "";
      if (!summary) { notifyToast("请填写审查说明", "warn"); return; }
      try {
        await apiFetch("/api/board/findings", {
          method: "POST",
          body: {
            file: state.inlineCommentTarget.file,
            line: state.inlineCommentTarget.line,
            severity: $("inline-finding-severity").value,
            root_cause: $("inline-finding-rc").value.trim(),
            task_id: $("inline-finding-task").value,
            summary: summary
          }
        });
        state.inlineCommentTarget = null;
        renderDiff();
        notifyToast("已添加审查项 (Finding)", "ok");
        await refreshState();
      } catch (err) {
        showGlobalAlert("提交 Finding 失败: " + err.message);
      }
      return;
    }
    if (action === "resolve-finding") {
      const fid = target.dataset.findingId;
      const stEl = document.getElementById("res-status-" + fid);
      const ntEl = document.getElementById("res-note-" + fid);
      try {
        await apiFetch(`/api/board/findings/${encodeURIComponent(fid)}/resolve`, {
          method: "POST",
          body: { status: stEl ? stEl.value : "fixed", resolution: ntEl ? ntEl.value.trim() : "" }
        });
        notifyToast("Finding 已处理: " + fid, "ok");
        await refreshState();
      } catch (err) {
        showGlobalAlert("处理 Finding 失败: " + err.message);
      }
      return;
    }
    if (action === "move-task") {
      const tid = target.dataset.taskId;
      const sel = document.getElementById("move-select-" + tid);
      const toCol = sel ? sel.value : "";
      if (!tid || !toCol) return;
      try {
        await apiFetch(`/api/board/tasks/${encodeURIComponent(tid)}/move`, {
          method: "POST",
          body: { to_column: toCol }
        });
        $("board-alert").classList.add("hidden");
        notifyToast(`已移动 ${tid} -> ${toCol}`, "ok");
        await refreshState();
      } catch (err) {
        if (err.status === 409) {
          showBoardAlert(`移动受阻 (409): ${err.message}`, tid, toCol);
        } else {
          showBoardAlert("移动任务失败: " + err.message);
        }
      }
      return;
    }
    if (action === "resolve-decision") {
      const did = target.dataset.decisionId;
      const choice = target.dataset.choice;
      try {
        await apiFetch(`/api/board/decisions/${encodeURIComponent(did)}/resolve`, {
          method: "POST",
          body: { choice: choice }
        });
        notifyToast(`决策 ${did} 已选定: ${choice}`, "ok");
        await refreshState();
      } catch (err) {
        showBoardAlert("决策提交失败: " + err.message);
      }
      return;
    }
    if (action === "inspect-wt-diff") {
      const wtName = target.dataset.name;
      $("diff-scope").value = "worktree";
      syncDiffScopeFields();
      $("diff-wt-name").value = wtName;
      switchTab("diff");
      try {
        await loadDiff();
      } catch (err) {
        showGlobalAlert("加载 Worktree Diff 失败: " + err.message);
      }
      return;
    }
    if (action === "merge-wt") {
      const wtName = target.dataset.name;
      const stratEl = document.getElementById("wt-merge-strat-" + wtName);
      try {
        await apiFetch("/api/worktrees/merge", {
          method: "POST",
          body: { name: wtName, strategy: stratEl ? stratEl.value : "merge" }
        });
        notifyToast("已合并 Worktree: " + wtName, "ok");
        await refreshState();
      } catch (err) {
        showGlobalAlert("合并 Worktree 失败: " + err.message);
      }
      return;
    }
    if (action === "ask-cleanup-wt") {
      state.pendingConfirm = "wt-clean:" + target.dataset.name;
      renderWorktrees();
      return;
    }
    if (action === "confirm-cleanup-wt") {
      const wtName = target.dataset.name;
      state.pendingConfirm = "";
      try {
        await apiFetch("/api/worktrees/cleanup", { method: "POST", body: { name: wtName } });
        notifyToast("已清理 Worktree: " + wtName, "ok");
        await refreshState();
      } catch (err) {
        showGlobalAlert("清理 Worktree 失败: " + err.message);
        renderWorktrees();
      }
      return;
    }
    if (action === "ask-restore-chk") {
      state.pendingConfirm = "chk-restore:" + target.dataset.ref;
      renderCheckpoints();
      return;
    }
    if (action === "confirm-restore-chk") {
      const ref = target.dataset.ref;
      state.pendingConfirm = "";
      try {
        await apiFetch("/api/checkpoints/restore", { method: "POST", body: { ref: ref, safety_backup: true } });
        notifyToast("已恢复到 Checkpoint: " + ref, "ok");
        await refreshState();
      } catch (err) {
        showGlobalAlert("恢复 Checkpoint 失败: " + err.message);
        renderCheckpoints();
      }
      return;
    }
    if (action === "cancel-confirm") {
      state.pendingConfirm = "";
      renderWorktrees();
      renderCheckpoints();
      return;
    }
    if (action === "release-slot") {
      const owner = target.dataset.owner;
      try {
        await apiFetch("/api/coordinator/slots/release", { method: "POST", body: { owner: owner } });
        notifyToast("已释放 Slot: " + owner, "ok");
        await refreshState();
      } catch (err) {
        showGlobalAlert("释放 Slot 失败: " + err.message);
      }
      return;
    }
    if (action === "query-models") {
      const member = target.dataset.member;
      try {
        const res = await apiFetch(`/api/harnesses/${encodeURIComponent(member)}/models`);
        const out = $("harness-models-output");
        out.textContent = JSON.stringify(res, null, 2);
        out.classList.remove("hidden");
        notifyToast("已查询模型列表: " + member, "ok");
      } catch (err) {
        showGlobalAlert("查询模型失败: " + err.message);
      }
      return;
    }
    if (action === "reset-cooldown") {
      const member = target.dataset.member;
      try {
        await apiFetch("/api/harnesses/reset-cooldown", { method: "POST", body: { member: member } });
        notifyToast("已清除冷却: " + member, "ok");
        await refreshState();
      } catch (err) {
        showGlobalAlert("清除冷却失败: " + err.message);
      }
    }
  });

  // Boot
  refreshState().catch(() => {});
  connectSSE();
})();
</script>
</body>
</html>
"""


def render_workbench_html(ui_token: str) -> str:
    """Safely inject the per-process UI token into WORKBENCH_HTML."""
    safe_token = (
        json.dumps(str(ui_token))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return WORKBENCH_HTML.replace("__HL_UI_TOKEN__", safe_token)
