# agent-team-mcp

一个可以切换"谁当总经理"的多 Agent 协作 MCP 服务（Windows）。

- 平时由 **Antigravity** 当总经理，调度 **Claude Code** 和 **DeepSeek Harness** 当无头员工干活。
- 用手机 Claude App（Remote Control）连到本地 Claude Code 时，反过来由 **Claude Code** 当总经理，调度本地 **Antigravity CLI（`agy`）** 和 **DeepSeek**。

同一个 MCP 服务，靠注册时的环境变量 `AGENT_TEAM_ROLE` 决定当前角色。

> ## 致谢与声明
>
> - **本项目的起点和主要思路来自 [GuDaStudio/codexmcp](https://github.com/GuDaStudio/codexmcp)**（MIT License，Copyright (c) 2025 guda.studio）。
>   codexmcp 让 Claude Code 通过 MCP 调用 Codex，并支持会话持久化、并行任务和错误处理。本项目的 v0.1 就是在它的结构和做法上改出来的：把被调度的对象换成了 Claude Code / Antigravity / DeepSeek，再往上加了角色切换和各种加固。
>   **特别感谢 GuDaStudio。** 如果你只需要 Claude Code 调 Codex，请直接用原项目。
> - **本项目的代码绝大部分由 AI 编写**（Claude Code、Antigravity 等），作者负责提需求、拍板和验收。
>   它是个人工作流工具，按"能在我这台 Windows 机器上稳定跑"的标准做的，没有经过大规模使用验证，请自行评估后使用。
> - 本项目与 Anthropic、Google、DeepSeek、OpenAI 均无关联。

## 角色

| `AGENT_TEAM_ROLE` | 总经理 | 暴露给总经理的员工工具 |
| :--- | :--- | :--- |
| `antigravity`（默认） | Antigravity IDE | `claude_code`、`deepseek_worker` |
| `claude` | Claude Code（含手机 Remote Control） | `antigravity_agent`（本地 `agy -p`）、`deepseek_worker` |
| `all` | 调试 / 测试 | 全部 |

任何角色下都有：`team_status`、`job_result`、`cancel_job`、`team_monitor`（实时监控面板，MCP App）。

## 安全与稳定性设计

- **进程树清理**：每个员工都跑在 Windows Job Object 里。超时、`cancel_job` 或 MCP 服务退出，会把整棵进程树一起结束。
- **任务不随客户端超时丢失**：派活调用最多阻塞 `wait_s` 秒，之后返回 `{status: "running", job_id}`，再用 `job_result` 取结果。
- **写入范围检查**：写类任务必须给出 git 仓库内的 `allowed_paths`。前后两次 `git status` 快照对比，报告 `changed_files`、`out_of_scope_files`（→ `scope_violation`）、`head_moved`。并发上限和路径冲突在本机所有 agent-team 实例之间统一生效。
- **只读审查**：claude 用 `--tools Read,Grep,Glob`；agy 没有硬性只读开关，靠只读前言加快照检查兜底。
- **防套娃**：员工的 `AGENT_TEAM_DEPTH` 加 1，嵌套启动的 agent-team 只暴露 `team_status`。
- **权限被拒 / 额度耗尽 / 瞬时限流** 分别返回 `permission_denied`、`quota_exhausted`、`rate_limited`，判定规则来自真实 CLI 输出样本。
- **用量账本**：`team_status.usage` 给出 5 小时 / 7 天窗口内各员工的任务数、耗时、花费，以及 Claude 和 Antigravity 的真实额度余量，方便两边额度均衡使用。
- **agy 独占**：全机同一时间只跑一个 agy 任务。
- 脱敏后的原始日志在 `%LOCALAPPDATA%\agent-team-mcp\logs\`。

## 安装

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。员工端按需安装：Claude Code CLI、Antigravity CLI（`agy`）、DeepSeek Harness。

```powershell
git clone <本仓库地址>
cd agent-team-mcp
uv sync
```

### 注册到 Antigravity

在 Antigravity 的 `mcp_config.json` 里加入（路径换成你自己的）：

```json
"agent-team": {
  "command": "<仓库路径>\\.venv\\Scripts\\agent-team-mcp.exe",
  "env": { "AGENT_TEAM_ROLE": "antigravity", "AGENT_TEAM_CLIENT_TIMEOUT": "1800" },
  "timeoutSeconds": 1800
}
```

### 注册到 Claude Code（用户级）

```powershell
claude mcp add --scope user agent-team -e AGENT_TEAM_ROLE=claude -e AGENT_TEAM_CLIENT_TIMEOUT=600 -- <仓库路径>\.venv\Scripts\agent-team-mcp.exe
```

DeepSeek Harness 不在默认位置时，再加 `-e "DSH_BIN=..." -e "DSH_ENTRY=..."`。

### 同步 Skill

两边总经理用的 `SKILL.md` 都由 `src/agent_team_mcp/skill_src/` 生成：

```powershell
.venv\Scripts\agent-team-mcp.exe sync-skills          # 写入 ~/.gemini/config/skills/... 和 ~/.claude/skills/...
.venv\Scripts\agent-team-mcp.exe sync-skills --check  # 不一致时退出码为 1
```

## 环境变量

| 变量 | 默认 | 作用 |
| :--- | :--- | :--- |
| `AGENT_TEAM_ROLE` | `antigravity` | 当前实例服务哪个总经理 |
| `AGENT_TEAM_CLIENT_TIMEOUT` | `1800` | 客户端工具调用超时；`wait_s` 上限为它减 60 |
| `AGENT_TEAM_MAX_CONCURRENT_JOBS` | `4` | 全机并发上限 |
| `AGENT_TEAM_REWORK_LIMIT` | `2` | 同一会话最多续接次数 |
| `AGENT_TEAM_TIER_BOOST` | `0` | 设为 `1` 时所有默认思考档位上调一档 |
| `AGENT_TEAM_TIMEOUT_{CLAUDE_CODE,CLAUDE_REVIEW,AGY_CODE,AGY_REVIEW,DEEPSEEK}` | 1500/900/1500/900/900 | 员工硬超时（秒） |
| `AGENT_TEAM_{CLAUDE,AGY,DEEPSEEK}_CMD` | 自动 | 用 JSON 数组覆盖启动命令（测试用假员工） |
| `AGENT_TEAM_*_QUOTA_PATTERNS` / `*_RATE_LIMIT_PATTERNS` | 内置 | 额度耗尽 / 限流的识别规则 |
| `DSH_BIN`、`DSH_ENTRY`、`DEEPSEEK_API_KEY` | — | DeepSeek Harness 位置与密钥 |
| `AGENT_TEAM_STATE_DIR` | `%LOCALAPPDATA%\agent-team-mcp` | 状态与日志目录 |

## 监控面板

`ui/` 是 `team_monitor` 的前端源码（Vite + TypeScript，打包成单文件）：

```powershell
npm --prefix ui install
npm --prefix ui run build   # 产物复制到 src/agent_team_mcp/ui_dist/monitor.html
```

## 测试

```powershell
.venv\Scripts\python.exe -m pytest tests -q
```

测试用 `tests/fake_worker.py` 模拟员工，不会真的调用任何模型。

## 许可证

MIT，见 [LICENSE](LICENSE)。其中保留了 codexmcp 的原版权声明。
