"""Isolated caller for any chat API: OpenAI-compatible (DeepSeek, Kimi, Qwen, GLM, OpenRouter, Ollama ...)
or Anthropic-compatible (Claude API, Coding Plan /anthropic endpoints ...).

usage:
  openai_worker.py [--protocol openai|anthropic] [--auth bearer|x-api-key] <key_file> <base_url> <model> <prompt_file> [image ...]
  openai_worker.py --list-models [--protocol ...] [--auth ...] <key_file|-> <base_url>
      with "-" the key is read from stdin (used before the key is saved); prints one model id per line.
Exit codes: 0 ok, 10 auth problem, 11 temporary (retry), 12 other. Never prints the key or the provider's error body.
"""
from __future__ import annotations

import base64
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

MAX_TOKENS = 8192
RETRY_TOKENS = 16384
RETRY_HINT = "请直接给出最终回答的正文。思考可以简短，但必须输出完整的最终回复内容，不能只思考不回答。"
LOCAL_URL = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/.*)?$")
MAX_IMAGE = 10 * 1024 * 1024
USER_AGENT = "agent-team-hub/1.0"


def fail(code: int, message: str) -> int:
    print(message, file=sys.stderr)
    return code


def read_key(path: Path) -> str:
    st = path.stat()
    if not path.is_file() or (st.st_mode & 0o777) != 0o600: raise ValueError("bad permissions")
    values = [line[len("API_KEY="):].strip() for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("API_KEY=")]
    if len(values) != 1 or not values[0]: raise ValueError("missing key")
    return values[0]


def redact(text: str, key: str) -> str:
    if not key: return text
    for size in (len(key), 12, 8):
        if size <= len(key):
            for i in range(len(key) - size + 1): text = text.replace(key[i:i + size], "[redacted]")
    return text


def headers(key: str, protocol: str, auth: str) -> dict:
    h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if protocol == "anthropic": h["anthropic-version"] = "2023-06-01"
    if key:
        if auth == "x-api-key": h["x-api-key"] = key
        else: h["Authorization"] = "Bearer " + key
    return h


def endpoint(base: str, protocol: str, what: str) -> str:
    base = base.rstrip("/")
    if protocol == "anthropic":
        if base.endswith("/v1"): base = base[:-3]
        return base + ("/v1/messages" if what == "chat" else "/v1/models")
    return base + ("/chat/completions" if what == "chat" else "/models")


def fetch(url: str, hdrs: dict, body: dict | None = None):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(request, timeout=240) as response:
        raw = response.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024: raise ValueError("response too large")
    return json.loads(raw)


# ---------------------------------------------------------------- images
def media_type(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"): return "image/png"
    if raw.startswith(b"\xff\xd8\xff"): return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")): return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP": return "image/webp"
    return None


def load_images(paths: list[str]) -> list[tuple[str, str]]:
    """(media type, base64) for hub attachment files only (runs/<task>/attachments/...)."""
    out = []
    for value in paths[:20]:
        path = Path(value)
        if path.parent.name != "attachments" or path.is_symlink() or not path.is_file(): raise ValueError("bad image path")
        raw = path.read_bytes()
        kind = media_type(raw)
        if not kind or len(raw) > MAX_IMAGE: raise ValueError("bad image file")
        out.append((kind, base64.b64encode(raw).decode("ascii")))
    return out


def user_message(prompt: str, images: list, protocol: str) -> dict:
    if not images: return {"role": "user", "content": prompt}
    if protocol == "anthropic":
        parts = [{"type": "image", "source": {"type": "base64", "media_type": k, "data": d}} for k, d in images]
    else:
        parts = [{"type": "image_url", "image_url": {"url": f"data:{k};base64,{d}"}} for k, d in images]
    return {"role": "user", "content": parts + [{"type": "text", "text": prompt}]}


# ---------------------------------------------------------------- answers
def strip_think(text: str) -> str:
    return re.sub(r"(?s)^\s*<think>.*?</think>\s*", "", text)   # some local models inline their reasoning


def final_text(payload, protocol: str) -> tuple[str, str]:
    if protocol == "anthropic":
        text = "".join(b.get("text", "") for b in payload.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")
        if strip_think(text).strip(): return strip_think(text), ""
        if payload.get("stop_reason") == "max_tokens": return "", "API 额度用完了，回答被截断"
        if any(isinstance(b, dict) and b.get("type") == "thinking" for b in payload.get("content") or []):
            return "", "API 只返回了思考过程，没有最终回答"
        return "", "API 没有返回回答"
    choice = payload["choices"][0]
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if isinstance(content, str):
        content = strip_think(content)
        if content.strip(): return content, ""
    if choice.get("finish_reason") == "length": return "", "API 额度用完了，回答被截断"
    if message.get("reasoning_content") or message.get("reasoning"): return "", "API 只返回了思考过程，没有最终回答"
    return "", "API 没有返回回答"


def ask(base, key, model, protocol, auth, prompt, images, budget, system=None):
    message = user_message(prompt, images, protocol)
    if protocol == "anthropic":
        body = {"model": model, "max_tokens": budget, "messages": [message]}
        if system: body["system"] = system
    else:
        messages = ([{"role": "system", "content": system}] if system else []) + [message]
        body = {"model": model, "messages": messages, "stream": False, "max_tokens": budget}
    return final_text(fetch(endpoint(base, protocol, "chat"), headers(key, protocol, auth), body), protocol)


def http_error(exc: urllib.error.HTTPError) -> int:
    if exc.code in (401, 403): return fail(10, f"API Key 无效或没有权限（HTTP {exc.code}）")
    if exc.code in (408, 429, 500, 502, 503, 504, 529): return fail(11, f"API 暂时不可用（HTTP {exc.code}）")
    if exc.code == 404: return fail(12, "API 地址或模型名不对（HTTP 404）")
    return fail(12, f"API 请求失败（HTTP {exc.code}，检查接口地址和模型名）")


def parse(argv: list[str]) -> tuple[dict, list[str]]:
    opts = {"protocol": "openai", "auth": "bearer", "list": False}
    rest = []
    it = iter(argv)
    for arg in it:
        if arg == "--list-models": opts["list"] = True
        elif arg in ("--protocol", "--auth"): opts[arg[2:]] = next(it, "")
        else: rest.append(arg)
    if opts["protocol"] not in ("openai", "anthropic") or opts["auth"] not in ("bearer", "x-api-key"): raise ValueError
    return opts, rest


def load_key(source: str, url: str) -> str:
    if source == "-": return sys.stdin.readline().strip()[:400]
    path = Path(source)
    if path.exists(): return read_key(path)
    if LOCAL_URL.fullmatch(url): return ""
    raise FileNotFoundError


def list_models(opts, key, url) -> int:
    try:
        payload = fetch(endpoint(url, opts["protocol"], "models"), headers(key, opts["protocol"], opts["auth"]))
        items = payload.get("data") if isinstance(payload, dict) else payload
        ids = sorted({str(m.get("id")) for m in items or [] if isinstance(m, dict) and m.get("id")})
        if not ids: return fail(12, "服务商没有返回模型列表，请手填模型名")
        print("\n".join(redact(i, key) for i in ids[:500]))
        return 0
    except urllib.error.HTTPError as exc:
        if exc.code == 404: return fail(12, "这个服务商不提供模型列表接口，请手填模型名")
        return http_error(exc)
    except (urllib.error.URLError, TimeoutError):
        return fail(11, "network error: API 连接失败")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return fail(12, "模型列表的格式看不懂，请手填模型名")


def main() -> int:
    try: opts, rest = parse(sys.argv[1:])
    except (ValueError, StopIteration): return fail(12, "worker argument error")
    need = 2 if opts["list"] else 4
    if len(rest) < need: return fail(12, "worker argument error")
    url = rest[1]
    if not (url.startswith("https://") or LOCAL_URL.fullmatch(url)): return fail(12, "API address must be https (or http://localhost)")
    try: key = load_key(rest[0], url)
    except FileNotFoundError: return fail(10, "还没有填 API Key")
    except (OSError, UnicodeError, ValueError): return fail(10, "API Key 文件有问题（需要权限 600）")
    if opts["list"]: return list_models(opts, key, url)
    model, prompt_path, image_paths = rest[2], Path(rest[3]), rest[4:]
    try:
        images = load_images(image_paths)
    except (OSError, ValueError):
        return fail(12, "图片附件读取失败")
    try:
        prompt = prompt_path.read_text(encoding="utf-8")
        content, problem = ask(url, key, model, opts["protocol"], opts["auth"], prompt, images, MAX_TOKENS)
        if problem:
            content, problem = ask(url, key, model, opts["protocol"], opts["auth"], prompt, images, RETRY_TOKENS, RETRY_HINT)
            if problem: return fail(12, problem + "（已自动重试一次）")
        print(redact(content, key))
        return 0
    except urllib.error.HTTPError as exc:
        if images and exc.code == 400: return fail(12, "API 拒绝了图片（这个模型可能不支持看图，可在设置里关掉「能看图」）")
        return http_error(exc)
    except (urllib.error.URLError, TimeoutError):
        return fail(11, "network error: API 连接失败")
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return fail(12, "API 返回的格式看不懂（协议选对了吗？OpenAI 兼容 / Anthropic 兼容）")


if __name__ == "__main__":
    sys.exit(main())
