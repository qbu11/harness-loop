# Implementation Plan: `harness-loop` v2.0

> 对应需求：[PRD-v2-BENCHMARK-AND-UPGRADE.md](PRD-v2-BENCHMARK-AND-UPGRADE.md)  
> 执行原则：纯 Python 3.9+ 标准库、模块化拆分、先单测/CLI 闭环、100% 保持既有 85+ 测试全绿。

---

## 1. 目标目录与模块架构

```text
harness-loop/
├── agents.json                          # [NEW] 15 个内置 CLI/ACP Harness 声明式清单
├── scenes/                              # [NEW] 5 个内置声明式场景模板（支持 ~/.config/harness-loop/scenes/ 覆盖）
│   ├── plan.md                          # 独立出方案（盲审）
│   ├── check.md                         # 挑方案漏洞
│   ├── work.md                          # 隔离目录派活
│   ├── review.md                        # 自动附带完整 Diff 审改动
│   └── ask.md                           # 快速跨模型咨询
├── docs/
│   ├── PRD-v2-BENCHMARK-AND-UPGRADE.md  # [NEW] 四项目对标 PRD 与 AC-01~AC-18
│   └── PLAN-v2-IMPLEMENTATION.md        # [NEW] 本实施计划
├── scripts/
│   ├── loopctl.py                       # [MOD] 薄接线层：新增子命令 + watch↔exit_policy 自动联动 + consult 守卫增强
│   ├── exit_policy.py                   # [KEEP] 三态熔断器、Reaction、SHA-256 合约
│   ├── provider_failover.py             # [KEEP] CC Switch 故障转移
│   ├── harness_registry.py              # [NEW] M1: 成员注册表、自动扫描、纯 stdlib ACP 客户端、环境净化、探针与冷却
│   ├── workspace_ops.py                 # [NEW] M2: Worktree 托管、多方案竞跑对比、隐藏 Git Ref Checkpoint、只读快照守卫、完整 Diff 收集
│   ├── scenes_handoff.py                # [NEW] M3: 声明式场景解析/路由/执行 + 跨 Harness 预算化 Handoff 打包与派发
│   ├── workflow_board.py                # [NEW] M4: Task DAG 状态机、列流转、行级 Review Findings、Learnings 经验复利
│   ├── mcp_server.py                    # [NEW] M5: 零依赖 Stdio JSON-RPC 2.0 MCP Server
│   ├── live_server.py                   # [NEW] M5: Loopback Hook HTTP 接收器（Bearer + 防抖）+ 单页 Web 看板 + Notify 派发器
│   ├── test_harness_registry.py         # [NEW] M1 隔离单测（含本地 Mock ACP Server 端到端）
│   ├── test_workspace_ops.py            # [NEW] M2 隔离单测（真实临时 Git 仓库测 worktree/compare/checkpoint/tamper/diff）
│   ├── test_scenes_handoff.py           # [NEW] M3 隔离单测（场景解析/覆盖/cast/handoff 预算/watch 熔断联动）
│   ├── test_workflow_board.py           # [NEW] M4 隔离单测（DAG 依赖/流转/finding 闭环/learnings 检索）
│   └── test_mcp_and_live.py             # [NEW] M5 隔离单测（MCP JSON-RPC 协议、Hook HTTP 鉴权防抖、Web 看板、Notify 降级）
└── references/
    └── v2-capabilities-guide.md         # [NEW] v2 新增能力速查与接入指南
```

---

## 2. 分阶段里程碑与技术要点

### 阶段 M1：`harness_registry.py` + `agents.json`（AC-01 ~ AC-05）

1. **数据结构**：
   - `agents.json`：保留 `id, short, name, kind, find, paths, args, login, tested` 严格 Schema 校验。
   - `~/.config/harness-loop/registry.json`（支持 `HARNESS_LOOP_CONFIG` 环境变量覆盖以便测试隔离）：存 `members`、`tested`、`scenes`；`state.json` 存 `rounds`、`failed`（冷却期时间戳），全程 `fcntl.flock` + 原子写保护。
2. **宿主检测与环境变量净化**：
   - 净化 `ANTIGRAVITY_AGENT / ANTIGRAVITY_CONVERSATION_ID / CLAUDECODE / CLAUDE_CODE_ENTRYPOINT / CODEX_THREAD_ID / CODEX_CI / CODEX_SANDBOX`；
   - 写入递归深度守卫（兼容 `HARNESS_LOOP_DEPTH`）；
   - 加载 `--env-file` 时解析 `KEY=VALUE`（支持 `export ` 与引号），若 POSIX 权限 `& 0o077 != 0` 输出警告。
3. **纯标准库 ACP 客户端（`call_acp`）**：
   - 基于 `subprocess.Popen` + 守护读线程 + `queue.Queue` 实现 JSON-RPC 2.0 over newline-delimited stdio；
   - 支持 `initialize` → `session/new` / `session/resume` / `session/load` → `configOptions`（model / effort / mode）探测与设置 → `session/prompt`；
   - **关键安全改进（超越 `agent-cast`）**：在 `write=False` 的只读模式下，收到 `session/request_permission` 时若 `toolCall.kind` 属于写/执行/删除类（如 `edit/write/delete/execute/bash`），默认拒绝并返回 `cancelled` 或 `reject_once`，实现协议层 + 快照层双保险。
4. **CLI 接入**：
   - `loopctl.py harness scan|show|add|remove|models|test|reset`
   - 兼容 `consult --to <member>` 与 `delegate --to <member>`：若 `<member>` 不在内置三端（`agy/claude/codex`）中，自动查询 `harness_registry` 并通过对应适配器执行（含 `acp / zcode / openclaw` 及自定义 `--env-file` 成员）。

### 阶段 M2：`workspace_ops.py`（AC-06 ~ AC-09）

1. **Git Worktree 托管**：
   - `create_worktree(repo, name, base_ref="HEAD", target_dir=None, branch=None)`：自动校验合法名称、创建分支 `hl/<slug>/<name>` 与隔离目录（默认 `<repo>/.worktrees/<name>`，确保 `.worktrees/` 被 `.git/info/exclude` 忽略不污染仓库），登记到 `manifest["worktrees"]`。
   - `list_worktrees(repo)`：融合 `git worktree list --porcelain` 与 manifest 元数据，标出洁净状态与领先提交数。
   - `compare_worktrees(repo, names, base_ref=None, check_cmd=None)`：逐个计算 diff stat、变更文件集、提交列表、可选单测命令退出码与耗时，输出并排对比 JSON + Markdown 表。
   - `merge_worktree(repo, name, strategy="merge|ff-only|cherry-pick")`：先校验主仓洁净，再安全合入。
   - `cleanup_worktree(repo, name, delete_branch=False)`：调用 `git worktree remove`（安全移除，绝不直接调用 `rm`）。
2. **隐藏 Git Ref 无污染 Checkpoints**：
   - 参考 T3 Code 隐藏 ref 设计，使用临时 `GIT_INDEX_FILE`：
     1. 将当前工作区（含 tracked + 未忽略 untracked 文件）写入临时 index（**不碰用户真实 `.git/index`**）；
     2. `git write-tree` 生成完整树对象；
     3. `git commit-tree <tree> [-p <parent_ref>] -m "<metadata JSON>"` 生成无分支引用的快照对象；
     4. `git update-ref refs/harness-loop/checkpoints/<run_id>/<seq>-<label> <commit>`。
   - `diff_checkpoints(repo, from_ref, to_ref)`：精确输出两轮间工作区改动，完全不受外部 `git pull/merge` 干扰。
   - `restore_checkpoint(repo, ref, create_safety_backup=True)`：先自动拍一个 `pre-restore` 保险快照，再通过临时 index + `git checkout-index -a -f`（并清理快照中不存在的额外未跟踪文件到安全备份/废纸篓逻辑或严格按策略还原）原子恢复工作区，零污染分支历史。
3. **只读防篡改守卫 & 完整 Diff 打包**：
   - `snapshot_workspace(folder)`：使用 `git --no-optional-locks status --porcelain -uall -z` + `HEAD` + 文件 `(size, mtime_ns)`；
   - `diff_snapshots(before, after)`：输出 `head_changed` 与 `touched_files`；集成到 `consult` 与只读 `cast`，越权修改直接返回 Exit Code 3 并记录事件。
   - `collect_complete_diff(folder, diff_base=None)`：合并 `git diff HEAD` 与未跟踪文件 `git diff --no-index /dev/null <file>`，超出 60KB 自动落临时文件。

### 阶段 M3：`scenes_handoff.py` + `watch ↔ exit_policy` 联动（AC-10 ~ AC-12）

1. **声明式场景引擎**：
   - `scenes/{plan,check,work,review,ask}.md` 完整定义场景元数据（`no/name/say/gist/when/access/exec/diff/max_rounds/effort/prefer/task/after`）与首轮/复核两段模板；
   - 加载优先级：`~/.config/harness-loop/scenes/<id>.md` > `<skill>/scenes/<id>.md`；
   - `loopctl.py cast <scene>`：支持自动跳宿主（`--me`）、场景轮次上限、脏目录拦阻、自动附带 diff、只读快照守卫、多成员并行竞评（`--parallel a,b`），并自动将交互摘要记入 `.agent-loop/<run>/DIALOGUE.md`（若处于活跃 run 中）。
2. **跨 Harness 预算化交接（`handoff`）**：
   - 借鉴 T3 Code `portable-handoffs`：默认 `token_budget=16000`（按保守估算 UTF-8 字节 / 字符预算分配）；
   - 优先级从高到低：
     1. 原始用户目标与本次新增指令（**永不截断**）；
     2. 目标工作区状态（分支、HEAD、最新 Checkpoint ref、未提交变更文件摘要、未闭环 `BLOCKING` findings）；
     3. 源会话最后几轮关键结论与命令结果（按剩余预算裁剪）；
     4. 被省略历史的文件路径指针（`DIALOGUE.md` / 原生 log 路径），供接手 Agent 按需查阅。
   - 写入 `.agent-loop/<run>/HANDOFF-<ts>-<from>-to-<to>.md`，若传 `--dispatch` 则自动调用 `delegate` 派给目标 Harness。
3. **`watch ↔ exit_policy` 全自动闭合**：
   - 在 `loopctl.py` 的 `cmd_watch`（单任务模式与整波模式）中，每当 job 落入终态：
     - `COMPLETED`：采样进度并调用 `ep_mod.supersede_reactions(manifest, "verifier_pass" | "job_completed")` 恢复熔断状态；
     - `STALLED` / `TIMEOUT` / `BLOCKED_OR_FAILED`：分类识别 `rate_limit_429` / `network_timeout`（`infra`）vs `capability_boundary`（`boundary`）vs `worker_stalled` / `job_failed`（`business`），调用 `ep_mod.record_reaction(...)` 并执行 `ep_mod.evaluate_exit_policy(...)`，自动决定是否进入 `HALF_OPEN` 或直接触发 `ESCALATED`；
     - 同步通过 `live_server.dispatch_notification(...)` 按需发送通知（若配置了通知通道）。

### 阶段 M4：`workflow_board.py`（AC-13 ~ AC-15）

1. **Task DAG 状态机（`.agent-loop/<run>/board.json`）**：
   - 状态列：`backlog` → `todo` → `in_progress` → `in_review` → `rework` → `blocked` → `done`；
   - `depends_on` DAG 校验：循环依赖检测（新增时拒绝环）、前置未 `done` 禁止置入 `in_progress`；
   - `task ready`：列出所有前置满足且处于 `todo` 的可执行任务，供主控按波次并行派活；
   - 默认流转规则（可按项目覆盖）：进入 `in_review` 建议交审校角色、被拒退回 `rework` 并指回原执行者、遇外部依赖入 `blocked` 保留上下文不误打回。
2. **行级审查项闭环（Review Findings）**：
   - 字段：`id, task_id, file, line, severity (BLOCKING|NON-BLOCKING|TECH-DEBT), root_cause, summary, status (open|fixed|wontfix|deferred), resolution, created_at, resolved_at`；
   - `task rework-brief --task-id <id>` 生成按根因聚合的定向返工清单；
   - `signoff` 守卫集成：若任务板存在 `status=open` 且 `severity=BLOCKING` 的 finding，阻断 `DONE`（除非显式解决或 `--force`）。
3. **跨运行经验复利（`learnings.md`）**：
   - `task retro` 自动汇总本轮已解决的 `BLOCKING` findings、熔断原因码与用户显式补充的规则，去重追加到 `<repo>/.agent-loop/learnings.md`（带标签、日期、适用模块路径）；
   - `search_learnings(repo, query, limit=5)` 按关键词/路径匹配返回最相关条目，供 `cast` / `handoff` / `delegate --with-learnings` 自动注入。

### 阶段 M5：`mcp_server.py` + `live_server.py`（AC-16 ~ AC-18）

1. **零依赖 Stdio MCP Server（`mcp_server.py`）**：
   - 标准 JSON-RPC 2.0 over stdin/stdout（支持 `Content-Length` 帧与 newline JSON 两种常见 MCP stdio 传输自动兼容）；
   - 协议版本协商（`2024-11-05` / `2025-03-26`），实现 `initialize`、`ping`、`tools/list`、`tools/call`、`resources/list`、`resources/read`；
   - 暴露 10 个核心 Tool + 2 个只读 Resource（`harness-loop://latest`、`harness-loop://board`），所有工具复用 Python 模块内部函数，不产生多余子进程开销。
2. **Loopback Hook 接收器 + 轻量 Web 实时看板（`live_server.py`）**：
   - 基于 `http.server.ThreadingHTTPServer`，强制绑定 `127.0.0.1`；启动时自动生成随机高熵 Bearer Token（也可由 `--token` 指定）并写入 `0600` 文件 `.agent-loop/<run>/live-server.json`；
   - `POST /api/hooks/event`：校验 Bearer Token，规范化字段（`harness, session_id, job_id, event_type, tool_name, status, message, ts`），采用 250ms trailing-edge debounce 原子落盘 `live-hooks.json`；
   - `loopctl.py hooks snippet`：输出带 `curl --max-time 1.5` 死端点兜底的 Claude / Codex / AGY Hook 配置 JSON/TOML；
   - `GET /`：内嵌轻量零外链 HTML+CSS+Vanilla JS 实时看板（支持深浅暖纸双色变量、自动轮询 `/api/state` 刷新：展示 Run 概览、三态熔断器、Task DAG 列看板、Worktree 状态、Checkpoints、Hook 活动流、审查 Finding 计数）。
3. **通知派发器（`notify`）**：
   - 支持通道：`macos`（`osascript display notification`）、`webhook`（通用 JSON POST，自动兼容飞书 `msg_type: text/interactive` 与通用 Slack/Discord `text` 字段）；
   - 通过环境变量 `HARNESS_LOOP_NOTIFY_WEBHOOK` 或 `manifest["notify"]` 配置，超短超时（3s），任何网络异常只记日志不抛错中断编排。

---

## 3. 验证与交付计划

1. **模块级隔离单测（不依赖真外部付费 API / 生产网络）**：
   - `test_harness_registry.py`：测 15 条 `agents.json` 校验、`scan`、`add --env-file`（含权限告警）、真实本地 Python 编写的 Mock ACP Server 端到端握手/对话/只读拒绝写权限/模型列表、并发 `test` 探针与冷却阻断。
   - `test_workspace_ops.py`：在真实临时 Git 仓库测 `worktree create/list/compare/merge/cleanup`、`checkpoint save/list/diff/restore`（验证 `git log` 零污染）、只读防篡改触发 Exit Code 3、新建未跟踪文件 diff 自动收集。
   - `test_scenes_handoff.py`：测 5 个内置场景解析与用户覆盖、自动跳宿主 `--me`、并行竞评、`handoff` 预算裁剪与源需求保留、以及 `watch` 触发 `STALLED` / `429` 自动联动 `exit_policy` 三态熔断与 `COMPLETED` 自动 `supersede`。
   - `test_workflow_board.py`：测 Task DAG 环检测、前置依赖阻断、`ready` 调度、状态流转、行级 finding 闭环与阻断 `signoff`、`retro` 沉淀与检索注入。
   - `test_mcp_and_live.py`：测 MCP Server `initialize / tools/list / tools/call / resources/read` 完整往返、Loopback Hook HTTP 鉴权（无 token 401 / 有效 token 200 + debounce 落盘）、Web 看板 HTML/JSON 响应、Webhook 本地回环接收与失败静默降级。
2. **全量回归**：执行 `python3 -B -m unittest discover -s ~/.agents/skills/harness-loop/scripts -p "test_*.py"`，确保新旧全部测试 100% 通过。
3. **文档与 Git 提交**：同步更新 `SKILL.md`、`README.md`、`references/v2-capabilities-guide.md`，按里程碑细粒度本地 commit（不主动 `git push`，留待用户拍板）。
