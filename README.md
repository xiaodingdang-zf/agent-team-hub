<div align="center">

# Agent Team Hub

**让多个 AI 在同一个页面里开会、分工、互相验收**

一个跑在你自己电脑上的多 AI 协作平台。Claude、Codex、Gemini、DeepSeek、Kimi、通义千问、GLM、本地模型……
用你自己的 API Key 或者已登录的订阅账号，把它们拉进同一个群聊或任务里。

[功能](#功能) · [支持的 AI](#支持的-ai) · [快速开始](#快速开始) · [部署](#部署) · [配置](#配置) · [使用](#使用) · [安全](#安全设计) · [常见问题](#常见问题)

![Python](https://img.shields.io/badge/python-3.11%2B-3776AB) ![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen) ![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey) ![License](https://img.shields.io/badge/license-MIT-blue)

</div>

> *English: A local, stdlib-only web hub where many AIs (Claude, Codex, Gemini, DeepSeek, Kimi, Qwen, GLM, local models, …) discuss, split work and review each other. Bring your own API keys or your own signed-in CLI subscriptions. The UI is in Chinese.*

![群聊界面](assets/screenshots/group-chat.png)

## 功能

- **群聊讨论**：最多 4 个 AI 按顺序轮流发言，你随时插话、拍板，想聊几轮就聊几轮。聊长了会自动带上前情摘要，也可以一键「总结并续聊」。
- **任务执行**：
  - *流水线*：按顺序接力，上一个的输出交给下一个。
  - *Leader 模式*：指定一个 AI 当组长，负责拆分任务、分派、验收；需要你拍板时给出选项和推荐，你点「按推荐来」就行。
  - 群聊讨论出结论后，可以「转为任务」，自动生成任务书。
- **开发模式**：给任务指定一个项目目录，带工具的 AI（Claude Code / Codex / Antigravity）直接在里面写代码、跑测试。目录会自动初始化成 git 仓库，每一步前后都存快照，随时可回滚。
- **图片和文件**：群聊和任务里可以发图片、PDF、Word、Excel、代码等（单个文件最大 20 MB）；能看图的 AI 会真的去看，文档会转成文字给所有 AI。
- **一键接入 40+ 种 AI**：设置页选服务商就自动填好地址、协议和推荐模型，还能直接从服务商拉取当前可用的模型列表。
- **稳定优先**：所有状态存 SQLite；每次调用都有超时；服务重启后自动续上没做完的工作；AI 需要登录时会暂停并提示，不会卡死。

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
| 国内 · 按量付费 API | DeepSeek、Kimi（月之暗面开放平台）、通义千问（阿里云百炼）、智谱 GLM（开放平台）、MiniMax（按量 API）、豆包（火山方舟）、腾讯混元、百度千帆（文心）、硅基流动（聚合国产开源模型）、阶跃星辰 |
| 订阅套餐 · 用套餐专属 Key | 智谱 GLM Coding Plan、Kimi Code 会员、阿里云百炼 Coding Plan、火山方舟 Coding Plan、MiniMax Token Plan（订阅） |
| 订阅账号 · 官方命令行（登录即用） | Claude Code（Claude Pro / Max）（内置）、Codex（ChatGPT Plus / Pro）（内置）、Antigravity CLI（Google，取代了 Gemini CLI）（内置）、Qwen Code（通义千问）、Kimi Code CLI（Kimi 会员）、GitHub Copilot CLI（Copilot 订阅）、Cursor CLI（Cursor 订阅）、OpenCode（可接各家账号）、Factory Droid、Grok Build CLI（xAI 订阅） |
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
python3 hub.py                 # 默认端口 8787
python3 hub.py --port 9000     # 换端口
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

- **API 类**：选服务商 → 填 Key → 点「获取模型列表」挑模型 → 如果模型支持识图，勾上「能看图」→ 保存。
- **命令行类**：先按面板上的提示在终端安装并登录 → 选服务商（命令模板会自动填好）→ 保存。
- **列表里没有的**：选「其他 OpenAI 兼容接口」「其他 Anthropic 兼容接口」或「其他命令行工具」手动填写。命令模板里用 `{prompt}` 标出提示词放的位置，例如 `mytool --print {prompt}`。

保存后记得点 **测试连接**。

### 文件放在哪

| 内容 | 位置 | 会进 git 吗 |
|---|---|---|
| 设置、自定义 AI 列表 | `~/.config/agent-team-hub/settings.json` | 不会 |
| API Key | `~/.config/agent-team-hub/<编号>.env`（权限 600） | 不会 |
| 任务、群聊、消息 | 项目目录下的 `hub.sqlite3` | 不会（已 gitignore） |
| 每次 AI 输出、上传的附件 | `runs/<任务ID>/` | 不会 |
| 运行日志 | `logs/hub.log`（单个最大 2 MB，保留 3 份） | 不会 |

### 环境变量

| 变量 | 作用 | 默认 |
|---|---|---|
| `AGENT_HUB_CONFIG` | 设置和 Key 的存放目录 | `~/.config/agent-team-hub` |
| `AGENT_HUB_OWNER` | 首次启动时你的称呼（之后以设置页为准） | `用户` |
| `AGENT_HUB_DEV_ROOT` | 首次启动时的开发目录（之后以设置页为准） | `~/AgentProjects` |
| `AGENT_HUB_PORT` / `AGENT_HUB_LABEL` | 仅 `scripts/*.sh` 使用 | `8787` / `com.agent-team-hub` |

## 使用

### 群聊

左侧「发起群聊」：写话题 → 选首段轮数 → **按点击顺序**选参与者（发言顺序就是点选顺序）→ 开始。

- 每段讨论结束后等你回复；你的回复会开启新一轮。AI 正在发言时你发的话，会插在下一位发言之前。
- 一场讨论最多 400 条 AI 发言；聊长了点「总结并续聊」，AI 会写一份摘要，然后带着摘要开新的一场。
- 某个 AI 连续两轮失败会被移出，修好后可以拉回同一场讨论。
- 讨论出结论后，点「转为任务」生成任务书，交给 Leader 执行。

### 任务

「新建任务」里选模式：

- **流水线**：勾选顺序就是执行顺序，上一个的输出交给下一个。AI 可以在回复末尾写 `HANDOFF: 编号: 说明` 把活转给其他参与者（最多转 8 次）。
- **Leader**：选一个组长，它负责拆分子任务、派给成员、逐个验收，最后出报告。可以勾选「每步确认」，每一步都等你点头。

### 开发模式

在任务表单里填一个项目目录（必须在设置里的「开发目录」下面，不存在会自动创建），任务就进入开发模式：

- Claude Code、Codex、Antigravity 在该目录里真实读写文件、运行命令，单步最长 30 分钟。
- 其他「纯文字」AI 的回复，由平台保存成项目里的 Markdown 文件。
- 目录会自动初始化成 git 仓库，每一步前后自动提交快照。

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

- **只监听本机**：服务只绑定 `127.0.0.1`，拒绝其他来源的请求。**没有登录认证，不要把端口转发到公网或局域网。**
- **Key 不离开配置目录**：Key 存在 `~/.config/agent-team-hub/`（权限 600），网页和 HTTP 接口永远不返回 Key。调用 API 的是独立子进程，Key 不会出现在命令行参数里，错误信息中出现 Key 会被抹掉。
- **只用官方入口**：只调用官方 API 或官方 CLI 的非交互模式；不操作 GUI、不开 tmux 或伪终端、不替你登录。子进程的标准输入是关闭的，遇到登录或确认提示会直接判定为「需要登录」并暂停，不会卡住。
- **有界执行**：每次调用都有超时，超时后连同所有子进程一起结束；输出上限 4 MB。
- **注意命令行 AI 的权限**：Kimi CLI、OpenCode 在非交互模式下会自动批准自己的工具调用，也就是会在任务目录里读写文件、执行命令。设置页选它们时会有提示。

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
hub.py              Web 服务 + 调度器 + SQLite（主程序）
adapters.py         调用各 AI 的适配层（CLI / API）
providers.py        设置页的服务商目录
openai_worker.py    通用 API 调用子进程（OpenAI / Anthropic 协议）
minimax_worker.py   内置 MiniMax 调用子进程
settings.py         设置与 Key 的读写
static/index.html   前端（单文件，无构建）
scripts/            macOS launchd 启停脚本
tests/              单元测试（全部用假 AI 和本机假 API，不消耗额度）
SPEC.md             设计说明（稳定性原则）
```

## 开发与测试

```sh
python3 -m unittest discover -s tests -v
```

测试不会调用真实模型，也不会读取你的 Key。欢迎提 Issue 和 PR，尤其是：新服务商的预设（改 `providers.py`）、Linux / Windows 适配、界面改进。提交前请确保测试全部通过。

## License

[MIT](LICENSE)
