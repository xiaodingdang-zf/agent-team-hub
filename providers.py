"""Catalog of mainstream AI services, used by the settings page to fill the "add AI" form in one click.

Two ways in:
  kind "api" - an HTTP API reached with a key (pay-as-you-go key, or a subscription / Coding Plan key).
               protocol "openai" (Chat Completions) or "anthropic" (Messages).
  kind "cli" - an official command-line tool the user installed and signed in to with their own account
               (subscription). The hub only runs it non-interactively; it never signs in for the user.

Addresses were checked against each provider's documentation in Nov 2026. Model names change often, so the
"models" lists are suggestions only: the settings page can fetch the live list from the provider instead.
Nothing in this file is secret.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

GROUPS = (
    ("intl", "国际 · 按量付费 API"),
    ("cn", "国内 · 按量付费 API"),
    ("plan", "订阅套餐 · 用套餐专属 Key"),
    ("cli", "订阅账号 · 官方命令行（登录即用）"),
    ("local", "本机模型 · 不用 Key"),
    ("custom", "其他 · 自己填"),
)

PLAN_NOTE = ("订阅套餐的条款通常写明「只限在编程工具里使用」。接入本平台属于套餐外用法，"
             "可能被限流或暂停权益，是否使用请自行判断。")
CLI_TOOLS_NOTE = "这个命令行 AI 自带工具，会在任务的工作目录里读写文件、跑命令。"


def _api(pid, label, group, base_url, *, name=None, protocol="openai", auth="bearer", models=(), key_url="",
         vision=False, note="", key_prefix=""):
    return {"id": pid, "label": label, "group": group, "kind": "api", "name": name or pid, "protocol": protocol,
            "auth": auth, "base_url": base_url, "models": list(models), "key_url": key_url, "vision": vision,
            "note": note, "key_prefix": key_prefix}


def _cli(pid, label, command, *, name=None, install="", login="", vision=False, models=(), note="", builtin=None, docs="", group="cli"):
    return {"id": pid, "label": label, "group": group, "kind": "cli", "name": name or pid, "command": command,
            "models": list(models), "install": install, "login": login, "vision": vision, "note": note, "builtin": builtin, "docs": docs}


PROVIDERS = [
    # ---------------------------------------------------------------- international, pay as you go
    _api("openai", "OpenAI（GPT）", "intl", "https://api.openai.com/v1", vision=True,
         key_url="https://platform.openai.com/api-keys"),
    _api("anthropic", "Anthropic（Claude API）", "intl", "https://api.anthropic.com", name="claude-api",
         protocol="anthropic", auth="x-api-key", vision=True, key_url="https://console.anthropic.com/settings/keys",
         note="这是按量付费的 Claude API。Claude Pro / Max 订阅请用下面「订阅账号」里的 Claude Code（已内置）。"),
    _api("gemini-api", "Google Gemini API", "intl", "https://generativelanguage.googleapis.com/v1beta/openai",
         vision=True, key_url="https://aistudio.google.com/apikey"),
    _api("xai", "xAI（Grok）", "intl", "https://api.x.ai/v1", name="grok", vision=True,
         key_url="https://console.x.ai"),
    _api("mistral", "Mistral", "intl", "https://api.mistral.ai/v1", key_url="https://console.mistral.ai/api-keys"),
    _api("groq", "Groq（极速推理）", "intl", "https://api.groq.com/openai/v1", key_url="https://console.groq.com/keys"),
    _api("perplexity", "Perplexity（联网搜索）", "intl", "https://api.perplexity.ai", models=("sonar", "sonar-pro"),
         key_url="https://www.perplexity.ai/settings/api", note="Perplexity 不提供模型列表接口，模型名请手填。"),
    _api("together", "Together AI", "intl", "https://api.together.xyz/v1", key_url="https://api.together.ai/settings/api-keys"),
    _api("fireworks", "Fireworks AI", "intl", "https://api.fireworks.ai/inference/v1",
         key_url="https://fireworks.ai/account/api-keys"),
    _api("openrouter", "OpenRouter（一个 Key 用几百个模型）", "intl", "https://openrouter.ai/api/v1",
         key_url="https://openrouter.ai/keys", note="模型名形如 厂商/模型，例如 anthropic/… 、google/… ，可点「获取模型列表」。"),
    # ---------------------------------------------------------------- China, pay as you go
    _api("deepseek", "DeepSeek", "cn", "https://api.deepseek.com", models=("deepseek-chat", "deepseek-reasoner"),
         key_url="https://platform.deepseek.com/api_keys"),
    _api("kimi", "Kimi（月之暗面开放平台）", "cn", "https://api.moonshot.cn/v1",
         models=("kimi-k2-5", "kimi-latest", "moonshot-v1-auto", "moonshot-v1-128k"), vision=True,
         key_url="https://platform.moonshot.cn/console/api-keys", note="海外账号把地址换成 https://api.moonshot.ai/v1"),
    _api("qwen", "通义千问（阿里云百炼）", "cn", "https://dashscope.aliyuncs.com/compatible-mode/v1",
         models=("qwen-max", "qwen-plus", "qwen3-coder-plus", "qwq-plus", "qwen-vl-max"), vision=True,
         key_url="https://bailian.console.aliyun.com/?tab=model#/api-key",
         note="国际站把地址换成 https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    _api("glm", "智谱 GLM（开放平台）", "cn", "https://open.bigmodel.cn/api/paas/v4",
         models=("glm-5.3", "glm-5.2", "glm-4.5", "glm-4-plus", "glm-4v-plus"), vision=True,
         key_url="https://open.bigmodel.cn/usercenter/apikeys", note="国际站 Z.ai 把地址换成 https://api.z.ai/api/paas/v4"),
    _api("xiaomi-mimo", "小米大模型（Xiaomi MiMo API）", "cn", "https://api.xiaomimimo.com/v1", name="mimo",
         models=("mimo-v2.6-pro", "mimo-v2.5-pro", "mimo-v2.5-omni", "mimo-v2-flash"), vision=True,
         key_url="https://platform.xiaomimimo.com", note="支持点「获取模型列表」拉取最新 MiMo 模型；若用订阅套餐请选下方「小米 MiMo Token Plan」。"),
    _api("minimax-api", "MiniMax（按量 API）", "cn", "https://api.minimaxi.com/v1",
         models=("MiniMax-M4", "MiniMax-M3", "MiniMax-M3.1-Flash", "MiniMax-M2.7"), vision=True,
         key_url="https://platform.minimaxi.com/user-center/basic-information/interface-key",
         note="海外账号把地址换成 https://api.minimax.io/v1"),
    _api("doubao", "豆包（火山方舟）", "cn", "https://ark.cn-beijing.volces.com/api/v3", vision=True,
         key_url="https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey",
         note="模型名填方舟控制台里的模型 ID 或推理接入点 ID（ep-…）。"),
    _api("hunyuan", "腾讯混元", "cn", "https://api.hunyuan.cloud.tencent.com/v1",
         key_url="https://console.cloud.tencent.com/hunyuan/api-key"),
    _api("qianfan", "百度千帆（文心）", "cn", "https://qianfan.baidubce.com/v2",
         key_url="https://console.bce.baidu.com/iam/#/iam/apikey/list"),
    _api("siliconflow", "硅基流动（聚合国产开源模型）", "cn", "https://api.siliconflow.cn/v1",
         key_url="https://cloud.siliconflow.cn/account/ak"),
    _api("stepfun", "阶跃星辰", "cn", "https://api.stepfun.com/v1", key_url="https://platform.stepfun.com/interface-key"),
    # ---------------------------------------------------------------- subscription plans (plan-only key)
    _api("glm-plan", "智谱 GLM Coding Plan", "plan", "https://open.bigmodel.cn/api/coding/paas/v4", name="glm-plan",
         models=("glm-5.3", "glm-5.2", "glm-4.5", "glm-4-plus"), key_url="https://open.bigmodel.cn/usercenter/apikeys",
         note=PLAN_NOTE + " 国际站 Z.ai：https://api.z.ai/api/coding/paas/v4"),
    _api("kimi-plan", "Kimi Code 会员", "plan", "https://api.kimi.com/coding/v1", name="kimi-plan",
         models=("kimi-for-coding", "kimi-for-coding-highspeed", "kimi-k2-5"), key_url="https://www.kimi.com/code/console",
         note=PLAN_NOTE + " 海外：https://api.kimi.ai/coding/v1"),
    _api("mimo-plan", "小米 MiMo Token Plan（订阅）", "plan", "https://token-plan-cn.xiaomimimo.com/v1", name="mimo-plan",
         models=("mimo-v2.6-pro", "mimo-v2.5-pro", "mimo-v2-flash"), key_prefix="tp-", vision=True,
         key_url="https://platform.xiaomimimo.com", note=PLAN_NOTE + " 订阅专属 Key 通常以 tp- 开头。"),
    _api("bailian-plan", "阿里云百炼 Coding Plan", "plan", "https://coding.dashscope.aliyuncs.com/v1",
         name="bailian-plan", models=("qwen3.7-plus", "qwen3-coder-plus", "qwen-max", "qwq-plus"), key_prefix="sk-sp-",
         key_url="https://bailian.console.aliyun.com/", note=PLAN_NOTE + " Key 以 sk-sp- 开头，不能和百炼按量 Key 混用。"),
    _api("ark-plan", "火山方舟 Coding Plan", "plan", "https://ark.cn-beijing.volces.com/api/coding/v3", name="ark-plan",
         models=("ark-code-latest", "doubao-seed-2.0-code", "deepseek-v3", "deepseek-r1"), key_url="https://console.volcengine.com/ark",
         note=PLAN_NOTE + " 地址必须带 /api/coding，用普通 /api/v3 会按量扣费。"),
    _api("minimax-plan", "MiniMax Token Plan（订阅）", "plan", "https://api.minimaxi.com/anthropic",
         name="minimax-plan", protocol="anthropic", auth="bearer",
         models=("MiniMax-M4", "MiniMax-M3", "MiniMax-M3.1-Flash", "MiniMax-M3.1-Flash-Preview", "MiniMax-M2.7"), vision=True,
         key_url="https://platform.minimaxi.com/user-center/payment/token-plan",
         note="内置的 minimax 成员已经走这个套餐；想再加一个 MiniMax 成员时用这项。海外：https://api.minimax.io/anthropic"),
    # ---------------------------------------------------------------- subscription accounts via official CLI
    _cli("claude-code", "Claude Code（Claude Pro / Max）", "claude --model {model} -p {prompt}", builtin="claude",
         models=("opus", "sonnet", "haiku", "opusplan", "claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5"),
         install="npm install -g @anthropic-ai/claude-code", login="claude  （进去后按提示登录）"),
    _cli("codex", "Codex（ChatGPT Plus / Pro）", "codex exec -m {model} {prompt}", builtin="codex",
         install="npm install -g @openai/codex", login="codex login"),
    _cli("antigravity", "Antigravity CLI（Google，取代了 Gemini CLI）", "agy --model {model} --print {prompt}", builtin="gemini",
         install="按 Google Antigravity 官网说明安装", login="agy  （进去后按提示登录 Google 账号）"),
    _cli("qwen-code", "Qwen Code（通义千问）", "qwen --model {model} -p {prompt} --output-format text", name="qwen-code",
         models=("qwen3-coder-plus", "qwen-max", "qwen-plus"),
         install="npm install -g @qwen-code/qwen-code", login="qwen  （进去后选登录方式）",
         note="默认审批模式下，需要批准的工具调用会直接失败，所以它只会回答文字。",
         docs="https://qwenlm.github.io/qwen-code-docs/zh/users/features/headless/"),
    _cli("kimi-cli", "Kimi Code CLI（Kimi 会员）", "kimi --model {model} --quiet -p {prompt}", name="kimi-cli",
         models=("kimi-for-coding", "kimi-k2-5", "kimi-latest"),
         install="curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash", login="kimi login",
         note=CLI_TOOLS_NOTE + " 非交互模式会自动批准工具调用。", docs="https://www.kimi.com/code/docs/"),
    _cli("copilot", "GitHub Copilot CLI（Copilot 订阅）", "copilot --model {model} -p {prompt} -s --no-ask-user", name="copilot",
         models=("claude-sonnet-4.5", "claude-opus-4.5", "gpt-5", "o3", "gemini-2.5-pro"),
         install="npm install -g @github/copilot", login="copilot  （进去后输入 /login）",
         note="支持在任务里自由切换 Copilot 订阅包含的 Claude / GPT / Gemini 模型。没给 --allow-all-tools，只回答文字。",
         docs="https://docs.github.com/en/copilot/how-tos/copilot-cli/automate-copilot-cli/run-cli-programmatically"),
    _cli("cursor", "Cursor CLI（Cursor 订阅）", "cursor-agent --model {model} -p --output-format text {prompt}", name="cursor",
         models=("claude-4.5-sonnet", "claude-4.5-opus", "gpt-5", "gemini-2.5-pro", "grok-4"),
         install="curl https://cursor.com/install -fsS | bash", login="cursor-agent login",
         note="支持在任务里切换 Cursor 订阅下的各家模型。不加 --force 时只提建议、不改文件。",
         docs="https://cursor.com/docs/cli/headless"),
    _cli("opencode", "OpenCode（可接各家账号）", "opencode run -m {model} {prompt}", name="opencode",
         install="curl -fsSL https://opencode.ai/install | bash", login="opencode auth login",
         note=CLI_TOOLS_NOTE + " 支持点「刷新模型」自动读取 opencode models 列表；非交互模式会自动批准所有权限。", docs="https://opencode.ai/docs/cli"),
    _cli("droid", "Factory Droid", "droid exec -m {model} {prompt}", name="droid",
         models=("claude-sonnet-4-5", "gpt-5", "o3"),
         install="curl -fsSL https://app.factory.ai/cli | sh", login="droid  （进去后登录）",
         note="默认只读模式，不改文件。", docs="https://docs.factory.ai/cli/droid-exec/overview"),
    _cli("grok-cli", "Grok Build CLI（xAI 订阅）", "grok -m {model} -p {prompt}", name="grok-cli",
         models=("grok-4", "grok-code-fast-1", "grok-3"),
         install="按 xAI 官网说明安装", login="grok  （进去后登录）", note=CLI_TOOLS_NOTE),
    _cli("aider", "Aider（通用编程 CLI）", "aider --model {model} --yes-always --no-git --message {prompt}", name="aider",
         install="python3 -m pip install aider-install && aider-install", login="按需配置对应模型环境",
         note=CLI_TOOLS_NOTE + " 支持通过 {model} 在任务中切换任意 Aider 支持的模型。"),
    # ---------------------------------------------------------------- local
    _api("ollama", "Ollama", "local", "http://localhost:11434/v1", key_url="https://ollama.com/download",
         note="先在本机装好 Ollama 并 ollama pull 一个模型，再点「获取模型列表」。"),
    _api("lmstudio", "LM Studio", "local", "http://localhost:1234/v1", key_url="https://lmstudio.ai",
         note="在 LM Studio 里打开「Local Server」，再点「获取模型列表」。"),
    # ---------------------------------------------------------------- anything else
    _api("custom-openai", "其他 OpenAI 兼容接口", "custom", "", name="", note="中转站、公司内网网关、Azure 以外的兼容服务都可以。"),
    _api("custom-anthropic", "其他 Anthropic 兼容接口", "custom", "", name="", protocol="anthropic",
         note="填到 /v1/messages 之前那一段地址。鉴权默认用 Bearer，Anthropic 官方是 x-api-key。"),
    _cli("custom-cli", "其他命令行工具", "", name="", group="custom", note="{prompt} 放提示词，可选加 -m {model} 或 --model {model} 支持在任务中切模型（未指定模型时自动省略该参数）。"),
]


CATALOG_URL = "https://models.dev/api.json"
CATALOG_TTL_SECONDS = 86400
CATALOG_MAX_BYTES = 8 * 1024 * 1024
_CATALOG_MODEL_RE = re.compile(r"^[\w.:/@+-]{1,120}$")
_CATALOG_LOCK = threading.Lock()
_CATALOG_MEMORY: dict[str, list[dict[str, str]]] = {}
_CATALOG_FETCHED_AT: float = 0.0
_CATALOG_CACHE_PATH: Path | None = None

CATALOG_PROVIDER_MAP: dict[str, tuple[str, ...]] = {
    "minimax": ("minimax-cn-coding-plan", "minimax-coding-plan", "minimax-cn", "minimax"),
    "minimax-plan": ("minimax-cn-coding-plan", "minimax-coding-plan", "minimax-cn", "minimax"),
    "minimax-api": ("minimax-cn", "minimax"),
    "claude": ("anthropic",),
    "anthropic": ("anthropic",),
    "claude-api": ("anthropic",),
    "openai": ("openai",),
    "codex": ("openai",),
    "gemini": ("google",),
    "gemini-api": ("google",),
    "deepseek": ("deepseek",),
    "glm": ("zhipuai",),
    "glm-plan": ("zhipuai-coding-plan", "zhipuai"),
    "kimi": ("moonshotai-cn", "moonshotai"),
    "kimi-plan": ("kimi-code-plan-cn", "kimi-code-plan-global", "moonshotai-cn"),
    "qwen": ("alibaba-cn", "alibaba"),
    "bailian-plan": ("alibaba-coding-plan-cn", "alibaba-coding-plan", "alibaba-cn"),
    "xiaomi-mimo": ("xiaomi",),
    "mimo": ("xiaomi",),
    "mimo-plan": ("xiaomi-token-plan-cn", "xiaomi"),
    "doubao": ("volcengine",),
    "ark-plan": ("volcengine-coding-plan", "volcengine"),
    "xai": ("xai",),
    "grok": ("xai",),
    "grok-cli": ("xai",),
    "mistral": ("mistral",),
    "groq": ("groq",),
    "perplexity": ("perplexity",),
    "siliconflow": ("siliconflow-cn", "siliconflow"),
    "stepfun": ("stepfun", "stepfun-ai"),
    "hunyuan": ("tencent-token-plan", "tencent-coding-plan"),
}

_CATALOG_HOST_HINTS: tuple[tuple[str, str], ...] = (
    ("minimaxi.com", "minimax"),
    ("minimax.io", "minimax"),
    ("minimax.cn", "minimax"),
    ("anthropic.com", "anthropic"),
    ("openai.com", "openai"),
    ("generativelanguage.googleapis.com", "gemini-api"),
    ("deepseek.com", "deepseek"),
    ("bigmodel.cn", "glm"),
    ("z.ai", "glm"),
    ("moonshot.cn", "kimi"),
    ("kimi.com", "kimi-plan"),
    ("kimi.ai", "kimi-plan"),
    ("dashscope.aliyuncs.com", "qwen"),
    ("xiaomimimo.com", "xiaomi-mimo"),
    ("volces.com", "doubao"),
    ("x.ai", "xai"),
    ("mistral.ai", "mistral"),
    ("groq.com", "groq"),
    ("perplexity.ai", "perplexity"),
    ("siliconflow.cn", "siliconflow"),
    ("stepfun.com", "stepfun"),
)


def parse_models_dev_catalog(raw_data: object) -> dict[str, list[dict[str, str]]]:
    """Parse models.dev/api.json into {provider_key: [{id, label}, ...]} sorted newest-first."""
    if not isinstance(raw_data, dict):
        return {}
    parsed: dict[str, list[dict[str, str]]] = {}
    for pkey, pobj in raw_data.items():
        if not isinstance(pkey, str) or not isinstance(pobj, dict):
            continue
        models_obj = pobj.get("models")
        if not isinstance(models_obj, dict):
            continue
        active: list[tuple[str, str, str]] = []
        deprecated: list[tuple[str, str, str]] = []
        for mk, mv in models_obj.items():
            if not isinstance(mv, dict):
                continue
            mid = str(mv.get("id") or mk or "").strip()
            if not mid or mid.startswith("-") or not _CATALOG_MODEL_RE.fullmatch(mid):
                continue
            label = str(mv.get("name") or mid).strip() or mid
            if len(label) > 80:
                label = mid
            rdate = str(mv.get("release_date") or "").strip()
            status = str(mv.get("status") or "").strip().lower()
            entry = (rdate, mid, label)
            if status == "deprecated":
                deprecated.append(entry)
            else:
                active.append(entry)
        chosen = active if active else deprecated
        chosen.sort(key=lambda x: (x[0], x[1]), reverse=True)
        seen: set[str] = set()
        items: list[dict[str, str]] = []
        for _, mid, label in chosen:
            if mid not in seen:
                seen.add(mid)
                items.append({"id": mid, "label": label})
            if len(items) >= 60:
                break
        if items:
            parsed[pkey] = items
    return parsed


def load_catalog_cache(cache_path: Path | None) -> tuple[float, dict[str, list[dict[str, str]]]]:
    if cache_path is None:
        return 0.0, {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return 0.0, {}
        fetched_at = float(raw.get("fetched_at") or 0.0)
        provs = raw.get("providers")
        if not isinstance(provs, dict):
            return 0.0, {}
        clean: dict[str, list[dict[str, str]]] = {}
        for k, v in provs.items():
            if isinstance(k, str) and isinstance(v, list):
                items = [
                    {"id": str(it["id"]).strip(), "label": str(it.get("label") or it["id"]).strip()}
                    for it in v
                    if isinstance(it, dict) and isinstance(it.get("id"), str) and _CATALOG_MODEL_RE.fullmatch(str(it["id"]).strip())
                ]
                if items:
                    clean[k] = items[:60]
        return fetched_at, clean
    except (OSError, ValueError, TypeError):
        return 0.0, {}


def _save_catalog_cache(cache_path: Path, fetched_at: float, providers_map: dict[str, list[dict[str, str]]]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps({"fetched_at": fetched_at, "providers": providers_map}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, cache_path)
    except OSError:
        pass


def configure_catalog_cache(cache_path: Path | None) -> None:
    """Bind the on-disk cache path and preload any existing cached catalog without network I/O."""
    global _CATALOG_CACHE_PATH, _CATALOG_FETCHED_AT, _CATALOG_MEMORY
    with _CATALOG_LOCK:
        _CATALOG_CACHE_PATH = cache_path
        if cache_path is not None and not _CATALOG_MEMORY:
            ts, cached = load_catalog_cache(cache_path)
            if cached:
                _CATALOG_FETCHED_AT = ts
                _CATALOG_MEMORY = cached


def refresh_public_catalog(
    cache_path: Path | None = None,
    *,
    force: bool = False,
    url: str = CATALOG_URL,
    timeout: float = 12.0,
) -> dict[str, list[dict[str, str]]]:
    """Fetch public read-only model catalog (no API keys sent) with 24h TTL local cache."""
    global _CATALOG_FETCHED_AT, _CATALOG_MEMORY, _CATALOG_CACHE_PATH
    with _CATALOG_LOCK:
        target_cache = cache_path if cache_path is not None else _CATALOG_CACHE_PATH
        if cache_path is not None:
            _CATALOG_CACHE_PATH = cache_path
        if not _CATALOG_MEMORY and target_cache is not None:
            ts, cached = load_catalog_cache(target_cache)
            if cached:
                _CATALOG_FETCHED_AT = ts
                _CATALOG_MEMORY = cached
        now_ts = time.time()
        if not force and _CATALOG_MEMORY and (now_ts - _CATALOG_FETCHED_AT) < CATALOG_TTL_SECONDS:
            return dict(_CATALOG_MEMORY)
        existing = dict(_CATALOG_MEMORY)

    parsed_url = urlparse(url)
    is_local = parsed_url.scheme == "http" and parsed_url.hostname in ("127.0.0.1", "localhost", "::1")
    if parsed_url.scheme != "https" and not is_local:
        return existing
    if not is_local and (os.environ.get("HUB_TEST_MODE") == "1" or os.environ.get("AGENT_HUB_OFFLINE") == "1"):
        return existing

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "agent-team-hub/1.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read(CATALOG_MAX_BYTES + 1)
        if len(raw_bytes) > CATALOG_MAX_BYTES:
            return existing
        parsed = parse_models_dev_catalog(json.loads(raw_bytes.decode("utf-8")))
        if not parsed:
            return existing
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return existing

    fetched_ts = time.time()
    with _CATALOG_LOCK:
        _CATALOG_MEMORY = parsed
        _CATALOG_FETCHED_AT = fetched_ts
        if target_cache is not None:
            _save_catalog_cache(target_cache, fetched_ts, parsed)
        return dict(_CATALOG_MEMORY)


def catalog_models_for(
    agent_name: str,
    custom_spec: dict | None = None,
    *,
    cache_path: Path | None = None,
) -> list[dict[str, str]]:
    """Return cached public-catalog models matching an agent/provider (0 network I/O)."""
    global _CATALOG_FETCHED_AT, _CATALOG_MEMORY
    with _CATALOG_LOCK:
        target_cache = cache_path if cache_path is not None else _CATALOG_CACHE_PATH
        if not _CATALOG_MEMORY and target_cache is not None:
            ts, cached = load_catalog_cache(target_cache)
            if cached:
                _CATALOG_FETCHED_AT = ts
                _CATALOG_MEMORY = cached
        mem = dict(_CATALOG_MEMORY)
    if not mem:
        return []

    lookup_keys: list[str] = []
    if custom_spec:
        prov = str(custom_spec.get("provider") or "").strip().lower()
        if prov:
            lookup_keys.append(prov)
        base_url = str(custom_spec.get("base_url") or "").strip().lower()
        if base_url:
            host = (urlparse(base_url).hostname or "").lower()
            for suffix, mapped in _CATALOG_HOST_HINTS:
                if host == suffix or host.endswith("." + suffix):
                    lookup_keys.append(mapped)
                    break
    if agent_name:
        lookup_keys.append(agent_name.strip().lower())

    catalog_keys: list[str] = []
    for lk in lookup_keys:
        for ck in CATALOG_PROVIDER_MAP.get(lk, ()):
            if ck not in catalog_keys:
                catalog_keys.append(ck)
        if lk in mem and lk not in catalog_keys:
            catalog_keys.append(lk)

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for ck in catalog_keys:
        for item in mem.get(ck) or ():
            mid = item["id"]
            if mid not in seen:
                seen.add(mid)
                out.append(dict(item))
    return out[:60]


def catalog() -> dict:
    enriched = []
    for p in PROVIDERS:
        item = dict(p)
        dyn = catalog_models_for(item.get("name") or item["id"], {"provider": item["id"], "base_url": item.get("base_url") or ""})
        if dyn:
            merged: list[str] = []
            seen: set[str] = set()
            for m in [d["id"] for d in dyn] + list(item.get("models") or ()):
                if m not in seen:
                    seen.add(m)
                    merged.append(m)
            item["models"] = merged[:40]
        enriched.append(item)
    return {"groups": [{"id": g, "label": label} for g, label in GROUPS], "providers": enriched}
