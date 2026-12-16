# 退出策略、三态熔断器与机器验收合约（`exit_policy.py`）

本手册说明 `harness-loop` 在闭环终止与循环收敛上引入的确定性机制，参考了 **ComposioHQ/agent-orchestrator**（Reaction 系统、事件指纹去重、Event Superseding、三级升级与富上下文通知）、**ralph-claude-code / ralph-orchestrator**（三态熔断器与背压门禁）及 **loop-eng**（SHA-256 锁定合约与机器只读验证证据）。

---

## 1. 结构化退出原因码（`exit_reason_code`）

| 原因码 | 触发场景 | 典型终态 |
|---|---|---|
| `COMPLETED` | 满足全部 `signoff` 门禁（含已锁定的机器验收合约全绿） | `DONE` |
| `FORCED_SIGNOFF` | 用户明确授权 `--force` 强行结项 | `DONE` |
| `USER_ABORTED` | 用户调用 `record --event abort` 中止 | `ABORTED` |
| `CAPABILITY_BOUNDARY` | 缺凭据 / 沙箱硬限 / 契约冲突（0 重试直出） | `ESCALATED` |
| `CONTRACT_DRIFT` | `contract.json` 被篡改或与 `manifest` 锁定 SHA-256 不一致 | `ESCALATED` |
| `WALL_TIMEOUT` | 闭环总壁钟耗时达到 `--max-wall-seconds` 上限 | `ESCALATED` |
| `SAME_ROOT_CAUSE` | 同一错误/审查根因指纹跨轮连续命中达到 `--same-error-limit`（默认 2） | `ESCALATED` |
| `NO_PROGRESS` | 连续 `--no-progress-limit`（默认 2）次采样无 `HEAD` 或 `git diff` 变化 | `ESCALATED` |
| `REGRESSION` | 连续 2 次验证通过数低于历史最佳值 | `ESCALATED` |
| `MAX_ROUNDS` | 业务返工轮次达到 `--max-rounds` 上限 | `ESCALATED` |
| `MAX_CONSULT_ROUNDS` | 同分支同工作区 `consult` 有效对抗审查轮次达到硬上限（全场景统一 **2 轮**；基础设施失败/超时不计数），禁止自动开第 3 轮，剩余修复由当前主控 Harness 直接完成收口 | `ESCALATED` |
| `CONSULT_TIMEOUT` | 单次 `consult` 审查达到时间预算上限（默认 **300s / 5 分钟**），自动停掉审查进程并返回 `next_action=complete_in_current_harness`，由当前主控 Harness 直接接手收口 | — |
| `MAX_INFRA_RETRIES` | 基础设施重试（429 / 网络 / failover）超过 `--max-infra-retries`（默认 4） | `ESCALATED` |
| `REACTION_ESCALATED` | 某类 Reaction 超过自身重试上限或持续超时 | `ESCALATED` |
| `CIRCUIT_OPEN` | 三态熔断器进入 `OPEN` 或 `HALF_OPEN` 主控复核超时（默认 600s） | `ESCALATED` |

---

## 2. Composio AO 式 Reaction 路由：指纹去重、覆盖清零与三级升级

### 2.1 三类 Reaction 与重试解耦

- **业务类（`business`）**：`ci_failed`、`review_changes_requested`、`verifier_needs_fix`、`merge_conflict`、`contract_failed`。参与同根因检测与熔断器状态转移。
- **基础设施类（`infra`）**：`rate_limit_429`、`provider_failover`、`network_error`、`worker_stalled`、`worker_timeout`。只计入 `infra_retries`，**绝不消耗业务 `round`**。
- **能力边界类（`boundary`）**：`capability_boundary`、`missing_credentials`、`contract_conflict`。`max_retries = 0`，首次触发即进入 `human_escalation` 并断开熔断器。

### 2.2 事件指纹去重（Event Fingerprinting）

`compute_fingerprint(category, text, scope)` 会自动剥离时间戳、PID、Commit SHA 噪声后生成 16 位 SHA-256 指纹：
- 同一 `category` + 同一指纹 + 同一 `delivery_generation` 在滑动窗口（`--dedup-window-sec`，默认 `300s`）内重复上报会被去重（`deduplicated: true`），不会虚增重试次数；
- 跨交付代次或超过窗口再次命中同一指纹则累计 `consecutive_same_error`，达阈值触发 `SAME_ROOT_CAUSE`。

### 2.3 事件覆盖清零（Event Superseding）

当恢复事件到达时，自动清零对应分类的待决失败计数，并将 `HALF_OPEN` 恢复为 `CLOSED`：
- `ci_recovery` / `contract_passed` → 清零 `ci_failed`、`contract_failed`
- `verifier_pass` → 清零 `verifier_needs_fix`、`review_changes_requested`、`ci_failed`、`contract_failed`
- `merge_ready` → 清零 `merge_conflict`
- `worker_recovered` / `delivery_completed` → 清零 `worker_stalled`、`worker_timeout`、`rate_limit_429`、`network_error`、`provider_failover`

### 2.4 三级升级语义

1. `auto_retry`：允许自动修复/重试；
2. `orchestrator_review`（对应熔断器 `HALF_OPEN`）：提醒主控更换排查思路、模型或赛道；若主控超过 `orchestrator_timeout_sec`（默认 600s）未解除，自动升级到第 3 级；
3. `human_escalation`：写入结构化 `escalation_context`（含 `run_id`、`exit_reason_code`、`category`、`attempts`、`fingerprint`、`last_error`、`actions_available`），拦截后续自动派活直至人工裁决或 `--force`。

---

## 3. 机器验收合约（Hash-Locked Contract & Evidence）

```bash
# 1. 冻结验收检查命令（写入 .agent-loop/<run>/contract.json 并锁定 SHA-256）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py contract arm \
  --repo . \
  --check "unit=pytest -q" \
  --check "typecheck=npm run typecheck" \
  --json

# 2. 由控制面亲自执行验收命令并生成只读证据 verification_results.json + evidence/*.log
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py contract verify --repo . --json

# 3. 统一评估 6 规则退出条件（可选 --sample-progress 采样 HEAD/diff，--record-escalate 自动落盘）
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py evaluate-exit --repo . --sample-progress --json

# 4. 记录外部/内部 Reaction 或恢复覆盖事件
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py react \
  --repo . --category ci_failed --summary "pytest failed" --error "AssertionError in auth" --json
python3 -B ~/.agents/skills/harness-loop/scripts/loopctl.py react \
  --repo . --supersede ci_recovery --json
```

一旦通过 `contract arm` 锁定合约，`record --event signoff` 会强制校验：
1. `contract.json` 未被篡改（SHA-256 与 `manifest` 一致）；
2. `verification_results.json` 由 `loopctl.contract.verify` 机器生成且 `all_green == true`；
3. 绑定当前 40 位 `HEAD` 与当前 `delivery_generation`。
