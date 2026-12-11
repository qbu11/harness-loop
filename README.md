# harness-loop

> 多 Harness 动态闭环协作与 `tmux` 并行编排 Skill —— 内置 **Antigravity (`agy`) ↔ Claude Code (`claude`) ↔ Codex (`codex`, 默认 `GPT-6.3-Astra` `xhigh`)**，并可平顺扩展更多 CLI/ACP Harness。  
> 纯 Python 3 标准库实现（零外部依赖）、全会话 `tmux` 实时可视化、零等待 Token 消耗。

---

## 一行零配置安装（macOS / Linux 新电脑直装）

```bash
curl -fsSL https://raw.githubusercontent.com/qbu11/harness-loop/main/install.sh | bash
```

安装脚本自动完成：
1. 克隆到规范目录 `~/.agents/skills/harness-loop`；
2. 挂载 **Claude Code**（`~/.claude/skills/`）、**Codex**（`~/.codex/skills/`）、**Antigravity**（`~/.gemini/config/skills/`）与 **Antigravity CLI**（`~/.gemini/antigravity-cli/skills/`）软链；
3. 运行 `loopctl.py doctor` 输出各端 CLI、`tmux` 与软链状态。

安装同时为项目写入协作约定：

```bash
curl -fsSL https://raw.githubusercontent.com/qbu11/harness-loop/main/install.sh | bash -s -- --init-agents /path/to/your-repo
```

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
   - 支持 Codex `--reasoning-effort <low|medium|high|xhigh>` 审查分级（常规 `high`、高危 `xhigh`）与两级对抗审校标准，只以可复现高危触发路径阻断放行。
7. **CC Switch 上游故障转移与两级会话断点恢复**
   - 直接以只读 SQLite 读取 `~/.cc-switch/cc-switch.db`，支持用户指定备选供应商链（`providers set-fallback`）、运行中嫌慢手动热切（`failover --to-provider ...`）及 `watch --auto-failover` 自动兜底。
   - 使用隔离 `0600` 运行时（不改全局配置、仓库零密钥），并在原生 `--resume` 跨上游报错时自动降级为确定性 `CHECKPOINT-*.md` 断点续传。
8. **v2 全链路扩展：15+ CLI/ACP 注册表、Worktree Arena、隐藏 Checkpoints、场景编排、Task DAG 与 MCP/实时看板**
   - **可扩展注册表 + 纯标准库 ACP 客户端（`harness`）**：内置 `agents.json` 覆盖 15 个主流 CLI/ACP Agent，支持 `--env-file` 派生多模型成员、宿主会话变量净化、协议层只读拦截、并发能力探针与失败冷却；`consult` / `delegate` 无缝支持全部注册成员。
   - **托管 Worktree & 隐藏 Git Ref Checkpoints（`worktree` / `checkpoint`）**：一键建删/竞跑对比（Arena Compare + 验收命令跑分）/择优合并；隐藏引用 `refs/harness-loop/checkpoints/...` 无污染快照与无损隔离恢复；只读调用事后快照防篡改（Exit Code 3）与未跟踪文件完整 diff 自动打包。
   - **声明式场景 `cast` + 预算化跨端 `handoff` + `watch` 自动熔断联动**：内置 5 个场景模板（支持 `~/.config/harness-loop/scenes/` 覆盖）；16k token 预算跨 Harness 无缝接力（永不截断原始需求与新指令）；`watch` 异常自动写入 `exit_policy` Reaction 触发三态熔断与通知。
   - **Task DAG 任务板、行级审查闭环与经验复利（`task`）**：`depends_on` 依赖调度、未闭环 `BLOCKING` finding 阻断 `signoff`、`retro` 沉淀跨运行 `.agent-loop/learnings.md` 并自动检索注入。
   - **Stdio MCP Server + Loopback Hook 接收器 + 轻量实时看板（`mcp` / `serve` / `hooks` / `notify`）**：零依赖对外暴露 14 个 MCP 工具、127.0.0.1 Bearer 鉴权 Hook 接收器（250ms 防抖）、零外链浏览器实时控制台与 macOS/飞书 Webhook 通知。
   - **主控运维与硬守卫（`context` / `slot` / `git-guard` / `batch` / `wrapup` / `handoff --coordinator`）**：借鉴 `coordinator-dispatch`：倒序快扫 Claude+Codex 上下文体积（250k/400k 自动轮换提示）与主控自我换班包、单机重资源互斥槽位 FIFO 队列（PID/TTL 自动回收）、零依赖 Python Worker Git `PreToolUse` 硬拦截 Hook、幂等批次脚手架与待人类决策聚合、以及白名单越界/密钥泄露交卷预检。

---

## 常用命令速查

```bash
# 1. 初始化并绑定赛道模型（未显式指定则继承目标 CLI 全局默认）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py init \
  --repo . --slug my-feature --track backend_codex=codex:GPT-6.3-Astra --track frontend=claude --json

# 2. 在隔离 worktree 派发并行任务（自动进 tmux + 看板）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py delegate \
  --repo . --workdir ../wt-backend --wave wave1 --track backend_codex --label backend --from agy --prompt-file task.md --json

# 3. 查看全波实时进度或进入 tmux
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py tmux status --repo .
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py tmux attach --repo .

# 4. 零 Token 等待整波完成（按需加 --auto-failover 开启故障转移）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py watch --repo . --wave wave1 --json

# 5. 运行中嫌主线路过慢，手动热切到指定 CC Switch 上游并恢复断点
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py providers list --harness claude
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py failover --repo . --job-id <id> --to-provider "<backup>" --json

# 6. 回看任意 Claude / Codex / AGY 会话内容
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py view --claude-id <id>
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py view --codex-id <id>
```

---

## 目录结构与自检

```text
harness-loop/
├── SKILL.md                             # 主规范入口
├── agents.json                          # 15 个内置 CLI/ACP Agent 注册清单
├── scenes/                              # 5 个内置声明式场景模板（plan/check/work/review/ask）
├── docs/                                # v2 四项目对标 PRD 与分阶段实施计划
├── agents/openai.yaml                   # Agents UI 元数据
├── install.sh                           # macOS/Linux 一键安装与软链脚本
├── references/
│   ├── coordinator-ops-and-failure-matrix.md # 上下文轮换、重资源槽位、Git 硬守卫与故障矩阵
│   ├── cross-harness-mesh.md            # 跨端互调、tmux 编排、赛道模型与沙箱边界
│   ├── doc-pack-templates.md            # 六件套文档骨架 + 3 套执行提示词 + 返工模板
│   ├── exit-policy-and-circuit-breaker.md # 退出策略、三态熔断器、Reaction 与机器验收合约
│   ├── provider-failover.md             # CC Switch 故障转移与两级会话断点恢复手册
│   ├── v2-capabilities-guide.md         # v2 新增能力速查与接入指南
│   └── verifier-and-ux-playbook.md      # tmux/watch 守候 + 四维终审 + 实机用户体验
└── scripts/
    ├── loopctl.py                       # 核心引擎（init/delegate/consult/watch/contract/react/view）
    ├── v2_cli.py                        # v2 子命令路由与 watch↔exit_policy 联动胶水层
    ├── coordinator_ops.py               # 上下文监测、主控换班、重资源槽位、Git 硬守卫、批次与交卷检查
    ├── harness_registry.py              # 多 Harness 注册表、内置 ACP 客户端、探针与冷却
    ├── workspace_ops.py                 # Worktree 托管/竞跑对比、隐藏 Checkpoints、防篡改与完整 Diff
    ├── scenes_handoff.py                # 声明式场景编排（cast）与预算化跨端交接（handoff）
    ├── workflow_board.py                # Task DAG 任务板、行级审查闭环与经验复利
    ├── mcp_server.py                    # 零依赖 Stdio JSON-RPC 2.0 MCP Server
    ├── live_server.py                   # Loopback Hook HTTP 接收器、实时 Web 看板与通知派发
    ├── exit_policy.py                   # 三态熔断器、Reaction 指纹去重/覆盖清零与机器合约验证
    ├── provider_failover.py             # 只读 CC Switch 读取、0600 隔离运行时与断点快照构建
    ├── audit_commits.py                 # 多里程碑 CUI-First 与门禁审计
    └── test_*.py                        # 全套隔离单测与端到端行为回归集
```

运行测试与环境自检：

```bash
python3 -B -m unittest discover -s ~/.agents/skills/harness-loop/scripts -v
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py doctor
```

## License

MIT
