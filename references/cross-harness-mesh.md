# 多 Harness 互调网、Tmux 并发路由与工程边界手册

> 本文档说明跨端调用矩阵（`consult` / `delegate` / `inspect`）、Tmux 全会话可视化布局、按赛道花名册路由及真实 CLI 边界。

---

## 1. 跨端互调矩阵（8 个内置本机 Harness + 官方 ACP Registry 预设）

| Harness ID | 支持传输 | 只读保障分级（`consult`） | 只读评审（`native_cli` / `acp`） | 派活写码（`delegate`） |
|---|---|---|---|---|
| **Antigravity (`agy`)** | `native_cli`, `acp` | `cli_enforced` | `agy --mode plan --sandbox --output-format stream-json -p <prompt>` / `agy acp` | `agy --mode accept-edits --output-format stream-json -p <prompt>` |
| **Claude Code (`claude`)** | `native_cli`, `acpx` | `cli_enforced` | `claude -p --permission-mode plan --output-format stream-json` | `claude --bg -n <名>`（自动进 tmux 窗 `claude attach`） |
| **Codex (`codex`)** | `native_cli`, `acpx` | `cli_enforced` | `codex exec -C <wt> -s read-only --json [-o <reply.md>]`（盲审省略 `-o`） | `codex exec -C <wt> -s workspace-write --json -o <last.md>` |
| **Gemini CLI (`gemini`)** | `native_cli`, `acp`, `acpx` | `cli_enforced` | `gemini -p <prompt> -o stream-json --approval-mode plan --sandbox` / `gemini --acp` | `gemini -p <prompt> -o stream-json --approval-mode auto_edit` |
| **OpenCode (`opencode`)** | `native_cli`, `acp`, `acpx` | `os_sandbox` | macOS `sandbox-exec` + `opencode run --format json --agent plan` / `opencode acp` | `opencode run --format json --dir <wt> -- <prompt>` |
| **Kimi CLI (`kimi`)** | `native_cli`, `acp`, `acpx` | `os_sandbox` | macOS `sandbox-exec` + `kimi -p <prompt> --output-format stream-json`（2.x 禁 `-p` 与 `--plan` 同用） / `kimi acp` | `kimi -p <prompt> --output-format stream-json --yolo` |
| **Grok CLI (`grok`)** | `native_cli`, `acp` | `cli_enforced` | `grok --cwd <wt> -p <prompt> --output-format streaming-json --permission-mode plan` / `grok --acp` | `grok --cwd <wt> -p <prompt> --output-format streaming-json --permission-mode acceptEdits` |
| **ZeroClaw (`zeroclaw`)** | `native_cli` | `os_sandbox` | macOS `sandbox-exec` + `zeroclaw agent -m <prompt>` | `zeroclaw agent -m <prompt>` |

> **二进制身份消歧**：`harness_registry.py` 按 `--version` / `--help` 关键词与排除词核验二进制身份（例如识别 `~/.local/bin/agent` 属于 `grok` 而非 `cursor`），并将指纹结果持久化到 `~/.cache/harness-loop/`，避免重复子进程探活。

### 分层注册表与安全护栏（`harnesses.json`）

1. **三层加载顺序**：内置 8 个 Harness + 官方 ACP Registry 预设 → 用户级配置（`~/.config/harness-loop/harnesses.json` 或 `HARNESS_LOOP_USER_CONFIG`）→ 仓库级配置（`<repo>/.agent-loop/harnesses.json`）。
2. **仓库级防越权红线**：仓库级配置绝对禁止覆写内置 Harness 的命令、传输、探活参数或降级 `readonly_tier`；仓库自定义新 Harness 仅在用户显式传入 `--trust-repo` 时允许执行（`loopd` ACPPool 永远拒绝 `trust_repo` 与写模式）。
3. **按需同步官方 ACP Registry**：运行 `loopctl.py harnesses sync-registry` 从 ACP Registry 拉取最新预设到本地缓存（默认离线零网络请求）。

**`loopctl.py` 自动执行的护栏与记账**：
1. 注入 `HARNESS_LOOP_DEPTH`（兼容旧变量 `AGY_LOOP_DEPTH`），默认限制嵌套 `< 2`；
2. 写冲突检查按 **目标 `workdir` 精确隔离**：不同 `git worktree` 可并发派活，同一工作目录禁止双写；
3. `fcntl.flock` + 原子写保障并发更新 `manifest.json` 与 `LATEST.md` 不丢记录；
4. 所有 `consult` / `fanout` / `delegate` / `delivery` / `audit` 全量留痕进 `<repo>/.agent-loop/<run-id>/DIALOGUE.md`；`fanout` 执行期间采用 `--blind-in-memory` 匿名管道、零落盘保证各兄弟端互不可见，全部退出后再统一入账与登记会话溯源。
5. 高频状态查询可通过 `loopctl.py loopd start` + `scripts/bin/loopctl-fast` 走指纹校验 Unix-socket 缓存（<3ms），但仅加速编排控制面与本地查询，不改变云端大模型自身推理延迟。

---

## 2. Tmux 全会话实时看板

只要本机已安装 `tmux`，`delegate` 与 `consult` 默认自动在会话 **`hl-<slug>`** 中分配命名窗口运行（需临时关闭时传 `--no-tmux`）：
- **Window 0 (`dashboard`)**：自动刷新全波任务总览表（窗口号、状态、Wave、Harness/模型、耗时、最近活跃时间、Workdir/分支）。
- **Worker 窗口 (`1..N`)**：
  - Codex / AGY：内部通过 `_run-job` 流式解码打印思考摘要、执行命令、修改文件与最终回复，原始 JSONL 同步无损落盘并原子写入 `.exit.json`；
  - Claude Code：`--bg` 启动隔离后台任务，同时在 tmux 窗内运行 `claude attach <bg-id>` 实时呈现原生交互界面。

| 命令 | 用途 |
|---|---|
| `loopctl.py tmux attach --repo <repo> [--job-id <id>]` | 一键接入或切换到对应 tmux 会话/窗口 |
| `loopctl.py tmux status --repo <repo> [--json]` | 打印当前所有任务窗口实时状态表 |
| `loopctl.py tmux tail --repo <repo> [--job-id <id>] [--lines 40]` | 不进 tmux 直接抓取某窗口末尾 40 行画面 |
| `loopctl.py tmux stop --repo <repo> (--job-id <id> \| --all)` | 安全关闭指定窗口或整组会话 |

> **全局配置零侵入**：仅对该 `hl-<slug>` 会话局部设置 `mouse on`、`remain-on-exit on`、`allow-rename off`，不写 `~/.tmux.conf`。

---

## 3. 按赛道花名册（`--track`）与多 Worktree 并发

当项目前后端、不同波次使用不同模型或 Harness 时，用 `--track` 绑定赛道（未指定 `--model` 时默认继承目标 CLI 全局配置，禁止跨端透传认证环境变量）：

```bash
# 1. 初始化闭环并声明各赛道默认分工
python3 -B "$HOME/.agents/skills/harness-loop/scripts/loopctl.py" init \
  --repo "<repo>" --slug "<slug>" --agy-id "<agy-id>" \
  --track backend_claude=claude --track backend_codex=codex:GPT-6.2-Sol \
  --track frontend=claude --json

# 2. 在两个隔离 Git Worktree 中并波派活（自动进入 tmux 分窗 + 看板）
python3 -B "$HOME/.agents/skills/harness-loop/scripts/loopctl.py" delegate \
  --repo "<repo>" --workdir "<wt-1a>" --wave "wave1" --track backend_claude \
  --label "w1a-files" --from agy --prompt-file "<p1a.md>" --json

python3 -B "$HOME/.agents/skills/harness-loop/scripts/loopctl.py" delegate \
  --repo "<repo>" --workdir "<wt-1b>" --wave "wave1" --track backend_codex \
  --label "w1b-outline" --from agy --prompt-file "<p1b.md>" --json

# 3. 零 Token 守候整波全部完成
python3 -B "$HOME/.agents/skills/harness-loop/scripts/loopctl.py" watch \
  --repo "<repo>" --wave "wave1" --stall-timeout 600 --json
```

### 本机常用模型别名（显式指定时可用）

| Harness | 常见简称 | 真实 CLI slug | 说明 |
|---|---|---|---|
| **Codex** | `GPT-6.2-Sol` / `6.2-sol` | `gpt-6.2-sol` | 复杂后端实现、对抗性代码审校 |
| **Codex** | `GPT-6.2-Astra` / `GPT-6-Astra` | `gpt-6.2-astra` / `gpt-6-astra` | 高推理深度设计/审校 |
| **Codex** | `Codex Auto Review` | `codex-auto-review` | 独立只读审校 |
| **Antigravity** | `Gemini 4 Neon XHigh` / `Claude Opus 5.5 High` | `gemini-4-neon-xhigh` / `claude-opus-5-5-high` | 架构、文档包、终审 |
| **Claude Code** | `fable` / `opus` / `sonnet` | **默认不传 `--model`** | 自动沿用用户当前切换的全局/供应商默认模型；仅在用户明确指定时传 `--model` |

> 显式指定的模型若在目标客户端不可用，CLI 返回非零时 `loopctl.py` 立即报错并拒绝绑定会话，不静默替换模型。  
> Codex `consult`/`delegate` 另支持 `--reasoning-effort <low|medium|high|xhigh>`（映射为 `-c model_reasoning_effort="<level>"`），便于常规审查用 `high`、高危逻辑升至 `xhigh`。

### 派活粒度与独立盲审协作原则
1. **派活粒度门槛**：几十行以内的小改、修审查指出的局部问题、或需要与页面频繁来回对接口的微调，由主控端直接完成；只将接口边界已定死、与页面解耦的独立成块模块（后端服务、算法、数据处理、性能优化、复杂多步浏览器操作）派给子执行端，避免跨端写提示词与验收的成本高过改动本身。
2. **大方案独立盲审**：遇到整体架构、数据存储或核心选型等重大决策时，主控端在起草自身方案的同时，可通过 `loopctl.py consult --to <advisor>` 让另一端独立出一版方案——**只传递用户原始诉求与客观背景，不传入己方草稿或倾向**；回收后由主控端对照真实代码与运行数据逐条核实，再向用户合并汇报一致结论、采纳或弃用理由，以及难以取舍的分歧选项。

---

## 4. 实测命令行与沙箱边界提示

1. **Codex macOS `workspace-write` 双沙箱边界**：
   - `.git/` 目录只读（`git add/commit` 建 `.git/index.lock` 会被拒绝）；
   - 禁止绑定本地回环端口（`127.0.0.1:0` HTTP 集成测试会报 `Operation not permitted`）。
   - **处理方式**：提示词明确告知在沙箱内跑通 compile/check + 本模块非网络单测，保留干净改动由主宿主验收提交；确需由 Codex 自提交时再显式加 `--sandbox danger-full-access`。
2. **原生 Session 恢复与已删 Worktree 查看**：
   - Codex 原生 TUI 按 CWD 过滤：Worktree 仍在时用 `cd "<wt>" && codex resume <sid>`；Worktree 已删时用 `codex resume --all -C "<main_repo>" <sid>` 或 `loopctl.py view --codex-id <sid>`。
   - Claude Code：可用 `claude logs <bg_id>` / `claude attach <bg_id>` / `cd "<wt>" && claude --resume <sid>`，或跨目录无视 worktree 删存直接用 `loopctl.py view --claude-id <id>`。
   - Antigravity Desktop 与 CLI 会话分库（`~/.gemini/antigravity/brain/` vs `antigravity-cli/brain/`），`agy --conversation <id>` 仅认 CLI 库；统一终端只读查看用 `loopctl.py view --agy-id <id>`。
3. **不重复造轮子**：
   - Codex 多文件内部并行流水线直接复用 `codex-workflows`；Claude Code 复杂多步任务用首行关键字 `ultracode`；
   - Tmux 架构借鉴 `ccmux`、`dmux`、`workmux` 与 `claude --worktree --tmux`，保持纯 Python 标准库 + 原生 `tmux`，未来扩新 Harness 只需在 `loopctl.py` 注册对应 CLI 与日志解析器。
