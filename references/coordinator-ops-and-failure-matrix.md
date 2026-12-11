# 主控运维、会话轮换、重资源槽位与故障不卡死矩阵

> 本手册融合 `coordinator-dispatch` 的实战运维纪律与 `harness-loop` 多 Harness 编排内核，覆盖上下文防膨胀轮换、单机重资源互斥槽位、Git 硬守卫 Hook、低成本优先二段审校与故障快速处置。

---

## 1. 会话上下文轮换阈值（Worker 与主控均适用）

Prompt Caching 命中接近 99% 后，膨胀到 400k–800k tokens 的长会话每走一步都在高价重读陈旧上下文且推理质量下降。用 `context` 定期扫描（1 MiB 倒序读日志，几乎零开销）：

```bash
# 查看最近 3 小时本仓库（含所有 worktree）Claude + Codex 上下文体积
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py context --repo .
# 只看超过 400k 的膨胀会话
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py context --repo . --over 400000 --json
```

| 实测体积 / 状态 | 级别 | 动作 |
|---|---|---|
| `< 250k` tokens | `OK` | 正常继续 |
| 阶段刚收尾 **且** `>= 250k` | `ROTATE_AT_STAGE` | 趁交接页最新立即轮换，成本最低 |
| 任意时刻 `>= 400k` | `ROTATE_NOW` | 到达下个安全停点强制轮换 |

- **Worker 轮换**：先落隐藏 Checkpoint（`checkpoint save`）→ 释放重资源槽位 → 生成预算化交接包（`handoff --from-job <id> --to <h>`）→ 在同一 worktree 重开新会话继续。
- **Coordinator 自我换班**：
  ```bash
  loopctl.py handoff --repo . --coordinator --doing-now "当前波次状态" --json
  ```
  自动生成 `.agent-loop/<run>/COORDINATOR-HANDOFF.md`（含活跃作业、槽位占有/排队、后台进程、待人类决策队列、未闭环 `BLOCKING` findings 与红线指针，**绝不复制任何密钥**）及单行接班首消息；新主控接管并回报后再关闭旧主控窗口。

---

## 2. 单机重资源互斥槽位（Heavy-Work Slot）

本机单机共享，全量 `cargo test`、全量构建、Playwright E2E 等高 CPU/内存命令通过 `slot` 严格排队（默认容量 `capacity=1`，支持 PID 存活与 TTL 超时自动回收死锁槽位）：

```bash
loopctl.py slot request --repo . --owner wave1-be --command "cargo test --workspace" --pid $$ --json
loopctl.py slot status --repo . --json
loopctl.py slot release --repo . --owner wave1-be --result "passed 42 tests" --json
```

---

## 3. Worker Git 策略硬守卫（不靠提示词，靠 PreToolUse 硬拦截）

- 规则源：`scripts/coordinator_ops.py::check_git_policy`；
- 拦截范围：推送受保护分支（`main/master/develop/trunk/release/*/production`）或他人分支、普通 `git push -f/--force/+ref`（rebase 后仅允许 `--force-with-lease`）、删远程分支/`--all`/`--tags`、`git branch -D/-m`、`git tag`、`git config` 写、`git worktree` 增删、`git switch/checkout main`、`gh pr merge/release/repo delete`、原生 `rm` 命令，以及偏离锁定分支 `HL_WORKER_BRANCH` 后的非切回写操作。
- 为 Claude Code Worker 注入 `PreToolUse` Hook（Exit Code 2 拦截并把原因直接反馈给模型）：

```bash
# 校验单条命令
loopctl.py git-guard check --branch hl/feat/api --cmd "git push origin main"
# 输出 Claude Code --settings Hook JSON 片段（启动 Worker 时配合 HL_WORKER_BRANCH=<branch>）
loopctl.py git-guard snippet
```

---

## 4. 批次脚手架、待决策聚合、低成本优先二段审校与交卷检查

1. **幂等批次脚手架（绝不覆盖已有文件）**：
   ```bash
   loopctl.py batch init --repo . --boss study-meta --workers api,ui --intent "用户原话意图" --json
   ```
   一次性生成 `common.md`、`<worker>.md`（含原话 Intent 与允许修改文件白名单）、`msg-<worker>.txt`（独立首消息文件）及 `<run>/handoff/<worker>.md` 黑匣子状态页。
2. **待人类决策聚合队列（不逐条打断用户）**：
   ```bash
   loopctl.py task decision-add --repo . --question "计费取整口径" --option "四舍五入" --option "银行家舍入" --recommended "四舍五入" --raised-by worker-api
   loopctl.py task decision-list --repo . --pending-only --json
   loopctl.py task decision-resolve --repo . --id D-001 --choice "四舍五入"
   ```
3. **低成本优先二段审校（Cheap-First Review）**：
   - 小改动不叠加多轮评审；核心逻辑先由低成本模型/场景（如 `cast review --effort medium` 或快捷子代理）筛一轮并修完明显问题，再交主力模型（如 Codex `gpt-6.3-astra xhigh`）做终审；
   - 同一 `root_cause` 在任务板出现第 **3 次**时，`task finding-add` 自动触发 `rule_suggestion_triggered=true`，提示沉淀为类型检查/守卫测试或写入 `.agent-loop/learnings.md`。
4. **结构化交卷预检（`wrapup`）**：
   ```bash
   loopctl.py wrapup --repo . --workdir .worktrees/api --base main --allow "backend/*" --allow "tests/*" --json
   ```
   一次机检：文件白名单越界、改动文件与交接页密钥/Token 泄露扫描（`sk-` / `ghp_` / `AKIA` / Private Key）、Base 分支落后提交数、重资源槽位是否归还、未闭环 `BLOCKING` findings 与待决策项计数。

---

## 5. 故障不卡死矩阵（Failure Matrix）

核心原则：**一条工作线受阻时绝不阻塞其他并行线**，先推进其余线并登记状态。

| 异常现象 | 处置动作 |
|---|---|
| 某 Worker 超过 5 分钟无进展或 `watch` 报 `STALLED` | `tmux tail` 查是否卡在权限弹窗；若卡权限交人确认；若进程死亡先读黑匣子交接页 + `checkpoint list`，在同 worktree 用 `handoff` 启动替补 |
| 两个 Worker 同时请求重资源槽位 | `slot request` 按 FIFO 排队，后者先做无需重资源的改动；持槽者失联时 `slot status` 自动按 PID 存活与 TTL 回收 |
| Worker 改动越出 Brief 文件白名单 | `wrapup --allow ...` 立即拦阻，由主控评估回滚（`checkpoint restore`）或拆到新任务，绝不静默带入合并 |
| 改动或交接页扫描出疑似密钥/Token | `wrapup` 立即阻断；未 push 直接改写提交清除，已 push 立刻轮换密钥并按仓库安全流程清理历史 |
| 某 Worker 上下文超过 400k | 派发轮换：存 Checkpoint → 还槽位 → 生成 `handoff` → 关旧窗开新窗续跑 |
| 主控自身上下文接近上限 | 执行 `handoff --coordinator` 生成交接页与接班首消息 → 新主控核对 `tmux status` 与台账后接管并关闭旧主控 |
| 多条并行分支准备合并 | 严禁一次性混并；逐条合并进主干，每合入一条即通知其余未合并 Worker 基于最新主干 rebase 后再验收 |
| 同类根因错误第 3 次复现 | 响应 `rule_suggestion_triggered`，将规则转为守卫测试/类型检查并通过 `task retro` 写入 `learnings.md` |
