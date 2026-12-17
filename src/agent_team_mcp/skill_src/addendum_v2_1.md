## 补充：v2.1 / v2.2 / v2.3 新增的返回状态与用量账本（双向架构）

| status / reason | 怎么处理 |
|---|---|
| running（带 job_id） | 任务还在跑，不是失败；用 `job_result(job_id, wait_s=...)` 继续等，或 `team_status` 看 PID |
| rate_limited | 瞬时限流（429 / `rate_limit_error` / `resource_exhausted` / `rate limit exceeded`，看 `rate_limit_signal`）；**等 60 秒后同一方最多重试 1 次**，重试仍失败再按 `quota_exhausted` 处理 |
| quota_exhausted | 员工额度耗尽（若外层 status 被越界检查改写，也看 `worker_status` 与 `quota_signal`）；**不要重试该员工**，直接把剩余任务转给另一方和 DeepSeek |
| permission_denied | 员工想做的事被权限拦下（看 permission_denials）。先判断是不是缺了 allowed_commands，补上后重派，不要绕过 |
| cancelled / aborted_by_restart | 被取消或 MCP 服务重启时中断；先 `git status` 看留下了什么，再决定重派 |
| rejected: worker_busy | 该员工全机只能串行（agy）；等 detail.job_id 结束 |
| rejected: nested_dispatch | 你自己是被调度的员工，不允许再派活——直接自己做完 |
| rejected: bad_cwd / unknown_job / not_owned | 改正参数；not_owned 表示任务属于另一个总经理实例，去那边取消 |
| concurrent_job_changes 非空 | 这些改动来自同时运行的其他任务，不算本任务越界，但审核时要分清归属 |
| rejected: bad_effort | 传入了非法的 `effort`（Claude 仅支持 `low` / `medium` / `high` / `xhigh` / `max`） |

### 模型与档位常态默认（v2.1）
- **常态默认（`AGENT_TEAM_TIER_BOOST=0`）**：
  - Antigravity (`antigravity_agent`)：`gemini-4-neon-high`（Neon High）
  - Claude Code 审核 (`mode="review"`)：`opus` + `effort="high"`
  - Claude Code 执行 (`mode="code"`)：`opus` + `effort="medium"`
- **临时升档**：在 `mcp_config.json` 设置 `AGENT_TEAM_TIER_BOOST=1` 可整体向上调一档（Claude 审核 `xhigh`、Claude 执行 `high`、Antigravity `gemini-4-neon-xhigh`），显式传 `model`/`effort` 参数则以单次调用为准。
- **前端实时监控**：老板从 Antigravity 侧边栏 `+` 菜单或左侧全局导航打开 **Agent Team Monitor**，可实时查看运行中员工的流式思考/工具调用、跨实例 MCP 交互事件流、文件改动与一键终止进程。
  - 你（模型）查状态一律用 `team_status`。**除非老板明确要求，不要调用 `team_monitor`**：它带界面，Antigravity 每次都会弹授权框。
- **跨实例用量账本（v2.2 / v2.3 `team_status.usage`）**：汇总本机所有实例的 `jobs/*.json`，提供 `5h` 和 `7d` 两个窗口，按 `claude_code` / `antigravity_agent` / `deepseek_worker` 统计 `jobs`、`duration_s`、`quota_exhausted` 与 `rate_limited`（均含 `count`、`last_at`、`last_at_epoch`）；其中 `claude_code.cost_usd` 为按 API 价格折算的相对指标（已对续接会话去重，不等于 Pro 额度），`antigravity_agent.tokens` 累加 agy 输出里的 `total_tokens`，`share` 为 Claude 与 agy 的运行时长占比。
  - `usage.claude_quota` 记录最近一次 Claude `rate_limit_event` 的真实 `five_hour` / `seven_day` 窗口（`utilization`、`resets_at` 本地时间、`status` 及 `sampled_at`）。派活前先看 `claude_quota`：若 `five_hour.utilization >= 0.85` 且离 `resets_at` 还有 30 分钟以上，新的实现类工作派给 `antigravity_agent` 或 `deepseek_worker`，Claude 只保留终审，并在汇报中注明。
  - `usage.agy_quota` 记录 Antigravity（Gemini 与第三方模型）的真实 `five_hour` / `weekly` 窗口（含 `remaining`、`utilization`、`resets_at`、`stale`、`high_water`）。当 `agy_quota.gemini` 的 `five_hour` 触发 `high_water`（`utilization >= 0.85` 且离 `resets_at` 还有 30 分钟以上）时，新的实现类工作不再派给 `antigravity_agent`（Antigravity 当总经理时少亲自写），转给 Claude 或 `deepseek_worker`，并在汇报中注明；两边都 `high_water` 时，只派 `deepseek_worker`，并报告老板。

### 审查节奏（v2.3）
- **机械检查不派模型审**：版本号一致、前端产物已重建、lock 文件干净、Skill 已同步，都由 `tests/test_release_hygiene.py` 和 pytest 兜底。跑测试，不要让审核员工照清单逐项核对。
- **不一步一审**：开发中途的小步只跑 pytest；一个版本或一个完整里程碑收口、准备提交前，再派**一次**独立审查。
- **按风险决定审不审**：低风险（文档、界面样式、配置、纯测试、样板活）不派模型审；中风险由写的人自查 diff；只有高风险（外部输出解析、并发与进程、权限与越界、核心后端、会写坏数据）才派跨模型审查。
- **审查也要给阅读清单**：只让审查者读 diff 和清单里列出的真实样本或相关函数，不让它通读仓库；审查默认 `effort="medium"`。
- **审查 prompt 不给答案式清单**：只给原始需求、`diff_base`，以及相关的真实日志或外部输出样本路径，只让它回答三个问题：
  1. 代码对外部 CLI/API 输出字段的假设，有没有和真实样本对不上的地方？
  2. 新增逻辑会不会被已有的早退分支（超时、取消、异常、重启恢复）绕过？
  3. 新增测试是不是在用自己编的数据测自己，漏掉了真实的失败路径？
- 在审查 prompt 末尾写明：**只报会导致功能出错或数据失真的问题；没有就只回复 PASS，不要凑非阻断建议。**
