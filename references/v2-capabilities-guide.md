# `harness-loop` v2 能力速查与接入指南

> 完整四项目对标分析与验收标准见 [docs/PRD-v2-BENCHMARK-AND-UPGRADE.md](../docs/PRD-v2-BENCHMARK-AND-UPGRADE.md) 与 [docs/PLAN-v2-IMPLEMENTATION.md](../docs/PLAN-v2-IMPLEMENTATION.md)。

---

## 0. 日常零摩擦入口（`ui` / `setup` / `pick` / `install.sh --setup`）

- **`install.sh --setup`**：安装到 `~/.agents/skills/harness-loop`，挂载 4 端技能软链与 `~/.local/bin/harness-loop`（`chmod +x bin/harness-loop`），并在 `doctor` 前自动执行 `loopctl.py setup --yes`。
- **`harness-loop setup`**：引导式幂等宿主配置（支持 `--dry-run` 预览、`.bak.<ts>` 自动备份、原子写）：
  - 注册 Claude（`~/.claude.json`）、Codex（`~/.codex/config.toml`）与 Antigravity（`~/.gemini/config/mcp_config.json`）的 `harness-loop` MCP Server；
  - 为 Claude（`~/.claude/settings.json`）配置 `PreToolUse` `git-guard hook` 与 `PreToolUse` / `Stop` live telemetry（`hooks emit`）；
  - 在 Codex `config.toml` 顶层 preamble 注入 `notify`（若用户已有自定义 `notify` 默认保留，加 `--force-codex-notify` 才覆盖）；
  - 常用参数：`--dry-run` `--yes` `--skip-scan` `--no-mcp` `--no-hooks` `--no-symlinks` `--no-bin` `--force-codex-notify` `--init-agents <repo>` `--json`。
- **`harness-loop pick`**：纯标准库终端交互选择器（支持方向键、`--plain` / 管道数字选择与 `--task "..."`），引导进入 `cast`、`resume`（自动排除只读 `consult` 会话）、`handoff` 或 `ui`；支持 `--action <act> --dry-run --json`。
- **`harness-loop ui`**（别名 `workbench`）：一键启动交互式实时控制台（`127.0.0.1:8765`，端口冲突自动退避到空闲端口除非 `--strict-port`；未 `init` 的新仓库可直接启动并通过面板或 `POST /api/run/init` 初始化）：
  - 参数：`[--repo .] [--run-id id] [--port 8765] [--strict-port] [--token t] [--open|--no-open] [--auto-init] [--json]`。

---

## 1. 可扩展多 Harness 注册表与内置 ACP 客户端（`harness`）

- 内置 `agents.json` 覆盖 15 个主流 CLI/ACP Agent（Codex、Claude、Antigravity、Gemini CLI、Grok Build、OpenCode、Hermes、OpenClaw、pi-acp、DeepSeek Harness、ZCode、CodeBuddy、Qwen Code、Kimi Code、MiniMax Code）。
- 注册表保存于 `~/.config/harness-loop/registry.json`（可用 `HARNESS_LOOP_CONFIG` 覆盖），绝不存储明文密钥。
- 支持通过 `--env-file` 为同一 CLI 派生多模型成员（如接国产模型或第三方中转），并自动剥离宿主会话变量（`CLAUDECODE` / `CODEX_THREAD_ID` / `ANTIGRAVITY_*`）。
- 内置纯标准库 JSON-RPC 2.0 ACP 客户端，在只读模式下协议层拦截写/执行权限请求，并与事后目录快照形成双保险。

```bash
# 扫描本机全部可用 CLI/ACP 成员（1 秒内）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py harness scan

# 查看可用成员、探测结果与默认场景路由
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py harness show --json

# 手动注册自定义 Agent 或 --env-file 多模型成员
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py harness add claude-glm claude --env-file ~/.config/glm.env -- claude

# 查询 ACP / AGY 可用模型与深度
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py harness models opencode --json

# 并发在临时空目录探测应答与写文件能力（失败自动进入 300s 冷却）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py harness test
```

---

## 2. 托管 Git Worktree、多方案竞跑与无污染 Checkpoint（`worktree` / `checkpoint`）

- `worktree create` 默认创建于 `<repo>/.worktrees/<name>` 并自动写入 `.git/info/exclude`，绝不弄脏主仓库。
- `worktree compare` 并排对比多方案的变更文件、提交数、行数与验收命令结果，输出决策对比表。
- `checkpoint` 写入隐藏 Git 引用 `refs/harness-loop/checkpoints/<run>/<seq>-<label>`，**零污染分支提交历史与 `.git/index`**；`restore` 前自动拍 `pre-restore-safety` 快照，多出的新文件安全迁入 `.agent-loop/_restore_quarantine/`（禁用 `rm`）。

```bash
# 创建两个竞跑 worktree 并排对比单测与 diff
loopctl.py worktree create --repo . --name sol-codex --slug feat-x --json
loopctl.py worktree create --repo . --name sol-claude --slug feat-x --json
loopctl.py worktree compare --repo . --names sol-codex,sol-claude --check-cmd "pytest -q"
loopctl.py worktree merge --repo . --name sol-codex --strategy ff-only
loopctl.py worktree cleanup --repo . --name sol-codex --delete-branch

# 无污染隐藏 Checkpoint 保存、查看 Turn Diff 与回滚
loopctl.py checkpoint save --repo . --run-id run-1 --label before-refactor --json
loopctl.py checkpoint list --repo . --run-id run-1 --json
loopctl.py checkpoint diff --repo . --from-ref refs/harness-loop/checkpoints/run-1/0001-before-refactor --to-ref refs/harness-loop/checkpoints/run-1/0002-after
loopctl.py checkpoint restore --repo . --ref refs/harness-loop/checkpoints/run-1/0001-before-refactor --json
```

---

## 3. 声明式场景调用（`cast`）与跨 Harness 预算化交接（`handoff`）

- 内置 5 个场景位于 `scenes/{plan,check,work,review,ask}.md`；用户可在 `~/.config/harness-loop/scenes/` 放同名或新场景覆盖（升级 Skill 永不覆盖）。
- **中英文口语意图路由（`harness-loop scene match --text "..." --json`）**：
  - 识别 `kind: "scene"`（`plan`/`check`/`work`/`review`/`ask` 或自定义场景）并自动提取目标 Harness `targets`（`codex`/`gpt`、`claude`、`agy`/`antigravity`、`gemini`、`opencode`、`qwen`、`kimi` 等）与深度 `effort`（`low`/`medium`/`high`/`xhigh`）；
  - 识别 `kind: "command"` 直达控制台与主控运维命令：`ui`（“打开实时控制台 / open web workbench”）、`setup`（“一键配置环境 / run setup”）、`pick`（“打开选择器 / pick”）、`context`（“查上下文体积 / context size”）、`slot`（“查槽位 / request slot”）、`handoff`（“做个交接 / handoff”）、`wrapup`（“交卷预检 / wrapup check”）、`board`（“打开任务看板 / task board”）。
- 支持口语操作与按场景持久化指定 Harness/模型/深度（四层优先级：单次 `--model/--effort` > `scene set --for` 场景专属 > 成员默认 > 场景默认 `effort`）：
  ```bash
  # 查看口语触发菜单、默认顺位与生效模型/深度
  loopctl.py scene show

  # 长期修改某场景优先成员或某成员专属模型/深度（写 default 恢复默认）
  loopctl.py scene set review --first codex --for codex --model gpt-6.3-astra --effort xhigh
  loopctl.py scene set plan --order agy,claude,codex

  # 新建用户专属场景（写入 ~/.config/harness-loop/scenes/copy-review.md，升级不覆盖）
  loopctl.py scene new copy-review --name 审文案 --access read --say "让 {who} 审一下这页文案" --when "页面文案定稿前" --body "按普通读者视角检查文案是否啰嗦、生硬或有工程师腔"
  ```
- `review` 场景自动打包 `git diff HEAD` + 新建未跟踪文件；所有只读场景及 `consult` 自动执行前后快照比对，越权篡改即以 **Exit Code 3** 告警。
- `handoff` 在指定 Token 预算内（默认 16,000）把当前源作业的目标、新指令（永不截断）、工作区状态、预交接隐藏 Checkpoint、未闭环审查项与最新输出打包为 `HANDOFF-*.md`，可无缝把 Claude 任务移交给 Codex / AGY / 任意 ACP 续做。

```bash
# 独立出方案 / 并行双模型盲审 / 自动附带未跟踪文件审改动
loopctl.py cast plan --repo . --task "设计多租户计费状态机" --to codex,agy --json
loopctl.py cast review --repo . --task "核对本次改动是否满足需求" --with-learnings --json

# 跨 Harness 预算化交接（自动拍预交接隐藏 Checkpoint）
loopctl.py handoff --repo . --from-job job-claude-01 --to codex --instruction "修复剩余 2 个集成测试并完成收口" --with-learnings --json
```

---

## 4. 任务板 DAG、行级审查闭环与经验复利（`task`）

- 状态列：`backlog → todo → in_progress → in_review → rework → blocked → done`。
- `depends_on` 强约束：前置未 `done` 禁止开工；未闭环 `BLOCKING` finding 同时拦阻 `task move --to done` 与 `record --event signoff`。
- `task retro` 自动提炼已闭环 `BLOCKING` 根因与熔断教训写入 `.agent-loop/learnings.md`，后续 `cast` / `handoff` / `delegate --with-learnings` 按关键词自动检索注入。

```bash
loopctl.py task add --repo . --id T-BE --title "实现后端接口" --assignee codex --json
loopctl.py task add --repo . --id T-FE --title "联调前端页面" --depends-on T-BE --assignee claude --json
loopctl.py task ready --repo . --json
loopctl.py task finding-add --repo . --task-id T-BE --file api.py --line 42 --severity BLOCKING --root-cause auth-bypass --summary "缺少管理员权限校验"
loopctl.py task rework-brief --repo . --task-id T-BE
loopctl.py task finding-resolve --repo . --id F-001 --status fixed --resolution "统一接入 require_admin 中间件"
loopctl.py task retro --repo . --json
```

---

## 5. Stdio MCP Server、Web Workbench（SSE 实时流）、Hooks 与通知

- **MCP Server（`harness-loop mcp --repo <dir>`）**：纯标准库 JSON-RPC 2.0（同时兼容 newline JSON 与 `Content-Length` 帧），暴露 **15 个编排工具**（含 `hl_status`、`hl_harness_scan`、`hl_cast`、`hl_worktree`、`hl_checkpoint`、`hl_handoff`、`hl_task_board`、`hl_evaluate_exit`、`hl_consult`、`hl_delegate`、`hl_context_size`、`hl_slot`、`hl_git_guard`、`hl_wrapup_check`、`hl_scene`）与 2 个只读资源（`harness-loop://latest`、`harness-loop://board`）。
- **交互式 Web Workbench（`harness-loop ui --repo <dir>` / `serve`）**：仅绑定 `127.0.0.1`（校验 `Host`/`Origin`，写接口采用 `X-HL-Token` / `Bearer` 双模鉴权），通过 `GET /api/events` SSE 实时推送任务日志流（含 `stdout_jsonl`、`claude_bg` JSONL、`cast` 日志与 `DIALOGUE.md`）、Hook 事件、看板与主控状态。涵盖 5 大交互面板：
  1. **Threads & Cast**：发派 `cast`/`delegate`（含扩展成员异步 `202` 流式运行）、续聊回复、取消作业与跨端切换（`handoff` / `failover`）；
  2. **Diff & Review**：查看工作区（含未跟踪文件）、Worktree 或 Checkpoint 区间 Diff，点击 `file:line` 挂审查 finding 并一键生成/派发返工；
  3. **Task DAG & Decisions**：管理 `backlog → done` 列、`depends_on` / `BLOCKING` 门禁、待人类决策与 `retro` 经验沉淀；
  4. **Worktrees & Checkpoints**：Worktree Arena 跑分对比/合并/清理与隐藏 Ref Checkpoint 保存/Diff/回滚；
  5. **Coordinator & Harnesses**：上下文扫描（250k/400k）、互斥槽位、交卷预检（`wrapup`）、6 规则退出评估、Harness 扫描/探针/冷却重置、Hook 片段与实时通知配置/测试。
- **Live Hook 发射与主动通知**：`harness-loop hooks emit --harness <h> --event <e>` 支持读取 Claude stdin JSON 与 Codex `notify` 参数，未运行 Server 时 `<50ms` 静默退出 0；`hooks snippet --repo .` 生成防挂起片段；`notify` 及 `watch --notify` 支持 macOS 与飞书/通用 Webhook 通知。
