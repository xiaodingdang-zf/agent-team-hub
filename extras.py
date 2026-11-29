"""Stdlib helpers for scheduled automations, project memory, and safe deliverable file previews."""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".next", "dist", "build"}
TEXT_PREVIEW_EXTS = {
    "md", "txt", "py", "js", "ts", "tsx", "jsx", "html", "htm", "css", "json", "yaml", "yml",
    "toml", "ini", "cfg", "sh", "zsh", "sql", "csv", "tsv", "xml", "svg", "log", "rs", "go", "java", "c", "cpp", "h",
}
IMAGE_PREVIEW_EXTS = {"png", "jpg", "jpeg", "webp", "gif"}
MAX_PREVIEW_BYTES = 512 * 1024

DAILY_RE = re.compile(r"^daily:(\d{1,2}):(\d{2})$")
WEEKLY_RE = re.compile(r"^weekly:([1-7](?:,[1-7])*):(\d{1,2}):(\d{2})$")
INTERVAL_RE = re.compile(r"^interval:(\d+)$")

PERSONA_PRESETS = [
    {"id": "architect", "label": "🛡️ 毒舌首席架构师", "prompt": "你的岗位角色是【首席架构师与安全审计官】：优先挑出并发竞态、边界异常、安全隐患与故障恢复漏洞；少说客套话，直接给最稳的工程方案。"},
    {"id": "minimalist", "label": "✂️ 极简主义老兵", "prompt": "你的岗位角色是【极简主义资深工程师（YAGNI）】：坚决砍掉过度设计与多余抽象，能用几十行标准库解决绝不搞复杂框架，代码和方案越短越清晰越好。"},
    {"id": "pm", "label": "🎯 用户体验产品官", "prompt": "你的岗位角色是【用户体验产品经理】：完全站在真实用户视角审视交互顺手度、大白话文案和核心痛点，指出任何让人困惑或繁琐的地方。"},
    {"id": "creator", "label": "📈 内容与增长主理人", "prompt": "你的岗位角色是【自媒体与增长操盘手】：聚焦选题钩子、差异化洞察、信息密度与读者共鸣，拒绝正确的废话和 AI 腔，给出可直接落地的表达。"},
]


# ---------------------------------------------------------------- schedules
def validate_schedule_spec(spec: str) -> str:
    s = str(spec or "").strip().lower()
    m = DAILY_RE.match(s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"daily:{hh:02d}:{mm:02d}"
        raise ValueError("每天触发时间格式应为 HH:MM（00:00–23:59）")
    m = WEEKLY_RE.match(s)
    if m:
        days = sorted({int(x) for x in m.group(1).split(",")})
        hh, mm = int(m.group(2)), int(m.group(3))
        if 0 <= hh <= 23 and 0 <= mm <= 59 and days:
            return f"weekly:{','.join(map(str, days))}:{hh:02d}:{mm:02d}"
        raise ValueError("每周触发时间格式不对")
    m = INTERVAL_RE.match(s)
    if m:
        mins = int(m.group(1))
        if 15 <= mins <= 10080:
            return f"interval:{mins}"
        raise ValueError("间隔分钟数需在 15 到 10080（7 天）之间")
    raise ValueError("不支持的定时规则（支持每天、指定星期几、或固定分钟间隔）")


def describe_schedule(spec: str) -> str:
    s = str(spec or "")
    m = DAILY_RE.match(s)
    if m:
        return f"每天 {int(m.group(1)):02d}:{int(m.group(2)):02d}"
    m = WEEKLY_RE.match(s)
    if m:
        names = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}
        d_txt = "、".join(names[int(x)] for x in m.group(1).split(","))
        return f"每{d_txt} {int(m.group(2)):02d}:{int(m.group(3)):02d}"
    m = INTERVAL_RE.match(s)
    if m:
        mins = int(m.group(1))
        return f"每 {mins // 60} 小时" if mins % 60 == 0 and mins >= 60 else f"每 {mins} 分钟"
    return s


def compute_next_run(spec: str, after_ts: float | None = None) -> float:
    """Compute the next local-timezone UNIX timestamp strictly after `after_ts`."""
    spec = validate_schedule_spec(spec)
    base_ts = time_now() if after_ts is None else after_ts
    m = INTERVAL_RE.match(spec)
    if m:
        return base_ts + int(m.group(1)) * 60

    local_dt = datetime.fromtimestamp(base_ts).astimezone()
    m = DAILY_RE.match(spec)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        cand = local_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= local_dt:
            cand += timedelta(days=1)
        return cand.timestamp()

    m = WEEKLY_RE.match(spec)
    if m:
        days = {int(x) for x in m.group(1).split(",")}
        hh, mm = int(m.group(2)), int(m.group(3))
        for delta in range(0, 8):
            day_dt = (local_dt + timedelta(days=delta)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if day_dt.isoweekday() in days and day_dt > local_dt:
                return day_dt.timestamp()
    return base_ts + 3600


def time_now() -> float:
    import time
    return time.time()


# ---------------------------------------------------------------- project memory
def memory_path(hub_root: Path, project_dir: str) -> Path:
    norm = str(Path(project_dir).resolve())
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    folder = Path(hub_root).resolve() / "memories"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{digest}.md"


def load_project_memory(hub_root: Path, project_dir: str) -> str:
    if not project_dir:
        return ""
    p = memory_path(hub_root, project_dir)
    try:
        return p.read_text(encoding="utf-8").strip()[:8000] if p.is_file() else ""
    except OSError:
        return ""


def save_project_memory(hub_root: Path, project_dir: str, content: str) -> str:
    if not project_dir:
        raise ValueError("请先填写项目目录")
    clean = str(content or "").strip()
    if len(clean) > 8000:
        raise ValueError("项目记忆最多 8000 字")
    p = memory_path(hub_root, project_dir)
    if not clean:
        try:
            p.unlink()
        except OSError:
            pass
        return ""
    tmp = p.with_suffix(".tmp")
    tmp.write_text(clean + "\n", encoding="utf-8")
    tmp.replace(p)
    return clean


# ---------------------------------------------------------------- deliverable file explorer & preview
def _classify_ext(path: Path) -> str:
    ext = path.suffix.lower().lstrip(".")
    if ext in ("md", "markdown"):
        return "markdown"
    if ext in ("html", "htm"):
        return "html"
    if ext in ("csv", "tsv"):
        return "csv"
    if ext in IMAGE_PREVIEW_EXTS:
        return "image"
    if ext in TEXT_PREVIEW_EXTS or not ext:
        return "code"
    return "binary"


def list_workspace_files(workspace_dir: str | Path, changed_paths: set[str] | None = None, limit: int = 250) -> list[dict]:
    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        return []
    changed = {unicodedata.normalize("NFC", p) for p in (changed_paths or set())}
    items: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in sorted(dirnames) if d not in SKIP_DIRS and not d.startswith(".hub")]
        rel_dir = Path(dirpath).resolve().relative_to(root)
        for fn in sorted(filenames):
            if fn == ".DS_Store":
                continue
            fp = Path(dirpath) / fn
            if fp.is_symlink():
                continue
            try:
                resolved = fp.resolve()
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    continue
                st = resolved.stat()
            except OSError:
                continue
            rel = unicodedata.normalize("NFC", str(rel_dir / fn) if str(rel_dir) != "." else fn)
            items.append({
                "path": rel,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "changed": rel in changed,
                "kind": _classify_ext(resolved),
            })
            if len(items) >= limit * 3:
                break
        if len(items) >= limit * 3:
            break
    # Sort AI-modified deliverables first, then newest mtime first
    items.sort(key=lambda x: (0 if x["changed"] else 1, -x["mtime"], x["path"]))
    return items[:limit]


def resolve_safe_file(workspace_dir: str | Path, rel_path: str) -> Path:
    root = Path(workspace_dir).resolve()
    rel = str(rel_path or "").strip().lstrip("/")
    if not rel or "\x00" in rel:
        raise ValueError("文件路径无效")
    target = (root / rel).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("禁止访问工作区以外的路径")
    if target.is_symlink() or not target.is_file():
        raise ValueError("文件不存在")
    if any(part in SKIP_DIRS for part in target.relative_to(root).parts):
        raise ValueError("该系统目录不支持预览")
    return target


def read_workspace_preview(workspace_dir: str | Path, rel_path: str) -> dict:
    fp = resolve_safe_file(workspace_dir, rel_path)
    st = fp.stat()
    kind = _classify_ext(fp)
    if kind == "image":
        return {"path": rel_path, "kind": "image", "size": st.st_size}
    if st.st_size > MAX_PREVIEW_BYTES:
        return {"path": rel_path, "kind": "large", "size": st.st_size, "note": "文件超过 512 KB，请点右上角下载查看"}
    raw = fp.read_bytes()
    if b"\x00" in raw[:4096]:
        return {"path": rel_path, "kind": "binary", "size": st.st_size, "note": "二进制文件不支持文本预览，请直接下载"}
    text = raw.decode("utf-8", "replace")
    out: dict = {"path": rel_path, "kind": kind, "size": st.st_size, "content": text}
    if kind == "csv":
        delim = "\t" if fp.suffix.lower() == ".tsv" else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))[:200]
        out["rows"] = [r[:30] for r in rows]
    return out
