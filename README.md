<div align="center">

# Agent Team Hub

**让多个 AI 在同一个工作台里圆桌开会、自评复杂度组队、自由切换订阅子模型、隔离写码与互相验收**

一个跑在你自己电脑上的**零依赖多 AI 团队编排与工程协作中心**。把 Claude Code、Codex、Antigravity (Gemini)、Cursor、Copilot、OpenCode、DeepSeek、Kimi、通义千问、智谱 GLM、MiniMax 与本地 Ollama 拉进同一个房间——直接复用你已登录的订阅账号（自动识别 `sol` / `astra` / `opus` / `neon` 等订阅子模型）或自有 API Key，从圆桌脑暴、**L1–L4 复杂度自评与串并联组队**，到独立 Git Worktree 沙盒开发、测试门禁自愈、行级 Diff 审阅一气呵成。

[核心亮点](#核心功能) · [编排架构](#智能编排与上下文机制) · [支持的 AI](#支持的-ai) · [快速开始](#快速开始) · [部署](#部署) · [配置](#配置) · [使用指南](#使用指南) · [安全设计](#安全设计)

![Release](https://img.shields.io/github/v/release/xiaodingdang-zf/agent-team-hub?color=2F6BF2) ![Python](https://img.shields.io/badge/python-3.11%2B-3776AB) ![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen) ![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey) ![License](https://img.shields.io/badge/license-MIT-blue)

</div>

> *English: A local, zero-dependency multi-AI orchestration & coding hub. Bring Claude Code, Codex, Antigravity (Gemini), Cursor, Copilot, OpenCode, DeepSeek, Kimi, Qwen, GLM, MiniMax, OpenRouter, and Ollama into one workspace—auto-discovering sub-models inside your existing subscriptions (`sol`/`astra`, `opus`/`sonnet`, `neon`, etc.), auto-triaging task complexity (`L1` single → `L2` pipeline → `L3` parallel/serial DAG → `L4` multi-Worktree Arena PK), self-healing against test gates, and reviewing line-level Git diffs. Bilingual UI (`中文 / EN`).*

![群聊界面](assets/screenshots/group-chat.png)

## 智能编排与上下文机制

```mermaid
flowchart LR
    U["🎯 一句话需求 / 群聊转任务"] --> R{"🤖 首席调度官自评 (L1-L4)"}
    R -->|"L1 简单明确"| S1["⚡ 单兵直出 (1 位 AI 一步交付)"]
    R -->|"L2 先后递进"| S2["🔗 串行流水线 (多 AI 逐棒精炼)"]
    R -->|"L3 多模块协同"| S3["🕸️ 串并联混合 DAG (并行 + 验收)"]
    R -->|"L4 方案比拼"| S4["⚔️ 多路 Worktree 竞技场 (并行 PK)"]
    S1 --> G["🛡️ 门禁自愈 · 🎯 视觉点选改 UI"]
    S2 --> G
    S3 --> G
    S4 --> G
    G --> L["🚀 交付落地台 (一键工程实装 / Squash 合并)"]
```

| 为什么顺手 | 解决什么痛点 |
|---|---|
| **🤖 免配智能自组队（Auto）** | 不用纠结该派谁、拆几步：系统结合项目文件树与各 AI 工具权限，自动在 **L1 单兵 / L2 串行 / L3 串并联 DAG / L4 多路 PK** 之间选择最经济的拓扑，支持调度官故障自动切换。 |
| **🚀 交付落地台（Launchpad）** | 方案写完了怎么真正落地？任务结束自动挂载「交付落地台」：支持将纯文本方案一键归档至 `docs/上游交付/*.md` 并原地开启 Git Worktree 二阶段编码实装、一键打包新建实装单，或一键 Squash 合并回主项目。 |
| **🎯 视觉点选改 UI（Design Mode）** | 在线预览多文件 HTML 网页原型时，开启「视觉点选」鼠标指哪改哪——自动抓取 DOM 选择器、实际渲染尺寸与计算后 CSS 样式直接喂给 AI 精准微调。 |
| **📱 扫码连手机 & 飞书已读回执** | 顶部栏按选定单网卡生成短期一次性配对二维码与 8 位配对码（默认优先 Tailscale 加密直连），手机免装客户端即可远程看实时流、只读审阅 Diff / 交付物或紧急止损取消；群聊内置飞书风绿色「✓ 某某已读」实时状态与明细浮层。 |
| **🎛 订阅子模型自动探测与单次切换** | 自动读取本机订阅与网关的模型列表（如 Codex `sol`/`astra`、Antigravity `agy models`、Claude `opus`/`sonnet`、OpenRouter/Ollama `/models`），支持全局默认与单次任务覆盖，手填新模型自动记忆。 |
| **🔀 按需继承 Worktree + 会话续接** | 新建 Worktree 自动零拷贝软链 `node_modules`/`.venv` 等依赖目录，**默认不复制 `.env*` 或 `.worktreeinclude` 本地私有文件**（确需使用时按单次任务显式勾选具体相对路径，防提交与预览泄露）；同模型跨回合自动 `--resume` 续接上下文。 |

## 核心功能

- **⚡ 实时流式工作台（SSE Live Stream & 工具轨迹）**：告别干等转圈，逐字实时看到各 AI 的思考过程、正在调用的工具（`Read` / `Edit` / `Bash`）、正文输出以及 Token 消耗与成功率统计。
- **💬 群聊会商 + `@点名追问` + `📌 共识置顶` + `✓ 飞书风已读回执`**：
  - 多位 AI（默认上限 6 位，可在设置页调高至 **16 位**）轮流头脑风暴或正反辩论，支持随时插话、自动滚动前情摘要与「总结并续聊」。
  - 支持 **`@成员名` 单独点名追问**（只有被点名的 AI 回复一轮，不触发全员刷屏）。
  - 每条发言下方实时显示**飞书风格绿色已读小框**（`✓ Claude、Codex 已读` / 部分已读进度 / 排队等待），点击可展开已读/未读成员与读取时间浮层。
  - 支持 **`📌 标为结论`** 高亮置顶关键共识；一键「转为任务」自动生成结构化任务书，置顶结论作为最高优先级决定。
- **🧭 五种任务协作编排（含 🤖 智能自组队 Auto 模式）**：
  - **🤖 智能自组队（Auto · 复杂度自评 + 自动串并联）**：只需填标题与目标（无需手选模式或成员），首席调度官自动感知项目目录结构与各 AI 工具能力/人设，将任务自评为 **L1 轻量单兵直出**、**L2 串行流水线**、**L3 串并联混合 DAG + 组长验收**（一步同时输出并行与汇聚计划）或 **L4 多路隔离并行比稿 PK**（动态创建多分支 Worktree），并支持调度官故障自动切换与非标准输出确定性兜底。
  - **Leader 模式（支持并行 DAG 与自动打回返工）**：指定一位组长拆解子任务（无依赖子任务自动并行启动）、居中答疑、逐项验收；验收不通过时自动发回执行 AI 返工（默认自动返工 4 次，可在设置页调整上限，超上限支持一键继续重做或换其他 AI 接手），全部过关后汇总最终验收报告；同一开发任务内自动复用 CLI 会话上下文（`--resume`）。
  - **⚔️ 同题竞技场（Arena PK）**：选多位 AI（默认 2–6 位，最高可调至 16 位）在各自独立的 Git Worktree 沙盒里并行同题实现，跑完自动门禁后由裁判横向打分推荐，你点一下即可将胜出方案 Squash 合并回主项目。
  - **流水线 / 自由接力（HANDOFF）**：按既定顺序流转或由 AI 按需点名移交下一位。
- **✋ 运行中随时「打断并纠偏」**：看到实时流发现 AI 跑偏时，无需取消整单重来——一键中断当前子进程（可选还原该步未提交文件改动），输入新指令即可原地重跑当前步，保留前置全部进度。
- **🚀 交付落地台（Execution Launchpad）**：
  - 任务全部交付完成后自动呈现闭环落地节点：支持把前序纯文本方案/PRD 自动导出归档至 `<工作区>/docs/上游交付/*.md`，一键挂载本地目录 + Git Worktree 开启二阶段编码实装（自动补齐编码 CLI 成员），或打包交付物新建独立实装单，以及一键将沙盒改动 Squash 合并回主项目。
- **🔀 Git Worktree 隔离沙盒 + 按需文件继承 + 行级 Diff 审阅 + 门禁自愈**：
  - **默认不带入本地敏感文件的环境继承**：新建 Worktree 自动零拷贝软链主目录 `node_modules` / `.venv` / `venv` / `vendor` / `.pnpm-store`；**默认不复制 `.env*` 或 `.worktreeinclude` 命中的未跟踪本地文件**。确实需要本地配置文件时，由用户按单次任务明确选择具体相对路径（界面只展示路径、不展示内容；后端严格重验路径，拒绝符号链接、越界路径与未选文件，以 `0600` 权限复制并写入本地 Git 排除表与在线预览黑名单；`.worktreeinclude` 仅作候选提示，不能绕过人工勾选）。已存在的历史任务与 Worktree 不做自动删除或静默迁移。
  - **网页内代码审阅**：彩色 Unified Diff 视图、**点击任意代码行直接添加修改批注**打回返工、快照回滚、一键合并主分支或直接创建 GitHub PR；支持粘贴 GitHub Issue / PR 链接一键导入为任务。
  - **确定性门禁与自动自愈**：配置验收命令（如 `pytest -q` / `npm test`）后，平台每步自动实跑检验；若未通过，自动将报错堆栈发回给执行 AI 原地修复重跑（最多自愈 2 次），全绿后再交卷。
- **🎛 通用订阅子模型自由切换（支持本机自动发现 + 任务级单次指定）**：
  - 同一个订阅账号下往往包含多个不同档位的模型——平台会**自动探测你本机已登录订阅的可用模型列表**（如 Codex 自动读取本地模型缓存识别 `sol` / `astra` / `o3` 等、Antigravity 自动调用 `agy models` 拉取全量模型、OpenCode 自动拉取 `opencode models`、API / OpenRouter / Ollama 一键拉取远端 `/models`）。
  - 支持在「设置 → AI 成员」设定日常**默认子模型**，也支持在每次「新建任务 / 发起群聊」时直接下拉或手填**单次子模型覆盖**（手填的新模型会自动记忆到下拉列表）；自定义命令行支持 `{model}` 占位符，未指定时自动省略，适配任意第三方 CLI 订阅。
- **🎭 岗位角色卡 + 🧠 项目长期记忆 + ⏰ 定时自动任务 + 📂 交付物在线预览**：
  - 给不同 AI 设定持久岗位人设（毒舌架构师、极简老兵、产品经理等）；为项目沉淀跨任务长期记忆（支持一键从已完成任务自动提炼踩坑经验，不污染项目 Git）。
  - 内置持久化定时调度器（支持每天、工作日、每周、或固定分钟间隔自动创建运行任务）。
  - 网页内直接预览交付目录中的 **Markdown 文档、多文件关联 HTML/CSS/JS 网页原型、CSV/TSV 表格、图片与源码**；支持 **「🎯 视觉点选改 UI（Design Mode）」** 直接框选预览网页中的任意 DOM 元素抓取选择器、尺寸与计算样式一键发给 AI 微调；支持跨任务全文检索、对话一键归档收纳与 `⌘Enter` 快捷发送。
- **📱 手机 / Tailscale 远程只读与止损伴侣 + 多端通知**：顶部栏内置 **`📱 手机伴侣`** 一次性短期配对（默认优先精确绑定 **Tailscale `100.x` WireGuard 加密网卡**，无可用 Tailscale 时默认拒绝启动，绝不静默回退到 `0.0.0.0` 或明文局域网；手动指定局域网 Wi-Fi IP 时明确提示明文 HTTP 风险）。远程端采用**默认拒绝最小权限边界**：仅开放实时流监看、只读 Diff / 交付预览与导出、取消任务 / 结束讨论、归档与置顶、单设备登出；所有新建、发言、步骤拍板、命令运行与 Git 写入严格限定于本机 `127.0.0.1`。同时支持飞书 / 企业微信 / 钉钉 / Slack / Discord / Bark Webhook 推送。
- **零依赖 · 稳定优先**：纯 Python 3.11+ 标准库 + 单文件原生前端，无需 `pip install` 或 `npm build`；SQLite WAL 持久化，崩溃/重启自动恢复中断任务。

## 支持的 AI

两种接入方式，可以混用：

| 方式 | 适合 | 怎么接 |
|---|---|---|
| **API** | 按量付费 Key、订阅套餐（Coding Plan）Key、本地模型 | 设置页填地址 + Key，支持 **OpenAI 兼容**和 **Anthropic 兼容**两种协议 |
| **命令行** | Claude Pro/Max、ChatGPT、Kimi 会员、Copilot 等**订阅账号** | 在终端装好官方 CLI 并登录，平台以非交互模式调用，不经手你的账号密码 |

设置页里预置的服务商：

| 分类 | 服务商 |
|---|---|
| 国际 · 按量付费 API | OpenAI（GPT）、Anthropic（Claude API）、Google Gemini API、xAI（Grok）、Mistral、Groq（极速推理）、Perplexity（联网搜索）、Together AI、Fireworks AI、OpenRouter（一个 Key 用几百个模型） |
| 国内 · 按量付费 API | DeepSeek、Kimi（月之暗面开放平台）、通义千问（阿里云百炼）、智谱 GLM（开放平台）、小米大模型（Xiaomi MiMo API）、MiniMax（按量 API）、豆包（火山方舟）、腾讯混元、百度千帆（文心）、硅基流动（聚合国产开源模型）、阶跃星辰 |
| 订阅套餐 · 用套餐专属 Key | 智谱 GLM Coding Plan、Kimi Code 会员、小米 MiMo Token Plan（订阅）、阿里云百炼 Coding Plan、火山方舟 Coding Plan、MiniMax Token Plan（订阅） |
| 订阅账号 · 官方命令行（登录即用） | Claude Code（Claude Pro / Max）（内置）、Codex（ChatGPT Plus / Pro）（内置）、Antigravity CLI（Google，取代了 Gemini CLI）（内置）、Cursor CLI（Cursor 订阅）、GitHub Copilot CLI（Copilot 订阅）、OpenCode（可接各家账号）、Qwen Code（通义千问）、Kimi Code CLI（Kimi 会员）、Factory Droid、Grok Build CLI（xAI 订阅）、Aider（均支持任务内切换子模型） |
| 本机模型 · 不用 Key | Ollama、LM Studio |
| 其他 · 自己填 | 任何 OpenAI / Anthropic 兼容接口（中转站、公司内网网关等），任何支持非交互模式的命令行工具 |

> [!WARNING]
> **关于订阅套餐**：智谱、Kimi、阿里云百炼、火山方舟等 Coding Plan 的条款通常写明「仅限在编程工具中使用」。接入本平台属于套餐外用法，可能被限流或暂停权益，请自行判断。按量付费的 API Key 没有这个限制。

## 快速开始

只要有 Python 3.11+ 就能跑，**不需要 `pip install` 任何东西**。

```sh
git clone https://github.com/xiaodingdang-zf/agent-team-hub.git
cd agent-team-hub
python3 hub.py
```

浏览器打开 <http://127.0.0.1:8787>，然后：

1. 点右上角 **设置**，填上你的名字（AI 会这样称呼你）和开发目录。
2. 在 **添加 AI** 里选一个服务商 → 填 API Key（或按提示在终端装好并登录 CLI）→ **保存这个 AI**。
3. 在 **AI 成员** 列表里点它的 **测试连接**，显示「连接正常」就能用了。
4. 切到 **群聊**，选几个 AI，发一个话题试试。

## 部署

### 环境要求

| 项目 | 要求 |
|---|---|
| 系统 | macOS（主要测试平台）或 Linux；Windows 未测试 |
| Python | 3.11 或更新（`python3 --version` 查看） |
| git | 开发模式需要，用来做每一步的快照 |
| 网络 | 能访问你要用的 AI 服务商；本地模型（Ollama / LM Studio）不需要外网 |

### 方式一：前台运行（试用 / 任何系统）

```sh
python3 hub.py                 # 默认仅本机访问 http://127.0.0.1:8787
python3 hub.py --port 9000     # 自定义端口
python3 hub.py --remote        # 开启远程鉴权模式（终端会打印带一次性强随机 Token 的访问链接，适合配合 Tailscale 用手机访问）
```

按 `Ctrl+C` 停止。

### 方式二：macOS 后台常驻（推荐日常使用）

用系统自带的 launchd 托管：开机自动启动、崩溃自动重启。

```sh
./scripts/start.sh       # 安装并启动
./scripts/restart.sh     # 更新代码后重启
./scripts/stop.sh        # 停止（不删除任何数据）
```

- `start.sh` 会自动创建 `.venv`，并**记下你当前终端的 PATH**。后台服务要靠这个 PATH 找到 `claude`、`codex`、`agy` 等命令，所以请在能正常运行这些命令的终端里执行它。
- 以后装了新的 CLI、或者 PATH 变了：先 `./scripts/stop.sh`，删掉 `~/Library/LaunchAgents/com.agent-team-hub.plist`，再 `./scripts/start.sh`。
- 可选环境变量：`AGENT_HUB_PORT`（端口，默认 8787）、`AGENT_HUB_LABEL`（服务名，默认 `com.agent-team-hub`）。
- 查看运行状态：`launchctl print gui/$(id -u)/com.agent-team-hub`

### 方式三：Linux 后台常驻（systemd 用户服务）

新建 `~/.config/systemd/user/agent-team-hub.service`，路径换成你自己的：

```ini
[Unit]
Description=Agent Team Hub

[Service]
WorkingDirectory=/home/you/agent-team-hub
ExecStart=/usr/bin/python3 /home/you/agent-team-hub/hub.py --port 8787
Environment=PATH=/home/you/.local/bin:/usr/local/bin:/usr/bin:/bin
Restart=always

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now agent-team-hub
journalctl --user -u agent-team-hub -f      # 看日志
```

`Environment=PATH=` 里要包含你装 CLI 的目录，否则后台找不到它们。

### 更新

```sh
git pull
./scripts/restart.sh                          # macOS
systemctl --user restart agent-team-hub       # Linux
```

数据库结构会自动升级，不需要手动迁移。

### 卸载

```sh
./scripts/stop.sh && rm ~/Library/LaunchAgents/com.agent-team-hub.plist   # macOS
rm -rf ~/.config/agent-team-hub          # 删除设置和所有 API Key（可选）
```

然后删掉项目文件夹即可（里面的 `hub.sqlite3`、`runs/` 是你的聊天和任务记录，需要的话先备份）。

## 配置

### 内置成员

| 成员 | 对应工具 | 准备工作 |
|---|---|---|
| `claude` | Claude Code | `npm install -g @anthropic-ai/claude-code`，运行 `claude` 登录 |
| `codex` | OpenAI Codex CLI | `npm install -g @openai/codex`，`codex login` |
| `gemini`（显示为 Antigravity） | Google Antigravity CLI `agy`（已取代 Gemini CLI） | 按官网安装，运行 `agy` 登录 |
| `minimax` | MiniMax 订阅（Anthropic 兼容接口） | 见下方 |

没装的内置成员会显示「不可用」，不影响其他成员。平台会自动在 PATH、`~/.local/bin`、`/opt/homebrew/bin`、nvm 目录里找这些命令。

内置 `minimax` 读取 `~/.config/agent-team-hub/minimax.env`，文件权限必须是 600：

```sh
mkdir -p ~/.config/agent-team-hub
echo 'MINIMAX_API_KEY=你的套餐Key' > ~/.config/agent-team-hub/minimax.env
chmod 600 ~/.config/agent-team-hub/minimax.env
```

不想手写文件的话，直接在设置里添加「MiniMax Token Plan」或「MiniMax 按量 API」更简单。

### 添加其他 AI

全部在网页的 **设置 → 添加 AI** 里完成：

- **API 类**：选服务商 → 填 Key → 点「获取模型列表」挑模型 → 如果模型支持识图，勾上「能看图」→ 保存。保存后在任务和群聊中依然可以随时切换同一网关下的其他子模型（如 OpenRouter 或 Ollama 里的不同模型）。
- **命令行类**：先按面板上的提示在终端安装并登录 → 选服务商（支持 Claude Code、Codex、Antigravity、Cursor CLI、GitHub Copilot CLI、OpenCode、Qwen Code、Kimi CLI、Factory Droid、Grok CLI、Aider 等，命令模板会自动填好 `{model}` 与 `{prompt}`）→ 保存。
- **列表里没有的**：选「其他 OpenAI 兼容接口」「其他 Anthropic 兼容接口」或「其他命令行工具」手动填写。命令模板里用 `{prompt}` 标出提示词位置，可选加 `-m {model}` 或 `--model {model}` 支持任务内切换子模型（未指定模型时平台会自动去掉该参数）。
- **同一订阅多模型同场 PK / 讨论**：日常切模型直接在新建任务里下拉选即可；如果想让同一订阅的两个子模型（例如 `Codex Sol` 与 `Codex Astra`）在同一场群聊辩论或竞技场同题比稿，可在「添加 AI」里选该订阅并用不同编号保存一个固定模型的分身。

保存后记得点 **测试连接**。

### 文件放在哪

| 内容 | 位置 | 会进 git 吗 |
|---|---|---|
| 设置、岗位角色卡、自定义 AI 列表 | `~/.config/agent-team-hub/settings.json` | 不会 |
| API Key / Webhook 地址 | `~/.config/agent-team-hub/<编号>.env`、`webhook.env`（权限 600） | 不会 |
| 任务、群聊、消息、定时任务 | 项目目录下的 `hub.sqlite3` | 不会（已 gitignore） |
| Git Worktree 隔离沙盒 / 项目长期记忆 | `worktrees/`、`memories/` | 不会（已 gitignore） |
| 每次 AI 输出、上传的附件 | `runs/<任务ID>/` | 不会 |
| 运行日志 | `logs/hub.log`（单个最大 2 MB，保留 3 份） | 不会 |

### 环境变量

| 变量 | 作用 | 默认 |
|---|---|---|
| `AGENT_HUB_CONFIG` | 设置和 Key 的存放目录 | `~/.config/agent-team-hub` |
| `AGENT_HUB_OWNER` | 首次启动时你的称呼（之后以设置页为准） | `用户` |
| `AGENT_HUB_DEV_ROOT` | 首次启动时的开发目录（之后以设置页为准） | `~/AgentProjects` |
| `AGENT_HUB_PORT` / `AGENT_HUB_LABEL` | 仅 `scripts/*.sh` 使用 | `8787` / `com.agent-team-hub` |

## 使用指南

### 群聊会商

左侧「发起群聊」：可直接点场景模板（选题脑暴 / 正反辩论 / 上线会审）或写话题 → 选首段轮数 → **按点击顺序**选参与者 → 开始（支持 `⌘Enter` 提交）。

- **单独点名追问**：直接在回复文字的任意位置输入 **`@成员名`**（输入 `@` 会自动弹出本场成员补全，支持在句中 `@` 一位或同时 `@` 多位 AI），本轮就**只有被 `@` 到的 AI 回答**，避免全员刷屏。
- **标定共识结论**：对拍板认可的发言点 **`📌 标为结论`**，结论会置顶汇总；点右上角 **「转为任务」** 自动生成任务书时，标定结论作为最高优先级决定写入。
- **运行中纠偏 & 归档收纳**：发言跑偏可随时点 **`✋ 打断纠偏`**；聊完的旧讨论可点 **`🗄️ 归档`** 收纳隐藏，随时在左侧「🗄️ 已归档」找回。

### 任务编排

「新建任务」支持一键粘贴 **GitHub Issue / PR 链接**（或 `owner/repo#12`）导入，可选五种执行模式：

- **🤖 智能自组队（Auto · 默认推荐）**：连 AI 都不用手动挑（也可圈定候选池范围）——平台自动选出首席调度架构师，结合目标与项目结构自评复杂度等级并动态组装模型结构：**L1 单兵直出**（省去多余拆解）、**L2 串行流水线接力**、**L3 串并联混合 DAG + 组长验收**，或 **L4 多路 Worktree 隔离并行比稿**。
- **Leader 模式**：手动指定组长负责拆分子任务（支持无依赖子任务**并行推进**）、解答成员疑问、逐个验收。若子任务被打回，平台会自动将打回意见发给执行该步的 AI 返工重做（可在设置页调整自动返工次数上限；连续返工仍未过关时，可一键继续重做或改派团队其他 AI 接手），最后输出总验收报告。
- **⚔️ 竞技场 PK（Arena）**：选多位 AI（默认上限 6 位，设置页最高可调至 16 位；任务模式最高可调至 20 位）同题独立实现（开发模式下各自拥有独立 Git Worktree 分支），完成后结合门禁结果由裁判横向对比推荐，你点一下即可采纳合并最优方案。
- **流水线 / 接力 HANDOFF**：按点击顺序依次接力，或由 AI 在末尾写 `HANDOFF: 编号: 说明` 动态移交（上限 8 跳）。
- **清晰的目标与多轮交付阅读视图**：右侧详情顶部常驻结构化「🎯 任务目标」卡片，支持右上角 **`⤢ 宽屏阅读`**；交付流内置 **`全部回合 / ✨ 核心交付 / 按子任务筛选 / ⬇️ 最新交付`** 导航栏，每步 AI 产出以吸顶标题卡片完整展示（自动标注修订版次与验收结论，自动折叠已被新版替代的旧草稿）。
- **高频效率动作**：支持运行中 **`✋ 打断纠偏`**、右上角 **`🔁 复用配置`** 快速再来一单、点 **`⏰ 存为定时`** 设为每日/每周/固定间隔自动运行，以及跨历史会话全文搜索。

### 开发模式与沙盒审阅

在任务表单里选择项目目录（位于设置里的「开发目录」下），即进入工程开发模式：

- **Git Worktree 隔离沙盒与按需本地文件继承**：默认推荐勾选，AI 在独立分支读写代码、运行测试（单步最长 30 分钟），不改动主目录当前工作树；依赖目录自动软链，`.env*` 与 `.worktreeinclude` 本地文件默认不复制，仅在创建任务时按需勾选具体相对路径才会复制进沙盒。同任务多步自动续接 Claude Code / Codex 会话上下文。
- **确定性门禁与报错自愈**：填写自动验收命令（如 `pytest -q`、`python3 -m unittest`、`npm test`）后，每步结束平台自动实跑；若报错，自动将堆栈打回给该 AI 原地修复重跑（最多自愈 2 次）。
- **代码 Diff 审阅与交付物预览**：
  - 点 **`🔀 代码变更 / Diff`**：查看彩色改动统计、点击任意代码行下修改批注打回返工、回滚任意快照、一键 Squash 合并回主项目或创建 GitHub PR。
  - 点 **`📂 交付文件`**：在线直接渲染预览 Markdown 文档、沙盒交互式 HTML 原型、CSV/TSV 表格、图片与源码。
  - 点 **`🧠 项目记忆`**：沉淀跨任务长期生效的项目红线与踩坑经验（支持一键 **`✨ 从当前任务提炼经验`**，存储在平台本地不脏项目 Git）。

### 外部程序投递（可选）

其他程序或 AI 可以往 `inbox/` 写 JSON 来建任务或发消息（先写临时文件，再原子重命名成 `*.json`，避免读到半个文件）：

```json
{"type": "task", "title": "整理资料", "goal": "把下面的材料整理成表格……", "agents": ["claude", "codex"], "mode": "pipeline"}
```

```json
{"type": "message", "task_id": "任务ID", "to": "codex", "content": "继续检查格式"}
```

处理成功的文件移到 `inbox/processed/`，格式错误的移到 `inbox/rejected/`。

## 安全设计

- **默认只监听本机 & 远程单网卡精确绑定**：主控管理服务始终严格绑定 `127.0.0.1` 并校验 `Host`、`Origin` 与 `Sec-Fetch-Site`。开启远程伴侣（网页弹窗或 CLI `--remote`）时，禁止绑定 `0.0.0.0` 通配地址——**默认优先精确绑定 Tailscale `100.x` 网卡 IP，未检测到可用 Tailscale 地址时直接报错拒绝启动，绝不自动回退开放普通局域网**。
- **区分传输层边界（令牌/会话鉴权 ≠ 传输加密）**：Tailscale 连接依托节点间 WireGuard 加密隧道传输；若在受信任家庭/私有网络手动指定局域网 Wi-Fi IP 开启监听，底层为**无 TLS 的明文 HTTP**——短期一次性配对码与 `HttpOnly; SameSite=Strict` 随机设备会话摘要（服务端 `0600` 仅存 SHA-256 摘要，URL 查询参数禁止用于任何 API 鉴权且日志全量脱敏）只能消除长期链接与日志留痕，**不能防止不可信 Wi-Fi 上的旁路窃听或会话 Cookie 嗅探劫持**，请勿在公共或访客网络开启局域网模式。
- **远程伴侣最小权限与交付物沙盒隔离**：远程端（Cookie 会话与显式 CLI Bearer 脚本共享同一权限边界）默认拒绝一切可能直接或间接触发本机 Agent 工具、Shell 命令或 Git 写入的接口，仅开放实时监看、只读 Diff/交付查看与导出、取消/结束、归档/置顶与会话登出；任务产出的 `/site/` 预览页、SVG 与附件统一施加无 `allow-same-origin` 的 `Content-Security-Policy: sandbox` 与 `connect-src 'none'` 隔离，阻断不可信交付物脚本调用同源管理接口。
- **Key 不离开配置目录**：Key 存在 `~/.config/agent-team-hub/`（权限 600），网页和 HTTP 接口永远不返回 Key。调用 API 的是独立子进程，Key 不会出现在命令行参数里，错误信息中出现 Key 会被抹掉。
- **只用官方入口**：只调用官方 API 或官方 CLI 的非交互模式；不操作 GUI、不开 tmux 或伪终端、不替你登录。子进程的标准输入是关闭的，遇到登录或确认提示会直接判定为「需要登录」并暂停，不会卡住。
- **有界执行**：每次调用都有超时，超时后连同所有子进程一起结束；输出上限 4 MB。
- **注意命令行 AI 的权限**：Kimi CLI、OpenCode 在非交互模式下会自动批准自己的工具调用，也就是会在任务目录里读写文件、执行命令。设置页选它们时会有提示。
- **Worktree 分支隔离 ≠ 操作系统文件系统权限隔离**：Git Worktree 的作用是隔离代码分支改动，并避免在新建任务时默认将 `.env*` 或 `.worktreeinclude` 本地私有文件复制到任务工作区（同时防止误进 Git 提交、Diff、导出和在线预览接口）。但命令行 AI 子进程仍以当前登录用户的操作系统身份运行，**这项机制本身不能阻止具备文件/Shell 工具能力的 AI 子进程读取同一系统账号有权访问的其他本机路径**（包括原项目目录或其他用户目录）。若涉及高敏感凭据，请结合操作系统账号隔离、容器或专用沙盒环境使用。

## 常见问题

<details>
<summary><b>内置成员一直显示「不可用」/「manual」</b></summary>

平台没找到对应的命令。在终端运行 `which claude codex agy` 确认装好了。macOS 后台模式下，PATH 是安装服务时记下的：重新执行一遍「先 stop、删除 plist、再 start」的流程即可。
</details>

<details>
<summary><b>显示「需要登录」（needs_login）</b></summary>

CLI 类：在终端运行一次对应命令完成登录，然后回到设置页点「测试连接」。API 类：Key 填错、Key 过期，或者套餐 Key 配上了普通（按量）接口地址，到设置里点「编辑」重新填写。
</details>

<details>
<summary><b>「获取模型列表」失败</b></summary>

少数服务商（例如 Perplexity）不提供模型列表接口，直接手填模型名即可。其他情况多数是 Key 或接口地址不对。
</details>

<details>
<summary><b>API 报「只返回了思考过程，没有最终回答」</b></summary>

推理模型把输出额度全用在了思考上。平台已经自动加大额度重试过一次；还是不行的话，换一个非推理模型。
</details>

<details>
<summary><b>发了图片，AI 说没看到</b></summary>

在设置里给这个 AI 勾上「能看图」，前提是所选模型本身支持识图。没勾的 AI 会被告知「本条消息有图片，你看不到」。
</details>

<details>
<summary><b>重启服务会丢任务吗？</b></summary>

不会。所有状态都在 SQLite 里；重启后，正在运行的调用会按重试次数重新排队或标记为失败。
</details>

## 项目结构

```text
hub.py              Web 服务 + SSE 事件总线 + 编排调度器 + SQLite（主程序）
adapters.py         各 AI 适配层（CLI JSONL 实时流、会话续接 --resume、API 流式监听）
git_ops.py          Git Worktree 隔离沙盒、Diff 解析、回滚、Squash 合并、PR 与自动门禁
extras.py           定时任务计算、项目长期记忆存储、交付文件安全浏览与预览
providers.py        设置页 40+ 服务商目录预设
openai_worker.py    通用 API 流式调用子进程（OpenAI / Anthropic 协议）
minimax_worker.py   内置 MiniMax 流式调用子进程
settings.py         设置、角色卡、Webhook 与 API Key（0600 权限）读写
static/index.html   前端工作台（单文件原生 HTML/CSS/JS，中英双语，无构建依赖）
scripts/            macOS launchd 常驻启停脚本
tests/              全套离线单元测试（假 AI 与本机假 API，零额度消耗）
SPEC.md             架构与稳定性设计说明
```

## 开发与测试

```sh
python3 -m unittest discover -s tests -v
```

测试不会调用真实模型，也不会读取你的 Key。欢迎提 Issue 和 PR，尤其是：新服务商的预设（改 `providers.py`）、Linux / Windows 适配、界面改进。提交前请确保测试全部通过。

## License

[MIT](LICENSE)
