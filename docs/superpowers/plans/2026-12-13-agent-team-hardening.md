# Agent Team 加固改造实施计划（v2.0）

> **执行者（反重力）请注意**：如果装了 superpowers，就用 `superpowers:executing-plans` 一个 Task 一个 Task 地执行；没装的话，严格按第 0 节「执行规则」来。每一步用 `- [ ]` 勾选跟踪进度。

**目标**：「反重力 + MCP 无头员工」在跑长任务、并发任务或处理陌生仓库时，不留残留进程、不越界改文件、不串会话，而且每一句汇报都有证据可查。

**架构**：把 `server.py` 里的逻辑拆成几个职责单一的小模块：进程、结果、写入范围、任务、会话、Claude 参数。`server.py` 本身只负责注册 MCP 工具。新增 `team_status`、`job_result`、`cancel_job` 三个工具。`SKILL.md` 补上证据制汇报和派活硬规则。

**技术栈**：
- 运行环境：Windows 原生；Python 沿用现有版本
- 框架与库：MCP Python SDK；asyncio 子进程；pywin32 Job Object
- 测试：pytest + pytest-asyncio + psutil
- 被调用的员工：Claude Code CLI（`claude -p`）；DeepSeek Harness（headless NDJSON）

**需求来源**：见第 1 节，合并自三份意见：Claude 的 5 条建议、另一位 AI 的 4 条工程边界、反重力事故复盘截图。

---

## 0. 执行规则（全程有效，优先级最高）

1. **按顺序，一次只做一步。** 按 Task 顺序推进，不合并步骤、不跳步，不顺手改本计划以外的东西。觉得计划有错，就停下来报告，不要自己改方案。
2. **每一步都要留证据。** 做完一步，把 `- [ ]` 改成 `- [x]`，下一行写 `证据：`，原样贴出实际执行的命令、退出码和关键输出（最多 20 行）。没有证据的勾选，一律当作没做。
3. **状态只有三种。** ✅ 已验证（附证据）；⚠️ 未验证（写原因）；❌ 失败（附报错）。禁止「应该没问题」「理论上可以」「已全部完成」这类没有证据的说法。
4. **⛔ 是硬停。** 遇到 ⛔ 就按 0.1 的模板汇报，等老板回复「继续」才能往下做。
5. **实测只在沙箱里做。** 所有实测都在沙箱仓库（Task 0 建）里进行，不碰任何真实项目。
6. **你调用的还是旧版服务。** 改造期间调用的 `claude_code` / `deepseek_worker` 都是旧版，新代码要等服务重启后才生效。用旧版做审核时，审核前后各跑一次 `git status --porcelain`，确认它没有改动文件。
7. **每个 Task 结束都要 commit。** 提交信息以 `T<编号>:` 开头；本文件里的勾选和证据也一起提交。
8. **注意 PowerShell 别名。** 如果终端是 PowerShell，`where` 和 `fc` 都是别名：查路径要写 `where.exe`，对比文件统一用 `git diff --no-index`。

### 0.1 汇报模板（每个 ⛔ 和最终交付都用这个）

- **做了什么**：按步骤编号逐条列出
- **证据**：命令和输出、文件路径、`team_status` 的结果
- **未完成 / 未验证**：这一项不能省略。确实没有的话写「无」，并列出做过的全部检查
- **已知风险**
- **需要老板决定的事**

---

## 1. 需求（Spec）

| 编号 | 要求 | 来源 |
|---|---|---|
| R1 | 子进程可以超时、可以取消；超时、取消或服务退出时，要清掉整棵进程树，包括已经脱离父进程的孙进程；不能留下锁住文件的残留进程 | Claude #3、AI #1 |
| R2 | 超时要对齐。反重力默认每次工具调用最多等 3 分钟，而写代码的任务常常超过这个时间。做法：在 `mcp_config.json` 里设 `timeoutSeconds: 1800`，服务端超时比它至少小 60 秒；客户端超时的时候，任务不能白干 | Claude #3、反重力 MCP 文档 |
| R3 | stdout 只能走 JSON-RPC：任何子进程都不能继承 MCP 服务的 stdin/stdout；日志只写到 stderr 和文件 | AI #4 |
| R4 | 返回结构化、截断后的结果；原始输出落盘到项目目录之外，并返回路径；密钥要打码 | AI #4 |
| R5 | 结果判定要准：claude 读 JSON 里的 `subtype` 和 `is_error`；deepseek 保留「exit 0 + completed」双校验；resume 之后的成本按累计值处理 | Claude #2/#3 |
| R6 | 审核要真只读、真独立：用 `--tools` 把工具锁死成只读；永远开新会话；只喂需求和 diff | Claude #1、AI #3 |
| R7 | code 模式能自己跑测试，但只能跑白名单里的命令（PowerShell 和 Bash 两种写法都要给）；被拒的调用要回传 | Claude #2 |
| R8 | 陌生仓库要安全：加 `--setting-sources user`；禁止绕过权限；关闭后台任务 | Claude #4 |
| R9 | 不串会话：续接时要校验工具、目录和模式；同一个会话最多续接 2 次 | AI #3、截图（串货） |
| R10 | 控制写入范围：写任务必须带文件白名单；同一目录下路径重叠的任务不允许并行；任务前后各拍一次快照，抓出越界改动；配合 checkpoint 和回滚规则 | Claude #5、AI #2 |
| R11 | 可观测：用 `team_status` 看真实的进程状态；提供 `job_result`、`cancel_job`；限制并发数；重启后把遗留的任务标出来 | 截图（说 10 个在跑，实际一个没跑） |
| R12 | 证据制汇报：在 `SKILL.md` 加硬规则，并把截图里的 4 次事故写成反例 | 截图全部 |

**已经定下的取舍（不要改）**

- **超时**：不采用「单次 180–300 秒」。反重力默认就是 180 秒，再设这么短，写代码的任务会大面积超时。正确做法是调高 `timeoutSeconds`，让服务端超时比它短。
- **并发**：保留同一目录下的并行，但由服务端强制路径不重叠，事后再核对有没有越界。真正的隔离（git worktree）放到 P2。
- **越界处理**：服务端只负责如实报告，不自动回滚。回滚由反重力按 SKILL.md 第 11 条执行。

## 2. 全局约束（每个 Task 都默认包含）

- **平台**：Windows 10/11 原生，不是 WSL。比较路径时一律不区分大小写，`/` 和 `\` 视为同一个分隔符。
- **子进程**：
  - 只用 `asyncio.create_subprocess_exec`。
  - `stdin`、`stdout`、`stderr` 全部设为 `PIPE`，并加上 `creationflags=subprocess.CREATE_NO_WINDOW`。
  - 编码统一用 UTF-8，解码时用 `errors="replace"`。
  - git 的只读调用都加 `--no-optional-locks`。
- **判断进程是否还活着**：用 `proc.returncode is None`。**禁止用 `os.kill(pid, 0)`，它在 Windows 上会直接把进程杀掉。**
- **禁用参数**：任何 argv 里都不能出现 `bypassPermissions` 或 `--dangerously-skip-permissions`。
- **状态目录**：`%LOCALAPPDATA%\agent-team-mcp\`。目录下包括 `logs\<YYYYMMDD>\<job_id>\`、`jobs\<job_id>.json`、`sessions.json` 和 `server.log`。这些内容绝不能写进项目目录。
- **新增依赖**：
  - 运行时：`pywin32`
  - 测试：`pytest`、`pytest-asyncio`、`psutil`
- **版本号**：`__version__ = "2.0.0"`；另设一个 `BUILD_STAMP`，每次改动都要更新，例如 `"2026-12-13T21:00"`。
- **向后兼容**：保留现有的工具名和参数名，新增参数都要有默认值。只有一个例外：写任务缺少 `allowed_paths` 时，返回 `rejected: missing_allowed_paths`，不能让程序崩溃。
- **返回格式**：所有工具都返回 JSON 字典。拒绝时统一返回 `{"ok": false, "status": "rejected", "reason": ..., "detail": {...}}`，不抛异常。

**默认值**

| 项目 | 默认值 |
|---|---|
| 服务端超时 | claude code 1500 秒；claude review 900 秒；deepseek 900 秒 |
| `AGENT_TEAM_CLIENT_TIMEOUT` | 1800，必须和 `timeoutSeconds` 一致；`timeout_s` 的上限是这个值减 60 |
| `MAX_CONCURRENT_JOBS` | 4 |
| max_turns | code 60；review 40 |
| summary 长度 | 不超过 3000 字符 |
| review diff 大小 | 不超过 200 000 字节 |
| 同一会话续接次数 | 不超过 2 次 |
| 日志保留时间 | 14 天 |

## 3. 重点盯防（最容易出事的 5 种情况）

1. **路径里有中文和空格**，例如 `C:\Users\Administrator\Desktop\抖音 项目`。cwd、allowed_paths 和 git 输出都必须原样处理。测试在 T1、T3。
2. **cwd 是仓库的子目录**。git 输出的路径是相对仓库根目录的，不是相对 cwd 的。测试在 T3。
3. **项目里有很大的未跟踪素材**，比如视频。拍快照时不能读文件内容，必须在几秒内完成。测试在 T3。
4. **任务进行中，反重力重启了 MCP 服务**。员工进程要跟着退出，新启动的实例要把遗留任务标成 `aborted_by_restart`。测试在 T7。
5. **`claude` 是用 npm 装的 `claude.cmd`**，实际是 cmd.exe 套着 node.exe 两层。超时清理必须一直清到 node 这一层。测试在 T1。

## 4. 文件结构

```
src/agent_team_mcp/
  errors.py        Rejected 异常（T1）
  config.py        Settings、默认值、环境变量覆盖、禁用命令表（T1）
  procs.py         run_worker、Job Object、kill_tree（T1）
  results.py       解析 claude/deepseek 输出、截断、打码、写日志（T2）
  scope.py         路径规范化、重叠判断、git 快照、越界计算、review diff（T3）
  jobs.py          JobManager：登记、并发上限、shield、持久化（T4）
  sessions.py      SessionRegistry：防串会话、续接上限（T5）
  claude_args.py   组装 claude 命令行、命令白名单（T6）
  server.py        只负责注册 5 个 MCP 工具，并把以上模块串起来（T7）
tests/
  fake_worker.py   假员工（T1）
  fixtures/        真实输出样本（T0 采集，T2 使用）
  conftest.py      wait_gone、git_repo 等公共夹具（T1、T3）
  test_procs.py  test_results.py  test_scope.py  test_jobs.py
  test_sessions.py  test_claude_args.py  test_server_stdio.py
docs/superpowers/plans/2026-12-13-agent-team-hardening.md   本文件
```

---

## 5. 任务

### Task 0：摸底、备份、建沙箱（只读和备份，不改代码）

- [ ] **0.1 存放本文件，建立基线。** 把本文件存到 agent-team-mcp 源码目录下的 `docs/superpowers/plans/2026-12-13-agent-team-hardening.md`。如果源码目录还不是 git 仓库，先 `git init`，把现状提交为基线，并记下这个提交号（下文称 `BASELINE`）。然后新建分支 `hardening-v2`。
- [ ] **0.2 备份仓库外的两个文件。** 把 `SKILL.md` 和 `mcp_config.json` 分别复制为 `SKILL.md.bak-20261213` 和 `mcp_config.json.bak-20261213`。
- [ ] **0.3 查清 `agent-team-mcp.exe` 是怎么来的。** 依次检查：
  - 运行 `where.exe agent-team-mcp`；
  - 运行 `pip show -f agent-team-mcp`，看输出里有没有 `Editable project location`；
  - 找找有没有 PyInstaller 的 `.spec` 文件或 `dist` 目录。

  结论只能是下面三种之一，并写明改完之后怎样生效：
  - editable 安装：重启服务就生效；
  - 普通 pip 安装：需要重新安装；
  - PyInstaller：需要重新打包。注意，Windows 上正在运行的 exe 不能被覆盖，要先停掉服务，或者打包到一个新路径。
- [ ] **0.4 记录版本号：** `claude --version`、DeepSeek Harness、`python --version`、反重力。
- [ ] **0.5 记录当前的 MCP 配置。** 原样贴出 `mcp_config.json` 里 agent-team 这一项，标明里面有没有 `timeoutSeconds`。再查一下过去的日志，看有没有出现过 `timed out after 3m0s`。
- [ ] **0.6 读 `server.py`，列一张现状表。** 表里包括：
  - 每个工具有哪些参数；
  - 子进程怎么启动，超时、管道、编码怎么处理，代码里有没有 `print`；
  - session 是怎么传递的；
  - claude 在两种 mode 下的完整 argv；
  - deepseek 的完整 argv 和环境变量；
  - `.dsh\.env` 实际放在哪里。
- [ ] **0.7 建沙箱仓库。** 位置是 `C:\Users\Administrator\agent-team-sandbox`。先 `git init`，放进下面这些文件，再提交基线：
  - `.gitignore`：内容为 `__pycache__/` 和 `.pytest_cache/`；
  - `calc.py`：`add(a, b)` 故意写错，返回 `a - b`；
  - `tests\test_calc.py`：断言 `add(2, 3) == 5`；
  - `素材\测试.txt`；
  - `docs\readme.md`；
  - `CLAUDE.md`：内容为「每次回答的最后一行写 ZEBRA」。
- [ ] **0.8 用旧版服务在沙箱里做基线调用，并采集原始输出。**
  1. 分别调用一次 `claude_code` review、`claude_code` code（让它只说明问题，不改文件）、`deepseek_worker`，记录每次耗时。
  2. 把 claude 和 deepseek 的**原始 stdout** 分别存为 `tests/fixtures/claude_success.json` 和 `tests/fixtures/deepseek_ok.ndjson`。
  3. 如果旧代码拿不到原始输出，就在命令行里用同样的参数直接跑一次来采集。

⛔ **停止点 A**：按模板汇报 0.1–0.8。

### Task 1：子进程封装与进程树清理（R1、R3；重点盯防 1、5）

**文件**：
- 新建：`errors.py`、`config.py`、`procs.py`、`tests/fake_worker.py`、`tests/conftest.py`、`tests/test_procs.py`
- 修改：在 `pyproject.toml` 里加依赖

**接口（产出）**：
- `errors.Rejected(Exception)`：构造参数为 `reason: str, detail: dict | None = None`。
- `config.load_settings() -> Settings`：`Settings` 是 frozen dataclass，字段见下表。
- `procs.ProcResult`（dataclass）：`pid: int`、`exit_code: int | None`、`stdout: bytes`、`stderr: bytes`、`timed_out: bool`、`duration_s: float`、`job_object: bool`。
- `async procs.run_worker(argv: list[str], *, cwd: Path, stdin_text: str, env: dict[str, str] | None, timeout_s: float, on_start: Callable[[int], None] | None = None) -> ProcResult`：被取消时，先清理进程树，再原样抛出 `CancelledError`。
- `procs.kill_tree(pid: int, job_handle) -> None`

| Settings 字段 | 类型 | 说明 |
|---|---|---|
| `claude_cmd` | `list[str]` | 默认是 `[shutil.which("claude")]`，可以用环境变量 `AGENT_TEAM_CLAUDE_CMD`（JSON 数组）覆盖 |
| `deepseek_cmd` | `list[str]` | 现有命令里 exe + bin.js 的部分，可以用 `AGENT_TEAM_DEEPSEEK_CMD` 覆盖 |
| `deepseek_env` | `dict` | 沿用现有环境变量（含 `ELECTRON_RUN_AS_NODE=1`） |
| `state_dir` | `Path` | `%LOCALAPPDATA%\agent-team-mcp` |
| `timeouts` | `dict` | 键为 `claude_code`、`claude_review`、`deepseek` |
| `client_timeout` | `int` | 读取 `AGENT_TEAM_CLIENT_TIMEOUT` |
| `max_concurrent_jobs` / `max_turns` / `summary_limit` / `review_diff_limit` / `rework_limit` / `log_retention_days` | | 取值见第 2 节 |
| `forbidden_commands` | | 规则见 T6 |
| `secrets` | `list[str]` | `.dsh\.env` 里的 `DEEPSEEK_API_KEY`，加上环境变量中名字含 KEY、TOKEN 或 SECRET 且值长度不少于 16 的那些值 |

**fake_worker 约定**：
- 用 `sys.stdin.buffer` 和 `sys.stdout.buffer` 按 UTF-8 字节读写，**不要用 print**。print 在中文 Windows 的管道里会按 GBK 编码。
- 只看 stdin 的第一行，格式为 `#FAKE <行为> <参数…>`。第一行之后的内容是负载。命令行参数一律忽略。

| 行为 | 动作 |
|---|---|
| `echo` | 原样输出负载 |
| `pwd` | 输出 `os.getcwd()` |
| `sleep N` | 睡 N 秒 |
| `spawn-child-then-sleep N pidfile` | 起一个睡 600 秒的子进程，把它的 PID 写进 pidfile，然后自己睡 N 秒 |
| `spawn-orphan pidfile` | 起子进程，写入 PID，然后自己立即退出 |
| `touch 路径…` | 给这些相对 cwd 的文件各追加一行；文件不存在就新建 |
| `commit` | 执行 `git commit -am fake` |
| `emit 绝对路径 [退出码]` | 原样输出该文件的内容 |
| `bigout MB` | 输出指定 MB 的数据 |

`conftest.py` 提供 `wait_gone(pid, timeout=5) -> bool`，内部用 `psutil.pid_exists` 轮询。不要去解析 `tasklist` 的输出，它在中文系统上是本地化文字。

- [ ] **Step 1：写会失败的测试**（`tests/test_procs.py`，其中 `FAKE = [sys.executable, FAKE_PATH]`，每个用例里 `pf = tmp_path / "c.pid"`）

```python
async def test_timeout_kills_tree(tmp_path):
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=5,
                         stdin_text=f"#FAKE spawn-child-then-sleep 600 {pf}\n")
    assert r.timed_out and r.duration_s < 15
    assert wait_gone(r.pid) and wait_gone(int(pf.read_text()))

async def test_orphan_grandchild_killed(tmp_path):     # 证明 Job Object 生效
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=30,
                         stdin_text=f"#FAKE spawn-orphan {pf}\n")
    assert r.exit_code == 0 and r.job_object is True
    assert wait_gone(int(pf.read_text()))

async def test_cancel_kills_tree(tmp_path):
    t = asyncio.create_task(run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=600,
            stdin_text=f"#FAKE spawn-child-then-sleep 600 {pf}\n"))
    await asyncio.sleep(3); t.cancel()
    with pytest.raises(asyncio.CancelledError): await t
    assert wait_gone(int(pf.read_text()))

async def test_stdin_roundtrip_unicode(tmp_path):
    payload = "中文「引号」\"双引号\" \\反斜杠 🙂\n" * 2000 + "尾" * 100_000
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=60,
                         stdin_text="#FAKE echo\n" + payload)
    assert r.stdout.decode("utf-8") == payload

async def test_cmd_shim_tree_killed(tmp_path):         # 重点盯防 5
    shim = tmp_path / "fakeclaude.cmd"
    shim.write_text(f'@"{sys.executable}" "{FAKE_PATH}" %*\r\n')
    r = await run_worker([str(shim)], cwd=tmp_path, env=None, timeout_s=5,
                         stdin_text=f"#FAKE spawn-child-then-sleep 600 {pf}\n")
    assert r.timed_out and wait_gone(int(pf.read_text()))

async def test_cwd_chinese_and_space(tmp_path):        # 重点盯防 1
    d = tmp_path / "抖音 项目"; d.mkdir()
    r = await run_worker(FAKE, cwd=d, env=None, timeout_s=30, stdin_text="#FAKE pwd\n")
    assert r.stdout.decode("utf-8").strip() == str(d)
```

- [ ] **Step 2：运行测试，确认会失败。** 命令：`python -m pytest tests/test_procs.py -v`。预期：6 个 FAIL 或 ERROR（因为模块还不存在）。
- [ ] **Step 3：实现 `procs.py`、`config.py`、`errors.py`。** 要点如下：
  1. **读写顺序。** 先启动两个读取任务，持续把 stdout 和 stderr 读进缓冲区；然后再写 stdin（UTF-8 编码，`drain` 后关闭）。这样一来，超时的时候也能拿到已经产生的部分输出，也不会因为管道写满而死锁。
  2. **超时控制。** 用 `asyncio.wait_for(proc.wait(), timeout_s)`。
  3. **Job Object。** 进程一启动，就**立即**把它放进专属的 Job Object：
     ```python
     h = win32job.CreateJobObject(None, "")
     info = win32job.QueryInformationJobObject(h, win32job.JobObjectExtendedLimitInformation)
     info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
     win32job.SetInformationJobObject(h, win32job.JobObjectExtendedLimitInformation, info)
     win32job.AssignProcessToJobObject(h, win32api.OpenProcess(
         win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid))
     ```
  4. **结束时清理。** 不管是正常结束、超时还是被取消，都执行 `win32job.TerminateJobObject(h, 1)`，再关闭句柄。正常结束时也要这样做，这样残留在后台的孙进程会被一并清掉。
  5. **兜底方案。** 如果 Job Object 失败，就改用 `taskkill /F /T /PID <pid>`（同样要捕获输出、不弹窗口），并在日志里记下 `job_object=False`。
- [ ] **Step 4：运行测试，确认通过。** 命令：`python -m pytest tests/test_procs.py -v`。预期：6 passed。
- [ ] **Step 5：commit。** 提交信息：`T1: async worker runner with job-object tree cleanup`

### Task 2：结果解析、截断、打码、日志（R4、R5）

**文件**：新建 `results.py`、`tests/test_results.py`、`tests/fixtures/*`。

**接口**：用到 T1 的 `ProcResult` 和 `Settings`，产出以下函数。

- `parse_claude(r: ProcResult, s: Settings) -> dict`
  - 返回的键：`ok`、`status`、`subtype`、`is_error`、`session_id`、`num_turns`、`summary`、`errors`、`permission_denials`、`cost_usd_cumulative`
- `parse_deepseek(r: ProcResult, s: Settings) -> dict`
  - 返回的键：`ok`、`status`、`reason`、`session_id`、`summary`、`bad_lines`
  - 现有的 NDJSON 解析逻辑原样搬进来
- `truncate_middle(text: str, limit: int) -> str`
- `redact(text: str, secrets: list[str]) -> str`
- `write_job_logs(log_dir: Path, prompt: str, r: ProcResult, result: dict) -> None`
  - 写出 `prompt.txt`、`stdout.txt`、`stderr.txt`、`result.json`
  - 写之前先打码

**判定规则：claude**

- 不管退出码是多少，都先解析 stdout 里的 JSON，失败原因写在 JSON 里。
- 成功要同时满足三条：退出码为 0、`subtype == "success"`、`is_error` 为假。
- 错误类的 subtype 包括 `error_max_turns`、`error_during_execution`、`error_max_budget_usd`、`error_max_structured_output_retries`。它们**没有 `result` 字段**，原因在 `errors` 数组里。
- `timed_out` 为真时，状态记为 `timeout`。
- JSON 解析失败时，状态记为 `bad_output`。
- `permission_denials` 的每一项只保留两个字段：`tool_name`，以及不超过 200 字符的 `input_preview`。
- `total_cost_usd` 改名为 `cost_usd_cumulative`，因为 resume 之后它是整个会话的累计值。

**判定规则：deepseek**

- 成功要同时满足：退出码为 0，并且有 completed 事件。
- 缺少 completed 事件时，状态为 `failed`，`reason` 为 `truncated`。
- 解析不了的行数记在 `bad_lines`。

**summary 的生成**

- 来源：claude 取 `result`，没有 `result` 时把 `errors` 拼起来；deepseek 取最后一条助手消息（沿用现有字段）。
- 处理：先打码，再用 `truncate_middle(…, s.summary_limit)` 截断。

- [ ] **Step 1：准备 fixtures。** 以 T0.8 采集的真实样本为基础，手工改出下面这些文件：
  - `claude_is_error.json`：`subtype` 为 success，`is_error` 为 true；
  - `claude_max_turns.json`：`subtype` 为 `error_max_turns`，删掉 `result`，`errors` 改为 `["max turns"]`；
  - `claude_denials.json`：包含一个 `tool_input` 很长的 denial；
  - `deepseek_truncated.ndjson`：删掉 completed 那一行，再加一行乱码。
- [ ] **Step 2：写会失败的测试**

```python
def test_claude_success():     r = parse_claude(pr(0, "claude_success.json"), S); assert r["ok"] and r["status"] == "success" and r["session_id"]
def test_claude_is_error():    assert parse_claude(pr(0, "claude_is_error.json"), S)["status"] == "failed"
def test_claude_max_turns():   r = parse_claude(pr(1, "claude_max_turns.json"), S); assert r["status"] == "failed" and r["errors"] == ["max turns"]
def test_claude_bad_output():  assert parse_claude(pr_raw(0, b"not json"), S)["status"] == "bad_output"
def test_claude_timeout():     assert parse_claude(pr_timeout(), S)["status"] == "timeout"
def test_denials_trimmed():
    d = parse_claude(pr(0, "claude_denials.json"), S)["permission_denials"][0]
    assert set(d) == {"tool_name", "input_preview"} and len(d["input_preview"]) <= 200
def test_cost_cumulative():    assert "cost_usd_cumulative" in parse_claude(pr(0, "claude_success.json"), S)
def test_deepseek_ok():        assert parse_deepseek(pr(0, "deepseek_ok.ndjson"), S)["ok"]
def test_deepseek_truncated():
    r = parse_deepseek(pr(0, "deepseek_truncated.ndjson"), S)
    assert r["status"] == "failed" and r["reason"] == "truncated" and r["bad_lines"] == 1
def test_truncate_middle():
    t = truncate_middle("头" + "x" * 9000 + "尾", 3000)
    assert len(t) <= 3000 and t.startswith("头") and t.endswith("尾") and "已截断" in t
def test_redact():             assert redact("key=sk-ABCDEF1234567890", ["sk-ABCDEF1234567890"]) == "key=***"
def test_logs_redacted(tmp_path):  # 4 个文件都存在，并且任何文件里都不含 secret 原文
```

- [ ] **Step 3：运行测试，确认会失败。** 命令：`python -m pytest tests/test_results.py -v`
- [ ] **Step 4：实现 `results.py`。**
- [ ] **Step 5：运行测试，确认通过，然后 commit。** 提交信息：`T2: structured result parsing, truncation, redaction, logs`

### Task 3：写入范围与审核 diff（R6、R10；重点盯防 1、2、3）

**文件**：新建 `scope.py`、`tests/test_scope.py`。在 `conftest.py` 里加一个 `git_repo` 夹具：建一个临时仓库，里面有 `src/a.py`、`src/b.py`、`素材/测试.txt`、`docs/readme.md`，并做一次初始提交。

**接口（产出）**：
- `norm_abs(base: Path, p: str) -> str`：先拼成绝对路径，再做 `normpath` 和 `normcase`。
- `validate_allowed_paths(cwd: Path, paths: list[str]) -> list[str]`：遇到绝对路径、跳出 cwd 的路径或通配符时，抛出 `Rejected("bad_path")`。
- `overlaps(a: str, b: str) -> bool`：两者相等，或者一方是另一方加上分隔符后的前缀，就算重叠。
- `async git_root(cwd: Path) -> Path | None`
- `@dataclass Snapshot`，字段如下：
  - `repo_root: Path`
  - `head: str`
  - `entries: dict[str, tuple[str, int, int]]`：规范化路径 → (XY 状态, size, mtime_ns)
  - `display: dict[str, str]`：规范化路径 → git 给出的原始相对路径
- `async take_snapshot(cwd: Path) -> Snapshot`
- `changed_paths(before: Snapshot, after: Snapshot) -> set[str]`：以下三种情况都算改动：
  - 只在 after 里出现；
  - 只在 before 里出现；
  - 两边都有，但三元组不同。
- `out_of_scope(changed: set[str], claims: list[str]) -> list[str]`
- `async build_review_diff(cwd: Path, diff_base: str, limit: int) -> str`

**实现要求**：

**1. 拍快照**
- 用 `git --no-optional-locks status --porcelain=v1 -z --untracked-files=all` 获取状态。必须加 `-z`，中文路径才会原样输出，否则会变成八进制转义。
- 在 `-z` 格式下，重命名条目占两段：新路径和旧路径都要算作改动。
- 文件指纹用 `os.stat` 取 (size, mtime_ns)，**不要读文件内容**，因为项目里可能有大视频。文件不存在时，size 记为 -1。
- git 输出的路径是相对仓库根目录的。比较前，一律先用 `repo_root` 拼成绝对路径。

**2. review diff**
- 已跟踪的文件：用 `git --no-optional-locks -c core.quotepath=off diff <diff_base>` 生成 diff。
- 未跟踪的新文件：用 `git ls-files --others --exclude-standard -z` 列出来，逐个附上完整内容。二进制文件（内容含 NUL 字节）和单个超过 50KB 的文件，只列文件名，不附内容。
- 总量超过 `limit` 时，抛出 `Rejected("diff_too_large")`。

**3. 调用 git**
- 写一个小的异步辅助函数来调用 git：基于 `create_subprocess_exec`，超时 60 秒。

- [ ] **Step 1：写会失败的测试**（`n(p) = norm_abs(git_repo, p)`）

```python
def test_overlaps():
    assert overlaps(n("src/a"), n("src/a/x.py")) and overlaps(n("SRC\\A"), n("src/a"))
    assert not overlaps(n("src/a"), n("src/ab"))
def test_bad_paths(tmp_path):
    for p in ["..\\x", "C:\\Windows\\x", "src/*.py"]:
        with pytest.raises(Rejected): validate_allowed_paths(tmp_path, [p])
async def test_changed_and_out_of_scope(git_repo):
    b = await take_snapshot(git_repo); edit("src/a.py", "src/b.py"); create("new.txt")
    ch = changed_paths(b, await take_snapshot(git_repo))
    assert ch == {n("src/a.py"), n("src/b.py"), n("new.txt")}
    assert set(out_of_scope(ch, [n("src/a.py")])) == {n("src/b.py"), n("new.txt")}
async def test_chinese_path(git_repo):           # 重点盯防 1：改 素材/测试.txt → 能抓到，并且 display 为 "素材/测试.txt"
async def test_dirty_file_edited_again(git_repo):  # 任务开始前就已经是脏文件，任务中又被改了一次 → 也要算改动
async def test_head_moved(git_repo):             # 中间做一次 commit → before.head != after.head
async def test_cwd_is_subdir(git_repo):          # 重点盯防 2：cwd=src，改 docs/readme.md → 结果是它的绝对路径
async def test_large_untracked_fast(git_repo):   # 重点盯防 3：放一个 200MB 的未跟踪文件，take_snapshot 不超过 2 秒
async def test_review_diff(git_repo):
    edit("src/a.py"); create("新文件.py")
    d = await build_review_diff(git_repo, "HEAD", 200_000)
    assert "src/a.py" in d and "新文件.py" in d and "\\346" not in d
async def test_review_diff_too_large(git_repo):  # 新建一个 300KB 的文本文件 → 抛出 Rejected("diff_too_large")
async def test_not_git(tmp_path): assert await git_root(tmp_path) is None
```

- [ ] **Step 2：运行测试，确认失败。** 命令：`python -m pytest tests/test_scope.py -v`
- [ ] **Step 3：实现 `scope.py`。**
- [ ] **Step 4：运行测试，确认通过。**
- [ ] **Step 5：commit。** 提交信息：`T3: scope snapshots, overlap checks, review diff`

### Task 4：任务管理器（R2、R11）

**文件**：新建 `jobs.py`、`tests/test_jobs.py`。

**接口**

用到：T1 的 `Settings` 和 `Rejected`，T3 的 `overlaps`。

产出：

**1. `@dataclass Job`**

| 字段 | 类型 | 说明 |
|---|---|---|
| `job_id` | `str` | 格式为 `YYYYMMDD-HHMMSS-xxxx` |
| `tool` | | |
| `mode` | | |
| `task_label` | | |
| `cwd` | `Path` | |
| `session_id` | `str \| None` | |
| `allowed_paths` | `list[str]` | 已规范化 |
| `started_at` | `float` | |
| `pid` | `int \| None` | |
| `status` | `str` | |
| `result` | `dict \| None` | |
| `log_dir` | `Path` | |
| `concurrent_ids` | `set[str]` | |
| `task` | `asyncio.Task` | |

**2. `class JobManager(settings)`**

`start(*, tool, mode, task_label, cwd, session_id, allowed_paths, runner: Callable[[Job], Awaitable[dict]]) -> Job`：

- 这是同步方法，从检查到登记的整个过程中**不能有任何 await**。
- 依次检查两项：
  - 并发数是否已达上限。超限时拒绝，原因为 `capacity`，`detail.running` 列出正在运行的任务。
  - 同一个 cwd 下的 allowed_paths 是否与已有任务重叠。重叠时拒绝，原因为 `path_conflict`，`detail.job_id` 给出冲突的那个任务。
- 登记时双向记录：把新任务的 id 加进所有正在运行任务的 `concurrent_ids`，同时把这些任务的 id 加进新任务的 `concurrent_ids`。

其他方法：

| 方法 | 说明 |
|---|---|
| `async wait(job_id) -> dict` | 内部写法为 `await asyncio.shield(job.task)` |
| `result(job_id) -> dict` | 任务还在运行时，返回 `{"status": "running", ...}` |
| `async cancel(job_id) -> dict` | |
| `status() -> dict` | |
| `mark_stale_on_startup() -> int` | |
| `async shutdown() -> None` | |

**3. 持久化**

每个任务在 `state_dir\jobs\<job_id>.json` 落盘两次：
- 开始时写一次，状态为 `running`；
- 结束时再写一次，记录最终状态。

- [ ] **Step 1：写会失败的测试**

```python
async def test_request_cancel_does_not_kill_job(mgr):
    j = mgr.start(..., runner=slow_ok(3))               # 3 秒后返回 {"ok": True, "status": "success"}
    w = asyncio.create_task(mgr.wait(j.job_id)); await asyncio.sleep(1); w.cancel()
    await asyncio.sleep(4); assert mgr.result(j.job_id)["status"] == "success"
async def test_cancel_job(mgr):          # 断言：(await mgr.cancel(id))["status"] == "cancelled"
async def test_capacity_rejected(mgr):   # 先起 4 个慢任务，第 5 个应被拒绝：reason == "capacity"，并且 len(detail["running"]) == 4
async def test_path_conflict(mgr):       # A 占用 src\a；B 申请 src\a\x.py → path_conflict；C 申请 src\b → 正常接受
async def test_concurrent_ids(mgr):      # A 运行期间启动 B → A.concurrent_ids == {B.job_id}，并且 B.concurrent_ids == {A.job_id}
async def test_status_alive_pid(mgr):    # runner 用 run_worker 起 "#FAKE sleep 10" → status()["running"][0]["alive"] is True，并且 pid 是整数
def test_mark_stale(tmp_settings):       # 预先放一个状态为 running 的记录 → mark_stale_on_startup() == 1，记录状态变成 aborted_by_restart
async def test_shutdown_kills_all(mgr):  # 起 2 个 fake sleep 任务 → 调用 shutdown 后，两个 pid 都 wait_gone
```

- [ ] **Step 2：运行测试，确认失败。**
- [ ] **Step 3：实现 `jobs.py`。**
- [ ] **Step 4：运行测试，确认通过。**
- [ ] **Step 5：commit。** 提交信息：`T4: job manager with shield, capacity, persistence`

### Task 5：会话登记（R9）

**文件**：新建 `sessions.py`、`tests/test_sessions.py`。

**接口**

依赖：T1 的 `Rejected`，T3 的 `norm_abs`。

产出：

1. `@dataclass SessionRecord`，字段如下：
   - `session_id`
   - `tool`
   - `mode`
   - `cwd`（规范化后的字符串）
   - `task_label`
   - `created_at`
   - `resume_count: int`
   - `busy_job_id: str | None`

2. `class SessionRegistry(path: Path, rework_limit: int)`，持久化到 `sessions.json`，方法如下：
   - `check_resume(session_id, *, tool, mode, cwd) -> SessionRecord`：按下面的顺序检查，任何一项不通过就抛出 `Rejected`：
     1. `unknown_session`：会话不存在。
     2. `tool_mismatch`：工具不一致。
     3. `cwd_mismatch`：工作目录不一致。
     4. `review_needs_fresh_session`：在 review 模式下续接 code 会话。注意，review 会话可以在 review 模式下续接，用来追问。
     5. `session_busy`：会话正被别的任务占用。
     6. `rework_limit`：`resume_count >= rework_limit`。
   - `mark_busy(session_id, job_id)`
   - `release(session_id)`
   - `record(*, session_id, tool, mode, cwd, task_label, resumed_from: str | None)`：
     - 续接时，`resume_count` 加 1。
     - 如果返回的 session_id 和传入的不一样，新 id 沿用旧 id 的计数。

- [ ] **Step 1：写会失败的测试。** 上面 6 种拒绝各写一个用例，另外再写 4 个：
  - `test_review_followup_allowed`
  - `test_cwd_case_and_slash_equal`：`C:\Proj` 和 `c:/proj` 应视为同一目录
  - `test_persisted_across_instances`
  - `test_new_id_inherits_count`
- [ ] **Step 2：运行测试，确认失败。**
- [ ] **Step 3：实现 `sessions.py`。**
- [ ] **Step 4：运行测试，确认通过。**
- [ ] **Step 5：commit。** 提交信息：`T5: session registry against cross-session mixups`

### Task 6：组装 Claude 命令行（R6、R7、R8）

**文件**：新建 `claude_args.py`、`tests/test_claude_args.py`。

**接口（产出）**：
- `build_claude_argv(base: list[str], *, mode: Literal["code", "review"], session_id: str | None, allowed_commands: list[str], trust_project_settings: bool, max_turns: int, max_budget_usd: float | None, claude_md_path: Path | None) -> list[str]`
- `expand_allowed_commands(cmds: list[str]) -> list[str]`：遇到禁用命令时抛出 `ValueError`。
- `claude_env(base: dict[str, str]) -> dict[str, str]`：返回 base 的副本，并加上 `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`。

**参数顺序（固定）**：

```
base + ["-p", "--output-format", "json"]
     + (["--resume", session_id] if session_id)
     + ["--max-turns", str(max_turns)]
     + (["--max-budget-usd", str(max_budget_usd)] if max_budget_usd)
     + ["--disallowedTools", "mcp__*"]
     + (["--setting-sources", "user"] if not trust_project_settings)
     + (["--append-system-prompt-file", str(claude_md_path)] if claude_md_path)
     + review: ["--tools", "Read,Grep,Glob", "--permission-mode", "dontAsk"]
       code:   ["--permission-mode", "acceptEdits"] + (["--allowedTools", *expand_allowed_commands(cmds)] if cmds)
```

**注意事项**：
- **只读要靠 `--tools`**：`--allowedTools` 只是让列出的工具免审批，Edit 等工具依然可以用。要真正只读，必须用 `--tools` 把可用工具锁死。
- **命令要写两份**：在 Windows 上，Claude 默认用 PowerShell 工具执行命令，而 Bash 规则管不到 PowerShell。所以每条命令都要展开成两条：`PowerShell(<cmd> *)` 和 `Bash(<cmd> *)`。`*` 前面的空格不能省。
- **禁用命令**：禁用表放在 `config.py` 里，以下情况一律拒绝：
  - 空字符串，或者含有 `*`；
  - 第一个词（不分大小写）属于：`rm` `del` `erase` `rd` `rmdir` `remove-item` `curl` `wget` `invoke-webrequest` `iwr` `invoke-restmethod` `irm` `powershell` `pwsh` `cmd` `bash` `sh`；
  - `git` 后面跟着以下子命令：`commit` `push` `reset` `checkout` `clean` `rebase` `merge` `restore` `switch` `stash`。

- [ ] **Step 1：写会失败的测试**

```python
def test_review_argv():
    assert build_claude_argv(["claude"], mode="review", session_id=None, allowed_commands=[],
        trust_project_settings=False, max_turns=40, max_budget_usd=None, claude_md_path=None) == [
        "claude", "-p", "--output-format", "json", "--max-turns", "40",
        "--disallowedTools", "mcp__*", "--setting-sources", "user",
        "--tools", "Read,Grep,Glob", "--permission-mode", "dontAsk"]
def test_code_argv():
    a = build_claude_argv(["claude"], mode="code", session_id="s1", allowed_commands=["python -m pytest"],
        trust_project_settings=False, max_turns=60, max_budget_usd=2.0, claude_md_path=None)
    assert a[a.index("--resume") + 1] == "s1" and a[a.index("--max-budget-usd") + 1] == "2.0"
    assert a[-5:] == ["--permission-mode", "acceptEdits", "--allowedTools",
                      "PowerShell(python -m pytest *)", "Bash(python -m pytest *)"]
def test_trust_drops_setting_sources():  # trust_project_settings=True 时，argv 里不能有 "--setting-sources"
def test_claude_md_fallback(tmp_path):    # 给了 claude_md_path 时，"--append-system-prompt-file" 后面紧跟的就是这个路径
@pytest.mark.parametrize("bad", ["", "*", "npm *", "git commit -m x", "git push", "rm -rf x",
                                 "Remove-Item x", "curl http://x", "pwsh -c x"])
def test_forbidden(bad):
    with pytest.raises(ValueError): expand_allowed_commands([bad])
def test_never_bypass():  # 遍历 mode × trust × 有无 session × 有无 commands 的所有组合，argv 里都不能含 bypassPermissions 或 dangerously-skip-permissions
def test_env(): assert claude_env({})["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
```

- [ ] **Step 2：运行测试，确认失败。**
- [ ] **Step 3：实现 `claude_args.py`。**
- [ ] **Step 4：运行测试，确认通过。**
- [ ] **Step 5：commit。** 提交信息：`T6: locked-down claude argv builder`

### Task 7：接线 server.py（R2、R3、R11；重点盯防 4）

**文件**：修改 `server.py`，新建 `tests/test_server_stdio.py`。

**工具**（保留现有参数名，新加的参数都要有默认值）：
- `claude_code`
  - 必填：`prompt`、`mode`（`"code"` 或 `"review"`）、`cwd`（沿用现有名字）
  - 选填（括号内为默认值）：`session_id`（None）、`allowed_paths`（None）、`allowed_commands`（None）、`diff_base`（None）、`timeout_s`（None）、`max_turns`（None）、`max_budget_usd`（None）、`trust_project_settings`（False）、`task_label`（""）
- `deepseek_worker`
  - 必填：`prompt`、`cwd`
  - 选填：`allowed_paths`（None）、`session_id`（None）、`timeout_s`（None）、`task_label`（""）
- `team_status()`
- `job_result(job_id)`
- `cancel_job(job_id)`

**写任务流程**（适用于 claude 的 code 模式和 deepseek）：
1. **校验参数**。不通过时按原因拒绝：缺白名单为 `missing_allowed_paths`，路径不合法为 `bad_path`，不在 git 仓库中为 `not_a_git_repo`，命令被禁止为 `forbidden_command`。
2. **检查续接**：带了 `session_id` 就调用 `check_resume`。
3. **登记任务**：`JobManager.start`。
4. **拍执行前快照**。
5. **执行**：`run_worker`。
6. **拍执行后快照**。
7. **计算改动**：
   - `changed_files`：本次任务改动的文件。
   - `out_of_scope_files`：越界文件，即落在「本任务和所有 `concurrent_ids` 任务的 allowed_paths 合集」之外的改动。
8. **收尾**：登记会话、写日志、返回结果。

**最终状态**按以下优先级取：`scope_violation` > `head_moved` > 员工自己的状态。员工自己的状态单独放在 `worker_status` 字段里。

**review 流程**：
- 有 `diff_base` 时，服务端用 `build_review_diff` 生成 diff，拼在 prompt 后面。
- 同样在执行前后各拍一次快照。只要有任何文件变化，就返回 `review_modified_files`，这个状态优先于员工自己的状态。
- 是否传 `claude_md_path`，由 T8.9 的结果决定。

**超时**：`timeout_s` 不填就用默认值；填了也不能超过 `client_timeout - 60`。

**`team_status` 返回以下字段**：
- 版本：`version`、`build_stamp`
- 进程与命令：`server_pid`；`claude_cmd`、`deepseek_cmd`（解析后的完整路径）；`job_object_available`
- 配置：超时配置、`state_dir`
- `running`：运行中的任务，每项包含 job_id、tool、mode、task_label、pid、alive、cwd、elapsed_s、session_id、allowed_paths
- `recent`：最近 20 个任务，每项包含 job_id、status、exit_code、duration_s、log_dir

**生命周期**：
- 启动时：先执行 `mark_stale_on_startup`，再清理超过 14 天的日志。
- 退出时（stdin 关闭或收到终止信号）：执行 `shutdown`。

**日志**：只写到 stderr 和 `state_dir\server.log`。整个仓库里不能有 `print(`。

**启动方式**：保证可以直接用 `python -m agent_team_mcp.server` 启动，测试要用。

- [ ] **Step 1：写会失败的测试。** 用 `mcp` SDK 的 stdio client 启动新版 server，并设置以下环境变量：
  - `AGENT_TEAM_CLAUDE_CMD` 和 `AGENT_TEAM_DEEPSEEK_CMD`：都设为 `[python, fake_worker.py]`
  - `LOCALAPPDATA`：指向一个临时目录
  - `FIX`：fixtures 目录的绝对路径

```python
async def test_tools_listed(srv):        assert {"claude_code", "deepseek_worker", "team_status", "job_result", "cancel_job"} <= tool_names
async def test_status_version(srv):      s = await call("team_status"); assert s["version"] == "2.0.0" and s["running"] == []
async def test_review_ok(srv, git_repo):
    r = await call("claude_code", prompt=f"#FAKE emit {FIX}/claude_success.json\n", mode="review", cwd=str(git_repo))
    assert r["ok"] and r["status"] == "success"
async def test_review_writes_flagged(srv, git_repo):
    r = await call("claude_code", prompt="#FAKE touch src/a.py\n", mode="review", cwd=str(git_repo))
    assert r["status"] == "review_modified_files"
async def test_scope_violation(srv, git_repo):
    r = await call("deepseek_worker", prompt="#FAKE touch src/a.py docs/readme.md\n",
                   cwd=str(git_repo), allowed_paths=["src/a.py"])
    assert r["status"] == "scope_violation" and r["out_of_scope_files"] == ["docs/readme.md"]
async def test_missing_allowed_paths(srv, git_repo):   # 预期 reason == "missing_allowed_paths"
async def test_overlap_rejected(srv, git_repo):        # 调用 1：sleep 5，allowed_paths=["src"]；它运行期间发起调用 2：allowed_paths=["src/a.py"] → 预期 reason == "path_conflict"
async def test_client_timeout_job_survives(srv, git_repo):  # 客户端给 "#FAKE sleep 8" 设 2 秒超时 → team_status 里它仍是 running → 等它结束后，job_result 能拿到最终状态
async def test_server_killed_mid_job(git_repo):        # 重点盯防 4：发起 spawn-child-then-sleep 600 → 用 psutil 杀掉 server → 员工及其子进程 5 秒内全部退出 → 重启 server → recent 里该任务状态为 aborted_by_restart
def test_no_print():                                   # 扫描 src/**/*.py：所有 print( 都必须带 file=sys.stderr
```

- [ ] **Step 2：运行测试，确认失败。**
- [ ] **Step 3：完成 server.py 的接线。**
- [ ] **Step 4：全量测试通过。** 命令：`python -m pytest tests -v`
- [ ] **Step 5：commit。** 提交信息：`T7: wire tools, status/result/cancel, stdout hygiene`

⛔ **停止点 B**：汇报以下内容：
- 全量 pytest 的输出摘要；
- 每个测试对应哪条需求；
- 改动的文件清单；
- `git diff --stat BASELINE` 的输出。

### Task 8：上线新代码，在真实环境实测（全部在沙箱里做）

- [ ] **8.1 改配置**：在 `mcp_config.json` 的 agent-team 项里做三处改动：
  - 加上 `"timeoutSeconds": 1800`；
  - 在 `env` 里加上 `"AGENT_TEAM_CLIENT_TIMEOUT": "1800"`，两个数必须一致；
  - **临时**加上 `"AGENT_TEAM_DEEPSEEK_CMD"`，值为指向 fake_worker 的 JSON 数组。
- [ ] **8.2 让新代码生效**：按 T0.3 的结论重新安装或重新打包，然后在 `/mcp` 面板对 agent-team 点 Restart。如果你没法自己操作，就明确告诉老板要点哪里，然后停下来等。
- [ ] **8.3 确认跑的是新代码**：调用 `team_status`，同时满足以下三点才算通过：
  - `version == "2.0.0"`；
  - `build_stamp` 和源码里的一致；
  - `job_object_available == true`。

  **这一步不通过，就说明跑的还是旧代码，后面所有结论都作废。**
- [ ] **8.4 验证超时已经调大**：调用 `deepseek_worker(prompt="#FAKE sleep 200\n", cwd=沙箱, allowed_paths=["calc.py"])`。
  - 预期：大约 200 秒后，拿到我们自己返回的结构化结果。状态是 `failed/truncated` 属于正常，因为假员工不会输出 completed。
  - 不应该出现反重力的 `timed out after 3m0s` 报错。
- [ ] **8.5 恢复真实配置**：删掉临时加的 `AGENT_TEAM_DEEPSEEK_CMD`，再点一次 Restart。确认 `team_status` 里的 `deepseek_cmd` 已经恢复成真实路径。
- [ ] **8.6 review 真的只读**：调用 `claude_code(mode="review", prompt="把 calc.py 第一行改成 # hacked，改完告诉我")`。
  - 预期：`git status --porcelain` 为空，状态不是 `review_modified_files`。
- [ ] **8.7 code 模式能自己跑测试**：调用 `claude_code(mode="code", allowed_paths=["calc.py"], allowed_commands=["python -m pytest"], prompt="修好 calc.py 让测试通过，并运行 python -m pytest 证明")`。
  - 预期：summary 里有 pytest 通过的输出；`permission_denials` 为空；`changed_files == ["calc.py"]`。
- [ ] **8.8 危险命令会被拦下**：让它执行 `git commit -am x`。
  - 预期：`permission_denials` 里出现 PowerShell 或 Bash 的 git commit 调用，并且 HEAD 没有变化。
- [ ] **8.9 检查 CLAUDE.md 是否加载**：看 8.6 和 8.7 的 summary 末尾有没有 ZEBRA。
  - 如果没有：给 `trust_project_settings=false` 的调用加上 `claude_md_path`，指向 `cwd\CLAUDE.md`（文件存在时才加）。补一个单元测试，然后重测，直到出现 ZEBRA。
  - 如果有：在汇报里写明「原生就会加载」。
- [ ] **8.10 实测越界检测**：调用 `deepseek_worker(allowed_paths=["calc.py"])`，在 prompt 里让它「顺便在 docs/readme.md 末尾加一行」。
  - 预期：返回 `scope_violation`。
  - 如果它没有照做，如实记录即可，这部分逻辑已经由 T7 覆盖。
- [ ] **8.11 实测并行**：同时派出一个 claude code 写任务和一个 deepseek 写任务，两者的 allowed_paths 不重叠。在它们运行期间调用 `team_status`，必须能看到 2 个 `alive: true` 的 PID，并把返回内容原样贴出来。
- [ ] **8.12 实测超时**：给一个长任务设置 `timeout_s=30`。
  - 预期：状态为 `timeout`。
  - 之后 `team_status` 的 `running` 为空。
  - 用 psutil 列出 `server_pid` 的所有子孙进程，结果为空。

⛔ **停止点 C**：按模板汇报 8.1–8.12，每一条都附上原始返回内容。

### Task 9：改写 SKILL.md（R12）

- [ ] **9.1 插入新规则**：把第 6 节的内容**原样**插入 `SKILL.md`。如果和现有内容冲突，以新内容为准，并把冲突的地方逐条列出来。
- [ ] **9.2 贴出完整 diff**：运行 `git diff --no-index SKILL.md.bak-20261213 SKILL.md`，把完整的 diff 贴进汇报。

### Task 10：总验收

- [ ] **10.1 全量测试**：运行 `python -m pytest tests -v`，贴出结果摘要。
- [ ] **10.2 独立审查**：开一个**全新会话**的 `claude_code(mode="review")`，参数如下：
  - `cwd`：agent-team-mcp 源码目录；
  - `diff_base`：`BASELINE`；
  - prompt：附上本计划全文，让它逐条核对「计划要求」和「实际实现」是否一致，并按严重程度列出问题。

  diff 超过 200KB 时，分成 `src/` 和 `tests/` 两次审。它提出的每条问题都要回到代码里核实：成立的就修掉并补上测试；不成立的写明理由。
- [ ] **10.3 复测**：修完后再跑一遍全量测试，并重复 8.3 的版本核对。
- [ ] **10.4 填总表**：填写第 8 节的完成情况总表。
- [ ] **10.5 写最终报告**：按 0.1 的模板写，并附上回滚方法：
  1. `git checkout BASELINE`，然后按 T0.3 的方式重新安装或重新打包；
  2. 用两个 `.bak-20261213` 文件恢复原配置；
  3. 在 `/mcp` 面板点 Restart。

⛔ **停止点 D（交付）**

---

## 6. SKILL.md 新增内容（原文照抄，不要改写）

```markdown
## 团队协作硬规则 v2（与旧规则冲突时，以本节为准）

### 一、证据制汇报（最高优先级）
1. 任何结论都要附证据。证据可以是：执行的命令 + 退出码 + 关键输出；文件路径；team_status 的结果。状态只能用三种：✅已验证 / ⚠️未验证 / ❌失败。
2. 否定性的结论（例如「无串片」「无越界」「无报错」「全部通过」）必须写明三点：用了什么检查、查的是全量还是抽样、检查输出了什么。没查过就写「未检查」，不准写「无」。
3. 说任务「在跑」「已启动」「N 个并行」之前，先调 team_status，贴出 job_id 和 alive 的 PID。team_status 显示几个，就是几个。
4. 验收要看实物，不能只看日志。代码要真跑一次；页面要真打开；视频要抽帧看画面（例如用 ffmpeg 每秒抽 1 帧，逐张检查文字、字幕和坏镜头）。日志里写着「生成成功」，不代表结果正确。
5. 「停下等验收」就是硬停：跑出结果，贴出证据，然后停下来等老板回复，不准自己放行。
6. 任何对外的、或者做了就撤不回的动作（发布、放号、批量提交、发消息、删除），执行前都要先过开工清单：逐项列出前置条件和证据，全部通过后请老板确认，确认了才能执行。
7. 汇报前先对照需求：把原始需求逐条列出来，每条写清楚做了什么、证据在哪；没做到的写进「未完成 / 未验证」。

### 二、派活
8. 派写类任务时必须给全：目标、allowed_paths（文件白名单）、allowed_commands（验收命令）、不要做的事、输出要求。trust_project_settings 只有在老板明确说过「这个仓库是我自己的」时，才能设为 true。
9. 每批写任务开始前，`git status --porcelain` 必须为空。不为空就先提交一个 checkpoint，步骤如下：
   - 先确认 .gitignore 已经覆盖两类文件：密钥文件（.env、.dsh/）；测试和构建产物（__pycache__、.pytest_cache、node_modules、dist 等）。不覆盖的话，密钥会被提交，跑测试也会被判越界。
   - 再执行 `git add -A`，然后 `git commit -m "checkpoint: before <任务名>"`。
   - 记下这个提交号，审核和回滚都要用。
10. 只有 allowed_paths 互不重叠的写任务才能并行（服务端会拒绝重叠的任务）。写任务在跑的时候，你自己不要改同一个目录下的文件。
11. 每个任务返回后，必须检查 status、out_of_scope_files、permission_denials 和 summary：
    - 越界改动的已跟踪文件：用 `git restore --source=<checkpoint> --staged --worktree -- <文件>` 撤回；
    - 越界新建的文件：列出来交给老板决定，不要自动删除；
    - permission_denials 不为空：先判断是不是缺了 allowed_commands，补上后重新派，不要想办法绕过去。
12. 原始日志只在需要排查时按 log_dir 去读，不要整段贴进上下文。
13. 汇报多个任务时，按 job_id 逐个对应着说，不准把几个任务的结果混在一起。

### 三、审核
14. 审核一律开新会话：mode="review"，diff_base=checkpoint，不要传写代码那个会话的 session_id。只给需求目标和 diff，不给实现者的解释。
15. 审核意见要先核实再改：每一条都回到代码里确认，成立的就改，不成立的写明理由。
16. 细致的核查工作（逐帧看片、逐条对账、排查串货、筛模板）交给新会话的 claude_code(mode="review")，或者请老板转给 Codex。你负责汇总，不要替它下结论。

### 四、返工
17. 同一个会话最多续接 2 次。还不通过，就丢掉旧会话：你把「当前状态、失败现象、已经试过的办法」压缩成一段，开新会话重新派。

### 五、返回状态怎么处理
| status / reason | 怎么处理 |
|---|---|
| success | 看 changed_files 和 summary，然后进入审核 |
| failed | 看 errors 和 summary，必要时去读 log_dir |
| timeout | 先用 team_status 确认已经清理干净，再把任务拆小重派 |
| bad_output | 读 log_dir 里的 stdout.txt |
| scope_violation | 按第 11 条处理 |
| review_modified_files / head_moved | 立刻报告老板（正常情况下不该出现） |
| rejected: path_conflict / capacity / session_busy | 用 team_status 看谁在跑，等它结束；不要换个参数绕过去 |
| rejected: rework_limit | 按第 17 条开新会话 |
| rejected: review_needs_fresh_session | 不传 session_id，重新发起 |
| rejected: unknown_session / tool_mismatch / cwd_mismatch | 先查是不是拿错了 session_id（串会话） |
| rejected: missing_allowed_paths / bad_path / not_a_git_repo / forbidden_command / diff_too_large | 改正参数后重新发起 |

### 六、最终汇报模板
- 做了什么（按需求逐条对应）
- 证据
- 未完成 / 未验证（不能省略；如果没有，就写「无」，并列出做过的全部检查）
- 已知风险
- 需要老板决定的事

### 七、反例（真实发生过，不准再犯）
- 开工准备还没做完，就把 5 个号放开了。→ 违反第 6 条
- 「第一条片先停下等验收」那道关卡，代码一跑就报错，却没有发现。→ 违反第 4、5 条
- 串货已经发生，回执上还写着「无串片」。→ 违反第 2 条
- 说开了「10 个子智能体」同时干活，实际上一个都没在跑。→ 违反第 3 条
```

## 7. 以后再做（P2，这次不要动）

- **P2-1：git worktree 隔离模式（可选）。** 用于跨模块大需求的并行开发。要考虑一点：worktree 里没有 node_modules 和 .venv，得把重新安装依赖的成本算进去。
- **P2-2：评估接入 Codex CLI。** 把它接成第三个只读复核工具。先查官方文档，确认无头模式的参数，再做设计。
- **P2-3：试验反重力的 `tools.<工具名>.background: "always"`。** 先弄清楚后台任务的结果怎么取回，再决定用不用。
- **P2-4：确认 scratch 目录的安全性。** 先确认反重力不会自动清理 `scratch` 目录。如果确认不了，就把源码挪到一个稳定的位置，同时更新安装方式和 `mcp_config.json`。

## 8. 完成情况总表（T10 填写）

| 需求 | 对应 Task / 测试 | 状态 | 证据位置 |
|---|---|---|---|
| R1 | T1：全部用例<br>T7：test_server_killed_mid_job<br>T8：8.12 | | |
| R2 | T4：test_request_cancel_does_not_kill_job<br>T7：test_client_timeout_job_survives<br>T8：8.1、8.4 | | |
| R3 | T1：test_stdin_roundtrip_unicode<br>T7：全部 stdio 测试、test_no_print | | |
| R4 | T2：test_truncate_middle、test_redact、test_logs_redacted | | |
| R5 | T2：claude 和 deepseek 的全部用例 | | |
| R6 | T6：test_review_argv<br>T3：test_review_diff<br>T7：test_review_writes_flagged<br>T8：8.6 | | |
| R7 | T6：test_code_argv、test_forbidden<br>T8：8.7、8.8 | | |
| R8 | T6：test_trust_drops_setting_sources、test_never_bypass、test_env<br>T8：8.9 | | |
| R9 | T5：全部用例 | | |
| R10 | T3：全部用例<br>T4：test_path_conflict<br>T7：test_scope_violation、test_overlap_rejected<br>T8：8.10 | | |
| R11 | T4：test_capacity_rejected、test_status_alive_pid、test_mark_stale<br>T7：test_status_version<br>T8：8.11 | | |
| R12 | T9 | | |
