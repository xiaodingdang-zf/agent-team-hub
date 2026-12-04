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
import os
import re
import sys
import time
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
    if not path.is_file() or (os.name != "nt" and (st.st_mode & 0o777) != 0o600): raise ValueError("bad permissions")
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


def _emit_stream(stream_path: str, text: str, thinking: bool, key: str, usage: dict | None = None):
    if not stream_path:
        return
    try:
        clean = redact(strip_think(text), key)
        payload: dict = {"text": clean[-24000:], "thinking": thinking}
        if usage:
            payload["usage"] = usage
        tmp = Path(stream_path + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(Path(stream_path))
    except OSError:
        pass


def _extract_usage(obj: dict) -> dict:
    u = obj.get("usage")
    if not isinstance(u, dict):
        return {}
    inp = u.get("input_tokens") or u.get("prompt_tokens") or 0
    out = u.get("output_tokens") or u.get("completion_tokens") or 0
    res = {}
    if isinstance(inp, int) and inp > 0:
        res["input_tokens"] = inp
    if isinstance(out, int) and out > 0:
        res["output_tokens"] = out
    return res


def fetch(url: str, hdrs: dict, body: dict | None = None, protocol: str = "openai", key: str = "", stream_path: str = ""):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(request, timeout=240) as response:
        hdrs_resp = getattr(response, "headers", None)
        ctype = (hdrs_resp.get("Content-Type", "") if hdrs_resp else "").lower()
        if body and body.get("stream") and "text/event-stream" in ctype:
            return _consume_sse(response, protocol, key, stream_path)
        raw = response.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024: raise ValueError("response too large")
    parsed = json.loads(raw)
    if stream_path and isinstance(parsed, dict):
        u = _extract_usage(parsed)
        if u:
            _emit_stream(stream_path, "", False, key, u)
    return parsed


def _consume_sse(response, protocol: str, key: str, stream_path: str) -> dict:
    text_parts: list[str] = []
    think_parts: list[str] = []
    finish = ""
    usage: dict = {}
    total_bytes = 0
    last_emit = 0.0
    while True:
        line_bytes = response.readline(262144)
        if not line_bytes:
            break
        total_bytes += len(line_bytes)
        if total_bytes > 8 * 1024 * 1024:
            raise ValueError("response too large")
        line = line_bytes.decode("utf-8", "replace").strip()
        if not line or not line.startswith("data:"):
            continue
        payload_str = line[5:].strip()
        if payload_str == "[DONE]":
            break
        try:
            ev = json.loads(payload_str)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        u_chunk = _extract_usage(ev)
        if u_chunk:
            usage.update(u_chunk)
        if protocol == "anthropic":
            etype = ev.get("type")
            if etype == "error":
                raise ValueError("anthropic stream error")
            if etype == "message_start":
                u_msg = _extract_usage(ev.get("message") or {})
                if u_msg:
                    usage.update(u_msg)
            elif etype == "content_block_delta":
                delta = ev.get("delta") or {}
                dtype = delta.get("type")
                if dtype == "text_delta" and delta.get("text"):
                    text_parts.append(str(delta["text"]))
                elif dtype == "thinking_delta" and delta.get("thinking"):
                    think_parts.append(str(delta["thinking"]))
            elif etype == "message_delta":
                stop = (ev.get("delta") or {}).get("stop_reason")
                if stop:
                    finish = str(stop)
        else:
            choices = ev.get("choices") or []
            if choices and isinstance(choices[0], dict):
                ch = choices[0]
                if ch.get("finish_reason"):
                    finish = str(ch["finish_reason"])
                delta = ch.get("delta") or {}
                if isinstance(delta, dict):
                    c = delta.get("content")
                    if isinstance(c, str) and c:
                        text_parts.append(c)
                    elif isinstance(c, list):
                        text_parts.extend(str(p.get("text", "")) for p in c if isinstance(p, dict))
                    rc = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(rc, str) and rc:
                        think_parts.append(rc)
        now_t = time.monotonic()
        if stream_path and now_t - last_emit >= 0.12:
            last_emit = now_t
            joined = "".join(text_parts)
            _emit_stream(stream_path, joined, bool(think_parts and not strip_think(joined).strip()), key, usage or None)
    joined = "".join(text_parts)
    if stream_path:
        _emit_stream(stream_path, joined, False, key, usage or None)
    if protocol == "anthropic":
        content = []
        if think_parts:
            content.append({"type": "thinking", "thinking": "".join(think_parts)})
        if joined:
            content.append({"type": "text", "text": joined})
        return {"content": content, "stop_reason": finish or "end_turn", "usage": usage}
    msg: dict = {"content": joined}
    if think_parts:
        msg["reasoning_content"] = "".join(think_parts)
    return {"choices": [{"message": msg, "finish_reason": finish or "stop"}], "usage": usage}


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
    stream_path = os.environ.get("HUB_STREAM_FILE", "").strip()
    use_stream = bool(stream_path)
    message = user_message(prompt, images, protocol)
    if protocol == "anthropic":
        body = {"model": model, "max_tokens": budget, "messages": [message]}
        if use_stream: body["stream"] = True
        if system: body["system"] = system
    else:
        messages = ([{"role": "system", "content": system}] if system else []) + [message]
        body = {"model": model, "messages": messages, "stream": use_stream, "max_tokens": budget}
    return final_text(fetch(endpoint(base, protocol, "chat"), headers(key, protocol, auth), body, protocol, key, stream_path), protocol)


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


def _extract_model_ids(payload) -> list[str]:
    """Parse OpenAI, Anthropic, Gemini, Ollama, and custom CN gateway /models JSON shapes."""
    items = payload
    if isinstance(payload, dict):
        for k in ("data", "models", "result", "items"):
            val = payload.get(k)
            if isinstance(val, list):
                items = val
                break
            if isinstance(val, dict) and isinstance(val.get("models"), list):
                items = val["models"]
                break
    if not isinstance(items, list):
        return []
    found: set[str] = set()
    for m in items:
        mid = ""
        if isinstance(m, str):
            mid = m.strip()
        elif isinstance(m, dict):
            raw = m.get("id") or m.get("slug") or m.get("model") or m.get("name") or ""
            mid = str(raw).strip()
            if mid.startswith("models/") and "/" not in mid[7:]:
                mid = mid[7:]
        if mid and not mid.startswith("-") and " " not in mid:
            found.add(mid)
    return sorted(found)


def list_models(opts, key, url) -> int:
    candidates = [endpoint(url, opts["protocol"], "models")]
    # Many Coding Plan endpoints (/api/coding/...) only mount /models on the sibling base path
    if "/coding/" in url or url.endswith("/coding"):
        alt_base = url.replace("/api/coding/", "/api/").replace("/coding/", "/")
        alt_ep = endpoint(alt_base, opts["protocol"], "models")
        if alt_ep not in candidates:
            candidates.append(alt_ep)
    # Anthropic-compatible gateways (e.g. .../anthropic) often expose /models on sibling /v1/models
    if url.rstrip("/").endswith("/anthropic"):
        alt_openai_ep = url.rstrip("/")[:-len("/anthropic")] + "/v1/models"
        if alt_openai_ep not in candidates:
            candidates.append(alt_openai_ep)
    hdrs = headers(key, opts["protocol"], opts["auth"])
    last_404 = False
    for target in candidates:
        try:
            payload = fetch(target, hdrs)
            ids = _extract_model_ids(payload)
            if ids:
                print("\n".join(redact(i, key) for i in ids[:500]))
                return 0
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 405):
                last_404 = True
                continue
            return http_error(exc)
        except (urllib.error.URLError, TimeoutError):
            return fail(11, "network error: API 连接失败")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    if last_404:
        return fail(12, "这个订阅/服务商未开放模型列表查询接口，可直接下拉选预置模型或手填模型名")
    return fail(12, "服务商没有返回模型列表，请手填模型名")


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
    override_m = os.environ.get("HUB_MODEL_OVERRIDE", "").strip()
    model, prompt_path, image_paths = override_m or rest[2], Path(rest[3]), rest[4:]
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
