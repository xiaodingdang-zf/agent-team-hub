"""User settings and custom AIs. Lives outside the repository: ~/.config/agent-team-hub/ (override with AGENT_HUB_CONFIG).

API keys are written to <config>/<name>.env (mode 600) and never returned by the HTTP API;
settings.json only keeps a 4-character hint so the UI can show which key is saved.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path

import providers

BUILTIN = ("claude", "codex", "gemini", "minimax")
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")
MODEL_RE = re.compile(r"^[\w.:/@+-]{1,120}$")
LOCAL_URL = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/.*)?$")
DEFAULTS = {
    "owner_name": os.environ.get("AGENT_HUB_OWNER") or "用户",
    "dev_root": os.environ.get("AGENT_HUB_DEV_ROOT") or str(Path.home() / "Desktop" / "Vscode" if (Path.home() / "Desktop" / "Vscode").is_dir()
                                                               else Path.home() / "AgentProjects"),
    "forbidden_paths": [],
    "custom_agents": [],
}


def config_dir() -> Path:
    return Path(os.environ.get("AGENT_HUB_CONFIG") or Path.home() / ".config" / "agent-team-hub")


def key_file(name: str) -> Path:
    return config_dir() / f"{name}.env"


def load() -> dict:
    data = dict(DEFAULTS)
    try:
        raw = json.loads((config_dir() / "settings.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict): data.update({k: raw[k] for k in DEFAULTS if k in raw})
    except (OSError, ValueError):
        pass
    data["custom_agents"] = [a for a in data.get("custom_agents") or [] if isinstance(a, dict) and NAME_RE.fullmatch(str(a.get("name", ""))) and a["name"] not in BUILTIN]
    return data


def _write_private(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f: f.write(text)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def save(data: dict):
    clean = {k: data.get(k, DEFAULTS[k]) for k in DEFAULTS}
    _write_private(config_dir() / "settings.json", json.dumps(clean, ensure_ascii=False, indent=2))


def save_key(name: str, key: str):
    key = str(key).strip()
    if not key or len(key) > 400 or any(c.isspace() for c in key): raise ValueError("API Key 格式不对")
    _write_private(key_file(name), f"API_KEY={key}\n")


def validate_general(owner_name, dev_root, forbidden) -> tuple[str, str, list]:
    owner_name = str(owner_name or "").strip()
    if not 1 <= len(owner_name) <= 20 or any(c in owner_name for c in "<>\"'\\"): raise ValueError("名字要 1–20 个字，不能带引号和尖括号")
    root = Path(str(dev_root or "").strip()).expanduser()
    if not root.is_absolute() or not root.is_dir(): raise ValueError("开发目录必须是已存在的绝对路径")
    if root == Path(root.anchor) or root == Path.home(): raise ValueError("开发目录不能是根目录或整个用户目录，请选一个专门放项目的文件夹")
    paths = [str(p).strip() for p in (forbidden or []) if str(p).strip()]
    if len(paths) > 20 or any(len(p) > 300 or "\n" in p for p in paths): raise ValueError("禁止访问的路径最多 20 条")
    return owner_name, str(root), paths


def validate_agent(spec: dict) -> dict:
    name = str(spec.get("name", "")).strip().lower()
    if not NAME_RE.fullmatch(name): raise ValueError("编号要用英文小写字母开头，2–24 位，只能有字母、数字、- 和 _")
    if name in BUILTIN: raise ValueError(f"{name} 是内置 AI 的编号，换一个")
    label = str(spec.get("label", "")).strip() or name
    if len(label) > 30: raise ValueError("显示名最多 30 个字")
    kind = spec.get("type")
    caps = str(spec.get("caps", "")).strip()[:300]
    out = {"name": name, "label": label, "type": kind, "caps": caps}
    if kind == "openai":
        url = str(spec.get("base_url", "")).strip().rstrip("/")
        if not (url.startswith("https://") or LOCAL_URL.fullmatch(url)) or len(url) > 300 or any(c.isspace() for c in url):
            raise ValueError("接口地址要以 https:// 开头（本机服务可以用 http://localhost）")
        model = str(spec.get("model", "")).strip()
        if not MODEL_RE.fullmatch(model): raise ValueError("模型名不对（不能为空，也不能有空格）")
        protocol = spec.get("protocol") or "openai"
        auth = spec.get("auth") or ("x-api-key" if "api.anthropic.com" in url else "bearer")
        if protocol not in ("openai", "anthropic"): raise ValueError("协议只能是 OpenAI 兼容或 Anthropic 兼容")
        if auth not in ("bearer", "x-api-key"): raise ValueError("鉴权方式不对")
        out.update(base_url=url, model=model, protocol=protocol, auth=auth)
    elif kind == "cli":
        command = str(spec.get("command", "")).strip()
        try: parts = shlex.split(command)
        except ValueError: raise ValueError("命令模板解析失败，检查引号")
        if not parts or len(command) > 500: raise ValueError("请填命令模板，例如：qwen -p {prompt}")
        out.update(command=command)
    else:
        raise ValueError("类型只能是 API 或命令行")
    out["vision"] = bool(spec.get("vision"))
    provider = str(spec.get("provider") or "").strip()
    if re.fullmatch(r"[a-z0-9-]{1,40}", provider): out["provider"] = provider
    return out


def public_view(data: dict) -> dict:
    """What the UI may see: never the key itself."""
    agents = []
    for a in data["custom_agents"]:
        a = dict(a)
        a["has_key"] = key_file(a["name"]).is_file()
        agents.append(a)
    return {"owner_name": data["owner_name"], "dev_root": data["dev_root"], "forbidden_paths": data["forbidden_paths"],
            "custom_agents": agents, "builtin": list(BUILTIN), "config_dir": str(config_dir()),
            "catalog": providers.catalog()}
