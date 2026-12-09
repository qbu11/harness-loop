---
name: harness-loop
description: Orchestrates multi-harness AI coding workflows across 8 built-in harnesses (Antigravity, Claude Code, Codex, Gemini CLI, OpenCode, Kimi, Grok, ZeroClaw) plus extensible CLI/ACP v1 harnesses, with tmux live dashboards, isolated git worktree waves, blind parallel fanout, kqueue/loopd high-speed orchestration, zero-token monitoring, and bidirectional session traceability. Activate when planning doc packs, running parallel worktrees in tmux, consulting or delegating across harnesses, viewing logs, or auditing multi-milestone CUI-first deliveries.
metadata:
  short-description: Multi-harness tmux loop, worktree waves, and traceable audit
---

# 多 Harness 动态闭环与 Tmux 并行编排工作流（`harness-loop`）

本 Skill 用于协调多个 AI 编程 Harness 协同开发——内置 8 个本机 Harness：**Antigravity（`agy`）**、**Claude Code（`claude`）**、**Codex（`codex`，含 `gpt-6.2-sol`）**、**Gemini CLI（`gemini`）**、**OpenCode（`opencode`）**、**Kimi CLI（`kimi`）**、**Grok CLI（`grok`）** 与 **ZeroClaw（`zeroclaw`）**，并内置零外部依赖 **ACP v1 JSON-RPC 2.0 桥**、可选 **`acpx` 委托** 与分层 JSON 注册表（含官方 ACP Registry 预设），同时提供 `kqueue` 事件监听、纯 Python `.git` 快照、`loopd` 查询守护 + `loopctl-fast` 极速客户端与零落盘并发盲审 `fanout`。

> **两条核心保障**：
> 1. **全程 Tmux 可视化**：派发与咨询会话默认自动运行在 `hl-<slug>` `tmux` 会话中（Window 0 为总览看板，每个工作流占独立命名窗），随时 `tmux attach` 或 `loopctl.py tmux tail` 查进度；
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

## 3. `loopctl.py` 与 `audit_commits.py` 速查

脚本目录：`"$HOME/.agents/skills/harness-loop/scripts"`

| 命令 | 用途 | 核心参数 |
|---|---|---|
| `loopctl.py init` | 初始化闭环、花名册、赛道与退出策略 | `--repo <dir> --slug <slug> [--architect/--executor/--verifier] [--track k=h[:m]] [--max-rounds 2] [--max-wall-seconds 0] [--no-progress-limit 2] [--same-error-limit 2] [--max-infra-retries 4] [--require-contract] [--tmux-session s] --json` |
| `loopctl.py set-roster` | 运行中动态改角色/赛道/模型 | `--repo <dir> [--executor ...] [--track k=h[:m]] --json` |
| `loopctl.py harnesses` | **多 Harness 发现、探活与 ACP 注册表** | `list [--repo d] [--trust-repo] \| probe [--acp] [--fresh] \| show <id> \| sync-registry` |
| `loopctl.py delegate` | **派发写任务（默认进 tmux 窗）** | `--repo <dir> --from <h> [--workdir <wt>] [--wave w] [--track t] [--label lbl] [--to h] [--transport auto\|native_cli\|acp\|acpx] [--trust-repo] (--prompt\|--prompt-file) [--provider p] [--fallback csv] [--model m] [--reasoning-effort low\|medium\|high\|xhigh] [--rework] [--force] [--tmux\|--no-tmux] --json` |
| `loopctl.py consult` | **只读跨端评审（支持多目标并发）** | `--repo <dir> [--workdir <wt>] --from <h> --to <h1[,h2,...]> [--transport auto\|native_cli\|acp\|acpx] [--pool] [--allow-cooperative-readonly] [--trust-repo] [--provider p] [--model m] [--reasoning-effort low\|medium\|high\|xhigh] (--prompt\|--prompt-file) [--no-tmux] --json` |
| `loopctl.py fanout` | **多 Harness 零落盘并发盲审** | `--repo <dir> [--workdir <wt>] --from <h> --to <h1,h2,...> [--transport auto\|native_cli\|acp\|acpx] [--concurrency 6] [--allow-cooperative-readonly] (--prompt\|--prompt-file) [--compact] --json` |
| `loopctl.py loopd` | **常驻指纹校验查询守护 & 温 ACP 池** | `start \| stop \| status \| ping`（搭配 `build-fast` 编译零依赖 C 客户端 `scripts/bin/loopctl-fast` 实现 <3ms 热查询） |
| `loopctl.py build-fast` | **编译 `loopctl-fast` 与 `.pyc` 字节码** | `[--json]`（有系统 `cc` 时编译 C 瘦客户端，无编译器时优雅降级为 Python） |
| `loopctl.py providers` | **查看 CC Switch 上游 / 设备用链 / 清理** | `list [--harness h] [--queue-only] \| show --repo <d> \| set-fallback --harness h --providers csv \| cleanup` |
| `loopctl.py failover` | **手动/故障热切上游并两级断点恢复** | `--repo <d> (--job-id id \| --harness h) [--to-provider p] [--recovery-mode auto\|resume\|checkpoint] [--reason txt] --json` |
| `loopctl.py watch` | **零 Token 守候单任务/整波（macOS `kqueue`）** | `--repo <dir> (--job-id id \| --wave w \| --jobs id1,id2 \| --all-active \| --harness h) [--auto-failover --fallback csv] [--stall-timeout 600] [--compact] --json` |
| `loopctl.py tmux` | 看板、接入、抓屏、停止 | `status [--compact] \| dashboard \| attach [--job-id id] \| tail [--job-id id] [--lines 40] \| stop (--job-id id\|--all)` |
| `loopctl.py view` | **纯只读回放任意端会话（支持增量分页）** | `[--repo dir] [--target all\|dialogue\|claude\|codex\|agy] [--claude-id id] [--codex-id id] [--agy-id id] [--job-id id] [--last 10] [--since <seq>] [--compact] [--full]` |
| `loopctl.py inspect` | 结构化只读切片 + 同步交卷 | `--harness <agy\|claude\|codex> --repo <dir> [--workdir <wt>] [--job-id id] [--sync-ledger] --json` |
| `loopctl.py record` | 写入事件、终审与停机终态 | `--repo <dir> --role <r> --event <type> --summary <txt> [--verdict PASS\|NEEDS_FIX] [--exit-reason-code CODE] [--error-fingerprint fp] [--skip-ux] [--allow-dirty] [--allow-squashed] [--audit-stage auto\|full\|cui\|none] [--no-stop-workers] [--force] [--commits csv]` |
| `loopctl.py contract` | **冻结/执行机器验收合约（SHA-256 锁）** | `arm --repo <d> --check "id=cmd" [--timeout 120] \| verify --repo <d> [--timeout 120] --json` |
| `loopctl.py react` | **Reaction 指纹去重、覆盖清零与分级升级** | `--repo <d> (--category <cat> --summary <txt> [--error <txt>] [--auto-escalate] \| --supersede <event>) --json` |
| `loopctl.py evaluate-exit` | **评估 6 规则退出决策与三态熔断器** | `--repo <d> [--sample-progress] [--record-escalate] --json` |
| `loopctl.py snippet` | 追加或升级项目 `AGENTS.md` 三行分工 | `[--append <repo>] [--update] [--json]` |
| `loopctl.py doctor` | 自检各 CLI、`tmux` 与软链 | `[--json]` |
| `audit_commits.py` | 7 项工程纪律与多里程碑审计 | `--repo <dir> --base <sha> [--stage full\|cui] [--skip-worktree-check] --json` |

---

## 4. 通用纪律与防踩坑规则

1. **只读咨询、并发盲审与派活粒度**：拿不准架构/接口时调用 `consult`（强制只读，不支持原生只读沙箱的 Harness 在 macOS 自动套 `/usr/bin/sandbox-exec` 写拒护栏，无 OS 沙箱时 fail-closed 需显式 `--allow-cooperative-readonly`）；大方案多方盲审直接用 `fanout --to a,b,c`（或 `consult --to a,b,c`），各目标经匿名管道 `--blind-in-memory` 并发执行、执行期间零落盘确保互不可见，全部退出后再统一入账；写代码用 `delegate`（同 `workdir` 防双写锁 + `HARNESS_LOOP_DEPTH < 2`），几十行内小改由主控直接改。
2. **零 Token 守候与严禁定时器轮询**：
   - `delegate`（异步派发）返回 `job_id` 与 `watch_cmd` 后，立即用后台命令（如 AGY `run_command` 设 `WaitMsBeforeAsync: 500`、`IsDaemon: false`）执行 `loopctl.py watch --repo <dir> (--job-id <id> | --wave <w>) --json`，随后**直接结束本轮**等待系统任务退出通知；**严禁**调用 `schedule` 设闹钟/定时器、写 `sleep` 循环或轮询 `tmux status`/`inspect`/`manage_task`。
   - `consult`（同步只读评审）本身阻塞至目标端返回，若被转入后台任务同样直接等待退出通知，**严禁**再设 `schedule` 定时器或轮询。
3. **默认继承目标 Harness 全局模型**：未显式指定模型时不传 `--model`/`-m`（例如 Claude Code 默认沿用用户当前切换的 `fable` / `opus` 或供应商默认模型），且绝不跨端传递认证或 Provider 环境变量。详细模型别名与多赛道用法见 [references/cross-harness-mesh.md](references/cross-harness-mesh.md)。
4. **两级对抗审查与纠错棘轮**：用 Codex（推荐 `gpt-6.2-sol`）做合并前审查时，常规传 `--reasoning-effort high`，触及计费/权限/外部发信或关键持久化传 `xhigh`；仅“能说清触发路径的高危项”阻断放行，持续根因修复并复审直至阻断清零（`--max-rounds` 为自动返工保护护栏，同类阻断尝试 3 种思路无进展或需产品拍板时转 `ESCALATED`）；同次返工尽量把被退回或被纠正的一类错转为类型约束或守卫测试。
5. **复杂任务优先原生强编排**：Claude Code 多阶段任务保留首行 `ultracode`；Codex 多模块流结合 `codex-workflows`；注意 Codex macOS `workspace-write` 对 `.git/index.lock` 只读与禁绑本地端口限制。
6. **文档包、并行提示词与验收**：
   - 文档包骨架、三套执行官与对抗审查提示词模板见 [references/doc-pack-templates.md](references/doc-pack-templates.md)；
   - Tmux 监测、四维终审、两级审查标准与实机体验规范见 [references/verifier-and-ux-playbook.md](references/verifier-and-ux-playbook.md)。
7. **上游故障转移与两级会话断点恢复**：通过 `providers list` 只读查询 CC Switch 配置，`providers set-fallback` / `failover` / `watch --auto-failover` 支持用户指定备用链与中转慢/断热切；先试隔离 `0600` 运行时原生 `--resume`，遇不兼容 400/签名报错自动降级为确定性 `CHECKPOINT-*.md` 断点续传，详见 [references/provider-failover.md](references/provider-failover.md)。
8. **操作安全红线**：禁用 `rm`（清理用 `mv <path> ~/.Trash/`）；使用原生 `git`（不加 AI 署名、未经授权不 `git push`）。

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

- **Antigravity（`agy`）**：默认任 **Architect + Post-Verifier + 体验官**——负责项目审查、撰写 PRD/Tech-Spec/Test-Plan/Handoff 规格包，用 `loopctl.py delegate`（默认跑进 `tmux` 总览看板与分窗）派活并挂 `loopctl.py watch` 后台守候等待退出通知（严禁设定时器或轮询），完工后独立四维终审、实机体验并向用户结项。
- **Claude Code（`claude`，沿用当前全局默认模型，不传 `--model`）**：默认任 **Executor**（复杂需求默认首行 `ultracode`）——严格按规格包 CUI-First 分阶段施工与提交，遇口径疑问可 `loopctl.py consult` 取经，收口前自跑 `audit_commits.py` 并回写 `.agent-loop/LATEST.md`。
- **Codex（`codex`，如 `GPT-6.2-Sol`）**：按用户指定任 **Executor / 审校顾问**——承担独立模块实现或合并前两级对抗性代码审校（可用 `--reasoning-effort high|xhigh` 分级，按根因收口至阻断清零），保持原生会话可追溯（`codex resume`），进度与交付同步至 `.agent-loop/LATEST.md`。
```
