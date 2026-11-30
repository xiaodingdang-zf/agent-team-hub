# agent-team-hub｜Agent 团队协作平台｜设计书 v1

签发：Claude｜2026-11-14｜执行：Codex｜批准：多多哥（当前会话）
唯一硬要求：**稳定**。所有设计取舍以"不卡死、不静默失败、能恢复"为第一优先，功能其次。

## 1. 为什么 Orca 会卡住（本设计要避免的事）

- agent 在交互式终端里运行，一旦弹出登录、目录信任、确认框、浏览器桥等待，没人回应就永久挂起。
- 状态在内存/终端会话里，进程一崩任务就丢。
- 没有超时、没有失败状态，界面看起来"在跑"，实际早已停住。

## 2. 稳定性铁律（每条都要有测试覆盖）

1. **只走非交互入口**：每个 agent 只能通过官方命令行的非交互模式或官方 API 调用。禁止驱动 GUI 客户端、禁止 tmux/PTY 交互会话、禁止模拟键盘。
2. **stdin 永远关闭**（`stdin=DEVNULL`），任何"请确认/请登录"的提示都不可能等住进程。
3. **硬超时**：每次调用有上限（默认 600s，可按 agent 配），超时杀整个进程组，记为 `timeout`。
4. **识别"需要登录/需要信任"输出** → 该 agent 标记 `needs_login`，暂停派活，不重试，界面红字提示多多哥本人去登录。平台自己永不尝试登录。
5. **重试有限**：只对网络类临时错误重试，最多 2 次，指数退避；其它错误直接 `failed`。
6. **状态全部落 SQLite（WAL 模式）**；服务重启后：`running` 超过超时的任务改回 `queued` 或 `failed`（按尝试次数），不丢任务。
7. **每个 agent 同时只跑 1 个任务**（per-agent 锁），避免同一账号并发撞限流。
8. **防死循环**：agent 之间互相派活最多 8 跳，超过即停止并标记 `hop_limit`。
9. **服务常驻**：macOS launchd（`KeepAlive`），崩溃自动拉起；日志按大小轮转。
10. **健康检查不烧额度**：定时只跑 `--version` 类检查；真正的模型"ping"只在界面上手动点。

## 3. 架构

- 目录：`~/Desktop/Vscode/agent-team-hub/`
- 后端：Python 3（独立 venv）+ SQLite + 一个小型 HTTP 服务（FastAPI+uvicorn 或标准库均可，选依赖最少、你最有把握稳定的）。只监听 `127.0.0.1`。
- 调度：单进程内一个调度循环 + 每 agent 一个执行槽。
- 前端：单个 HTML 页面，2 秒轮询（不用 WebSocket，断网/休眠后自动恢复）。
- 交接：每个任务一个工作目录 `runs/<task_id>/`，agent 输出、产物、日志都写在里面。

### 3.1 Agent 适配器（adapters/）

每个 agent 一个适配器，统一接口：`check()`（版本/可用性）、`run(prompt, workdir, timeout) -> {status, output, stderr_tail, duration}`。

| Agent | 入口（阶段 0 摸底确认） | 备注 |
|---|---|---|
| Codex | `codex exec` 非交互模式 | 沙箱/审批参数按 Vscode/AGENTS.md 现有约束，不放宽 |
| Gemini | 多多哥说命令是 `ag`；另有 `/opt/homebrew/bin/gemini`（0.67.0，此前登录超时） | 先摸底哪个可用；非交互 + 跳过目录信任参数 |
| MiniMax | MiniMax Code 是否带命令行（查 `~/.minimax-agent-cn`、`~/.minimax`）；否则官方 API | 不读取/打印任何 key；需要 key 时只读环境变量名是否存在 |
| Claude | 本机若有 `claude` 命令行（`claude -p`）则接入；否则 Claude 通过"文件收件箱"参与（见 3.3） | |

阶段 0 摸底时哪个 agent 没有非交互入口，就在界面上标为 `manual`（只显示，不派活），**不得用 GUI 自动化补位**。

### 3.2 任务与交互模型

- `task`：标题、目标、参与 agent、发起人、状态（queued/running/done/failed/cancelled/hop_limit）。
- `message`：task_id、from、to、内容、状态（queued/running/done/failed/timeout/needs_login）、尝试次数、开始/结束时间、耗时、产物路径。
- 两种协作方式：
  1. **流水线**：发起时指定顺序，例如 Gemini 调研 → Codex 实现 → MiniMax 复核；上一步输出作为下一步输入。
  2. **接力**：agent 输出末尾可写一行 `HANDOFF: <agent>: <请求>`，平台据此给下一个 agent 派消息（限本任务参与者、限 8 跳）。
- 每次调用的提示词前缀固定加上：角色说明 + Vscode/AGENTS.md 的硬边界（不登录平台、不上传、不发布、不删文件）。

### 3.3 文件收件箱（让 Claude 在云端也能参与）

- `inbox/*.json` 放入即创建任务或追加消息（格式写进 README）；处理后移到 `inbox/processed/`。
- 每个任务完成后导出 `runs/<task_id>/thread.md`（完整对话）方便 Claude 读取审核。

### 3.4 页面（http://127.0.0.1:8787）

- 左栏：每个 agent 的状态灯（可用 / 忙 / 需要登录 / 不可用 / manual）、最后检查时间、手动 ping 按钮。
- 中栏：任务列表（状态、耗时、发起人）、新建任务表单（选参与 agent 和协作方式）。
- 右栏：选中任务的对话流，像聊天记录一样显示谁对谁说了什么；失败/超时红色并显示 stderr 末尾；"重试这一步"、"取消任务"按钮。
- 页面顶部一行服务健康：调度循环心跳时间、队列长度。心跳超过 30 秒没更新就显示红色告警。

## 4. 阶段

- **阶段 0｜摸底（只读）**：逐个确认各 agent 的非交互入口、版本、是否已登录（用不消耗额度或极小额度的方式），写 `docs/agent-inventory.md`。任何需要登录的，记下来报 Claude，不要替多多哥登录。
- **阶段 1｜搭建**：按第 2、3 节实现。
- **阶段 2｜自测**（全部写成可重复运行的脚本 `tests/`，结果写 `docs/test-report.md`）：
  1. 状态机单元测试。
  2. 假 agent 故障注入：正常完成 / 超时（sleep 超过上限）/ 崩溃（exit 1）/ 输出"请登录" / 读 stdin 等输入 / 输出超大文本 —— 全部必须进入正确终态，无一卡在 running。
  3. 运行中 `kill -9` 服务 → launchd 拉起 → 任务恢复或正确标失败。
  4. 接力死循环（两个假 agent 互相 HANDOFF）→ 第 8 跳停止。
  5. 浸泡测试：30 分钟内连续提交 20 个假任务，无卡死、无内存持续上涨（记录 RSS）。
  6. 真实接力 1 次：一个极小任务走 Gemini → Codex → MiniMax（例如：Gemini 列 3 个电热毯安全要点 → Codex 整理成 Markdown 表 → MiniMax 检查格式并给出通过/不通过），连续跑 3 次。
- **阶段 3｜交给 Claude 验收**：Claude 独立重跑测试并审代码，通过后才交给多多哥。

## 5. 不做的事

- 不做 GUI 自动化、不做自动登录、不碰任何 token/Keychain 内容。
- 不发布、不上传任何平台内容。
- 不做花哨功能（多用户、权限、云同步）。稳定优先。

## 补充 1（2026-11-14 13:40，多多哥确认）

- **Gemini 的命令是 `agy`**（不是 `ag`，也不是 /opt/homebrew/bin/gemini）。阶段 0 用 `agy` 摸底：`type -a agy`、`agy --version`、`agy --help`，找非交互参数，跑一次最小测试；要登录或超时就标 needs_login / unavailable，不替多多哥登录。注意本机走代理 127.0.0.1:7993，之前 Gemini 客户端/CLI 都在 OAuth 换票时超时过，超时要能被识别为网络类错误。
- **MiniMax**：多多哥平时用 MiniMax Code 客户端，不知道是否有命令行。只读排查：App 包内是否自带 CLI（`/Applications/MiniMax*.app/Contents` 下的可执行文件）、`~/.minimax-agent-cn`、`~/.minimax` 目录结构（只看文件名，不读密钥内容）、PATH 里是否有 minimax/mmx 类命令、是否已配置官方 API（只检查环境变量名是否存在）。找不到稳定的非交互入口就标 **manual**，不得用 GUI 自动化补位。

## 补充 2（2026-11-14 13:46，多多哥确认）

- **MiniMax 走官方 API，国内站 minimaxi.com**（接口地址以 minimaxi.com 开放平台官方文档为准，不用国际站 minimax.io）。
- 密钥由多多哥本人存放在 `~/.config/agent-team-hub/minimax.env`（一行 `MINIMAX_API_KEY=...`，权限 600）。平台服务启动时读取该文件注入**仅 MiniMax 适配器进程**的环境；任何日志、页面、报错、测试报告都不得输出密钥或其片段。Codex/Claude 只允许检查文件是否存在及权限，不得 cat、grep 或打印内容。
- 文件不存在或认证失败 → MiniMax 标 needs_login，页面提示"检查 minimax.env"，不重试。
- 接入后 MiniMax 从 manual 改为正式成员，真实接力测试改为 Gemini(agy) → Codex → MiniMax，连续 3 次。

## 补充 3（2026-11-14 14:18，多多哥更正，覆盖补充 1 中的 agy）

- **Gemini 命令行是 `ag`**（多多哥更正：之前说的 `agy` 不对；Homebrew 的 `gemini` 报 IneligibleTierError 也不用）。多多哥说 `ag` 已登录。
- 此前 Codex 在非交互 shell 和交互 zsh 里都找不到 `ag`。排查顺序（只读）：`zsh -lic 'type -a ag'`（登录式 shell，会加载 .zprofile/.zshrc）；`bash -lic 'type -a ag'`；在 `~/.gemini/antigravity-cli/`、`~/.gemini/antigravity/`、`~/.antigravity*/`、`~/.local/bin`、`~/.npm-global/bin`、`~/.bun/bin`、`/opt/homebrew/bin`、`/usr/local/bin` 下找名为 `ag` 的可执行文件或别名定义（只看路径和别名定义行，不读其它配置值）。
- 找到后适配器使用**绝对路径**调用（launchd 环境没有用户 PATH）；如果 `ag` 是别名，适配器直接调用别名背后的真实程序和参数。
- 先 `--help` 找非交互参数，再跑一次极小测试（如"1+1=?"）。要求登录或超时 → 记录原始提示，标 needs_login/unavailable，不代登录。
- 如果所有位置都找不到 `ag`，停下回报，由 Claude 请多多哥在他自己的终端运行 `type -a ag` 提供路径。

## 补充 4（2026-11-14 16:54，多多哥在本人终端确认，覆盖补充 1、3）

- `ag` 不存在（多多哥终端 `type -a ag` → not found）。**Gemini 入口是 Antigravity CLI：`~/.local/bin/agy`**（`type -a agy` 结果）。配置目录 `~/.gemini/antigravity-cli/`。
- 适配器必须用该**绝对路径**（launchd 与 Codex 的 PATH 都不含 `~/.local/bin`）。
- 先 `agy --help` 找非交互/单次提问参数与输出格式；极小测试 1 次（"1+1=?"）。不读 `~/.gemini/antigravity-cli/` 下任何文件内容。
- 不再使用 `/opt/homebrew/bin/gemini`（IneligibleTierError）。
- 通过后跑真实接力 Gemini(agy) → Codex → MiniMax 连续 3 次。

## 6. v1.1 架构演进（保持零依赖与全部稳定性铁律）

在不破坏第 2 节全部十条稳定性铁律（无交互 PTY、`stdin=DEVNULL`、硬超时杀进程组、SQLite WAL 崩溃恢复、密钥零泄露）的前提下，新增以下工程与协作能力：

1. **SSE 实时事件总线（`GET /api/events`）**：子进程非阻塞管道 + 原子流文件双通道推送思考状态、正文增量、工具轨迹（JSONL 解析）与 Token 统计；前端保留定时轮询作为断流兜底。
2. **Git Worktree 隔离沙盒（`git_ops.py`）**：通过 `git worktree add` 在 `worktrees/` 创建独立分支工作区，`agent-team-hub` 标记仅写入子工作区私有 gitdir，确保用户主仓库零污染；支持彩色 Diff、代码行级批注返工、快照回滚、Squash 合并与创建 PR。
3. **同题竞技场（`mode="arena"`）与并行 DAG**：支持多位 AI 在各自独立 Worktree 并行实现同一需求并由裁判评审；Leader 模式支持 `depends_on` 无依赖子任务并行调度与 CLI `--resume` 会话续接（过期自动降级新会话）。
4. **确定性门禁与报错自愈（`verify_cmd`）**：每步完成后自动运行校验命令，未通过时自动触发最多 2 次原地自愈修复。
5. **运行中打断纠偏、点名追问、角色卡、项目记忆、定时调度与交付物预览（`extras.py`）**：支持进程组中断重跑（`steer`）、群聊 `@mention` 单点回复与 `pinned` 共识置顶、持久岗位人设、不污染项目仓库的长期记忆（含自动经验提炼）、SQLite 持久化周期任务、对话归档收纳，以及带路径穿越防护的网页内交付物渲染预览。
6. **智能自组队与动态拓扑路由（`mode="auto"`）**：前置 `triage` 步骤在只读沙盒中依据目标、工作区结构概览与成员工具能力自评 `L1–L4` 复杂度，动态转换为单兵（`L1`）、串行流水线（`L2`）、串并联混合 DAG（`L3`，单次直出 `depends_on` 计划）或多路隔离 Worktree 竞技场（`L4`），内置调度官故障自动切换与确定性启发式降级。
