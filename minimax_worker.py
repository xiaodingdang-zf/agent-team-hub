"""Isolated MiniMax process. Never print the key or provider error body.

Default mode "plan": MiniMax subscription (Token Plan / M Plan) key via the
Anthropic-compatible Messages API. Legacy mode "payg" (pay-as-you-go API key via
chatcompletion_v2) is kept for rollback: add MINIMAX_MODE=payg to minimax.env.

Optional non-secret lines in minimax.env:
  MINIMAX_MODE=plan|payg
  MINIMAX_MODEL=<model id>          (default tries MiniMax-M3, then fallbacks)
  MINIMAX_BASE_URL=<anthropic base>  (default tries api.minimaxi.com, then api.minimax.cn)
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PAYG_URL = "https://api.minimaxi.com/v1/text/chatcompletion_v2"
URL = PAYG_URL  # kept for tests/back-compat
PLAN_BASE_URLS = ("https://api.minimaxi.com/anthropic", "https://api.minimax.cn/anthropic")
PLAN_MODELS = ("MiniMax-M3", "MiniMax-M3.1-Flash", "MiniMax-M2.7")
MODEL = "MiniMax-M3"
MAX_COMPLETION_TOKENS = 8192
RETRY_COMPLETION_TOKENS = 16384
RETRY_HINT = "请直接给出最终回答的正文。思考可以简短，但必须输出完整的最终回复内容，不能只思考不回答。"
MAX_IMAGE = 10 * 1024 * 1024
VISION_MODELS = ("MiniMax-M3", "MiniMax-M3.1-Flash", "MiniMax-M3.1-Flash-Preview")
ALLOWED = ("MINIMAX_API_KEY", "MINIMAX_MODE", "MINIMAX_MODEL", "MINIMAX_BASE_URL")


class ModelRejected(Exception):
    pass


def fail(code: int, message: str) -> int:
    print(message, file=sys.stderr)
    return code


def read_config(path: Path) -> dict:
    st = path.stat()
    if not path.is_file() or (os.name != "nt" and (st.st_mode & 0o777) != 0o600):
        raise ValueError("Bad key file permissions")
    cfg: dict = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        for name in ALLOWED:
            if line.startswith(name + "="):
                if name in cfg:
                    raise ValueError("Duplicate " + name)
                cfg[name] = line[len(name) + 1:].strip()
    if not cfg.get("MINIMAX_API_KEY"):
        raise ValueError("Missing API key")
    return cfg


def read_key(path: Path) -> str:
    return read_config(path)["MINIMAX_API_KEY"]


def redact(value: str, key: str) -> str:
    # Provider output is untrusted. Suppress the full credential and long fragments.
    for size in (len(key), 12, 8):
        if size <= len(key):
            for i in range(len(key) - size + 1):
                value = value.replace(key[i:i + size], "[redacted]")
    return value


def base_code_error(payload) -> int | None:
    """Map MiniMax base_resp codes (both APIs may return them). Returns exit code or None."""
    base_code = (payload.get("base_resp") or {}).get("status_code", 0) if isinstance(payload, dict) else 0
    if isinstance(base_code, str) and base_code.isdigit():
        base_code = int(base_code)
    if base_code in (0, None):
        return None
    if base_code in (1004, 2049, 2057):
        return fail(10, "Check minimax.env")
    if base_code in (1002, 1001, 1013, 1039):
        return fail(11, "MiniMax temporary service error")
    if base_code == 1008:
        return fail(12, "MiniMax API status 1008（余额/套餐额度不足，或 minimax.env 里不是订阅套餐 Key）")
    safe_code = str(base_code) if str(base_code).isdigit() and len(str(base_code)) <= 5 else "unknown"
    return fail(12, "MiniMax API status " + safe_code)


# ---------- images ----------

def image_media_type(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"): return "image/png"
    if raw.startswith(b"\xff\xd8\xff"): return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")): return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP": return "image/webp"
    return None


SHRINK_OVER = 1536 * 1024


def shrink(path: Path) -> bytes:
    """Keep many-image requests small: re-encode big images to a 1568px JPEG with macOS sips (falls back to original)."""
    import shutil, subprocess, tempfile
    sips = shutil.which("sips") or "/usr/bin/sips"
    if path.suffix.lower() == ".gif" or not Path(sips).exists():
        return path.read_bytes()
    with tempfile.TemporaryDirectory(prefix="mm-img-") as tmp:
        out = Path(tmp) / "x.jpg"
        try:
            subprocess.run([sips, "-Z", "1568", "-s", "format", "jpeg", "-s", "formatOptions", "80", str(path), "--out", str(out)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
            data = out.read_bytes()
            return data if image_media_type(data) else path.read_bytes()
        except (OSError, subprocess.SubprocessError):
            return path.read_bytes()


def load_images(paths: list[str]) -> list[dict]:
    """Anthropic image blocks for hub attachment files only (runs/<task>/attachments/<32hex>.<ext>)."""
    blocks = []
    for value in paths[:20]:
        path = Path(value)
        if path.parent.name != "attachments" or path.is_symlink() or not path.is_file():
            raise ValueError("Bad image path")
        raw = shrink(path) if path.stat().st_size > SHRINK_OVER else path.read_bytes()
        media = image_media_type(raw)
        if not media or len(raw) > MAX_IMAGE:
            raise ValueError("Bad image file")
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": media,
                                                   "data": base64.b64encode(raw).decode("ascii")}})
    return blocks


# ---------- plan mode (Anthropic-compatible) ----------

def _emit_mm_stream(stream_path: str, text: str, thinking: bool, key: str, usage: dict | None = None):
    if not stream_path:
        return
    try:
        payload = {"text": redact(text, key)[-24000:], "thinking": thinking}
        if usage:
            payload["usage"] = usage
        tmp = Path(stream_path + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(Path(stream_path))
    except OSError:
        pass


def _consume_mm_sse(response, key: str, stream_path: str) -> dict:
    text_parts: list[str] = []
    think_parts: list[str] = []
    stop_reason = ""
    usage: dict = {}
    total = 0
    last_emit = 0.0
    while True:
        line_b = response.readline(262144)
        if not line_b:
            break
        total += len(line_b)
        if total > 4 * 1024 * 1024:
            raise ValueError("MiniMax stream exceeded limit")
        line = line_b.decode("utf-8", "replace").strip()
        if not line or not line.startswith("data:"):
            continue
        raw_ev = line[5:].strip()
        if raw_ev == "[DONE]":
            break
        try:
            ev = json.loads(raw_ev)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("base_resp"):
            return ev
        etype = ev.get("type")
        if etype == "error":
            return ev
        if etype == "message_start":
            u = ((ev.get("message") or {}).get("usage")) or {}
            if u.get("input_tokens"):
                usage["input_tokens"] = int(u["input_tokens"])
        elif etype == "content_block_delta":
            delta = ev.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                text_parts.append(str(delta["text"]))
            elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                think_parts.append(str(delta["thinking"]))
        elif etype == "message_delta":
            d = ev.get("delta") or {}
            if d.get("stop_reason"):
                stop_reason = str(d["stop_reason"])
            u = ev.get("usage") or {}
            if u.get("output_tokens"):
                usage["output_tokens"] = int(u["output_tokens"])
        now_t = time.monotonic()
        if stream_path and now_t - last_emit >= 0.12:
            last_emit = now_t
            joined = "".join(text_parts)
            _emit_mm_stream(stream_path, joined, bool(think_parts and not joined.strip()), key, usage or None)
    joined = "".join(text_parts)
    if stream_path:
        _emit_mm_stream(stream_path, joined, False, key, usage or None)
    content = []
    if think_parts:
        content.append({"type": "thinking", "thinking": "".join(think_parts)})
    if joined:
        content.append({"type": "text", "text": joined})
    return {"type": "message", "stop_reason": stop_reason or "end_turn", "content": content, "usage": usage}


def plan_post(key: str, base: str, model: str, prompt: str, budget: int, system: str | None, images: list | None = None):
    stream_path = os.environ.get("HUB_STREAM_FILE", "").strip()
    content = [*images, {"type": "text", "text": prompt}] if images else prompt
    body = {"model": model, "max_tokens": budget,
            "messages": [{"role": "user", "content": content}]}
    if stream_path:
        body["stream"] = True
    if system:
        body["system"] = system
    request = urllib.request.Request(base.rstrip("/") + "/v1/messages",
        data=json.dumps(body, ensure_ascii=False).encode(), headers={
            "x-api-key": key, "Authorization": "Bearer " + key,
            "anthropic-version": "2023-06-01", "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=240) as response:
            hdrs = getattr(response, "headers", None)
            ctype = (hdrs.get("Content-Type", "") if hdrs else "").lower()
            if stream_path and "text/event-stream" in ctype:
                payload = _consume_mm_sse(response, key, stream_path)
            else:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    return fail(12, "MiniMax response exceeded limit")
                payload = json.loads(raw)
                if stream_path and isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
                    u = payload["usage"]
                    _emit_mm_stream(stream_path, "", False, key, {
                        k: int(u[k]) for k in ("input_tokens", "output_tokens") if isinstance(u.get(k), int)
                    })
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            try:
                detail = exc.read(4096).decode("utf-8", "replace").lower()
            except Exception:
                detail = ""
            if "model" in detail:
                raise ModelRejected() from None
        raise
    code = base_code_error(payload)
    if code is not None:
        return code
    if payload.get("type") == "error":
        etype = str((payload.get("error") or {}).get("type", "unknown"))[:40]
        if etype in ("authentication_error", "permission_error"):
            return fail(10, "Check minimax.env")
        if etype in ("overloaded_error", "rate_limit_error", "api_error"):
            return fail(11, "MiniMax temporary service error")
        return fail(12, "MiniMax error " + "".join(ch for ch in etype if ch.isalnum() or ch == "_"))
    return payload


def plan_text(payload) -> tuple[str, str]:
    blocks = payload.get("content") or []
    text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    if text.strip():
        return text, ""
    stop = str(payload.get("stop_reason"))[:20]
    types = ",".join(sorted({str(b.get("type"))[:20] for b in blocks if isinstance(b, dict)}))[:80]
    shape = " [stop=%s; blocks=%s]" % (stop, types)
    if stop == "max_tokens":
        return "", "MiniMax completion token budget exhausted; final text truncated" + shape
    if "thinking" in types:
        return "", "MiniMax returned reasoning only; no final text (check completion token budget)" + shape
    return "", "MiniMax returned no final text" + shape


def run_plan(cfg: dict, prompt: str, images: list | None = None) -> int:
    key = cfg["MINIMAX_API_KEY"]
    bases = (cfg["MINIMAX_BASE_URL"],) if cfg.get("MINIMAX_BASE_URL") else PLAN_BASE_URLS
    override = os.environ.get("HUB_MODEL_OVERRIDE", "").strip()
    chosen = override or cfg.get("MINIMAX_MODEL") or ""
    models = (chosen,) if chosen else (VISION_MODELS if images else PLAN_MODELS)
    last_net = False
    for base in bases:
        for model in models:
            try:
                payload = plan_post(key, base, model, prompt, MAX_COMPLETION_TOKENS, None, images)
                if isinstance(payload, int): return payload
                content, problem = plan_text(payload)
                if problem:
                    payload = plan_post(key, base, model, prompt, RETRY_COMPLETION_TOKENS, RETRY_HINT, images)
                    if isinstance(payload, int): return payload
                    content, problem = plan_text(payload)
                    if problem: return fail(12, problem + "（已自动重试一次）")
                print(redact(content, key))
                return 0
            except ModelRejected:
                continue
            except urllib.error.HTTPError:
                raise
            except (urllib.error.URLError, TimeoutError):
                last_net = True
                break  # try next base URL
    if last_net:
        return fail(11, "MiniMax network error")
    return fail(12, "MiniMax 套餐不支持所配置的模型（可在 minimax.env 加 MINIMAX_MODEL=...）")


# ---------- payg mode (legacy chatcompletion_v2) ----------

def post(key: str, messages: list, budget: int, model: str = ""):
    use_model = os.environ.get("HUB_MODEL_OVERRIDE", "").strip() or model or MODEL
    data = json.dumps({"model": use_model, "messages": messages, "stream": False,
                       "max_completion_tokens": budget}, ensure_ascii=False).encode()
    request = urllib.request.Request(PAYG_URL, data=data, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=240) as response:
        body = response.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
        return fail(12, "MiniMax response exceeded limit")
    payload = json.loads(body)
    code = base_code_error(payload)
    return code if code is not None else payload


def final_text(payload) -> tuple[str, str]:
    choice = payload["choices"][0]
    message = choice["message"]
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if isinstance(content, str) and content.strip(): return content, ""
    shape = " [finish=%s; fields=%s; content_type=%s]" % (
        str(choice.get("finish_reason"))[:20], ",".join(sorted(k for k, v in message.items() if v))[:120], type(message.get("content")).__name__)
    if choice.get("finish_reason") == "length":
        return "", "MiniMax completion token budget exhausted; final text truncated" + shape
    if message.get("reasoning") or message.get("reasoning_content"):
        return "", "MiniMax returned reasoning only; no final text (check completion token budget)" + shape
    return "", "MiniMax returned no final text" + shape


def run_payg(cfg: dict, prompt: str) -> int:
    key = cfg["MINIMAX_API_KEY"]
    cfg_m = cfg.get("MINIMAX_MODEL") or ""
    messages = [{"role": "user", "content": prompt}]
    payload = post(key, messages, MAX_COMPLETION_TOKENS, cfg_m)
    if isinstance(payload, int): return payload
    content, problem = final_text(payload)
    if problem:
        payload = post(key, [{"role": "system", "content": RETRY_HINT}] + messages, RETRY_COMPLETION_TOKENS, cfg_m)
        if isinstance(payload, int): return payload
        content, problem = final_text(payload)
        if problem: return fail(12, problem + "（已自动重试一次）")
    print(redact(content, key))
    return 0


def _extract_model_ids(payload) -> list[str]:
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
            mid = str(m.get("id") or m.get("slug") or m.get("model") or m.get("name") or "").strip()
        if mid and not mid.startswith("-") and " " not in mid:
            found.add(mid)
    return sorted(found)


def list_models(cfg: dict) -> int:
    key = cfg["MINIMAX_API_KEY"]
    bases = [cfg["MINIMAX_BASE_URL"].rstrip("/")] if cfg.get("MINIMAX_BASE_URL") else list(PLAN_BASE_URLS)
    candidates: list[str] = []
    for base in bases:
        b = base.rstrip("/")
        ep = b + "/v1/models" if not b.endswith("/v1") else b + "/models"
        if ep not in candidates:
            candidates.append(ep)
        if b.endswith("/anthropic"):
            alt = b[:-len("/anthropic")] + "/v1/models"
            if alt not in candidates:
                candidates.append(alt)
    for target in candidates:
        hdrs = {"Authorization": "Bearer " + key, "Accept": "application/json"}
        if "/anthropic" in target:
            hdrs["anthropic-version"] = "2023-06-01"
        try:
            req = urllib.request.Request(target, headers=hdrs, method="GET")
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                continue
            ids = _extract_model_ids(json.loads(raw))
            if ids:
                print("\n".join(redact(i, key) for i in ids[:200]))
                return 0
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 405):
                continue
            if exc.code in (401, 403):
                return fail(10, "Check minimax.env")
            continue
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError):
            continue
    return fail(12, "MiniMax /models endpoint unavailable")


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--list-models":
        try:
            cfg = read_config(Path(sys.argv[2]))
        except (OSError, UnicodeError, ValueError):
            return fail(10, "Check minimax.env")
        return list_models(cfg)
    if len(sys.argv) < 3:
        return fail(12, "MiniMax worker argument error")
    try:
        cfg = read_config(Path(sys.argv[1]))
    except (OSError, UnicodeError, ValueError):
        return fail(10, "Check minimax.env")
    try:
        prompt = Path(sys.argv[2]).read_text(encoding="utf-8")
        mode = (cfg.get("MINIMAX_MODE") or "plan").lower()
        if mode == "payg":
            return run_payg(cfg, prompt)
        try:
            images = load_images(sys.argv[3:])
        except (OSError, ValueError):
            return fail(12, "MiniMax image attachment error")
        return run_plan(cfg, prompt, images)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return fail(10, "Check minimax.env")
        if exc.code in (429, 502, 503, 504, 529):
            return fail(11, "MiniMax temporary service error")
        return fail(12, f"MiniMax HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError):
        return fail(11, "MiniMax network error")
    except (OSError, ValueError, KeyError, IndexError, TypeError, json.JSONDecodeError):
        return fail(12, "MiniMax response or request error")


if __name__ == "__main__":
    sys.exit(main())
