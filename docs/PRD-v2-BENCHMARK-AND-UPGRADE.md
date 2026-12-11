# PRD: `harness-loop` v2 对标升级与多 Harness 编排能力补全

> 版本：v2.0  
> 基线提交：`09088ac`（已具备 tmux 看板、CC Switch 故障转移、Composio AO 风格三态熔断器、SHA-256 机器验收合约、`MAX_CONSULT_ROUNDS` 审查硬上限）  
> 对标参考：`stablyai/orca`、`pingdotgg/t3code`、`multica-ai/multica`、`KKKKhazix/khazix-skills/agent-cast`、`AllenChen-Xingan/skills/coordinator-dispatch`

---

## 1. 四项目横向对比与现状差距剖析

### 1.1 定位差异总览

| 维度 | **Orca** (`stablyai/orca`) | **T3 Code** (`pingdotgg/t3code`) | **Multica** (`multica-ai/multica`) | **agent-cast** (`khazix-skills`) | **当前 `harness-loop`** (`09088ac`) |
|---|---|---|---|---|---|
| 产品形态 | Electron 桌面 ADE + 移动端 + CLI | Electron/Web/iOS/Android 控制面 + MCP Server | Web/Desktop + Go/PG 服务端 + 多机 Daemon + CLI | 零依赖 Python CLI Skill | 零依赖 Python CLI + `tmux` Skill |
| Harness 覆盖 | 15+ CLI（原生钩子协议 + 伪 tmux 派发） | 10+ 内置 + 官方 ACP Registry（ACP v1/v2） | 11+ CLI（多机 Runtime 自动扫描） | 15 个内置（6 协议：`codex/claude/agy/zcode/openclaw/acp`）+ 自定义 `--env-file` | **硬编码 3 个**（`agy/claude/codex`），无 ACP 客户端 |
| Worktree 生命周期 | 一等公民（`worktree create/ps`、父子 worktree、多模型同题竞跑对比） | 每线程独立 worktree/branch + Diff 面板 + 一键 PR | Daemon 托管本地工作区 | 仅做脏目录拦截，由主助手手动建 worktree | **0 行 `git worktree` 托管代码**，需手工建删 |
| 回合快照与回滚 | Diff 审查 + 分支隔离 | **隐藏 Git Ref Checkpoints**（无污染工作区快照 + 精确 Turn Diff + 回滚） | Issue 维度记录 run 与 diff | 无 | 仅文本版故障转移快照，**无 Git 级回滚点** |
| 只读安全守卫 | 权限模式 + 人工 diff 审批 | 4 级权限模式（Supervised / Auto-accept / Auto / Full） | Workspace 安全模型 + 人工合并 | **事后目录快照比对**（只读改文件/改 HEAD 报 Exit 3）+ 宿主 env 净化 | 依赖各 CLI 只读 flag，**无事后文件/HEAD 篡改校验** |
| 跨端交接（Handoff） | Full Handoff vs Supervised Orchestration 分离 | **Portable Context Handoff**（16k token 预算跨模型/跨 Harness 续写） | 看板列自动移交给下一 Agent/成员 | 单成员 `--resume`，无跨模型交接 | 仅同 Harness 换供应商 failover，**无跨 Harness 交接** |
| 场景与快捷编排 | 预设 skill-guides + Bot 触发 | Workflows (Labs) 持久化多步 TS 流水线 | Issue 看板状态流转 + Skills 沉淀 + Autopilot 定时 | **5 个声明式 Markdown 场景**（`plan/check/work/review/ask`）+ 自动附带未跟踪文件 diff | 长命令参数组装，无声明式场景与未跟踪 diff 自动打包 |
| 任务编排与协作 | Task DAG + ask/reply 门禁 | 线程队列 + MCP 外部编排 | **Issue/Task 看板 + 自动流转 + 行级/评论讨论 + Skills 经验复利** | 单次/并行调用，无任务板 | 仅平铺 `wave` + `jobs`，**无 Task DAG 与经验沉淀** |
| 外部开放接口 | Orca CLI + Loopback HTTP Hook（Bearer + 1.5s 超时） | **OAuth MCP Server** + `t3 thread` CLI + Webhook 事件 | **OAuth 2.1 HTTP + stdio MCP Server** + 飞书/Slack/企微/微信 Bot | 纯 CLI | 纯 CLI，**无 MCP Server / Loopback Hook / 通知钩子** |
| 退出策略与工程门禁 | 人工审核为主 | 线程完成态与 Checkpoint 分离 | 人工审批合并 | `max_rounds` + 成员冷却（300s） | **强项**：6 规则退出、三态熔断、SHA-256 合约、`audit_commits.py`、`MAX_CONSULT_ROUNDS` |

### 1.2 当前 `harness-loop` 的 6 大逻辑与功能短板

1. **短板一：扩展性名实不符（硬编码 3 Harness，缺 ACP 与自检冷却）**
   - 文档声明“可平顺扩展更多 CLI/ACP Harness”，但代码中 `HARNESSES = ("agy", "claude", "codex")` 写死且 `ACP` 实现为 0。
   - 缺少像 `agent-cast` 一样的声明式成员注册表（`agents.json`）、零依赖 JSON-RPC 2.0 ACP 客户端、`--env-file` 多配置派生、宿主会话变量净化（防子 CLI 继承宿主状态）及单成员失败冷却期（防连撞 429）。
2. **短板二：缺少 Worktree 托管、多方案竞跑对比、无污染 Checkpoint 与只读防篡改**
   - 并发隔离完全依赖调用方手敲 `git worktree add/remove`，容易路径冲突、漏清理或误用脏目录。
   - 缺少 T3 Code 式的**隐藏 Git Ref Checkpoint**（`refs/harness-loop/checkpoints/...`），无法在不污染分支提交历史的前提下追踪单轮改动（Turn Diff）或原子回滚。
   - 缺少 Orca 式的**同题多方案竞跑对比（Arena Compare）**与择优合并流程。
   - `consult` 只靠 CLI 参数声称只读，未做执行前后目录与 `HEAD` 快照校验，也未自动打包新建未跟踪文件的 unified diff。
3. **短板三：轻量日常协作门槛高、跨 Harness 接力断裂、`watch` 与 `exit_policy` 未自动闭合**
   - 临时要“独立出方案 / 盲审看方案 / 审未提交改动”时，需要手写大段 prompt 与多条 `loopctl` 参数，缺少 `agent-cast` 式声明式场景模板（且支持用户目录自定义覆盖）。
   - 当 Claude 做到一半卡壳或触及边界想无缝交给 Codex / AGY / ACP 续做时，没有 T3 Code 式的预算化 `handoff` 打包机制。
   - **关键逻辑缺口**：`watch` 检测到任务卡死（`STALLED`）、超时（`TIMEOUT`）、失败（`BLOCKED_OR_FAILED`）或 429 时，目前未自动写入 `exit_policy.record_reaction()` 触发三态熔断器与分级升级，导致上一轮建设的退出策略系统在自动巡检链路中存在断层。
4. **短板四：平铺 `jobs` 缺少 Task DAG、行级审查项追踪与跨运行经验复利**
   - 复杂需求中任务之间存在先后依赖（`depends_on`）和流转状态（`todo → in_progress → in_review → rework → blocked → done`），缺少 Multica 式的结构化任务板状态机。
   - 审查返工依赖整段自由文本，缺少 Orca/T3 Code 式的行级 `file:line` 审查 finding 闭环表（区分 `BLOCKING / NON-BLOCKING / TECH-DEBT` 及 `open / fixed / wontfix` 状态）。
   - 闭环结束后踩坑教训散落在历史 `LATEST.md`，缺少 Multica 式的经验沉淀（`learnings.md`）与新任务自动检索注入。
5. **短板五：缺少 MCP Server、实时 Hook 总线与非侵入看板/通知**
   - 外部 Agent 调用 `harness-loop` 仍需拼装复杂 Shell 命令；缺少 T3 Code / Multica 式的标准 **stdio MCP Server**。
   - 进度观测依赖轮询日志与 `tmux attach`；缺少 Orca 式的 **Loopback HTTP Hook 接收器（Bearer Token）**、轻量本地 Web 实时看板与结项/熔断主动通知（macOS 通知 + Webhook/飞书机器人）。
6. **短板六：跨端 GUI / 多机远程 Runtime / IM 双向交互（明确划入 v3 边界）**
   - 原生 Electron 桌面端、iOS/Android 移动 App、PostgreSQL 多人团队云、浏览器 Design Mode、SSH 多机远端 Daemon、飞书/Slack 双向审批 Bot 属于重运行时形态；`harness-loop` 坚持“零外部依赖核心 + 可选扩展”的边界，v2 先补齐协议与本地轻量服务底座，重运行时与远端多机归入 v3 演进路线图。

---

## 2. 产品目标与架构边界

### 2.1 核心设计原则

1. **零外部依赖底线不变**：v2 全部核心模块继续基于 Python 3.9+ 标准库与本机 `git` / `tmux`，不引入 `pip` 依赖、Node 构建链或数据库进程。
2. **模块化演进，拒绝把 `loopctl.py` 堆成巨石**：新增能力按职责拆分为独立模块（`harness_registry.py`、`workspace_ops.py`、`scenes_handoff.py`、`workflow_board.py`、`mcp_server.py`、`live_server.py`），`loopctl.py` 仅作薄路由与兼容集成层。
3. **100% 向后兼容**：既有 `init / delegate / consult / watch / failover / contract / react / evaluate-exit / view / tmux / audit_commits` 接口与原有 85+ 测试全部保持通过。
4. **安全与纪律不妥协**：沿用禁用 `rm`、绝不存明文密钥进仓库、`--env-file` 权限 `0600` 校验、严禁自动 `git push`、只读场景事后篡改即报警。

### 2.2 分期范围划分

| 期别 | 包含模块 | 交付状态 |
|---|---|---|
| **v2.0（本轮立即实现并验证）** | **M1** 多 Harness 注册表 + ACP 客户端 + 冷却/探针<br>**M2** Worktree 托管 + 多方案对比 + 隐藏 Git Ref Checkpoint + 只读防篡改 + 完整 Diff 打包<br>**M3** 声明式场景 `cast` + 跨 Harness 预算化 `handoff` + `watch ↔ exit_policy` 全自动联动<br>**M4** 结构化 Task DAG 任务板 + 行级审查闭环 + `learnings.md` 经验复利<br>**M5** 零依赖 Stdio MCP Server + Loopback Hook 接收器 + 轻量 Web 实时看板 + 通知派发器 | **本轮全量交付并单测通过** |
| **v3.0（后续演进规划，纳入 Roadmap）** | **R1** SSH 远端 Worktree 与 Relay Hook 转发（对标 Orca SSH / Multica 多机 Daemon）<br>**R2** 飞书/Slack/Telegram 双向 Bot 审批与远程触发（对标 Multica Channels / Orca Bots）<br>**R3** 定时 Autopilot / GitHub Webhook 触发器（对标 Multica Autopilots / T3 Workflows）<br>**R4** 浏览器元素拾取 Design Mode 插件桥接（对标 Orca Design Mode） | 写入 v3 演进架构设计，按需独立立项 |

---

## 3. v2.0 功能需求与验收标准（AC-01 ~ AC-18）

### M1：可扩展多 Harness 注册表与内置 ACP 协议客户端

- **AC-01（声明式注册表与自动发现）**：内置 `agents.json` 覆盖 15 个主流 CLI/ACP Agent（Codex、Claude、Antigravity、Gemini CLI、Grok Build、OpenCode、Hermes、OpenClaw、pi-acp、DeepSeek Harness、ZCode、CodeBuddy、Qwen Code、Kimi Code、MiniMax Code）；`loopctl.py harness scan` 1 秒内扫描本机可用成员并持久化至 `~/.config/harness-loop/registry.json`（不存密钥），支持识别 `PATH` 中未登记的 `*-acp` / `acp-*` 工具并提示手动注册。
- **AC-02（自定义成员与 `--env-file` 隔离）**：支持 `loopctl.py harness add <name> <kind> [--model M] [--effort E] [--env-file F] [--] <cmd...>`，运行时自动净化宿主环境变量（`ANTIGRAVITY_* / CLAUDECODE / CODEX_THREAD_ID` 等），加载 `--env-file` 并对非 `0600` 权限发出告警。
- **AC-03（纯标准库 ACP 客户端）**：支持 JSON-RPC 2.0 over stdio 完整握手（`initialize → session/new | session/resume | session/load → configOptions/model/effort 选择 → session/prompt`），实时处理 `session/update` 文本/工具流与 `session/request_permission`（只读模式下拒绝写/执行权限或按策略受控响应），支持 `loopctl.py harness models <name>` 探测 ACP 可选模型与深度。
- **AC-04（能力探针与失败冷却）**：`loopctl.py harness test [members...]` 在独立空临时目录并发探测成员的“应答能力”与“写文件能力”；失败成员自动写入冷却时间（默认 300s，可配置），冷却期内非 `--force` 自动拦阻重试并给出下一顺位备选。
- **AC-05（主链路无缝接入）**：`loopctl.py consult` 与 `loopctl.py delegate` 除内置 `agy/claude/codex` 外，可直接指定注册表中任意成员（含 `acp / zcode / openclaw` 及自定义 `--env-file` 成员）。

### M2：Worktree 托管、无污染 Checkpoint 与只读防篡改守卫

- **AC-06（Worktree 全生命周期托管）**：`loopctl.py worktree create|list|diff|compare|merge|cleanup` 统一管理隔离工作树（默认置于 `<repo>/.worktrees/<name>` 或 `--dir`，自动建分支、登记进 `manifest.json`、安全清理且严禁使用 `rm`，必要时通过 `git worktree remove` 或移入废纸篓）。
- **AC-07（多方案同题竞跑与对比）**：`loopctl.py worktree compare --repo <r> --names a,b [--check-cmd <cmd>]` 并排对比多个 worktree 的变更文件列表、增删行数、`git diff --stat`、提交数及可选验收命令结果，输出结构化 JSON + Markdown 决策对比表；支持 `worktree merge --name <winner>` 择优合入。
- **AC-08（隐藏 Git Ref 无污染 Checkpoints）**：`loopctl.py checkpoint save|list|diff|restore` 使用 `git write-tree` + `git commit-tree` 写入隐藏引用 `refs/harness-loop/checkpoints/<run>/<label>`，**零污染用户当前分支与 `git log`**；支持查看任意两个 checkpoint 之间的精确 Turn Diff，以及原子恢复工作区至指定 checkpoint。
- **AC-09（只读事后篡改守卫 & 完整 Diff 自动收集）**：只读调用（`consult` 与只读 `cast` 场景）执行前后抓取 `HEAD` 与目录状态快照（含未跟踪文件 mtime/size，且用 `--no-optional-locks` 不碰 index 锁）；若发现文件被篡改或 `HEAD` 漂移，明确输出违规清单并以 **Exit Code 3** 告警；审改动场景自动收集 `git diff HEAD` + 新建未跟踪文件 `--no-index` diff（超阈值自动落临时文件）。

### M3：声明式场景编排（`cast`）、跨 Harness 预算化交接（`handoff`）与 `watch ↔ exit_policy` 联动

- **AC-10（声明式场景体系与 `cast` 快捷入口）**：内置 `scenes/{plan,check,work,review,ask}.md`（YAML frontmatter + 正文 + `=== 再来一轮 ===`），支持 `~/.config/harness-loop/scenes/` 用户级热覆盖；`loopctl.py cast <scene> --repo <r> --task <txt|file> [--to <m>] [--me <m>] [--resume <id>] [--diff <base>] [--parallel a,b]` 自动跳过当前宿主自身、按场景路由候选成员、自动挂载 diff、并写入台账。
- **AC-11（跨 Harness 预算化交接 `handoff`）**：`loopctl.py handoff --repo <r> --from-job <id> --to <target_harness> [--token-budget 16000] [--workdir <wt>] [--dispatch]` 自动采集源任务目标、最新进展/回复、工作区 diff 摘要、最近 Checkpoint 引用与未解审查项，在指定 Token 预算内生成确定性 `HANDOFF-*.md`（原始需求与新指令永不截断，长历史附原文路径按需检索），可选立即派发给目标 Harness。
- **AC-12（`watch ↔ exit_policy` 全自动熔断联动）**：`loopctl.py watch` 在观测到 `STALLED`、`TIMEOUT`、`BLOCKED_OR_FAILED`（区分 429/网络 `infra` 与业务失败/能力边界）时，自动调用 `exit_policy.record_reaction()` 与 `evaluate_exit_policy()`，在返回 JSON 中附带 `exit_decision`、`circuit_state`、`exit_reason_code`，并在触发 `escalate` 时自动更新 manifest 升级状态；任务成功恢复时自动触发 `supersede` 清零同类失败计数。

### M4：结构化任务板 DAG、行级审查闭环与经验复利

- **AC-13（持久化 Task DAG 与列流转引擎）**：`loopctl.py task add|list|ready|move|assign|next` 在 `.agent-loop/<run>/board.json` 维护任务图，支持 `depends_on` 依赖校验（未全 `done` 不允许流转到 `in_progress`）、状态列机（`backlog → todo → in_progress → in_review → rework → blocked → done`）与列交接建议（如进入 `in_review` 自动推荐审校成员，遇外因入 `blocked` 不误退回）。
- **AC-14（行级审查项闭环）**：`loopctl.py task finding-add|finding-list|finding-resolve` 记录带 `file:line`、`severity (BLOCKING|NON-BLOCKING|TECH-DEBT)`、`root_cause`、`status (open|fixed|wontfix|deferred)` 的审查项；`task rework-brief` 自动聚合全部 `open` finding 生成精准定向返工提示词；`signoff` 前可检查是否仍有未闭环的 `BLOCKING` finding。
- **AC-15（跨运行经验复利）**：`loopctl.py task retro --repo <r> [--save-learning]` 从本次运行的审查项、熔断事件与修复结论中提炼结构化经验写入 `<repo>/.agent-loop/learnings.md`（及可选全局 `~/.config/harness-loop/learnings.md`），后续 `cast` / `handoff` / `delegate` 支持 `--with-learnings` 按关键词自动检索相关踩坑条目注入上下文。

### M5：零依赖 Stdio MCP Server、Loopback Hook 接收器与轻量实时看板

- **AC-16（纯标准库 Stdio MCP Server）**：`loopctl.py mcp [--repo <r>]` 实现 MCP JSON-RPC 2.0（`initialize`、`notifications/initialized`、`tools/list`、`tools/call`、`resources/list`、`resources/read`），暴露不少于 10 个结构化工具（`hl_status`、`hl_harness_scan`、`hl_cast`、`hl_worktree`、`hl_checkpoint`、`hl_handoff`、`hl_task_board`、`hl_evaluate_exit`、`hl_consult`、`hl_delegate`），任何 MCP 客户端零配置即连。
- **AC-17（Loopback Hook HTTP 接收器 + 轻量 Web 实时看板）**：`loopctl.py serve --repo <r> [--port 0] [--token <t>]` 启动本地回环 HTTP 服务（仅绑定 `127.0.0.1`）：
  - `POST /api/hooks/event`（校验 `Authorization: Bearer <token>`）：接收外部 CLI Hook 实时事件（`PreToolUse / PostToolUse / Notify / WaitingApproval / Done`），250ms 防抖落盘至 `.agent-loop/<run>/live-hooks.json`；提供 `loopctl.py hooks snippet` 生成带 1.5s 超时防死锁的 Claude/Codex/AGY hook 配置片段。
  - `GET /` 与 `GET /api/state`：零构建单页 HTML 实时仪表盘，展示当前 Run、熔断器三态、Task DAG 看板、Worktree 列表、Checkpoints、最近 Hook 活动与 `LATEST.md` 日志，支持浏览器一键查看。
- **AC-18（事件主动通知）**：`loopctl.py notify` 支持在波次完工、熔断升级（`ESCALATED`）或等待审批时触发 macOS 本地通知（`osascript`）与通用 HTTPS Webhook（含飞书群机器人文本/卡片格式），失败静默降级绝不阻塞主流程。

### M6：主控运维守卫（取长补短自 `coordinator-dispatch`，v2.1 已交付）

- **AC-19（跨 Harness 上下文体积监测与双阈值轮换）**：`loopctl.py context` 以 1 MiB 倒序扫描本仓库及所有 worktree 的 Claude Code 与 Codex JSONL 会话日志，输出实时 token 体积并按 250k（阶段轮换）/ 400k（强制轮换）分级提示（`OK / ROTATE_AT_STAGE / ROTATE_NOW`）。
- **AC-20（Coordinator 自我换班交接包）**：`loopctl.py handoff --coordinator` 自动汇总活跃作业、重资源槽位占有/排队、后台进程、待人类决策队列、未闭环 `BLOCKING` findings、Worktrees 与最近 Checkpoints，写出无密钥的 `COORDINATOR-HANDOFF.md` 与单行接班首消息。
- **AC-21（单机重资源互斥槽位 FIFO 队列）**：`loopctl.py slot request|release|status` 协调全量 `cargo test` / 全量构建 / E2E 互斥执行，支持 FIFO 排队、释放自动晋升、PID 存活与 TTL 超时防死锁回收。
- **AC-22（Worker Git 策略硬守卫 & Claude PreToolUse Hook）**：`loopctl.py git-guard check|hook|snippet` 以纯 Python 零依赖实现 15+ 条分支/远端/`gh`/禁 `rm`/分支漂移硬拦截规则，Hook 违规返回 Exit Code 2 直接阻断模型执行。
- **AC-23（幂等批次脚手架、待决策聚合与三次同类错规则棘轮）**：`loopctl.py batch init` 生成不覆盖已有文件的 `common.md`、`<worker>.md`、`msg-<worker>.txt` 及黑匣子状态页；`task decision-add|list|resolve` 批量聚合待人拍板选项；同 `root_cause` 第 3 次出现自动触发规则建议提示。
- **AC-24（结构化交卷预检）**：`loopctl.py wrapup` 一次机检文件白名单越界、密钥/Token 正则泄露、Base 落后提交数、未释放槽位与未闭环 `BLOCKING` findings。

---

## 4. v3.0 后续演进路线图（超出零依赖本地 Skill 范围的规划）

以下能力在 Orca / T3 Code / Multica 中属重服务/重客户端特性，本轮不盲目引入重型运行时，但在 v2 数据契约中预留扩展点，按需立项推进：

1. **R1 远程 SSH Worktree & Relay Daemon**：基于 v2 `workspace_ops.py` 抽象执行端接口与 `live_server.py` 的 Hook 协议，增加 SSH 隧道转发与远端守护进程，实现笔记本休眠后云端续跑。
2. **R2 飞书 / Slack / Telegram 双向审批 Bot**：在 v2 单向 `notify` Webhook 基础上，增加带签名校验的入站命令处理器，支持在群聊里 `@bot` 派单、审批 `--force` 放行或回复澄清问题。
3. **R3 定时 Autopilot 与 GitHub PR/Issue Webhook 监听**：复用 v2 `workflow_board.py` 与 `exit_policy.py`，增加 cron 触发器（如每日巡检、依赖升级、PR Review 自动跟进）。
4. **R4 浏览器 Design Mode 桥接**：通过 Chrome DevTools MCP 或轻量书签脚本拾取页面 DOM/CSS/截图并自动注入 `cast` / `delegate` 任务上下文。
