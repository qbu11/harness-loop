# harness-loop

> 多 Harness 动态闭环协作与 `tmux` 并行编排 Skill —— 原生内置 **8 个主流编程 Harness（`agy` / `claude` / `codex` / `gemini` / `opencode` / `kimi` / `grok` / `zeroclaw`）** + 零依赖 **ACP v1 JSON-RPC 桥** + 可扩展分层注册表。
> 纯 Python 3 标准库 + 可选零依赖 C 客户端 `loopctl-fast`（macOS `kqueue` 事件唤醒、`loopd` 常驻指纹校验缓存、零落盘并发盲审 `fanout`）、全会话 `tmux` 可视化、零等待 Token 消耗。

---

## 一行零配置安装（macOS / Linux 新电脑直装）

```bash
curl -fsSL https://raw.githubusercontent.com/qbu11/harness-loop/main/install.sh | bash
```

安装脚本自动完成：
1. 克隆到规范目录 `~/.agents/skills/harness-loop`；
2. 挂载 **Claude Code**（`~/.claude/skills/`）、**Codex**（`~/.codex/skills/`）、**Antigravity**（`~/.gemini/config/skills/`）与 **Antigravity CLI**（`~/.gemini/antigravity-cli/skills/`）软链；
3. 若本机有系统 `cc`，自动编译零依赖 C 瘦客户端 `scripts/bin/loopctl-fast` 与 `.pyc`（无 `cc` 时优雅跳过）；
4. 运行 `loopctl.py doctor` 输出各端 CLI、`tmux` 与软链状态。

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
8. **8 大本机 Harness 全兼容 + 内置零依赖 ACP v1 桥 + 分层安全注册表**
   - 原生兼容 `agy`、`claude`、`codex`、`gemini`、`opencode`、`kimi`、`grok`、`zeroclaw`（自动做同名二进制身份消歧，例如区分 `~/.local/bin/agent` 属于 Grok 而非 Cursor），并内置官方 ACP Registry 预设与 `harnesses sync-registry` 按需同步。
   - 支持 `--transport auto|native_cli|acp|acpx`：内置 stdlib ACP v1 JSON-RPC 2.0 客户端与权限护栏；非原生只读沙箱 Harness 在 macOS 上自动以 `/usr/bin/sandbox-exec` SBPL 拒绝仓库/Git 写入与保护 daemon 端点（无 OS 沙箱时默认 fail-closed）。
   - 分层 `harnesses.json`（用户级 + 仓库级），仓库级配置严格禁止覆写内置命令或降级只读安全等级，且仅在显式传 `--trust-repo` 时允许执行仓库自定义命令。
9. **百倍编排提速与提效引擎（`perf_engine.py` / `loopd.py` / `loopctl-fast`）**
   - **纯 Python `.git` 快照**（免 `git` 子进程）、**macOS `kqueue` 内核事件监听**（替代 5s 轮询）、**`(dev, ino, offset)` 增量日志游标**、**脏检查 `render_dialogue`**、**`--compact --since` 增量分页载荷**、**零落盘内存管道并发盲审 `fanout`** 与 **`loopd` 指纹校验守护 + 零依赖 C 客户端 `loopctl-fast`**。
   - 本机可复现基准（`python3 scripts/bench_harness_loop.py` 实测，加速项针对编排控制面与上下文效率，不含云端模型推理耗时）：

| 基准项 | 旧实现（基线） | 新引擎 | 实测提速 / 压缩 |
|---|---:|---:|---:|
| Git HEAD/分支快照（`fast_git_snapshot`） | `6.79 ms` | `0.054 ms` | **125.8x** |
| 8-Harness 探测（`loopd` 缓存命中） | `2581.8 ms` | `3.06 ms` | **845.1x** |
| `watch` 终态感知（`kqueue` vs 2.5s 平均轮询） | `2500.0 ms` | `0.29 ms` (p50) | **8,710.8x** |
| 250 次日志轮询读取 I/O（增量游标） | `505.8 MB` | `4.03 MB` | **125.5x** |
| 热态 CLI `status`（`loopctl-fast` + `loopd`） | `201.2 ms` | `2.72 ms` | **73.9x** |
| 协调器增量载荷（`--compact --since`） | `3605 B` | `309 B` | **11.7x** |
| 无变更 `render_dialogue`（脏检查跳过） | `1.31 ms` | `0.33 ms` | **3.9x** |
| 多 Harness 并发盲审 `fanout`（实机并行） | 串行求和 | 并行墙钟 | **1.78x–2.96x** |

---

## 常用命令速查

```bash
# 1. 初始化并绑定赛道模型（未显式指定则继承目标 CLI 全局默认）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py init \
  --repo . --slug my-feature --track backend_codex=codex:GPT-6.2-Sol --track frontend=claude --json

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

# 6. 探测所有本机 Harness（含 ACP v1 握手探活）与多端并发盲审
python3 ~/.agents/skills/harness-loop/scripts/loopctl.py harnesses probe --acp --json
python3 ~/.agents/skills/harness-loop/scripts/loopctl.py fanout \
  --repo . --from agy --to claude,codex,gemini,opencode,kimi --prompt-file review.md --compact --json

# 7. 启动常驻查询守护与编译 <3ms 瘦客户端
python3 ~/.agents/skills/harness-loop/scripts/loopctl.py build-fast --json
python3 ~/.agents/skills/harness-loop/scripts/loopctl.py loopd start --json
~/.agents/skills/harness-loop/scripts/bin/loopctl-fast status --repo . --compact

# 8. 回看任意会话内容（支持增量 --since 与紧凑 --compact 输出）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py view --repo . --since 10 --compact
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py view --claude-id <id>
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py view --codex-id <id>
```

---

## 目录结构与自检

```text
harness-loop/
├── SKILL.md                             # 主规范入口
├── agents/openai.yaml                   # Agents UI 元数据
├── install.sh                           # macOS/Linux 一键安装与软链脚本
├── references/
│   ├── cross-harness-mesh.md            # 跨端互调、tmux 编排、赛道模型与沙箱边界
│   ├── doc-pack-templates.md            # 六件套文档骨架 + 3 套执行提示词 + 返工模板
│   ├── exit-policy-and-circuit-breaker.md # 退出策略、三态熔断器、Reaction 与机器验收合约
│   ├── provider-failover.md             # CC Switch 故障转移与两级会话断点恢复手册
│   └── verifier-and-ux-playbook.md      # tmux/watch 守候 + 四维终审 + 实机用户体验
└── scripts/
    ├── loopctl.py                       # 核心编排引擎（init/harnesses/delegate/consult/fanout/loopd/watch/view）
    ├── harness_registry.py              # 8 内置 Harness + ACP 预设 + 分层安全注册表与身份消歧探活
    ├── acp_bridge.py                    # 零依赖 ACP v1 JSON-RPC 2.0 桥、macOS Seatbelt 沙箱、ACPPool 与 acpx 委托
    ├── harness_adapters.py              # 多 Harness CLI/ACP 适配、参数校验与统一输出/会话解析器
    ├── perf_engine.py                   # 纯 Python Git 快照、macOS kqueue 监听、增量游标与 compact/delta 裁剪
    ├── loopd.py                         # 指纹校验 Unix-socket 查询守护与鉴权只读温 ACP 池
    ├── fast_client.c                    # 零依赖 POSIX C 瘦客户端源码（编译为 scripts/bin/loopctl-fast）
    ├── bench_harness_loop.py            # 可复现本机提速/提效基准脚本
    ├── exit_policy.py                   # 三态熔断器、Reaction 指纹去重/覆盖清零与机器合约验证
    ├── provider_failover.py             # 只读 CC Switch 读取、0600 隔离运行时与断点快照构建
    ├── audit_commits.py                 # 多里程碑 CUI-First 与门禁审计
    ├── test_loopctl.py                  # 核心编排隔离单测集
    ├── test_exit_policy.py              # 退出策略、熔断器与合约防篡改隔离单测集
    ├── test_provider_failover.py        # 故障转移与断点恢复隔离单测集
    ├── test_multi_harness.py            # 多 Harness 注册表、Seatbelt 沙箱与 ACP v1 单测集
    └── test_perf_engine.py              # 100x 性能引擎、kqueue、loopd 安全与并发盲审回归单测集
```

运行测试与环境自检：

```bash
python3 -B -m unittest discover -s ~/.agents/skills/harness-loop/scripts -v
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py doctor
```

## License

MIT
