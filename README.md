# harness-loop

> 多 Harness 动态闭环协作与 `tmux` 并行编排 Skill —— 内置 **Antigravity (`agy`, `gemini-4-neon` `xhigh`) ↔ Claude Code (`claude`, `deepseek-v4.1-flash` `max`) ↔ Codex (`codex`, `gpt-6.3-astra` `fast` `high`) ↔ Kimi Code (`kimi`, `k3.1-pro-highspeed`)**，并可平顺扩展更多 CLI/ACP Harness。
> 纯 Python 3 标准库实现（零外部依赖）、全会话 `tmux` 实时可视化、零等待 Token 消耗。

---

## 一行零配置安装（macOS / Linux 新电脑直装）

```bash
# 安装并自动配齐 Hooks / 软链 / ~/.local/bin/harness-loop（推荐，纯 CLI+Skill 无 MCP）
curl -fsSL https://raw.githubusercontent.com/qbu11/harness-loop/main/install.sh | bash -s -- --setup

# 仅安装目录、技能软链与 CLI 包装器，然后运行 doctor
curl -fsSL https://raw.githubusercontent.com/qbu11/harness-loop/main/install.sh | bash
```

安装脚本要求 Python `>= 3.9`（纯标准库即可运行与执行 `setup`；仅可选的 Codex Provider Failover TOML 解析在 Python `< 3.11` 时需要 `tomli`），自动完成：
1. 克隆到规范目录 `~/.agents/skills/harness-loop`；
2. 挂载 **Claude Code**（`~/.claude/skills/`）、**Codex**（`~/.codex/skills/`）、**Antigravity**（`~/.gemini/config/skills/`）与 **Antigravity CLI**（`~/.gemini/antigravity-cli/skills/`）软链，并挂载 `~/.local/bin/harness-loop`（`chmod +x bin/harness-loop`）；
3. 传入 `--setup` 时先运行 `loopctl.py setup --yes`（配置 Claude `PreToolUse` git-guard + live telemetry Hooks 与 Codex preamble `notify`，不注册任何 MCP Server，修改前自动做 `.bak.<ts>` 备份），最后运行 `loopctl.py doctor`。

安装同时为项目写入协作约定：

```bash
curl -fsSL https://raw.githubusercontent.com/qbu11/harness-loop/main/install.sh | bash -s -- --setup --init-agents /path/to/your-repo
```

---

## 日常快捷入口（Web Workbench / Setup / Picker）

- **`harness-loop ui`**（别名 `workbench`）：一行启动本地交互式实时控制台（`127.0.0.1:8765`，端口冲突自动退避到空闲端口，未运行 `init` 的新仓库也可直接进场）。内置 **SSE 实时推送**（`/api/events`）与五大面板：
  1. **Threads & Cast**：发派声明式场景（`plan/check/work/review/ask`/自定义）与 `delegate`（支持扩展 ACP 异步流式输出）、回复续跑、取消作业、跨端 `handoff` / `failover`；
  2. **Diff & Review**：解析工作区/未跟踪文件/Worktree/Checkpoint 完整 Diff，点击 `file:line` 挂审查问题单并一键生成/派发返工简报；
  3. **Task DAG & Decisions**：可视化 `backlog → done` 依赖调度、未闭环 `BLOCKING` 阻断门禁、待人类决策队列与 `retro` 经验沉淀；
  4. **Worktrees & Checkpoints**：Worktree Arena 并排跑分对比/择优合并/清理，以及隐藏 Git Ref 快照保存、Diff 与安全回滚；
  5. **Coordinator & Harnesses**：250k/400k 上下文扫描、重资源互斥槽位队列、交卷预检（`wrapup`）、6 规则退出策略、Harness 探针/冷却重置、Hook 片段与实时通知测试。
- **`harness-loop setup`**：引导式幂等宿主挂载（支持 `--dry-run` 预览与 `--yes` 非交互），在不覆盖已有配置与用户自定义 Codex `notify` 的前提下配齐 Hooks、软链与 CLI 包装器（不触碰任何 MCP 配置）。
- **`harness-loop pick`**：纯标准库终端交互选择器（方向键 + `--plain` 数字兜底），一步触发 `cast`、`resume`（自动排除只读 `consult` 会话）、`handoff` 或 `ui`。

---

## 核心能力

1. **全会话默认跑在 `tmux`（Window 0 总览看板 + 独立命名窗）**
   - `delegate` 与 `consult` 默认在 `hl-<slug>` 会话中开启独立窗口执行（Codex/AGY 实时解码流式进度，Claude Code `--bg` 自动 `attach` 进窗），局部开启 `mouse on` 与 `remain-on-exit on`，不改全局 `~/.tmux.conf`。
   - 随时 `loopctl.py tmux attach --repo <repo>` 进场鼠标切窗或 `Ctrl-b d` 脱离，也可不进 TUI 直接 `loopctl.py tmux status` / `tmux tail --job-id <id>` 抓屏。
2. **多 Git Worktree 并行波次 & 按赛道花名册（`--track`）**
   - `delegate --workdir <wt> --wave <w> --track <name>` 支持多路隔离并行，写冲突检查精确限定到目标 `workdir`，`fcntl` 可重入文件锁 + 原子写保护 `manifest.json` 并发更新。
3. **跨端只读咨询 & 零 Token 整波守候**
   - `consult`（强制各端只读模式）负责跨端评审；`watch --wave <w>` 综合终态事件、原子退出码、PID/僵尸进程、工作区活跃度与静默卡死阈值，全波完工自动汇总入账。
4. **全端统一可读回放（无视 Worktree 删存）**
   - `loopctl.py view --repo <repo>` 一行汇总台账与各端记录；
   - 支持 `--claude-id <uuid或8位bg_id>`、`--codex-id <uuid>`、`--agy-id <uuid>`、`--job-id <id>`、`--full`，即使原 Worktree 已删除仍可秒级回放对话。
5. **多里程碑提交审计（`audit_commits.py --stage cui|full`）**
   - 独立检查每里程碑（`M1`, `M2`...）后端先于前端纪律、工作区洁净、无 AI 署名、无残留失败截图与测试报告新鲜度。
6. **确定性退出策略、三态熔断器与机器验收合约（`DONE / ESCALATED / ABORTED`）**
   - 借鉴 Composio Agent Orchestrator、Ralph 与 loop-eng：内置 **6 规则退出决策器**、**三态熔断器（`CLOSED → HALF_OPEN → OPEN`）**、**事件指纹去重（滑动窗）**、**Event Superseding（恢复事件自动清零同类失败计数）** 与 **业务轮次/基础设施重试解耦**（429/网络/failover 计入 `infra_retries`，不消耗业务 `round`；能力边界 0 重试直出 `CAPABILITY_BOUNDARY`）。
   - 支持 `contract arm / verify` 冻结 SHA-256 哈希锁定的验收命令清单，由控制面亲自执行并写出不可伪造的 `verification_results.json` 与 `evidence/*.log`；`record --event signoff` 硬校验当前交付代次（`delivery_generation`）+ 完整 40 位 `HEAD` 的 `verifier_audit PASS` + `ux_walkthrough` + 机器合约全绿 + 洁净工作区与审计通过后才落为 `DONE`。
   - 支持全端 `--reasoning-effort` / `--effort <low|medium|high|xhigh|max>` 审查与执行分级，且 `consult` / `delegate` / `cast` / `handoff` 自动注入全量读码、完整跑测、一次性指出全部问题与拒绝点修硬协议。
7. **CC Switch 上游故障转移与两级会话断点恢复**
   - 直接以只读 SQLite 读取 `~/.cc-switch/cc-switch.db`，支持用户指定备选供应商链（`providers set-fallback`）、运行中嫌慢手动热切（`failover --to-provider ...`）及 `watch --auto-failover` 自动兜底。
   - 使用隔离 `0600` 运行时（不改全局配置、仓库零密钥），并在原生 `--resume` 跨上游报错时自动降级为确定性 `CHECKPOINT-*.md` 断点续传。
8. **v2 全链路扩展：15+ CLI/ACP 注册表、Worktree Arena、隐藏 Checkpoints、场景编排、Task DAG 与实时看板**
   - **可扩展注册表 + 纯标准库 ACP 客户端（`harness`）**：内置 `agents.json` 覆盖 15 个主流 CLI/ACP Agent，支持 `--env-file` 派生多模型成员、宿主会话变量净化、协议层只读拦截、并发能力探针与失败冷却；`consult` / `delegate` 无缝支持全部注册成员。
   - **托管 Worktree & 隐藏 Git Ref Checkpoints（`worktree` / `checkpoint`）**：一键建删/竞跑对比（Arena Compare + 验收命令跑分）/择优合并；隐藏引用 `refs/harness-loop/checkpoints/...` 无污染快照与无损隔离恢复；只读调用事后快照防篡改（Exit Code 3）与未跟踪文件完整 diff 自动打包。
   - **声明式场景 `cast` + 预算化跨端 `handoff` + `watch` 自动熔断联动**：内置 5 个场景模板（支持 `~/.config/harness-loop/scenes/` 覆盖）；16k token 预算跨 Harness 无缝接力（永不截断原始需求与新指令）；`watch` 异常自动写入 `exit_policy` Reaction 触发三态熔断与通知。
   - **Task DAG 任务板、行级审查闭环与经验复利（`task`）**：`depends_on` 依赖调度、未闭环 `BLOCKING` finding 阻断 `signoff`、`retro` 沉淀跨运行 `.agent-loop/learnings.md` 并自动检索注入。
   - **Loopback Hook 接收器 + 实时 Web Workbench（`ui` / `serve` / `hooks` / `notify`）**：纯 CLI + Skill + Hooks 零外挂 MCP，提供 `127.0.0.1` 双模鉴权（`X-HL-Token` / `Bearer`）Hook 接收器与 SSE 实时交互控制台，支持 macOS 与飞书/通用 Webhook 通知。
   - **主控运维与硬守卫（`context` / `slot` / `git-guard` / `batch` / `wrapup` / `handoff --coordinator`）**：借鉴 `coordinator-dispatch`：倒序快扫 Claude+Codex 上下文体积（250k/400k 自动轮换提示）与主控自我换班包、单机重资源互斥槽位 FIFO 队列（PID/TTL 自动回收）、零依赖 Python Worker Git `PreToolUse` 硬拦截 Hook、幂等批次脚手架与待人类决策聚合、以及白名单越界/密钥泄露交卷预检。

---

## 常用命令速查

```bash
# 0. 一键体验：预览宿主挂载、打开终端选择器、或直接启动实时 Web Workbench
harness-loop setup --dry-run --json
harness-loop pick --repo .
harness-loop ui --repo .

# 1. 口语 / 声明式场景调用（自动附带 diff、防篡改、全量审校硬协议与提取目标/深度）
harness-loop scene match --text "让 GPT 用 high 审一下刚才的改动" --json
harness-loop cast review --repo . --to codex --effort high --task "核对本次改动" --json
harness-loop cast review --repo . --to kimi --task "独立二审本次改动" --json

# 2. 初始化并绑定赛道模型（未显式指定则继承目标 CLI 全局默认）
harness-loop init --repo . --slug my-feature --track backend_codex=codex:GPT-6.3-Astra --track frontend=claude --json

# 3. 在隔离 worktree 派发并行任务（自动进 tmux + 看板）
harness-loop delegate --repo . --workdir ../wt-backend --wave wave1 --track backend_codex --label backend --from agy --prompt-file task.md --json

# 4. 零 Token 等待整波完成（按需加 --auto-failover 开启故障转移）
harness-loop watch --repo . --wave wave1 --json

# 5. 运行中热切 CC Switch 上游并回看任意端会话
harness-loop providers list --harness claude
harness-loop failover --repo . --job-id <id> --to-provider "<backup>" --json
harness-loop view --claude-id <id>
```

---

## 目录结构与自检

```text
harness-loop/
├── SKILL.md                             # 主规范入口
├── bin/harness-loop                     # POSIX 符号链接安全 CLI 包装器（挂载至 ~/.local/bin/harness-loop）
├── agents.json                          # 15 个内置 CLI/ACP Agent 注册清单
├── scenes/                              # 5 个内置声明式场景模板（plan/check/work/review/ask）
├── docs/                                # v2 四项目对标 PRD 与分阶段实施计划
├── agents/openai.yaml                   # Agents UI 元数据
├── install.sh                           # macOS/Linux 一键安装脚本（支持 --setup / --init-agents）
├── references/
│   ├── coordinator-ops-and-failure-matrix.md # 上下文轮换、重资源槽位、Git 硬守卫与故障矩阵
│   ├── cross-harness-mesh.md            # 跨端互调、tmux 编排、赛道模型与沙箱边界
│   ├── doc-pack-templates.md            # 六件套文档骨架 + 3 套执行提示词 + 返工模板
│   ├── exit-policy-and-circuit-breaker.md # 退出策略、三态熔断器、Reaction 与机器验收合约
│   ├── provider-failover.md             # CC Switch 故障转移与两级会话断点恢复手册
│   ├── v2-capabilities-guide.md         # v2 新增能力速查与接入指南
│   └── verifier-and-ux-playbook.md      # tmux/watch 守候 + 四维终审 + 实机用户体验
└── scripts/
    ├── loopctl.py                       # 核心引擎（init/delegate/consult/watch/contract/react/view/doctor）
    ├── v2_cli.py                        # v2 子命令路由与 watch↔exit_policy 联动胶水层
    ├── workbench_ui.py                  # 零外链交互式 Web Workbench SPA（5 大面板 + SSE）
    ├── live_server.py                   # 127.0.0.1 交互 API、SSE 推流、Hook 接收与通知派发
    ├── setup_wizard.py                  # 引导式 Hooks / 软链 / CLI 挂载向导与 live hook emit
    ├── cli_picker.py                    # 纯标准库终端交互选择器（cast/resume/handoff/ui）
    ├── coordinator_ops.py               # 上下文监测、主控换班、重资源槽位、Git 硬守卫、批次与交卷检查
    ├── harness_registry.py              # 多 Harness 注册表、内置 ACP 客户端、探针与冷却
    ├── workspace_ops.py                 # Worktree 托管/竞跑对比、隐藏 Checkpoints、防篡改与完整 Diff
    ├── scenes_handoff.py                # 声明式场景编排（cast）、中英文口语路由与跨端交接（handoff）
    ├── workflow_board.py                # Task DAG 任务板、行级审查闭环与经验复利
    ├── exit_policy.py                   # 三态熔断器、Reaction 指纹去重/覆盖清零与机器合约验证
    ├── provider_failover.py             # 只读 CC Switch 读取、0600 隔离运行时与断点快照构建
    ├── audit_commits.py                 # 多里程碑 CUI-First 与门禁审计
    └── test_*.py                        # 全套隔离单测与端到端 Playwright 行为回归集
```

运行测试与环境自检：

```bash
python3 -B -m unittest discover -s ~/.agents/skills/harness-loop/scripts -p "test_*.py" -v
harness-loop doctor
```

## License

MIT
