---
name: harness-loop
description: Orchestrates multi-harness AI coding workflows across Antigravity (agy), Claude Code, Codex, and other CLI/ACP harnesses with an interactive Web Workbench (ui), guided hook/symlink setup, terminal picker, tmux dashboards, isolated git worktree Arena, hidden checkpoints, declarative scenes (plan/check/work/review/ask), Task DAG, and zero-token watch. Activate for cross-harness planning, parallel worktrees, code review, or spoken requests in Chinese/English like "打开实时控制台 / open web workbench", "一键配置环境 / run setup", "打开选择器 / pick", "让 GPT 审一下改动", "也让 Gemini 独立出一份方案", "这块交给 Codex 做", "查上下文体积", "申请槽位", "做个交接", "交卷预检", "打开任务看板".
metadata:
  short-description: Multi-harness Web Workbench, tmux loop, worktree Arena, and NL routing
---

# harness-loop：Claude 统筹，Codex 与 Gemini 执行

一步一条命令，脚本负责建分支、派活、跑检查、扫密钥、提交、推送，只回简短结果。**不要手工拼 git / codex / agentapi 命令，不要读完整日志或轮询**；失败时先看输出里给出的末尾几行，不够再读它指出的日志文件。

## 日常四步

```bash
# 1. 大方案：Gemini Carbon 独立出一份（只给用户原话和背景，不给草案；文件用“附件：路径”逐行附上，限项目内未被忽略的文件）
harness-loop cast plan --repo <仓库> --task-file <文件>

# 2. 派活：新分支 feat/<名> + 独立目录 <仓库>-<名>，写完自动跑检查
harness-loop do --repo <仓库> --name <名> --task-file <文件> --to codex --check "<验收命令>"
harness-loop do --repo <仓库> --name <名> --again --task "<返工要求>"      # 同一会话、同一目录继续

# 3. 评审：最多两轮；仍有 BLOCKING 就停下问用户
codex-review <仓库>-<名>

# 4. 提交并推送该分支（扫密钥；拒绝 main；不会合并）
harness-loop ship --repo <仓库> --name <名> -m "feat: ..."
```

`do` 要几分钟到几十分钟：用后台命令运行，等退出通知。几个互不相干的模块可同时各跑一个 `do`。

## 派给谁

| `--to` | 模型 | 用在 |
|---|---|---|
| `codex`（默认） | `gpt-6.3-astra` high | 接口已定的后端、算法、数据处理、性能；难排查的问题 |
| `agy` | `gemini-4-neon-xhigh` | 普通代码 |
| `helium` | `gemini-helium-tiered-xhigh` | 普通代码，Neon 之外的另一选择 |
| `carbon` | `gemini-4-carbon-high` | 要先想透再动手的改动；独立出方案 |

评审固定 `gpt-6.2-sol` high，涉及钱、登录权限、对外消息自动 xhigh。前端、视觉、文案初稿、小改动、评审修复由 Claude 自己做，不派。

## 规则

- 任务里写清：目标与范围、不准动的地方、接口约定、验收标准。执行者不提交、不推送、不装依赖、不联网。
- 交回后 Claude 必须自己读 diff 再 `ship`；`ship` 会重跑 `--check`，不过就不提交；`do` 报“越界”时先查清楚。
- 从最新主线开工用 `--base origin/main`；项目自己的分支名、提交格式、推送授权规则优先于这里。
- Gemini 没有系统级沙盒，只能靠约定加事后核对；涉及钱、权限、密钥的代码交给 Codex。
- Antigravity 必须开着。Gemini 改隐藏目录里的文件（如 `.github/`）会停下等人批准，这类改动 Claude 自己做。

## 其他

- 换新机器，或提示 `Unknown member`：按 [references/full-guide.md](references/full-guide.md) 第 7 节设置一次
- 看当前分工：`harness-loop scene show`；改默认：`harness-loop scene set <场景> --first <成员> --for <成员> --model M --effort E`
- 看板与控制台：`harness-loop ui`、`harness-loop tmux status`
- 口语对应的命令：`harness-loop scene match --text "<原话>" --json`
- 多波并行、任务图、交接、故障转移等：读 [references/full-guide.md](references/full-guide.md) 对应小节
