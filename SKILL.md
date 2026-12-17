---
name: harness-loop
description: Orchestrates multi-harness AI coding workflows across Antigravity (agy), Claude Code, Codex (incl. GPT-6.3-Astra), Kimi Code (k3.1-pro-highspeed), and 15+ CLI/ACP harnesses with an interactive Web Workbench (ui), guided hook/symlink setup, terminal picker, tmux dashboards, isolated git worktree Arena, hidden checkpoints, declarative scenes (plan/check/work/review/ask), Task DAG, and zero-token watch. Activate for cross-harness planning, parallel worktrees, code review, or spoken requests in Chinese/English like "打开实时控制台 / open web workbench", "一键配置环境 / run setup", "打开选择器 / pick", "让 GPT 审一下改动", "让 Kimi Code 审一下", "也让 Gemini 独立出一份方案", "这块交给 Codex 做", "查上下文体积", "申请槽位", "做个交接", "交卷预检", "打开任务看板".
metadata:
  short-description: Multi-harness Web Workbench, tmux loop, worktree Arena, and NL routing
---

# 多 Harness 动态闭环与实时控制台（`harness-loop`）

本 Skill 用于协调多个 AI 编程 Harness 协同开发——内置 **Antigravity（`agy`，本机默认 `gemini-4-neon` `xhigh`）**、**Claude Code（`claude`，本机默认 `deepseek-v4.1-flash` `max`）**、**Codex（`codex`，本机默认 `gpt-6.3-astra` `fast` `high`）** 与 **Kimi Code（`kimi`，本机默认 `k3.1-pro-highspeed` via ACP）**，角色花名册、共享台账 `.agent-loop/` 与 `tmux` 编排均与具体 Harness 解耦，可平顺扩展更多 CLI/ACP Harness。

## 0. 日常高频入口（安装后直接使用 `harness-loop`）

运行 `./install.sh --setup`（或 `harness-loop setup --yes`）后，CLI 包装器会自动挂载至 `~/.local/bin/harness-loop`：

| 入口命令 | 作用 | 常用参数 |
|---|---|---|
| `harness-loop ui`（别名 `workbench`） | **一键启动实时 Web Workbench**（`127.0.0.1`，端口冲突自动降级，未 `init` 仓库也可直接进场；SSE 实时流 + 行级 Diff 审查 + Task DAG + Worktree Arena + Checkpoints + Coordinator 运维） | `[--repo .] [--port 8765] [--strict-port] [--open\|--no-open] [--auto-init]` |
| `harness-loop setup` | **引导式幂等挂载**（带 `.bak.<ts>` 备份：扫本机 Harness、挂软链与 CLI、配 Claude `git-guard` + live telemetry Hooks 与 Codex preamble `notify`；纯 CLI+Skill+Hook，不注册 MCP） | `[--dry-run] [--yes] [--no-hooks] [--no-symlinks] [--no-bin] [--force-codex-notify] [--init-agents <repo>] [--json]` |
| `harness-loop pick` | **纯标准库终端交互选择器**（支持方向键与 `--plain` 数字兜底，在 `cast` / `resume` / `handoff` / `ui` 间一步直达；`resume` 自动排除只读 `consult` 会话） | `[--repo .] [--action cast\|resume\|handoff\|ui] [--task "..."] [--plain] [--dry-run] [--json]` |

> **两条核心保障**：
> 1. **实时控制台 + Tmux 双视角**：写任务与咨询会话默认进 `hl-<slug>` `tmux` 窗，同时可通过 `harness-loop ui` 在浏览器实时查看日志流、Hook 活动与审改闭环；
> 2. **全链路可追溯台账**：每次闭环都在目标仓库生成 Git 自动忽略的 `<repo>/.agent-loop/LATEST.md`，留存角色/赛道分配、提示词、交付实测、终审裁决与全端原生恢复命令。

---

## 1. 六阶段闭环与多里程碑并行模型

```text
[Phase 1: Architect 审查]   ──▶ init（设花名册/赛道）+ record --event audit_summary
[Phase 2: 规格包 + 派发]    ──▶ 产出 PRD / FRONTEND-DESIGN / TECH-SPEC / TEST-PLAN / HANDOFF
                            ──▶ 按 Wave + 独立 Worktree 调 delegate 并行启动进 tmux
[Phase 3: 进度与零Token守候]──▶ tmux attach / tmux status / tmux tail 实时看；watch --wave 零 Token 守候
                            ──▶ 任意端中途疑问用 consult（只读）或 inspect/view 互通
[Phase 4: Post-Verifier]    ──▶ audit_commits.py --stage <cui|full> + 读 Diff + 复跑快检 + 逐张读图
                            ├─ NEEDS_FIX（round < max_rounds，默认 2）▶ delegate --rework 回 Phase 3
                            └─ PASS ──────────────▶ 进入 Phase 5
[Phase 5: 交付实机体验]     ──▶ 跑活体健康检查（如 dev-status.sh）→ 扮演真实用户走通核心链路
[Phase 6: 结项或升级停机]   ──▶ signoff（DONE）| escalate（ESCALATED）| abort（ABORTED）
```

---

## 2. 闭环结束与升级停机条件（Exit Criteria）

闭环只有 **3 种合法终态**；`loopctl.py` 用硬门禁拦住超轮次自动返工与未达标强行结项：

| 终态 (`phase`) | 触发方式 | 必须同时满足的条件 | 后续动作 |
|---|---|---|---|
| **`DONE`**（正常完工） | `record --event signoff` | ① 全波 `jobs` 无活跃/未闭环失败项、worktree 已合并；② `audit_commits.py --stage full` 返回 `0 failed`；③ 已针对当前交付代次（`delivery_generation`）与完整 40 位 `HEAD` 记录 `verifier_audit --verdict PASS`；④ 已针对同代次同完整 `HEAD` 记录 `ux_walkthrough`（纯脚本/无界面任务显式传 `--skip-ux`）；⑤ 若已通过 `contract arm` 锁定机器验收合约，必须存在未漂移且匹配当前 `HEAD`/代次的全绿 `verification_results.json` | 输出门禁实测表、`exit_reason_code=COMPLETED` 与恢复命令；默认保留本地提交（未授权不 `git push`）与 `tmux` 供回看，确认清理时跑 `tmux stop --all` |
| **`ESCALATED`**（异常升级） | `record --event escalate`、`evaluate-exit --record-escalate`、`react --auto-escalate` 或派活门禁自动触发 | 命中任一 6 规则停机红线（带机器可读 `exit_reason_code` 与结构化 `escalation_context`）：① 能力边界 `CAPABILITY_BOUNDARY`（0 重试直出）；② 合约被篡改 `CONTRACT_DRIFT`；③ 总壁钟超时 `WALL_TIMEOUT`；④ 三态熔断器（`CLOSED → HALF_OPEN → OPEN`）触发 `SAME_ROOT_CAUSE` / `NO_PROGRESS` / `REGRESSION` / `CIRCUIT_OPEN`；⑤ `MAX_ROUNDS` / `MAX_INFRA_RETRIES` / `REACTION_ESCALATED`；⑥ `watch` 报 `STALLED`（600s）或 `TIMEOUT`（7200s）。详见 [references/exit-policy-and-circuit-breaker.md](references/exit-policy-and-circuit-breaker.md) | 立即停止自动派活，列出阻塞证据、原因码与可执行选项交用户拍板；用户确认后加 `--force` 放行 |
| **`ABORTED`**（用户中止） | `record --event abort` | 用户明确取消本轮目标或要求止损 | 按需保留或归档 worktree，停掉相关窗口后收口 |

---

## 3. `harness-loop`（`loopctl.py`）与 `audit_commits.py` 速查

CLI 包装器：`~/.local/bin/harness-loop`（直连 `"$HOME/.agents/skills/harness-loop/scripts/loopctl.py"`）。

| 命令 | 用途 | 核心参数 |
|---|---|---|
| `harness-loop ui` | **一键启动实时 Web Workbench（SSE 实时推流 + 5 大交互面板）** | `[--repo <d>] [--run-id id] [--port 8765] [--strict-port] [--open\|--no-open] [--auto-init] [--json]` |
| `harness-loop setup` | **一键挂载 Claude Hooks / Codex Notify / 软链 / CLI（无 MCP）** | `[--dry-run] [--yes] [--skip-scan] [--no-hooks] [--force-codex-notify] [--init-agents <d>] [--json]` |
| `harness-loop pick` | **终端交互选择器（`cast` / `resume` / `handoff` / `ui`）** | `[--repo <d>] [--run-id id] [--action <act>] [--task txt] [--plain] [--dry-run] [--json]` |
| `loopctl.py init` | 初始化闭环、花名册、赛道与退出策略 | `--repo <dir> --slug <slug> [--architect/--executor/--verifier] [--track k=h[:m]] [--max-rounds 2] [--max-wall-seconds 0] [--no-progress-limit 2] [--same-error-limit 2] [--max-infra-retries 4] [--require-contract] [--tmux-session s] --json` |
| `loopctl.py set-roster` | 运行中动态改角色/赛道/模型 | `--repo <dir> [--executor ...] [--track k=h[:m]] --json` |
| `loopctl.py delegate` | **派发写任务（默认进 tmux 窗，自动注入完整读码/全量跑测/防点修硬协议）** | `--repo <dir> --from <h> [--workdir <wt>] [--wave w] [--track t] [--label lbl] [--to h] [--with-learnings] (--prompt\|--prompt-file) [--provider p] [--fallback csv] [--model m] [--reasoning-effort\|--effort low\|medium\|high\|xhigh\|max] [--rework] [--force] [--tmux\|--no-tmux] --json` |
| `loopctl.py consult` | **只读跨端评审（自动注入全量通读/实跑验证/一次报全所有问题协议 + 默认 300s 预算 + 2 轮硬上限 + 防篡改）** | `--repo <dir> [--workdir <wt>] --from <h> --to <h> [--timeout 300] [--attach-diff] [--skip-tamper-check] [--provider p] [--model m] [--reasoning-effort\|--effort low\|medium\|high\|xhigh\|max] [--review-scope auto\|business\|tooling] [--max-consult-rounds 2] [--force] (--prompt\|--prompt-file) [--no-tmux] --json` |
| `loopctl.py harness` | **多 Harness 注册表（15+ CLI/ACP 扫描/添加/探针/模型）** | `scan \| show \| add <name> <kind> [--env-file f] -- <cmd...> \| remove \| models <name> \| test [names...] \| reset` |
| `loopctl.py worktree` | **托管 Git Worktree 与多方案竞跑对比（Arena）** | `create --name n \| list \| diff --name n \| compare --names a,b [--check-cmd c] \| merge --name n \| cleanup --name n [--delete-branch]` |
| `loopctl.py checkpoint` | **隐藏 Git Ref 无污染回合快照与回滚** | `save --label lbl \| list \| diff --from-ref r1 --to-ref r2 \| restore --ref r` |
| `loopctl.py cast` | **声明式场景快捷调用（`plan/check/work/review/ask`）** | `<scene> --repo <d> (--task\|--task-file) [--to a,b] [--me h] [--resume m:sid] [--diff base] [--model m] [--effort e] [--with-learnings] [--force] --json` |
| `loopctl.py scene` | **口语场景菜单、按场景持久化模型/深度与新建自定义场景** | `show [--me h] \| set <scene> [--first m] [--order a,b] [--for m --model M --effort E] \| new <id> ... \| match --text "..."` |
| `loopctl.py handoff` | **跨 Harness 预算化交接 / 主控自我换班** | `--repo <d> ([--from-job id] --to <h> [--token-budget 16000] \| --coordinator [--doing-now txt]) --json` |
| `loopctl.py task` | **Task DAG、行级审查闭环、待决策聚合与经验复利** | `add \| list \| ready \| move \| finding-add \| finding-resolve \| rework-brief \| decision-add \| decision-list \| decision-resolve \| retro \| learnings` |
| `loopctl.py context` | **跨端上下文体积监测（250k/400k 轮换阈值）** | `--repo <d> [--hours 3] [--over 400000] --json` |
| `loopctl.py slot` | **单机重资源互斥槽位 FIFO 队列（防并发爆机）** | `request --owner o [--command c] [--pid p] \| release --owner o \| status` |
| `loopctl.py git-guard` | **Worker Git 策略硬守卫 & Claude PreToolUse Hook** | `check --branch b --cmd "..." \| hook \| snippet` |
| `loopctl.py batch` | **幂等批次脚手架与 Worker 黑匣子交接页** | `init --repo <d> --boss b --workers a,b [--intent txt] --json` |
| `loopctl.py wrapup` | **交卷预检（白名单越界/密钥扫描/槽位/Base 漂移）** | `--repo <d> [--workdir wt] [--base main] [--allow glob] --json` |
| `loopctl.py hooks` / `serve` / `notify` | **Live Telemetry Hook 发射、Loopback 接收与通知** | `hooks emit --harness h --event e [--status s] [--repo .] \| hooks snippet --repo <d> \| serve --repo <d> [--port 8765] \| notify --title t --message m [--webhook url] [--macos]` |
| `loopctl.py providers` | **查看 CC Switch 上游 / 设备用链 / 清理** | `list [--harness h] [--queue-only] \| show --repo <d> \| set-fallback --harness h --providers csv \| cleanup` |
| `loopctl.py failover` | **手动/故障热切上游并两级断点恢复** | `--repo <d> (--job-id id \| --harness h) [--to-provider p] [--recovery-mode auto\|resume\|checkpoint] [--reason txt] --json` |
| `loopctl.py watch` | **零 Token 守候单任务/整波（自动联动退出策略与通知）** | `--repo <dir> (--job-id id \| --wave w \| --jobs id1,id2 \| --all-active \| --harness h) [--auto-failover --fallback csv] [--auto-escalate] [--notify] [--stall-timeout 600] --json` |
| `loopctl.py tmux` | 看板、接入、抓屏、停止 | `status \| dashboard \| attach [--job-id id] \| tail [--job-id id] [--lines 40] \| stop (--job-id id\|--all)` |
| `loopctl.py view` | **纯只读回放任意端会话全文** | `[--repo dir] [--target all\|dialogue\|claude\|codex\|agy] [--claude-id id] [--codex-id id] [--agy-id id] [--job-id id] [--last 10] [--full]` |
| `loopctl.py inspect` | 结构化只读切片 + 同步交卷 | `--harness <agy\|claude\|codex> --repo <dir> [--workdir <wt>] [--job-id id] [--sync-ledger] --json` |
| `loopctl.py record` | 写入事件、终审与停机终态 | `--repo <dir> --role <r> --event <type> --summary <txt> [--verdict PASS\|NEEDS_FIX] [--exit-reason-code CODE] [--error-fingerprint fp] [--skip-ux] [--allow-dirty] [--allow-squashed] [--audit-stage auto\|full\|cui\|none] [--no-stop-workers] [--force] [--commits csv]` |
| `loopctl.py contract` | **冻结/执行机器验收合约（SHA-256 锁）** | `arm --repo <d> --check "id=cmd" [--timeout 120] \| verify --repo <d> [--timeout 120] --json` |
| `loopctl.py react` | **Reaction 指纹去重、覆盖清零与分级升级** | `--repo <d> (--category <cat> --summary <txt> [--error <txt>] [--auto-escalate] \| --supersede <event>) --json` |
| `loopctl.py evaluate-exit` | **评估 6 规则退出决策与三态熔断器** | `--repo <d> [--sample-progress] [--record-escalate] --json` |
| `loopctl.py snippet` | 追加或升级项目 `AGENTS.md` 三行分工 | `[--append <repo>] [--update] [--json]` |
| `loopctl.py doctor` | 自检各 CLI、`tmux` 与软链 | `[--json]` |
| `audit_commits.py` | 7 项工程纪律与多里程碑审计 | `--repo <dir> --base <sha> [--stage full\|cui] [--skip-worktree-check] --json` |

---

## 3.5 口语驱动与双语路由（`agent-cast` 场景 + `coordinator-dispatch` 运维）

内置场景存放在 Skill 根目录 `scenes/`（用户自定义或覆盖文件存放在 `~/.config/harness-loop/scenes/`，升级 Skill 永不覆盖）。`harness-loop scene match --text "..." --json` 同时识别中英文口语，返回 `kind`（`scene` / `command`）、提取目标成员 `targets`（如 `codex`/`gpt`、`claude`、`agy`/`antigravity`、`gemini`、`opencode`、`qwen`、`kimi` 等）及深度 `effort`（`low`/`medium`/`high`/`xhigh`）：

### A. 声明式场景（`kind: "scene"` → `harness-loop cast`）

| 中英文口语示例 | 对应场景 | 默认模式与自动护栏 | 实际执行命令 |
|---|---|---|---|
| “这个方案也让 Gemini 独立出一份” | `plan` | 只读盲出方案（不传己方草稿）+ 事后防篡改 | `harness-loop cast plan --repo <r> --to gemini --task ...` |
| “让 GPT 看看我的方案有没有漏洞” | `check` | 只读、不跑项目代码、单次默认 5 分钟预算、最多 2 轮复核 | `harness-loop cast check --repo <r> --to codex --task ...` |
| “这块独立模块交给 Codex 去做” | `work` | 可写、强制检查干净目录/worktree | `harness-loop cast work --repo <r> --workdir <wt> --to codex --task ...` |
| “让 GPT 用 high 审一下刚才的改动” / “让 Kimi Code 审一下” / `code review` | `review` | 只读、自动附带未提交改动及未跟踪文件 diff、允许只读实跑测试、强制通读全量代码并一次报全所有问题、单次默认 5 分钟预算、最多 2 轮 | `harness-loop cast review --repo <r> --to codex --effort high --task ...` |
| “问问另一个模型怎么看” | `ask` | 快速只读第二视角咨询 | `harness-loop cast ask --repo <r> --task ...` |
| “看看现在默认都是怎么安排的” | — | 输出全部场景口语菜单、成员顺位与生效模型/深度 | `harness-loop scene show` |
| “以后审改动默认找 Codex，用 xhigh” | — | 持久化写入 `~/.config/harness-loop/registry.json`（单次则只传 `cast --to --model --effort`） | `harness-loop scene set review --first codex --for codex --effort xhigh` |
| “帮我加一个‘审文案’的专属场景” | — | 写入 `~/.config/harness-loop/scenes/copy-review.md` | `harness-loop scene new copy-review --name 审文案 ...` |

模型与深度解析遵循四层优先级：**本次 `cast --model/--effort` > 场景专属 `scene set --for` > 成员默认配置 > 场景默认 `effort`**。

### B. 主控运维与控制台直达（`kind: "command"`）

| 中英文口语示例 | 识别 `command` | 对应操作与命令 |
|---|---|---|
| “打开实时控制台” / `open web workbench` / `start ui` | `ui` | `harness-loop ui --repo <r>`（含行级 Diff 评论、Task DAG、Arena 与 Live SSE） |
| “一键配置环境” / “挂载 Hooks” / `run setup` / `onboarding` | `setup` | `harness-loop setup`（幂等配齐 Hooks、软链与 CLI 包装器） |
| “打开选择器” / “交互式选择” / `pick` | `pick` | `harness-loop pick --repo <r>`（`cast` / `resume` / `handoff` / `ui`） |
| “查一下上下文体积” / “上下文是不是快满了” / `context size` | `context` | `harness-loop context --repo <r>`（标出 250k/400k 轮换阈值） |
| “查槽位状态” / “申请重资源槽位” / `slot status` / `request slot` | `slot` | `harness-loop slot status\|request\|release --repo <r>` |
| “做个交接” / “主控换班” / `handoff` / `handover` | `handoff` | `harness-loop handoff --repo <r> (--to <h> \| --coordinator)` |
| “交卷前预检” / “跑一下 wrapup” / `wrapup check` | `wrapup` | `harness-loop wrapup --repo <r> [--workdir <wt>] [--allow <glob>]` |
| “打开任务看板” / “查待决策事项” / `task board` / `pending decisions` | `board` | `harness-loop task list --repo <r>` / `task decision-list` / Web Workbench「Task DAG & Decisions」 |

---

## 4. 通用纪律与防踩坑规则

1. **启用门槛、只读咨询与派活粒度**：文案、配置、文档、样式微调及几十行低风险小改免跨端审查直接 `commit`，不启用本 Skill；仅大项目、多轨道并行或高危大审查才委派 Codex 及其他 Harness。拿不准架构/接口时调用 `consult`（强制只读）；大方案做独立盲审时，只向对方传用户原话与必要背景，不传主控草稿；写代码用 `delegate`（同 `workdir` 防双写锁 + `HARNESS_LOOP_DEPTH < 2`），几十行内小改或与页面来回对接口的微调由主控直接改，只将接口定死的独立成块模块外派；读码与返工按改动风险分级，仅高危或大项目跨端委派时强制全链路通读与五类自检。
2. **零 Token 守候与严禁定时器轮询**：
   - `delegate`（异步派发）返回 `job_id` 与 `watch_cmd` 后，立即用后台命令（如 AGY `run_command` 设 `WaitMsBeforeAsync: 500`、`IsDaemon: false`）执行 `loopctl.py watch --repo <dir> (--job-id <id> | --wave <w>) --json`，随后**直接结束本轮**等待系统任务退出通知；**严禁**调用 `schedule` 设闹钟/定时器、写 `sleep` 循环或轮询 `tmux status`/`inspect`/`manage_task`。
   - `consult`（同步只读评审）本身阻塞至目标端返回，若被转入后台任务同样直接等待退出通知，**严禁**再设 `schedule` 定时器或轮询。
3. **默认模型与深度按注册表自动生效**：`~/.config/harness-loop/registry.json` 中的成员默认模型与深度会自动作用于 `delegate` / `consult` / `cast`（未配置时继承目标 CLI 全局默认，且绝不跨端传递认证或 Provider 环境变量）。本机默认：`codex` = `gpt-6.3-astra` `fast` `high`（`~/.codex/config.toml` 中 `service_tier = "fast"`）、`agy` = `gemini-4-neon` `xhigh`、`claude` = `deepseek-v4.1-flash` `max`、`kimi` = `k3.1-pro-highspeed`。详细模型别名与多赛道用法见 [references/cross-harness-mesh.md](references/cross-harness-mesh.md)。
4. **全量通读、完整跑测、一次性暴露全部问题与拒绝点修**：
   - 每次通过 `delegate` / `consult` / `cast` / `handoff` / Web Workbench 调用其他 Harness 时，`harness-loop` **自动注入 `[harness-loop 协作硬协议]`**（默认单次时间预算 `consult=300s` / `cast review|check|ask=5 min`、同步 `delegate --sync=1200s`，`scenes/review.md` 开启只读 `exec: true`）：
     - **审查端（`consult` / `review`；静态 `check` 仅做深度静态核验）**：必须在单次时间预算内通读完整 Diff、修改文件全文、调用方与测试；可执行审校场景须实跑只读测试验证（沙箱受限须如实写明命令与报错），**在本轮一次性指出范围内所有 `[BLOCKING]` / `[NON-BLOCKING]` / `[TECH-DEBT]` 问题**（严禁只报 1–2 个问题把其余留到下次 loop），按根因归类并列全同模块同类未覆盖入口与缺失不变量，末尾附诚实覆盖与核验清单。
     - **执行端（`delegate` / `work` / `rework` / `handoff`）**：动手前完整通读上下文；**严禁点修**（禁止只在报错行打局部 `if` 补丁），必须走「根因归类 → 确立统一不变量 → 同模块同类入口一次封死 → 并发/空窗/重试/迟到响应/边界等价五类自检与行为回归测试 → 跑完完整相关测试至 0 失败」，一次性清零全部已知问题。
   - **单次审查时间预算、全任务 2 轮硬上限与主控兜底收口（禁止无限审查循环）**：Codex（默认 `gpt-6.3-astra` `fast` `high`，高危复杂审校可升 `xhigh`）与 Kimi Code（`k3.1-pro-highspeed`）做合并前审查时，仅“本次 Diff 直接引入、会导致真实故障且写清触发路径与 `文件:行号` 的高危项”判 `BLOCKING`，历史旧债标 `[TECH-DEBT]`、依赖多重罕见巧合的极端假设标 `[NON-BLOCKING]`，不连坐阻断。
     - **单次审查时间预算**：`loopctl.py consult` 默认 `--timeout 300`（5 分钟），`scenes/review.md` / `scenes/check.md` 默认 `timeout_minutes: 5`；直接执行 `codex exec` 也须加同等时间预算。单次超时立即终止审查进程（返回 `CONSULT_TIMEOUT` / `next_action=complete_in_current_harness`），由当前主控 Harness 接手。
     - **同一个任务最多 2 轮审核（全场景统一硬上限）**：`loopctl.py consult` 内置 `MAX_CONSULT_ROUNDS` 机械拦截（`tooling` 与 `business` 均默认硬上限 **2 轮**，超限直接返回 `exit 2` 与 `next_action=complete_in_current_harness`，仅用户明确拍板后可传 `--force`）；`scenes/review.md` / `scenes/check.md` 同样锁定 `max_rounds: 2`。
     - **当前主控 Harness 直接收口**：达 2 轮审核上限或单次审核超时后，如果仍有未修完的问题，**由当前主控 Harness 直接完成最终修复、回归测试与对照 Spec 裁决收口**，严禁把剩余修复或第 3+ 轮审核继续抛回 Codex，也不得对门禁加固任务叠加 `/goal` 无限循环。
   - 同次返工尽量把被退回或被纠正的一类错转为类型约束或守卫测试（不新增按轮次命名的补丁测试文件）。
5. **复杂任务优先原生强编排**：Claude Code 多阶段任务保留首行 `ultracode`；Codex 多模块流结合 `codex-workflows`；注意 Codex macOS `workspace-write` 对 `.git/index.lock` 只读与禁绑本地端口限制。
6. **文档包、并行提示词与验收**：
   - 文档包骨架、三套执行官与对抗审查提示词模板见 [references/doc-pack-templates.md](references/doc-pack-templates.md)；
   - Tmux 监测、四维终审、两级审查标准与实机体验规范见 [references/verifier-and-ux-playbook.md](references/verifier-and-ux-playbook.md)。
7. **上游故障转移与两级会话断点恢复**：通过 `providers list` 只读查询 CC Switch 配置，`providers set-fallback` / `failover` / `watch --auto-failover` 支持用户指定备用链与中转慢/断热切；先试隔离 `0600` 运行时原生 `--resume`，遇不兼容 400/签名报错自动降级为确定性 `CHECKPOINT-*.md` 断点续传，详见 [references/provider-failover.md](references/provider-failover.md)。
8. **操作安全红线**：禁用 `rm`（清理用 `mv <path> ~/.Trash/` 或 `git worktree remove`）；使用原生 `git`（不加 AI 署名、未经授权不 `git push`）。
9. **v2 扩展与主控运维手册**：多 Harness ACP 注册表、Worktree/Arena、隐藏 Checkpoints、场景 `cast`、Task DAG 与实时 Web Workbench 见 [references/v2-capabilities-guide.md](references/v2-capabilities-guide.md)；上下文轮换（250k/400k）、主控自我换班、重资源互斥槽位、Git 硬守卫 Hook、低成本优先二段审校与故障不卡死矩阵见 [references/coordinator-ops-and-failure-matrix.md](references/coordinator-ops-and-failure-matrix.md)。

---

## 5. 终端直达与追溯清单（回复末尾必附）

- **Tmux 实时看板**：`tmux attach -t <tmux_session>`（或 `loopctl.py tmux attach --repo "<repo>"`）
- **闭环总台账**：`[LATEST.md](file://<repo>/.agent-loop/LATEST.md)`
- **一行统一回看**：`python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py view --repo "<repo>"`
- **按单会话跨目录回放**：`view --claude-id <id>` / `view --codex-id <id>` / `view --agy-id <id>`
- **原生接管命令**：
  - Claude Code：`claude logs <bg_id>` / `claude attach <bg_id>` / `cd "<workdir>" && claude --resume <sid>`
  - Codex：`cd "<workdir>" && codex resume <sid>`（原 worktree 已清理时：`codex resume --all -C "<repo>" <sid>`）
  - Antigravity：`conversation://<agy_id>`（CLI 会话另支持 `agy --conversation <agy_id>`）

---

## 6. 新项目 `AGENTS.md` 三行接入模板

运行 `python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py snippet --append <repo>`：

```markdown
## 多 Harness 协作角色（默认口径，均调用 `harness-loop`）

- **Antigravity（`agy`，本机默认 `gemini-4-neon` `xhigh`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。
- **Claude Code（`claude`，未指定时沿用全局默认、不传 `--model`；本机默认 `deepseek-v4.1-flash` `max`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——完整通读相关代码与调用链，严格按规格包 CUI-First 分阶段施工、跑完完整测试并拒绝点修，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。
- **Codex（`codex`，本机默认 `gpt-6.3-astra` `fast` `high`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（完整读码并实跑验证，一次性把范围内全部问题列清，严禁留待下次 loop；按根因收口至阻断清零，遵循统一不变量+同模块扫全，拒绝点修），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。
- **Kimi Code（`kimi`，本机默认 `k3.1-pro-highspeed` via ACP）**：作为高速并发实现与独立二审端，遵守同等全量通读、完整跑测、一次性暴露全部问题与防点修协议。
```
