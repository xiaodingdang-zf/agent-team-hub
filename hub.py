"""Local-only, SQLite-backed agent handoff service (stdlib only)."""
from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import html
from http.cookies import SimpleCookie
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import adapters as adapters_mod
import extras
import git_ops
import settings as settings_mod
from adapters import Adapter, NETWORK_RE, custom_adapter, production_adapters

def resource_root() -> Path:
    """Return the read-only application resource directory (supports PyInstaller _MEIPASS and source checkout)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


ROOT = resource_root()
INSTANCE_LOCK_ACQUIRE_TIMEOUT = 5.0
INBOX_PARTIAL_GRACE_SECONDS = 5.0
INSTANCE_LOCK_ACQUIRE_INTERVAL = 0.05


def default_runtime_root(
    frozen: bool | None = None,
    platform_name: str | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return default writable runtime root: preserves source-tree ROOT unless frozen or AGENT_HUB_DATA_DIR is set."""
    e = os.environ if env is None else env
    override = str(e.get("AGENT_HUB_DATA_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if is_frozen:
        return settings_mod.default_data_dir(platform_name=platform_name, env=e, home=home)
    return ROOT


def _is_windows() -> bool:
    return os.name == "nt"


def _is_inside_resource_root(target: Path, res_root: Path) -> bool:
    t = target.resolve()
    r = res_root.resolve()
    return t == r or t.is_relative_to(r)


def _acquire_os_file_lock(path: Path) -> int | None:
    """Acquire a non-blocking exclusive OS file lock on `path` (never unlinked).
    Returns the open file descriptor on success, or None if another live holder owns the lock.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    if not _is_windows():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    try:
        if _is_windows():
            import msvcrt  # type: ignore[import-not-found]
            st = os.fstat(fd)
            if st.st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _write_private_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False))
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    if not _is_windows():
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    if not _is_windows():
        os.chmod(path, 0o600)


def _terminate_pid_tree(pid: int) -> bool:
    """Best-effort cross-platform termination of a managed subprocess tree.
    Returns True only when termination succeeded or the process was already gone;
    checks taskkill non-zero exit codes instead of treating invocation as success.
    """
    if not pid or pid <= 0:
        return True
    if _is_windows():
        try:
            res = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            if res.returncode == 0:
                return True
            logging.warning(
                "taskkill failed for pid=%s (rc=%s): %s",
                pid,
                res.returncode,
                (res.stderr or res.stdout or "").strip()[:160],
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logging.warning("taskkill error for pid=%s: %s", pid, exc)
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except ProcessLookupError:
            return True
        except OSError:
            return False
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    if hasattr(os, "killpg"):
        try:
            os.killpg(pid, sigkill)
            return True
        except ProcessLookupError:
            return True
        except (PermissionError, OSError):
            return False
    try:
        os.kill(pid, sigkill)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False
BOUNDARY = ("You are part of a local agent team. Never log in, upload, publish, delete existing files, "
            "drive a GUI, or start an interactive terminal. All required information is in this prompt; "
            "do not read files or call tools except explicitly permitted image Read; answer directly in text. Unless the task asks otherwise, "
            "reply in Simplified Chinese. Return a substantive answer. ")
DEV_ROOT = Path(settings_mod.DEFAULTS["dev_root"])
DEV_TIMEOUT = 1800
DEV_BOUNDARY = ("You are part of a local agent team. Never log in, upload, publish, delete files outside the project directory, "
                "drive a GUI, or start an interactive terminal. "
                "开发模式：你可以在项目目录 {project_dir} 内读写文件、运行命令（如 uv、pytest），只修改该目录内文件；"
                "不得读取 {forbidden}与任何密钥文件；未经批准不做计费 API 调用；"
                "项目目录由 git 管理，平台会在每一步前后自动提交快照：你不要 git push，不要改写或丢弃历史（reset --hard、rebase、checkout -- 等）。"
                "完成后报告真实执行的命令与结果，未执行的不得声称已执行。Unless the task asks otherwise, "
                "reply in Simplified Chinese. Return a substantive answer. ")
HANDOFF = re.compile(r"^HANDOFF:\s*([a-zA-Z0-9_-]+):\s*(.{1,4000})$", re.MULTILINE)
MAX_HOPS = 8
MAX_ATTEMPTS = 3
DISCUSS_MAX_ATTEMPTS = 2  # one automatic retry per discussion turn
DISCUSS_RETRY_BACKOFF = 15
MAX_DISCUSS_MESSAGES = 400
QUESTION_RE = re.compile(r"^[\s>*#_`-]*(需要确认|NEED_CONFIRM)\s*[:：]")
ASK_HINT = ("\n【提问规则】多多哥不是技术人员，很多技术细节他也答不上来，所以：\n"
            "1. 先看目标/任务书和多多哥的补充，里面写明了的不要再问；任务书里「尚未确定」的事项，按其中写的推荐做法执行。\n"
            "2. 能自己合理判断的事（技术方案、格式、命名、文件结构、工具选择、细节取舍等）不要问，直接按最合理的做法完成，"
            "并在回复最后用一行「假设：」开头，逐条列出你替多多哥做的判断（没有就不写）。\n"
            "3. 只有多多哥本人才能决定、且猜错代价大的事（花钱、对外发布、账号、方向性取舍、明显的个人偏好）才提问："
            "整条回复以「需要确认：」开头，最多 3 个问题，每个问题都写成选择题（A/B/C，用大白话），并标出你【推荐】哪个、一句理由。"
            "任务会暂停等他选，他也可能直接回复「按推荐来」。")
RECOMMEND_TEXT = "我不确定，按你标的【推荐】选项来；没标推荐的，按你认为最合理的做法定，并在回复最后用「假设：」写明你的选择。"
BRIEF_ORDER = ("claude", "codex", "minimax", "gemini")
LEADER_KINDS = ("plan", "review", "answer", "report", "chat")
LEADER_CAPS = {
    "claude": "claude：擅长规划、写作、审稿、写代码；开发模式下能读写项目文件、运行命令。",
    "codex": "codex：擅长写代码、改代码、查资料核对事实；开发模式下能读写项目文件、运行命令、联网。",
    "gemini": "gemini（显示名 Antigravity）：擅长调研、长文档；开发模式下只能读写文件，不能运行任何命令。",
    "minimax": "minimax：没有任何工具，不能读写文件、不能联网、不能运行命令；只能根据提示里给它的文字写文字（文案、点子、初稿、整份文档）。开发模式下平台会把它的回复原样存成项目里的 Markdown 文件，平台也会把项目里现有的 Markdown 文档内容附给它。",
}
TOOLLESS = ("minimax",)      # agents that cannot touch files: the hub feeds them docs and saves their reply
MD_NAME = re.compile(r"([\w\u4e00-\u9fff+\-（）()]+\.md)")
LEADER_MAX_SUBTASKS = 8
LEADER_MAX_REWORK = 2       # Leader may send a subtask back this many times before asking 多多哥
LEADER_MAX_ASKS = 2         # worker questions the Leader answers per subtask before escalating
LEADER_MAX_MESSAGES = 240
PLAN_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
VERDICT_RE = re.compile(r"^[\s>*#_`-]*验收(?:结果|结论)?\s*[:：]\s*\**\s*(通过|合格|打回|不通过|驳回|问多多哥|需确认|需要确认)", re.M)
ARENA_PICK_RE = re.compile(r"^\s*[>*#_`-]*推荐方案\s*[:：]\s*\**`?([^\s`*（(：:，,。]+)`?\**", re.M)
ESCALATE_RE = re.compile(r"^[\s>*#_`-]*(需要多多哥确认|需要确认)\s*[:：]")
REDO_MARK = "\n\n【上一版产出】\n"
SUMMARY_TRIGGER = 6000      # transcript chars before the rolling summary kicks in
SUMMARY_KEEP_TAIL = 6       # newest entries always shown verbatim
SUMMARY_BATCH = 4           # fold older entries into the summary this many at a time
SUMMARY_CHUNK = 16000       # max chars of transcript sent to the summarizer per pass
SUMMARY_ORDER = ("minimax", "claude", "codex", "gemini")
CONTINUE_MARK = "\n\n【上一场讨论摘要】\n"
MAX_IMAGE = 10 * 1024 * 1024
MAX_UPLOAD = 20 * 1024 * 1024
IMAGE_EXTS = ("png", "jpg", "webp", "gif")
TEXT_EXTS = ("txt", "md", "csv", "tsv", "json", "yaml", "yml", "xml", "html", "css", "js", "ts", "tsx", "jsx", "py", "sh", "sql", "log", "toml", "ini")
DOC_EXTS = ("pdf", "docx", "doc", "rtf", "odt", "xlsx")
FILE_EXTS = IMAGE_EXTS + TEXT_EXTS + DOC_EXTS
ATTACHMENT = re.compile(r"^[0-9a-f]{32}\.(?:" + "|".join(FILE_EXTS) + r")$")
FILE_TYPES = {"pdf": "application/pdf", "txt": "text/plain", "md": "text/plain", "csv": "text/plain", "tsv": "text/plain", "json": "application/json"}
TASK_ID = re.compile(r"^[0-9a-f]{32}$")
MAX_FILES = 20
VISION_AGENTS = ("codex", "claude", "gemini", "minimax")
IMAGE_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}

def image_kind(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24 and raw[12:16] == b"IHDR": return "png"
    # Many phone/WeChat JPEGs carry trailing data after the EOI marker, so only the SOI header is required.
    if raw.startswith(b"\xff\xd8\xff") and len(raw) >= 128: return "jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")) and len(raw) >= 13: return "gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP" and len(raw) >= 16: return "webp"
    return None


CONVERT_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis")

def convertible_kind(raw: bytes) -> str | None:
    """Image formats agents can't take directly (HEIC/HEIF/AVIF/BMP/TIFF); converted to JPEG with macOS sips."""
    if len(raw) >= 12 and raw[4:8] == b"ftyp" and raw[8:12] in CONVERT_BRANDS: return "heif"
    if raw.startswith(b"BM") and len(raw) >= 26: return "bmp"
    if raw.startswith((b"II*\x00", b"MM\x00*")): return "tiff"
    return None


def sips_jpeg(raw: bytes, max_side: int | None = None) -> bytes:
    """Convert/downscale an image to JPEG with the built-in macOS `sips`. Raises ValueError on failure."""
    import shutil, tempfile
    sips = shutil.which("sips") or ("/usr/bin/sips" if Path("/usr/bin/sips").exists() else None)
    if not sips: raise ValueError("这台机器不能转换这种图片格式，请先另存为 PNG/JPG")
    with tempfile.TemporaryDirectory(prefix="ath-img-") as tmp:
        src, dst = Path(tmp) / "in", Path(tmp) / "out.jpg"
        src.write_bytes(raw)
        cmd = [sips, "-s", "format", "jpeg", "-s", "formatOptions", "85"]
        if max_side: cmd += ["-Z", str(max_side)]
        try:
            subprocess.run(cmd + [str(src), "--out", str(dst)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
            out = dst.read_bytes()
        except (OSError, subprocess.SubprocessError):
            raise ValueError("图片转换失败，请先另存为 PNG/JPG 再上传") from None
    if image_kind(out) != "jpeg": raise ValueError("图片转换失败，请先另存为 PNG/JPG 再上传")
    return out


def normalize_image(raw: bytes) -> tuple[bytes, str] | None:
    """(bytes, kind) for anything we accept as an image, converting/downscaling as needed; None if not an image."""
    kind = image_kind(raw)
    if not kind and convertible_kind(raw):
        raw, kind = sips_jpeg(raw, 2560), "jpeg"
    if not kind: return None
    if len(raw) > MAX_IMAGE and kind != "gif":
        for side in (2560, 1920, 1440):
            raw, kind = sips_jpeg(raw, side), "jpeg"
            if len(raw) <= MAX_IMAGE: break
    if len(raw) > MAX_IMAGE: raise ValueError("图片超过 10 MB")
    return raw, kind


GIT_MARK = "agent-team-hub"
GITIGNORE = ("# 由 Agent Team Hub 创建；大文件和依赖不进快照\n.DS_Store\nnode_modules/\n.venv/\nvenv/\n__pycache__/\n*.pyc\ndist/\nbuild/\n.next/\n*.log\n"
             ".env\n.env.*\n.envrc\n.env_*\n!.env.example\n!.env.sample\n!.env.template\n!.env.dist\n"
             "*.mp4\n*.mov\n*.mkv\n*.avi\n*.wav\n*.mp3\n*.flac\n*.m4a\n*.zip\n*.tar.gz\n*.dmg\n*.psd\n")


def _git(cwd, *args, timeout=60):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", "-c", "user.name=Agent Team Hub", "-c", "user.email=agent-team-hub@localhost", "-c", "commit.gpgsign=false",
                           "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)


def ensure_project_repo(path, protect: list[str] | None = None) -> str:
    """Make sure a dev-mode project dir is a git repo. Returns a short human note.

    Selected local files in `protect` are Git-excluded BEFORE the very first commit; protection failures raise
    ValueError (fail closed) instead of committing.
    """
    p = Path(path)
    try:
        top = _git(p, "rev-parse", "--show-toplevel", timeout=15)
        if top.returncode == 0:
            gitdir = Path(_git(p, "rev-parse", "--absolute-git-dir", timeout=15).stdout.strip() or ".")
            if (gitdir / GIT_MARK).exists(): return "平台管理的 git 仓库：每一步前后自动存快照，可回滚"
            return f"已是你自己的 git 仓库（{top.stdout.strip()}）：平台不自动提交，请自己管理"
        r = _git(p, "init", "-q", timeout=30)
        if r.returncode: return "git 初始化失败，未存快照：" + (r.stderr.strip()[-160:] or "未知原因")
        created_gitignore = not (p / ".gitignore").exists()
        try:
            if created_gitignore:
                (p / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
            gitdir = Path(_git(p, "rev-parse", "--absolute-git-dir", timeout=15).stdout.strip())
            (gitdir / GIT_MARK).write_text("created by Agent Team Hub\n", encoding="utf-8")
            git_ops.protect_local_paths(p, protect)
            git_ops.exclude_sensitive_untracked(p)
            git_ops.assert_protected(p, "初始快照")
        except Exception:
            shutil.rmtree(p / ".git", ignore_errors=True)
            if created_gitignore:
                (p / ".gitignore").unlink(missing_ok=True)
            raise
        _git(p, "add", "-A", timeout=120)
        c = _git(p, "commit", "-q", "--allow-empty", "-m", "[hub] 初始快照", timeout=120)
        if c.returncode: return "已初始化 git，但初始快照失败：" + (c.stderr.strip()[-160:] or "未知原因")
        return "已自动初始化成 git 仓库（平台管理）：每一步前后自动存快照，可回滚"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git 不可用，未存快照（{type(exc).__name__}）"


def git_snapshot(path, message: str) -> bool:
    """Commit everything in a hub-managed repo. No-op for repos the hub did not create. Never raises."""
    p = Path(path)
    try:
        gitdir = _git(p, "rev-parse", "--absolute-git-dir", timeout=15)
        if gitdir.returncode or not (Path(gitdir.stdout.strip()) / GIT_MARK).exists(): return False
        problems = git_ops.verify_protection(p)
        if problems:
            logging.error("git snapshot refused in %s: protected local files not safely excluded (%d issue(s))", p, len(problems))
            return False
        git_ops.exclude_sensitive_untracked(p)
        _git(p, "add", "-A", timeout=120)
        return _git(p, "commit", "-q", "-m", message[:200], timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        logging.warning("git snapshot failed in %s", p); return False


def safe_filename(name: str, fallback: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(name or "")).strip(" .")[:120]
    return name or fallback


def sniff_file(raw: bytes, ext: str) -> bool:
    """Light content check so a renamed binary can't pose as a document."""
    if ext in ("docx", "xlsx", "odt"): return raw.startswith(b"PK\x03\x04")
    if ext == "pdf": return raw.startswith(b"%PDF")
    if ext == "doc": return raw.startswith(b"\xd0\xcf\x11\xe0")
    if ext == "rtf": return raw.lstrip().startswith(b"{\\rtf")
    if ext in TEXT_EXTS:
        if b"\x00" in raw[:8192]: return False
        for enc in ("utf-8-sig", "gb18030"):
            try: raw.decode(enc); return True
            except UnicodeDecodeError: pass
        return False
    return False


def extract_text(path: Path) -> str | None:
    """Best-effort plain text for an uploaded document; None when it can't be read here."""
    ext = path.suffix[1:].lower()
    try:
        if ext in TEXT_EXTS:
            raw = path.read_bytes()
            for enc in ("utf-8-sig", "gb18030"):
                try: return raw.decode(enc)
                except UnicodeDecodeError: pass
            return None
        if ext in ("docx", "doc", "rtf", "odt"):
            try:
                p = subprocess.run(["/usr/bin/textutil", "-convert", "txt", "-stdout", str(path)], capture_output=True, timeout=60)
                if p.returncode == 0 and p.stdout.strip(): return p.stdout.decode("utf-8", errors="replace")
            except (OSError, subprocess.SubprocessError): pass
            if ext == "docx":   # textutil missing (non-mac): read the XML directly
                import zipfile
                with zipfile.ZipFile(path) as z: xml = z.read("word/document.xml").decode("utf-8", errors="replace")
                xml = re.sub(r"</w:p>", "\n", xml)
                return html.unescape(re.sub(r"<[^>]+>", "", xml))
            return None
        if ext == "xlsx":
            import zipfile
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                shared = []
                if "xl/sharedStrings.xml" in names:
                    for si in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8", errors="replace"), re.S):
                        shared.append(html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
                out = []
                for sheet in sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))[:5]:
                    out.append(f"## {sheet.rsplit('/', 1)[-1][:-4]}")
                    for row in re.findall(r"<row[^>]*>(.*?)</row>", z.read(sheet).decode("utf-8", errors="replace"), re.S)[:400]:
                        cells = []
                        for attrs, body in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                            v = re.search(r"<v>(.*?)</v>", body, re.S)
                            t = re.search(r"<t[^>]*>(.*?)</t>", body, re.S)
                            if 't="s"' in attrs and v: cells.append(shared[int(v.group(1))] if v.group(1).isdigit() and int(v.group(1)) < len(shared) else "")
                            elif t: cells.append(html.unescape(t.group(1)))
                            elif v: cells.append(v.group(1))
                            else: cells.append("")
                        out.append("\t".join(cells))
                return "\n".join(out)
        if ext == "pdf":
            import shutil
            tool = shutil.which("pdftotext")
            if tool:
                p = subprocess.run([tool, "-layout", str(path), "-"], capture_output=True, timeout=60)
                if p.returncode == 0 and p.stdout.strip(): return p.stdout.decode("utf-8", errors="replace")
            return None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
        return None
    return None


def validate_project_dir(value, dev_root: Path = DEV_ROOT, forbidden: tuple[Path, ...] = (ROOT,), create: bool = True) -> str:
    """Return '' (non-dev) or a resolved absolute path under dev_root; raise ValueError otherwise."""
    if value is None: return ""
    if not isinstance(value, str): raise ValueError("project_dir must be a string")
    value = value.strip()
    if not value: return ""
    if len(value) > 1000 or "\x00" in value: raise ValueError("Invalid project_dir")
    raw = Path(value).expanduser() if value.startswith("~") else Path(value)
    if not raw.is_absolute(): raise ValueError("project_dir must be an absolute path")
    try:
        path, base = raw.resolve(), Path(dev_root).resolve()
    except (OSError, RuntimeError) as exc: raise ValueError("Invalid project_dir") from exc
    if path == base or not path.is_relative_to(base):
        raise ValueError(f"project_dir must be inside {base}/")
    for bad in forbidden:
        bad = Path(bad).resolve()
        if path == bad or path.is_relative_to(bad) or bad.is_relative_to(path):
            raise ValueError("project_dir cannot be the hub's own directory")
    if path.exists() and not path.is_dir(): raise ValueError("project_dir exists and is not a directory")
    if create: path.mkdir(parents=True, exist_ok=True)
    return str(path)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Hub:
    def __init__(self, root: Path | None = None, adapters: dict[str, Adapter] | None = None, start_scheduler: bool = True):
        self.resource_root = resource_root()
        self.root = Path(default_runtime_root() if root is None else root).resolve()
        if getattr(sys, "frozen", False) and _is_inside_resource_root(self.root, self.resource_root):
            raise ValueError("Refusing to write runtime data into read-only packaged resource directory or its subdirectory")
        self._instance_id = secrets.token_hex(16)
        self.root.mkdir(parents=True, exist_ok=True)
        for d in ("runs", "inbox", "inbox/processed", "inbox/rejected", "logs"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        if getattr(sys, "frozen", False) and not _is_windows():
            os.chmod(self.root, 0o700)
            for d in ("runs", "inbox", "inbox/processed", "inbox/rejected", "logs"):
                os.chmod(self.root / d, 0o700)
        self._is_prod = adapters is None
        if adapters is None:   # production: user settings + custom AIs from ~/.config/agent-team-hub
            self.settings = settings_mod.load()
            self.custom = {a["name"]: a for a in self.settings["custom_agents"]}
            adapters = production_adapters()
            for spec in self.custom.values():
                try: adapters[spec["name"]] = custom_adapter(spec, settings_mod.key_file(spec["name"]))
                except ValueError: logging.warning("Skipping bad custom agent %s", spec["name"])
            self.dev_root = Path(self.settings["dev_root"])
            adapters_mod.OWNER_NAME = self.settings["owner_name"]
            adapters_mod.set_forbidden(self.settings["forbidden_paths"])
        else:                  # tests: defaults, nothing read from the user's machine
            self.settings = dict(settings_mod.DEFAULTS, custom_agents=[], max_rework=LEADER_MAX_REWORK)
            self.custom = {}
            self.dev_root = DEV_ROOT
        self.adapters = adapters
        self.lock = threading.RLock()
        self.active: set[str] = set()
        self.stop_event = threading.Event()
        self._live: dict[str, dict] = {}
        self._event_cond = threading.Condition()
        self._event_seq = 0
        self._sse_wake_gen = 0
        self._event_buf: collections.deque[tuple[int, str, dict]] = collections.deque(maxlen=256)
        self._notified_states: dict[str, str] = {}
        self._remote_server: ThreadingHTTPServer | None = None
        self._remote_port_bound: int = 0
        self._remote_host_bound: str = ""
        self._remote_mode_bound: str = ""
        self._remote_bearer_hash: str | None = None
        self._pair_state: dict | None = None
        self._pair_rate: dict[str, list[float]] = {}
        self._remote_sessions: dict[str, dict] = settings_mod.load_remote_sessions(self._sessions_dir())
        (
            self._revoked_bearer_hashes,
            self._bearer_revocation_fail_closed,
            self._bearer_revocation_reason,
        ) = settings_mod.load_revoked_bearer_state(self._sessions_dir())
        if self._bearer_revocation_fail_closed:
            logging.warning("CLI Bearer revocation fail-closed active: %s", self._bearer_revocation_reason)
        self._sessions_dirty_at: float = 0.0
        self.db = sqlite3.connect(self.root / "hub.sqlite3", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        if getattr(sys, "frozen", False) and not _is_windows():
            for db_f in (self.root / "hub.sqlite3", self.root / "hub.sqlite3-wal", self.root / "hub.sqlite3-shm"):
                if db_f.exists():
                    os.chmod(db_f, 0o600)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (
          id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, agents TEXT NOT NULL,
          mode TEXT NOT NULL, initiator TEXT NOT NULL, status TEXT NOT NULL,
          created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT);
        CREATE TABLE IF NOT EXISTS messages (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
          prompt TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          hop INTEGER NOT NULL, step_index INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0,
          started_at TEXT, finished_at TEXT, duration REAL, output TEXT, stderr_tail TEXT,
          artifact_path TEXT, pid INTEGER, FOREIGN KEY(task_id) REFERENCES tasks(id));
        CREATE INDEX IF NOT EXISTS messages_queue ON messages(status,available_at);
        CREATE TABLE IF NOT EXISTS agents (
          name TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT, checked_at TEXT);
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS schedules (
          id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, agents TEXT NOT NULL,
          mode TEXT NOT NULL, leader TEXT NOT NULL DEFAULT '', project_dir TEXT NOT NULL DEFAULT '',
          use_worktree INTEGER NOT NULL DEFAULT 0, verify_cmd TEXT NOT NULL DEFAULT '',
          spec TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, next_run_at REAL NOT NULL DEFAULT 0,
          last_run_at TEXT NOT NULL DEFAULT '', last_task_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
        """)
        for table, columns in {
            "tasks": {"round": "INTEGER NOT NULL DEFAULT 0", "round_limit": "INTEGER NOT NULL DEFAULT 0", "removed_agents": "TEXT NOT NULL DEFAULT '[]'", "summary": "TEXT NOT NULL DEFAULT ''", "summary_upto": "REAL NOT NULL DEFAULT -1",
                      "confirm_steps": "INTEGER NOT NULL DEFAULT 0", "notes": "TEXT NOT NULL DEFAULT '[]'", "pending_mid": "TEXT", "pending_kind": "TEXT", "project_dir": "TEXT NOT NULL DEFAULT ''", "git_note": "TEXT NOT NULL DEFAULT ''",
                      "leader": "TEXT NOT NULL DEFAULT ''", "plan": "TEXT NOT NULL DEFAULT ''", "files": "TEXT NOT NULL DEFAULT '[]'", "plan_index": "INTEGER NOT NULL DEFAULT 0", "source_chat": "TEXT NOT NULL DEFAULT ''",
                      "worktree_dir": "TEXT NOT NULL DEFAULT ''", "worktree_branch": "TEXT NOT NULL DEFAULT ''", "base_commit": "TEXT NOT NULL DEFAULT ''",
                      "verify_cmd": "TEXT NOT NULL DEFAULT ''", "merge_status": "TEXT NOT NULL DEFAULT ''", "arena_meta": "TEXT NOT NULL DEFAULT '{}'",
                      "auto_meta": "TEXT NOT NULL DEFAULT '{}'", "model_overrides": "TEXT NOT NULL DEFAULT '{}'", "agent_sessions": "TEXT NOT NULL DEFAULT '{}'", "archived": "INTEGER NOT NULL DEFAULT 0", "inherit_files": "TEXT NOT NULL DEFAULT '[]'"},
            "messages": {"round": "INTEGER NOT NULL DEFAULT 0", "speaker": "TEXT", "visible_transcript_hash": "TEXT", "event_at": "REAL", "attachments": "TEXT NOT NULL DEFAULT '[]'", "kind": "TEXT NOT NULL DEFAULT ''", "sub_index": "INTEGER NOT NULL DEFAULT -1",
                         "verify_result": "TEXT NOT NULL DEFAULT ''", "usage_json": "TEXT NOT NULL DEFAULT ''", "tools_json": "TEXT NOT NULL DEFAULT '[]'", "pinned": "INTEGER NOT NULL DEFAULT 0", "model_used": "TEXT NOT NULL DEFAULT ''"},
            "schedules": {"model_overrides": "TEXT NOT NULL DEFAULT '{}'", "inherit_files": "TEXT NOT NULL DEFAULT '[]'"},
            "agents": {"reason": "TEXT NOT NULL DEFAULT ''"},
        }.items():
            existing = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            for column, definition in columns.items():
                if column not in existing:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN "{column}" {definition}')
        self.db.execute(
            "UPDATE agents SET reason='provider_rejected' WHERE status='unavailable' AND reason='' "
            "AND (detail LIKE 'Provider rejected%' OR detail='Use manual model ping to confirm provider access')"
        )
        self.db.execute("UPDATE agents SET reason='auth' WHERE status='needs_login' AND reason=''")
        first_seen = {name for name in self.adapters if not self.db.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone()}
        self._recover_running()
        self._check_agents()
        initial_path = self.root / "config" / "initial-agent-status.json"
        if not initial_path.exists():
            initial_path = self.resource_root / "config" / "initial-agent-status.json"
        if initial_path.exists():
            initial = json.loads(initial_path.read_text(encoding="utf-8"))
            for name in first_seen:
                if name in initial and name in self.adapters:
                    item = initial[name]
                    ist = str(item.get("status") or "")
                    idet = str(item.get("detail") or "")
                    ireason = (
                        "auth" if ist == "needs_login"
                        else ("provider_rejected" if ist == "unavailable" and ("reject" in idet.lower() or "ping" in idet.lower())
                              else ("probe_failed" if ist == "unavailable" else ""))
                    )
                    self.db.execute("UPDATE agents SET status=?,detail=?,reason=? WHERE name=?", (ist, idet, ireason, name))
        self._heartbeat()
        self._catalog_cache_path = self.root / "model_catalog_cache.json"
        import providers as providers_mod
        providers_mod.configure_catalog_cache(self._catalog_cache_path)
        self.thread = None
        if start_scheduler:
            self.thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
            self.thread.start()
            gem_ad = self.adapters.get("gemini")
            if (
                (gem_ad and gem_ad.command and Path(gem_ad.command[0]).name.lower() == "agy" and Path(gem_ad.command[0]).is_file())
                or self._is_prod
            ):
                threading.Thread(target=self._warm_cli_models, daemon=True).start()
            if self._is_prod and self.settings.get("remote_enabled"):
                try:
                    self._sync_remote_server(
                        True,
                        int(self.settings.get("remote_port") or 8788),
                        bind_mode=str(self.settings.get("remote_bind_mode") or "tailscale"),
                        bind_host=str(self.settings.get("remote_bind_host") or ""),
                    )
                except ValueError as exc:
                    logging.warning("Remote companion auto-start skipped (fail-closed): %s", exc)
                except Exception:
                    logging.exception("Failed to auto-start remote companion listener")

    def _warm_cli_models(self):
        try:
            changed = False
            gem_ad = self.adapters.get("gemini")
            if gem_ad and gem_ad.command and Path(gem_ad.command[0]).name.lower() == "agy" and Path(gem_ad.command[0]).is_file():
                adapters_mod.refresh_cli_models(gem_ad.command[0], "agy")
                changed = True
            if self._is_prod and os.environ.get("HUB_TEST_MODE") != "1":
                import providers as providers_mod
                if providers_mod.refresh_public_catalog(self._catalog_cache_path, force=False):
                    changed = True
            if changed:
                self._emit_event("refresh", {})
        except Exception:
            pass

    def _remember_models(self, model_map: dict[str, str]):
        if not model_map:
            return
        saved = dict(self.settings.get("saved_models") or {})
        changed = False
        for ag, mid in model_map.items():
            if not settings_mod.valid_model_id(mid):
                continue
            cur = list(saved.get(ag) or [])
            if mid not in cur:
                saved[ag] = ([mid] + cur)[:60]
                changed = True
        if changed:
            self.settings["saved_models"] = saved
            try:
                settings_mod.save(self.settings)
            except OSError:
                pass

    def _resolve_model(self, task, agent_name: str) -> tuple[str, str]:
        """Return (override_to_pass, display_model_used)."""
        overrides = {}
        if task:
            try:
                overrides = json.loads(task["model_overrides"] or "{}") or {}
            except (TypeError, ValueError, IndexError):
                overrides = {}
        ov = str(overrides.get(agent_name) or "").strip()
        if not settings_mod.valid_model_id(ov):
            ov = ""
        dm = str((self.settings.get("default_models") or {}).get(agent_name) or "").strip()
        if not settings_mod.valid_model_id(dm):
            dm = ""
        chosen = ov or dm
        if chosen:
            return chosen, chosen
        spec = self.custom.get(agent_name)
        if spec and spec.get("type") == "openai" and spec.get("model"):
            return "", str(spec["model"])
        info = adapters_mod.discover_agent_models(agent_name, self.adapters.get(agent_name), spec)
        return "", info.get("native_default") or ""

    def _emit_event(self, kind: str, payload: dict):
        with self._event_cond:
            self._event_seq += 1
            self._event_buf.append((self._event_seq, kind, payload))
            self._event_cond.notify_all()

    def _maybe_notify_webhook(self, task_id: str):
        with self.lock:
            row = self.db.execute("SELECT title,mode,status,pending_kind FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row or row["mode"] == "discuss":
                return
            st = row["status"]
            sig = f"{st}:{row['pending_kind'] or ''}"
            if self._notified_states.get(task_id) == sig or st not in ("waiting_user", "done", "failed", "hop_limit"):
                return
            self._notified_states[task_id] = sig
            title = row["title"]
            pkind = row["pending_kind"] or ""
        wh = settings_mod.load_webhook()
        if not wh:
            return
        labels = {
            "waiting_user": f"⏸ 等你拍板（{'AI 提问' if pkind == 'question' else '竞技场选优' if pkind == 'arena' else '步骤确认'}）",
            "done": "✅ 任务已完成",
            "failed": "❌ 任务异常暂停",
            "hop_limit": "⚠️ 达到步数上限暂停",
        }
        threading.Thread(
            target=settings_mod.send_webhook,
            args=(wh, labels.get(st, st), f"任务：{title}\nID：{task_id[:12]}"),
            kwargs={"extra": {"task_id": task_id, "status": st}},
            daemon=True,
        ).start()

    def _active_dir(self, task, agent_name: str = "") -> str:
        if not task or not task["project_dir"]:
            return ""
        if task["mode"] == "arena" and agent_name:
            meta = self._arena_of(task)
            wt = ((meta.get("slots") or {}).get(agent_name) or {}).get("worktree_dir") or ""
            if wt:
                return wt
        return task["worktree_dir"] or task["project_dir"]

    @staticmethod
    def _arena_of(task) -> dict:
        try:
            d = json.loads(task["arena_meta"] or "{}")
            return d if isinstance(d, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _save_arena(self, task_id: str, meta: dict):
        self.db.execute("UPDATE tasks SET arena_meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), task_id))

    @staticmethod
    def _auto_of(task) -> dict:
        try:
            d = json.loads(task["auto_meta"] or "{}")
            return d if isinstance(d, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _save_auto(self, task_id: str, meta: dict):
        self.db.execute("UPDATE tasks SET auto_meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), task_id))

    def _pick_router_agent(self, pool: list[str], preferred: str = "", has_dev: bool = False) -> str:
        if preferred and preferred in pool:
            return preferred
        tool_agents = [a for a in pool if not self._toolless(a)]
        for fav in ("claude", "codex", "gemini"):
            if fav in tool_agents:
                return fav
        if tool_agents:
            return tool_agents[0]
        for fav in ("claude", "codex", "deepseek", "kimi", "qwen", "glm", "minimax"):
            if fav in pool:
                return fav
        return pool[0]

    @staticmethod
    def _workspace_brief(project_dir: str) -> str:
        if not project_dir:
            return ""
        root = Path(project_dir)
        if not root.is_dir():
            return f"开发项目目录（将自动创建）：{project_dir}"
        skip = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target"}
        entries: list[str] = []
        try:
            for p in sorted(root.iterdir(), key=lambda x: x.name):
                if p.name in skip or p.name.startswith(".agent-team-hub") or git_ops.is_local_env_file(p.name):
                    continue
                if p.is_file():
                    entries.append(p.name)
                elif p.is_dir():
                    sub = [c.name for c in sorted(p.iterdir(), key=lambda x: x.name)[:10] if c.name not in skip]
                    entries.append(f"{p.name}/ ({', '.join(sub[:5])}{'…' if len(sub) > 5 else ''})")
                if len(entries) >= 28:
                    break
        except OSError:
            pass
        return f"开发项目目录：{project_dir}\n目录结构概览：{'、'.join(entries) if entries else '（空目录）'}"

    def _recover_running(self):
        with self.lock:
            rows = self.db.execute("SELECT id,to_agent,attempts,pid FROM messages WHERE status='running'").fetchall()
            for m in rows:
                pid = m["pid"]
                adapter = self.adapters.get(m["to_agent"])
                if pid and adapter and adapter.command and not _is_windows():
                    try:
                        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], stdin=subprocess.DEVNULL,
                                             capture_output=True, text=True, timeout=3).stdout
                        marker = Path(adapter.command[0]).name
                        if hasattr(os, "getpgid") and os.getpgid(pid) == pid and (marker in cmd or "fake_agent.py" in cmd):
                            _terminate_pid_tree(pid)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                status = "queued" if m["attempts"] < MAX_ATTEMPTS else "failed"
                self.db.execute("UPDATE messages SET status=?,pid=NULL,available_at=?,stderr_tail=? WHERE id=?",
                                (status, time.time(), "Service restart recovered an interrupted invocation", m["id"]))
                if status == "failed":
                    self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=(SELECT task_id FROM messages WHERE id=?)", (now(), m["id"]))

    def _check_agents(self):
        for name, adapter in self.adapters.items():
            status, detail = adapter.check()
            reason = "auth" if status == "needs_login" else ("probe_failed" if status == "unavailable" else "")
            with self.lock:
                old = self.db.execute("SELECT status, detail, reason FROM agents WHERE name=?", (name,)).fetchone()
                if old and (
                    old["status"] == "needs_login"
                    or (old["status"] == "unavailable" and (old["reason"] or "") == "provider_rejected")
                ):
                    status, detail, reason = old["status"], old["detail"], (old["reason"] or ("auth" if old["status"] == "needs_login" else "provider_rejected"))
                self.db.execute(
                    "INSERT INTO agents(name,status,detail,checked_at,reason) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET status=excluded.status,detail=excluded.detail,checked_at=excluded.checked_at,reason=excluded.reason",
                    (name, status, detail, now(), reason),
                )

    def _heartbeat(self):
        with self.lock:
            self.db.execute("INSERT INTO meta(key,value) VALUES('heartbeat',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now(),))

    def attachment_paths(self, task_id: str, names: list[str]) -> list[Path]:
        if not TASK_ID.fullmatch(task_id) or not isinstance(names, list) or len(names) > MAX_FILES or len(set(names)) != len(names):
            raise ValueError("Invalid attachments")
        paths = []
        base = (self.root / "runs" / task_id / "attachments").resolve()
        if not base.is_relative_to((self.root / "runs").resolve()) or base.is_symlink(): raise ValueError("Invalid attachment path")
        for name in names:
            if not isinstance(name, str) or not ATTACHMENT.fullmatch(name): raise ValueError("Invalid attachment id")
            path = self.root / "runs" / task_id / "attachments" / name
            if not path.resolve().is_relative_to(base) or not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_UPLOAD:
                raise ValueError("Attachment absent or invalid")
            paths.append(path)
        return paths

    def upload(self, task_id: str, raw: bytes, declared_type: str, filename: str = "") -> str:
        if not TASK_ID.fullmatch(task_id): raise ValueError("Invalid task id")
        if not raw or len(raw) > MAX_UPLOAD: raise ValueError("文件为空或超过 20 MB")
        # File contents decide the type; the browser's declared type / extension is only a hint.
        image = normalize_image(raw)
        if image:
            raw, kind = image
            ext = "jpg" if kind == "jpeg" else kind
            if Path(str(filename)).suffix.lower() in (".heic", ".heif", ".avif", ".bmp", ".tif", ".tiff"):
                filename = Path(str(filename)).stem + "." + ext
        else:
            ext = Path(str(filename)).suffix[1:].lower()
            if ext not in TEXT_EXTS + DOC_EXTS: raise ValueError("不支持这种文件：支持图片、PDF、Word、Excel、txt/md/csv/json 和常见代码文件")
            if not sniff_file(raw, ext): raise ValueError("文件内容和扩展名对不上")
        with self.lock:
            task = self.db.execute("SELECT mode,status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task and task["mode"] == "discuss" and task["status"] not in ("queued", "running", "waiting_user", "failed", "hop_limit"):
                raise ValueError("Discussion is not active")
            if task and task["status"] == "cancelled": raise ValueError("任务已取消")
            folder = self.root / "runs" / task_id / "attachments"
            if not folder.resolve().is_relative_to((self.root / "runs").resolve()): raise ValueError("Invalid attachment path")
            folder.mkdir(parents=True, exist_ok=True)
            name = uuid.uuid4().hex + "." + ext
            fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out: out.write(raw)
            (folder / (name + ".name")).write_text(safe_filename(filename, name), encoding="utf-8")
            return name

    def display_name(self, path: Path) -> str:
        try: return (path.parent / (path.name + ".name")).read_text(encoding="utf-8").strip() or path.name
        except OSError: return path.name

    def files_text(self, task_id: str, names: list, limit: int = 20000, copied: dict | None = None) -> str:
        """Readable block for prompts: extracted text of uploaded documents (images and unreadable PDFs are only listed)."""
        parts, size = [], 0
        for path in self.attachment_paths(task_id, names) if names else []:
            label, ext = self.display_name(path), path.suffix[1:]
            where = f"（原件已复制到项目目录 {copied[path.name]}）" if copied and path.name in copied else ""
            if ext in IMAGE_EXTS: parts.append(f"[图片：{label}]{where}"); continue
            text = extract_text(path)
            if text is None:
                parts.append(f"[附件：{label}，这里无法转成文字]{where}"); continue
            piece = f"===== 附件：{label} {where}=====\n{text if len(text) <= 8000 else text[:5000] + chr(10) + '[中间省略]' + chr(10) + text[-2500:]}"
            if size + len(piece) > limit: parts.append(f"[附件：{label}，内容过长已省略]{where}"); continue
            parts.append(piece); size += len(piece)
        return "\n".join(parts)

    def _copy_to_project(self, task, names: list, target_dir: str = "") -> dict:
        """Dev mode: put the originals under <project>/资料/ so agents with file tools can open them."""
        out = {}
        active = target_dir or self._active_dir(task)
        if not active or not names: return out
        dest = Path(active) / "资料"
        try: dest.mkdir(parents=True, exist_ok=True)
        except OSError: return out
        for path in self.attachment_paths(task["id"], names):
            label = safe_filename(self.display_name(path), path.name)
            target = dest / label
            n = 1
            while target.exists() and target.read_bytes() != path.read_bytes():
                target = dest / f"{Path(label).stem}-{n}{Path(label).suffix}"; n += 1
            try:
                if not target.exists(): target.write_bytes(path.read_bytes())
                out[path.name] = f"资料/{target.name}"
            except OSError: pass
        return out

    def _files_ctx(self, task) -> str:
        names = json.loads(task["files"] or "[]") if "files" in task.keys() else []
        if not names: return ""
        try:
            copied = {p.name: f"资料/{safe_filename(self.display_name(p), p.name)}" for p in self.attachment_paths(task["id"], names)} if task["project_dir"] else None
            return "\n\n【多多哥提供的文件】\n" + self.files_text(task["id"], names, copied=copied)
        except ValueError: return ""

    def _max_discuss_agents(self) -> int:
        try:
            return max(2, min(16, int(self.settings.get("max_discuss_agents") or 6)))
        except (TypeError, ValueError):
            return 6

    def _max_task_agents(self) -> int:
        try:
            return max(2, min(20, int(self.settings.get("max_task_agents") or 8)))
        except (TypeError, ValueError):
            return 8

    def _subtask_cap(self) -> int:
        return max(LEADER_MAX_SUBTASKS, self._max_task_agents())

    def _max_rework(self) -> int:
        try:
            return max(1, min(10, int(self.settings.get("max_rework") or LEADER_MAX_REWORK)))
        except (TypeError, ValueError):
            return LEADER_MAX_REWORK

    @staticmethod
    def _parse_verdict(output: str) -> str:
        head = "\n".join((output or "").splitlines()[:20])
        m = VERDICT_RE.search(head)
        if not m:
            return ""
        raw = m.group(1)
        if raw in ("通过", "合格"):
            return "通过"
        if raw in ("打回", "不通过", "驳回"):
            return "打回"
        return "问多多哥"

    def list_worktree_candidates(self, raw_dir: str) -> dict:
        if not raw_dir or not str(raw_dir).strip():
            return {"project_dir": "", "dependency_dirs": [], "has_worktreeinclude": False, "candidates": []}
        pdir = validate_project_dir(raw_dir, self.dev_root, (ROOT, self.root), create=False)
        return git_ops.discover_local_worktree_candidates(pdir)

    def create_task(self, title: str, goal: str, agents: list[str], mode: str, initiator: str = "local", rounds: int = 2, task_id: str | None = None, attachments: list[str] | None = None, confirm_steps: bool = False, project_dir: str | None = None, leader: str | None = None, source_chat: str | None = None, use_worktree: bool = False, verify_cmd: str = "", model_overrides: dict | None = None, inherit_files: list[str] | None = None) -> str:
        title, goal, initiator = str(title).strip(), str(goal).strip(), str(initiator).strip()
        if not title or len(title) > 200 or not goal or len(goal) > 20000 or not initiator or len(initiator) > 100:
            raise ValueError("Invalid title, goal, or initiator")
        clean_models = settings_mod.validate_model_map(model_overrides)
        max_d, max_t = self._max_discuss_agents(), self._max_task_agents()
        cap = max_d if mode in ("discuss", "arena") else max_t
        if mode not in ("pipeline", "relay", "discuss", "leader", "arena", "auto") or not isinstance(agents, list) or len(set(agents)) != len(agents):
            raise ValueError("Invalid mode or agent list")
        auto_all_pool = False
        if mode != "auto" and not agents:
            raise ValueError("Invalid mode or agent list")
        if len(agents) > cap:
            raise ValueError(f"当前模式最多选 {cap} 位 AI（可在右上角「设置」里调高上限）")
        if mode == "arena" and len(agents) < 2:
            raise ValueError("竞技场（PK）模式请至少选 2 位参赛 AI")
        if mode == "discuss" and (type(rounds) is not int or not 1 <= rounds <= 4):
            raise ValueError("Invalid discussion rounds")
        names = attachments or []
        if task_id is not None and not TASK_ID.fullmatch(task_id):
            raise ValueError("Invalid task id")
        if mode == "discuss" and project_dir not in (None, ""): raise ValueError("Dev mode is only for tasks, not discussions")
        leader = str(leader or "").strip()
        contenders = list(agents) if mode == "arena" else []
        if mode == "leader":
            if not leader: raise ValueError("Leader 模式要先选一位 Leader")
            if leader not in agents: agents = list(agents) + [leader]
            if len(agents) > max_t + 1: raise ValueError(f"Leader 模式最多 {max_t} 位组员（可在「设置」调高）")
        elif mode == "arena":
            if not leader: leader = contenders[0]
            if leader not in agents: agents = list(agents) + [leader]
        elif mode != "auto" and leader:
            raise ValueError("Only Leader mode takes a leader")
        source_chat = str(source_chat or "").strip()
        if source_chat and (mode == "discuss" or not TASK_ID.fullmatch(source_chat)): raise ValueError("Invalid source chat")
        project_dir = validate_project_dir(project_dir, self.dev_root, (ROOT, self.root), create=False) if mode != "discuss" else ""
        verify_cmd = str(verify_cmd or "").strip()
        if len(verify_cmd) > 500 or "\x00" in verify_cmd:
            raise ValueError("验收命令格式无效（上限 500 字符）")
        if verify_cmd and not project_dir:
            raise ValueError("只有填写了项目目录（开发模式）才能配置自动验收命令")
        clean_inherit = git_ops.validate_inherit_files(inherit_files)
        if clean_inherit and not project_dir:
            raise ValueError("只有填写了项目目录才能选择继承本地文件")
        if clean_inherit and mode != "arena" and not use_worktree:
            raise ValueError("未开启 Git Worktree 沙盒时无需选择继承本地文件")
        with self.lock:
            if task_id and self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone(): raise ValueError("Task id exists")
            if names: self.attachment_paths(task_id, names)
            if mode == "auto" and not agents:
                auto_all_pool = True
                agents = [
                    r["name"]
                    for r in self.db.execute("SELECT name, status FROM agents ORDER BY name")
                    if r["name"] in self.adapters and r["status"] in ("available", "busy")
                ][:max_t]
                if not agents:
                    raise ValueError("当前没有可用的 AI 成员，请先在「设置」中添加或登录至少一位 AI")
            else:
                for name in agents:
                    row = self.db.execute("SELECT status FROM agents WHERE name=?", (name,)).fetchone()
                    if name not in self.adapters or not row or row["status"] in ("manual", "unavailable", "needs_login"):
                        raise ValueError(f"Agent {name} is unavailable")
            if mode == "auto":
                leader = self._pick_router_agent(agents, leader, bool(project_dir))
                if leader not in agents:
                    agents = list(agents) + [leader]
            task_id, message_id = task_id or uuid.uuid4().hex, uuid.uuid4().hex
        git_note = ""
        worktree_dir = worktree_branch = base_commit = ""
        arena_meta: dict = {}
        auto_meta: dict = (
            {"requested": True, "routed": False, "auto_all": auto_all_pool, "pool": list(agents), "router": leader, "tried": [leader], "use_worktree": bool(use_worktree)}
            if mode == "auto"
            else {}
        )
        if project_dir:
            Path(project_dir).mkdir(parents=True, exist_ok=True)
            if clean_inherit:
                clean_inherit = git_ops.validate_inherit_files(clean_inherit, project_dir)
            git_note = ensure_project_repo(project_dir, protect=clean_inherit)
            git_ops.protect_local_paths(project_dir, clean_inherit)
            git_ops.assert_protected(project_dir, "任务开始前快照")
            git_snapshot(project_dir, f"[hub] 任务开始前：{title[:60]}")
            info = git_ops.repo_info(project_dir)
            base_commit = info.get("head") or ""
            if mode == "arena":
                slots = {}
                created_wts: list[dict] = []
                try:
                    for c in contenders:
                        wt = git_ops.create_worktree(project_dir, self.root, task_id, suffix=c, inherit_files=clean_inherit)
                        created_wts.append(wt)
                        slots[c] = {"worktree_dir": wt["worktree_dir"], "branch": wt["branch"], "base_commit": wt["base_commit"], "status": "queued"}
                except Exception:
                    for wt_done in created_wts:
                        git_ops.cleanup_worktree(project_dir, wt_done["worktree_dir"])
                        git_ops.run_git(project_dir, "branch", "-D", wt_done["branch"], timeout=15)
                    raise
                arena_meta = {"contenders": contenders, "judge": leader, "slots": slots, "winner": "", "recommended": ""}
                inh_tag = f"；已按选择复制本地文件：{', '.join(clean_inherit[:5])}" if clean_inherit else "；默认未复制 .env* 与本地私有文件"
                git_note = f"竞技场隔离沙盒：已为 {', '.join(contenders)} 各创建独立 Git Worktree 分支并行开发{inh_tag}"
            elif use_worktree and mode != "auto":
                wt = git_ops.create_worktree(project_dir, self.root, task_id, inherit_files=clean_inherit)
                worktree_dir, worktree_branch, base_commit, git_note = wt["worktree_dir"], wt["branch"], wt["base_commit"], wt["note"]
        elif mode == "arena":
            arena_meta = {"contenders": contenders, "judge": leader, "slots": {c: {"status": "queued"} for c in contenders}, "winner": "", "recommended": ""}
        with self.lock:
            self._remember_models(clean_models)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO tasks(id,title,goal,agents,mode,initiator,status,created_at,round,round_limit,confirm_steps,project_dir,worktree_dir,worktree_branch,base_commit,verify_cmd,arena_meta,auto_meta,model_overrides,inherit_files) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (task_id, title, goal, json.dumps(agents), mode, initiator, "queued", now(), 1 if mode == "discuss" else 0, rounds if mode == "discuss" else 0,
                                 1 if (confirm_steps is True and mode != "discuss") else 0, project_dir, worktree_dir, worktree_branch, base_commit, verify_cmd, json.dumps(arena_meta, ensure_ascii=False), json.dumps(auto_meta, ensure_ascii=False), json.dumps(clean_models, ensure_ascii=False), json.dumps(clean_inherit, ensure_ascii=False)))
                if git_note: self.db.execute("UPDATE tasks SET git_note=? WHERE id=?", (git_note, task_id))
                if names and mode != "discuss": self.db.execute("UPDATE tasks SET files=? WHERE id=?", (json.dumps(names), task_id))
                if names and mode == "discuss":
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at,attachments) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (uuid.uuid4().hex, task_id, "多多哥", "", goal, "done", 0, 1, "多多哥", goal, now(), time.time(), json.dumps(names)))
                if source_chat:
                    chat = self.db.execute("SELECT * FROM tasks WHERE id=? AND mode='discuss'", (source_chat,)).fetchone()
                    if not chat: raise ValueError("Source chat not found")
                    self.db.execute("UPDATE tasks SET source_chat=? WHERE id=?", (source_chat, task_id))
                    note = f"本场讨论已整理成任务书，转为任务「{title[:80]}」" + ("，由系统智能自评复杂度并编排团队" if mode == "auto" else (f"，由 {leader} 担任 Leader 拆活、派活、验收" if mode == "leader" else "")) + "。"
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (uuid.uuid4().hex, source_chat, "系统", "", "", "done", 0, chat["round"], "系统", note, now(), time.time()))
                if mode == "auto":
                    self.db.execute("UPDATE tasks SET leader=? WHERE id=?", (leader, task_id))
                    row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (message_id, task_id, initiator, leader, self._auto_triage_prompt(row, agents), "queued", 1, 0, "triage", -1))
                elif mode == "leader":
                    self.db.execute("UPDATE tasks SET leader=? WHERE id=?", (leader, task_id))
                    row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (message_id, task_id, initiator, leader, self._plan_prompt(row), "queued", 1, 0, "plan", -1))
                elif mode == "arena":
                    self.db.execute("UPDATE tasks SET leader=? WHERE id=?", (leader, task_id))
                    row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    for idx_c, c in enumerate(contenders):
                        self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                        (uuid.uuid4().hex, task_id, initiator, c, self._arena_work_prompt(row, c), "queued", idx_c + 1, idx_c, "arena_work", idx_c))
                else:
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,round,speaker) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (message_id, task_id, initiator, agents[0], goal if mode == "discuss" else f"Title: {title}\nGoal: {goal}", "queued", 1, 0, 1 if mode == "discuss" else 0, agents[0]))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            if names and mode not in ("discuss", "auto") and project_dir:
                row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if mode == "arena":
                    for c in contenders:
                        self._copy_to_project(row, names, self._active_dir(row, c))
                else:
                    self._copy_to_project(row, names)
        self._emit_event("refresh", {"task_id": task_id})
        return task_id

    def _resolve_discuss_targets(self, task, content: str, explicit_target: str = "") -> list[tuple[str, int]]:
        agents = json.loads(task["agents"])
        aliases: list[tuple[str, str, int]] = []
        for idx, ag in enumerate(agents):
            spec = self.custom.get(ag)
            label = (spec["label"] if spec else {"gemini": "Antigravity"}.get(ag, ag)).strip()
            aliases.append((ag.lower(), ag, idx))
            if label and label.lower() != ag.lower():
                aliases.append((label.lower(), ag, idx))
        # Longest alias first so e.g. @qwen-coder beats @qwen
        aliases.sort(key=lambda x: -len(x[0]))

        if explicit_target:
            low = str(explicit_target).strip().lower()
            for al, ag, idx in aliases:
                if low == al:
                    return [(ag, idx)]
            raise ValueError(f"{explicit_target} 不在本场群聊成员中")

        text = str(content or "")
        found: list[tuple[str, int]] = []
        seen: set[str] = set()
        for m in re.finditer(r"(?<![A-Za-z0-9._%+-])@", text):
            tail = text[m.end():]
            tail_low = tail.lower()
            for al, ag, idx in aliases:
                if not tail_low.startswith(al):
                    continue
                nxt = tail[len(al):len(al) + 1]
                # Prevent @codex from matching @codex.com or @codex_extra, while allowing @codex你看看 or @codex：
                if nxt and nxt.isascii() and (nxt.isalnum() or nxt in "_-."):
                    continue
                if ag not in seen:
                    seen.add(ag)
                    found.append((ag, idx))
                break
        return found

    def discuss_reply(self, task_id: str, content: str, attachments: list[str] | None = None, target_agent: str = "") -> str:
        content = str(content).strip()
        names = attachments or []
        if (not content and not names) or len(content) > 10000: raise ValueError("Invalid reply")
        with self.lock:
            if names: self.attachment_paths(task_id, names)
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] != "discuss" or task["status"] not in ("queued", "running", "waiting_user", "failed", "hop_limit"):
                raise ValueError("Discussion is not active")
            count = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND speaker NOT IN ('多多哥','系统')", (task_id,)).fetchone()[0]
            if count >= MAX_DISCUSS_MESSAGES: raise ValueError("Discussion message limit")
            direct_targets = self._resolve_discuss_targets(task, content, target_agent)
            paused = task["status"] in ("waiting_user", "failed", "hop_limit")
            next_round = task["round"] + paused
            mid = uuid.uuid4().hex
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at,attachments) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (mid, task_id, "多多哥", "", content, "done", 0, next_round, "多多哥", content, now(), time.time(), json.dumps(names)))
                if direct_targets:
                    target_names = {ag for ag, _ in direct_targets}
                    old_removed = json.loads(task["removed_agents"])
                    removed = [a for a in old_removed if a not in target_names]
                    if len(removed) != len(old_removed):
                        self.db.execute("UPDATE tasks SET removed_agents=? WHERE id=?", (json.dumps(removed), task_id))
                    self.db.execute("UPDATE tasks SET status='queued',round=?,round_limit=MAX(round_limit,?),finished_at=NULL WHERE id=?", (next_round, next_round, task_id))
                    for d_ag, d_idx in direct_targets:
                        self._queue_discuss(task_id, d_ag, next_round, d_idx, kind="direct")
                elif paused:
                    agents = json.loads(task["agents"])
                    removed = set(json.loads(task["removed_agents"]))
                    index = next((i for i, agent in enumerate(agents) if agent not in removed), None)
                    if index is None: raise ValueError("No discussion participants remain")
                    self.db.execute("UPDATE tasks SET status='queued',round=?,round_limit=?,finished_at=NULL WHERE id=?", (next_round, next_round, task_id))
                    self._queue_discuss(task_id, agents[index], next_round, index)
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            self._export_thread(task_id)
        self._emit_event("refresh", {"task_id": task_id})
        return mid

    def resume_discussion(self, task_id: str) -> str:
        """Resume a failed discussion using an already recorded user reply, without creating one."""
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] != "discuss" or task["status"] != "failed":
                raise ValueError("Discussion is not paused")
            count = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND speaker NOT IN ('多多哥','系统')", (task_id,)).fetchone()[0]
            if count >= MAX_DISCUSS_MESSAGES: raise ValueError("Discussion message limit")
            users = self.db.execute("SELECT id,event_at FROM messages WHERE task_id=? AND speaker='多多哥' ORDER BY event_at,rowid", (task_id,)).fetchall()
            done = self.db.execute("SELECT finished_at FROM messages WHERE task_id=? AND speaker NOT IN ('多多哥','系统') AND status='done' ORDER BY finished_at DESC LIMIT 1", (task_id,)).fetchone()
            last_done = datetime.fromisoformat(done["finished_at"]).timestamp() if done and done["finished_at"] else 0
            if not users or (not done and len(users) < 2) or users[-1]["event_at"] <= last_done:
                raise ValueError("No unused user reply to resume")
            agents = json.loads(task["agents"])
            removed = set(json.loads(task["removed_agents"]))
            index = next((i for i, agent in enumerate(agents) if agent not in removed), None)
            if index is None: raise ValueError("No discussion participants remain")
            round_no = task["round"] + 1
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("UPDATE tasks SET status='queued',round=?,round_limit=?,finished_at=NULL WHERE id=?", (round_no, round_no, task_id))
                self._queue_discuss(task_id, agents[index], round_no, index)
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            self._export_thread(task_id)
            return users[-1]["id"]

    def rejoin_agent(self, task_id: str, name: str):
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] != "discuss": raise ValueError("Not a discussion")
            if task["status"] in ("done", "cancelled", "hop_limit"): raise ValueError("Discussion already ended")
            agents = json.loads(task["agents"])
            removed = json.loads(task["removed_agents"])
            if name not in removed: raise ValueError("Agent is not removed")
            removed = [a for a in removed if a != name]
            self.db.execute("UPDATE tasks SET removed_agents=? WHERE id=?", (json.dumps(removed), task_id))
            self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (uuid.uuid4().hex, task_id, "系统", "", "", "done", 0, task["round"], "系统", f"{name} 已拉回本场，下一位轮到时发言", now(), time.time()))
            self._export_thread(task_id)

    def end_discussion(self, task_id: str):
        with self.lock:
            task = self.db.execute("SELECT mode,status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] != "discuss": raise ValueError("No discussion")
            if task["status"] in ("done", "cancelled", "hop_limit"): return
            self.cancel(task_id)
            self.db.execute("UPDATE tasks SET status='done',finished_at=? WHERE id=?", (now(), task_id))
            self._export_thread(task_id)

    def _queue_discuss(self, task_id: str, agent: str, round_no: int, index: int, kind: str = ""):
        count = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND speaker NOT IN ('多多哥','系统')", (task_id,)).fetchone()[0]
        mid = uuid.uuid4().hex
        self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,round,speaker,kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (mid, task_id, "群聊", agent, "", "queued", count + 1, index, round_no, agent, kind))

    def _discuss_entries(self, task_id, exclude_id=None):
        """Finished discussion entries as (event_at, text), oldest first."""
        rows = self.db.execute("SELECT id,speaker,to_agent,output,status,attachments,round,event_at FROM messages WHERE task_id=? AND status NOT IN ('queued','running') ORDER BY event_at,rowid", (task_id,)).fetchall()
        return [(r["event_at"] or 0, r["round"], f"{r['speaker'] or r['to_agent']}（{r['status']}）：{r['output'] or '无输出'}", len(json.loads(r["attachments"])))
                for r in rows if r["id"] != exclude_id]

    def _discuss_prompt(self, task, message):
        # Messages added after this queued turn (user interjections) must also be visible.
        raw = self._discuss_entries(task["id"], message["id"])
        entries = [text + (f" [图片 {n} 张" + (f"，已在第 {rnd} 轮看过" if rnd < message["round"] else "") + "]" if n else "") for _, rnd, text, n in raw]
        summary = task["summary"] if "summary" in task.keys() else ""
        if summary and len("\n".join(entries)) > SUMMARY_TRIGGER:
            # Rolling summary replaces everything it covers; newer entries stay verbatim.
            fresh = [e for (at, *_), e in zip(raw, entries) if at > task["summary_upto"]]
            tail, size = [], 0
            for e in reversed(fresh):
                if tail and size + len(e) > 5200: break
                tail.insert(0, e); size += len(e)
            skipped = len(fresh) - len(tail)
            parts = [f"【前情摘要｜覆盖此前 {len(entries) - len(fresh)} 条发言，由记录员压缩，细节以多多哥的话为准】\n{summary}"]
            if skipped: parts.append(f"（另有 {skipped} 条较早发言未显示）")
            transcript = "\n".join(parts + ["【最近发言】"] + tail)
            if len(transcript) > 9000: transcript = transcript[:3200] + "\n（中间内容已截断）\n" + transcript[-5600:]
        else:
            if len("\n".join(entries)) > 6000 and len(entries) > 7:
                entries = entries[:1] + [f"（中间省略 {len(entries)-7} 条）"] + entries[-6:]
            transcript = "\n".join(entries)
            if len(transcript) > 6000:
                transcript = transcript[:1200] + "\n（中间内容已截断）\n" + transcript[-4700:]
        direct_hint = "（本条是多多哥单独 @点名追问你，请直接针对他最新的问题深入回答，不用客套。）" if (message["kind"] or "") == "direct" else ""
        prompt = (f"你是多多哥本地 agent 团队成员 {message['to_agent']}。话题：{task['goal']}\n"
                  f"完整讨论记录（按时间）：\n{transcript or '（尚无发言）'}\n"
                  f"你是 {message['to_agent']}，第 {message['round']} 轮，请接着说。{direct_hint}这是群聊发言，不要联网搜索、不要调用工具、不要读写文件；直接回答，默认不超过 400 字，除非多多哥要求详细。")
        return prompt, hashlib.sha256(transcript.encode()).hexdigest()

    def _summarizer(self):
        for name in SUMMARY_ORDER:
            row = self.db.execute("SELECT status FROM agents WHERE name=?", (name,)).fetchone()
            if name in self.adapters and row and row["status"] == "available": return name
        return None

    def _refresh_summary(self, task_id, exclude_id=None, keep_tail=SUMMARY_KEEP_TAIL, batch=SUMMARY_BATCH, force=False, max_passes=1):
        """Fold older discussion entries into tasks.summary. Never raises; returns True when nothing is left to fold."""
        for attempt in range(max_passes + 1):
            with self.lock:
                task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not task or task["mode"] != "discuss": return True
                raw = self._discuss_entries(task_id, exclude_id)
                if not force and (len("\n".join(e[2] for e in raw)) <= SUMMARY_TRIGGER or len(raw) <= keep_tail + 1): return True
                old = raw[:len(raw) - keep_tail] if keep_tail else raw
                pending = [e for e in old if e[0] > task["summary_upto"]]
                if not pending or (task["summary"] and len(pending) < batch and not force): return True
                name = self._summarizer()
                if not name or attempt == max_passes: return False
                chunk, size, upto = [], 0, task["summary_upto"]
                for at, _, text, _ in pending:
                    text = text if len(text) <= 1200 else text[:800] + "…（略）…" + text[-350:]
                    if chunk and size + len(text) > SUMMARY_CHUNK: break
                    chunk.append(text); size += len(text); upto = at
                previous, goal = task["summary"], task["goal"].split(CONTINUE_MARK)[0][:1500]
            request = ("你是群聊记录员。把下面的群聊内容压缩成一份【前情摘要】，让后面发言的人不看原文也知道之前讨论了什么。\n"
                       "要求：不超过 700 字；必须保留：多多哥提出的要求、偏好和已拍板的决定；已达成的共识和结论；各方仍有分歧的点；待办和没解决的问题；关键数字、名称、工具名。"
                       "只写记录里实际出现的内容，不评论、不补充新观点、不编造；失败或无输出的发言忽略。只输出摘要正文。\n\n"
                       f"话题：{goal}\n\n"
                       + (f"【已有摘要】（请与新增发言合并成一份新摘要，旧结论被后来推翻的以后来为准）\n{previous}\n\n" if previous else "")
                       + "【新增发言】\n" + "\n".join(chunk))
            try:
                result = self.adapters[name].run(self._owner(request), self.root / "runs" / task_id / "summary", timeout=120)
            except Exception:
                logging.exception("Summary invocation failed"); return False
            text = (result.output or "").strip()
            if result.status != "done" or not text:
                logging.warning("Summary by %s failed: %s", name, result.status); return False
            with self.lock:
                self.db.execute("UPDATE tasks SET summary=?,summary_upto=? WHERE id=?", (text[:3000], upto, task_id))
        return False

    def continue_discussion(self, task_id: str) -> str:
        """Summarize a whole discussion and start a new one seeded with that summary."""
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] != "discuss": raise ValueError("Not a discussion")
            if task["status"] in ("queued", "running"): raise ValueError("本轮还在进行，等这一轮结束后再总结")
            if not self._discuss_entries(task_id): raise ValueError("还没有可总结的发言")
            if not self._summarizer(): raise ValueError("没有可用的 AI 来写摘要，请先检查 agent 状态")
        if not self._refresh_summary(task_id, keep_tail=0, batch=1, force=True, max_passes=8):
            raise ValueError("摘要生成失败（网络或模型出错），请稍后再点一次")
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            agents = [a for a in json.loads(task["agents"]) if a in self.adapters and
                      (self.db.execute("SELECT status FROM agents WHERE name=?", (a,)).fetchone() or {"status": "manual"})["status"] not in ("manual", "unavailable", "needs_login")]
            if not agents: raise ValueError("原来的成员现在都不可用")
            goal = task["goal"].split(CONTINUE_MARK)[0][:16000] + CONTINUE_MARK + task["summary"]
            title = task["title"] if task["title"].startswith("续·") else ("续·" + task["title"])[:200]
        new_id = self.create_task(title, goal, agents, "discuss", "多多哥", 1)
        with self.lock:
            self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (uuid.uuid4().hex, task_id, "系统", "", "", "done", 0, task["round"], "系统", "本场已总结，并带着摘要续到新一场。摘要如下：\n" + task["summary"], now(), time.time() + 1))
            self.db.execute("UPDATE tasks SET summary_upto=? WHERE id=?", (time.time() + 2, task_id))
        self.end_discussion(task_id)
        with self.lock: self._export_thread(task_id)
        return new_id

    def list_dirs(self, value: str = "") -> dict:
        """Folders under the dev root, for the project-dir picker. Hidden folders and the hub itself are skipped."""
        base = Path(self.dev_root).resolve()
        try:
            p = Path(value).expanduser().resolve() if value else base
            if not (p == base or p.is_relative_to(base)) or not p.is_dir(): raise ValueError(f"只能选 {base}/ 里面已存在的文件夹")
            dirs = []
            for c in sorted(p.iterdir(), key=lambda x: x.name.lower()):
                if c.name.startswith(".") or c.is_symlink() or not c.is_dir(): continue
                r = c.resolve()
                if r in (ROOT, Path(self.root).resolve()): continue
                dirs.append({"name": c.name, "path": str(r), "git": (c / ".git").exists()})
                if len(dirs) >= 500: break
        except OSError as exc: raise ValueError("读取文件夹失败：" + type(exc).__name__) from exc
        return {"path": str(p), "parent": str(p.parent) if p != base else None, "root": str(base), "dirs": dirs}

    def task_brief(self, task_id: str) -> dict:
        """Turn a discussion into a task brief (title + goal text) for task mode. Read-only for the discussion."""
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] != "discuss": raise ValueError("Not a discussion")
            raw = self._discuss_entries(task_id)
            if not any(text for *_ , text, _ in raw): raise ValueError("还没有可整理的发言")
            name = next((n for n in BRIEF_ORDER if n in self.adapters and (self.db.execute("SELECT status FROM agents WHERE name=?", (n,)).fetchone() or {"status": ""})["status"] == "available"), None)
            if not name: raise ValueError("没有可用的 AI 来写任务书，请先检查 agent 状态")
            clip = lambda t: t if len(t) <= 4000 else t[:2500] + "…（略）…" + t[-1200:]
            entries = [(at, clip(text)) for at, _, text, _ in raw]
            if len("\n".join(e for _, e in entries)) <= 24000:
                transcript = "\n".join(e for _, e in entries)
            else:
                summary = task["summary"] or ""
                fresh = [e for at, e in entries if at > task["summary_upto"]] if summary else [e for _, e in entries]
                tail, size = [], 0
                for e in reversed(fresh):
                    if tail and size + len(e) > 18000: break
                    tail.insert(0, e); size += len(e)
                head = f"【前情摘要（较早发言由记录员压缩）】\n{summary}\n" if summary else ""
                skipped = len(fresh) - len(tail)
                transcript = head + (f"（另有 {skipped} 条较早发言未显示）\n" if skipped else "") + "【发言记录】\n" + "\n".join(tail)
            topic = task["goal"][:6000]
            agents = [a for a in json.loads(task["agents"]) if a in self.adapters]
            pinned_rows = self.db.execute(
                "SELECT speaker,to_agent,output FROM messages WHERE task_id=? AND pinned=1 AND status='done' ORDER BY event_at,rowid",
                (task_id,),
            ).fetchall()
            pinned_block = ""
            if pinned_rows:
                pinned_block = "\n\n【多多哥在群聊里重点标定的共识结论（最高优先级，必须纳入「已确定的决定」）】\n" + "\n".join(
                    f"- {r['speaker'] or r['to_agent']}：{(r['output'] or '').strip()[:1500]}" for r in pinned_rows
                )
        request = ("你是任务书撰写员。多多哥和几个 AI 在群聊里讨论出了一个任务，现在要交给另一批 AI 执行，它们看不到群聊。"
                   "请根据下面的群聊记录写一份任务书，让执行的 AI 不看群聊、也不用回头问多多哥基础问题就能开工。\n"
                   "格式（Markdown，严格按这个顺序）：\n"
                   "第一行：# 任务标题（不超过 30 字）\n"
                   "## 目标\n一两句话说清要做成什么、给谁用。\n"
                   "## 已确定的决定\n多多哥拍板的和大家达成共识的，逐条列出。\n"
                   "## 具体要求与交付物\n要产出什么、格式、数量、长度、风格等。\n"
                   "## 限制与禁止\n不能做的事、必须遵守的规则。\n"
                   "## 尚未确定的事项\n每条写成「问题 → 推荐默认做法（理由）」，执行时按推荐做法来；确实只有多多哥能拍板的，标注【需多多哥确认】。\n"
                   "## 背景信息\n关键数字、名称、工具、账号名、文件路径、参考资料等。\n"
                   "要求：只写记录里实际出现的内容，后来推翻的以后来为准，以多多哥的话为最高优先级；不编造、不加新观点；"
                   "不要写成会议纪要，不写谁说了什么，只写结论；总长不超过 1500 字；不要调用工具、不要读写文件；只输出任务书正文。\n\n"
                   f"【群聊话题】\n{topic}{pinned_block}\n\n【群聊记录】\n{transcript}")
        try:
            result = self.adapters[name].run(self._owner(request), self.root / "runs" / task_id / "brief", timeout=240)
        except Exception:
            logging.exception("Brief invocation failed"); raise ValueError("任务书生成失败（调用出错），请稍后再试")
        text = (result.output or "").strip()
        if result.status != "done" or not text: raise ValueError(f"任务书生成失败（{name}: {result.status}），请稍后再试")
        lines = text.splitlines()
        first = next((i for i, l in enumerate(lines) if l.strip()), 0)
        title = lines[first].strip().lstrip("#").strip() if lines and lines[first].lstrip().startswith("#") else ""
        body = "\n".join(lines[first + 1:] if title else lines).strip()
        title = (title or task["title"])[:80]
        goal = (body + f"\n\n（任务书由 {name} 根据群聊「{task['title'][:60]}」整理）")[:19000]
        return {"title": title, "goal": goal, "agents": agents, "writer": name}

    def _discuss_docs(self, task_id: str, limit: int = 15000) -> str:
        rows = self.db.execute("SELECT attachments FROM messages WHERE task_id=? AND speaker='多多哥' AND attachments!='[]' ORDER BY event_at DESC,rowid DESC", (task_id,)).fetchall()
        names = [n for r in rows for n in json.loads(r["attachments"]) if n.split(".")[-1] not in IMAGE_EXTS]
        try: return self.files_text(task_id, names[:12], limit) if names else ""
        except ValueError: return ""

    def recent_images(self, task_id: str, round_no: int) -> list[Path]:
        rows = self.db.execute("SELECT attachments FROM messages WHERE task_id=? AND speaker='多多哥' AND round=? ORDER BY event_at,rowid", (task_id, round_no)).fetchall()
        paths = []
        for row in rows:
            names = json.loads(row["attachments"])
            if names: paths.extend(self.attachment_paths(task_id, names))
        return paths

    def add_message(self, task_id: str, to_agent: str, prompt: str, from_agent: str = "inbox") -> str:
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["status"] in ("done", "failed", "cancelled", "hop_limit"):
                raise ValueError("Task is absent or terminal")
            if task["mode"] == "discuss": raise ValueError("Use discussion reply")
            if to_agent not in json.loads(task["agents"]): raise ValueError("Agent not in task")
            agent = self.db.execute("SELECT status FROM agents WHERE name=?", (to_agent,)).fetchone()
            if not agent or agent["status"] in ("manual", "unavailable", "needs_login"):
                raise ValueError("Agent unavailable")
            max_hop = self.db.execute("SELECT MAX(hop) FROM messages WHERE task_id=?", (task_id,)).fetchone()[0] or 0
            hop_cap = max(MAX_HOPS, len(json.loads(task["agents"])))
            if max_hop >= hop_cap:
                self.db.execute("UPDATE tasks SET status='hop_limit',finished_at=? WHERE id=?", (now(), task_id))
                raise ValueError("Hop limit")
            mid = uuid.uuid4().hex
            self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop) VALUES(?,?,?,?,?,?,?)",
                            (mid, task_id, from_agent, to_agent, str(prompt)[:20000], "queued", max_hop + 1))
            return mid

    def _loop(self):
        last_check = 0.0
        last_sched = 0.0
        while not self.stop_event.is_set():
            try:
                self._heartbeat()
                self._process_inbox()
                if time.monotonic() - last_check >= 60:
                    self._check_agents()
                    last_check = time.monotonic()
                if time.monotonic() - last_sched >= 5:
                    self._check_schedules()
                    last_sched = time.monotonic()
                self._dispatch()
            except Exception:
                logging.exception("Scheduler tick failed")
            self.stop_event.wait(0.5)

    def _dispatch(self):
        with self.lock:
            rows = self.db.execute("SELECT m.*,t.status AS task_status,t.mode AS task_mode FROM messages m JOIN tasks t ON t.id=m.task_id "
                                   "WHERE m.status='queued' AND m.available_at<=? ORDER BY t.created_at,m.rowid", (time.time(),)).fetchall()
            for m in rows:
                name = m["to_agent"]
                agent = self.db.execute("SELECT status FROM agents WHERE name=?", (name,)).fetchone()
                if m["task_status"] == "cancelled":
                    self.db.execute("UPDATE messages SET status='cancelled',finished_at=? WHERE id=?", (now(), m["id"]))
                    continue
                if m["task_status"] in ("failed", "done", "hop_limit") or name in self.active: continue
                if m["task_mode"] == "discuss" and self.db.execute("SELECT 1 FROM messages WHERE task_id=? AND status='running' LIMIT 1", (m["task_id"],)).fetchone(): continue
                if m["task_mode"] == "discuss" and (not agent or agent["status"] in ("needs_login", "unavailable", "manual")):
                    failed_status = "needs_login" if agent and agent["status"] == "needs_login" else "failed"
                    self.db.execute("UPDATE messages SET status=?,finished_at=?,stderr_tail=? WHERE id=?",
                                    (failed_status, now(), "Agent unavailable", m["id"]))
                    task = self.db.execute("SELECT * FROM tasks WHERE id=?", (m["task_id"],)).fetchone()
                    self._advance_discuss(task, m, failed_status)
                    self._export_thread(m["task_id"])
                    continue
                if not agent or agent["status"] != "available": continue
                self.active.add(name)
                self.db.execute("UPDATE messages SET status='running',attempts=attempts+1,started_at=?,event_at=?,pid=NULL WHERE id=?", (now(), time.time(), m["id"]))
                self.db.execute("UPDATE tasks SET status='running',started_at=COALESCE(started_at,?) WHERE id=?", (now(), m["task_id"]))
                self._emit_event("refresh", {"task_id": m["task_id"]})
                threading.Thread(target=self._execute, args=(m["id"],), name=f"agent-{name}", daemon=True).start()

    def _execute(self, mid: str):
        name = task_id = None
        stream_file = None
        try:
            with self.lock:
                early = self.db.execute("SELECT task_id FROM messages WHERE id=?", (mid,)).fetchone()
            if early:
                try: self._refresh_summary(early["task_id"], mid)
                except Exception: logging.exception("Rolling summary failed; continuing without it")
            with self.lock:
                m = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                name, task_id = m["to_agent"], m["task_id"]
                task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if task["mode"] == "discuss":
                    request, visible_hash = self._discuss_prompt(task, m)
                    attached = self.recent_images(task_id, m["round"])
                    images = [p for p in attached if p.suffix[1:] in IMAGE_EXTS]
                    docs = self._discuss_docs(task_id)
                    if docs: request += "\n\n多多哥在群聊里上传的文件（内容已转成文字）：\n" + docs
                    if name == "claude":   # Claude can Read PDFs we could not turn into text
                        images += [p for p in attached if p.suffix == ".pdf" and extract_text(p) is None]
                    if images and not self._vision(name):
                        request += f"\n本条消息附有 {len(images)} 张图片，你看不到，请基于文字发言并说明未看图。"
                    elif images:
                        request += f"\n本轮带图消息附有 {len(images)} 张图片，请仅依据已提供的图片输入描述实际看见的内容；看不到时明确说明。"
                    self.db.execute("UPDATE messages SET prompt=?,visible_transcript_hash=? WHERE id=?", (request, visible_hash, mid))
                    m = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                else: images = []
            workdir = self.root / "runs" / task_id
            workdir.mkdir(parents=True, exist_ok=True)
            active_agent = name if (m["kind"] or "") == "arena_work" else ""
            project_dir = self._active_dir(task, active_agent) if task["mode"] != "discuss" else ""
            if (task["mode"] == "arena" and (m["kind"] or "") == "arena_judge") or (m["kind"] or "") == "triage":
                project_dir = ""
            boundary = DEV_BOUNDARY.format(project_dir=project_dir, forbidden="".join(p + " " for p in self.settings["forbidden_paths"])) if project_dir else BOUNDARY
            if project_dir and name == "gemini":
                boundary += ("【重要】你在本平台以无人值守方式运行，不能运行任何终端命令（包括 ls、cat、git、python 等），一调用就会被自动拒绝并导致本步失败。"
                             "只用读文件、写文件、搜索文件的工具完成工作；需要运行命令才能验证的内容，写明「未验证（需要运行命令）」，照样给出完整结果，不要停下来。")
            no_ask_kinds = LEADER_KINDS + ("arena_work", "arena_judge", "triage")
            persona = self._persona_of(name)
            persona_block = f"\n【你的专属岗位角色设定】{persona}\n" if persona else ""
            prompt = boundary + persona_block + (ASK_HINT if task["mode"] != "discuss" and (m["kind"] or "") not in no_ask_kinds else "") + f"\nYour role: {name}. Task ID: {task_id}.\nRequest: {m['prompt']}"
            if task["mode"] != "discuss":
                # Notes 多多哥 added after this step was queued would otherwise be missed.
                missing = [n for n in json.loads(task["notes"] or "[]") if n not in (m["prompt"] or "")]
                if missing: prompt += "\n\n多多哥最新补充（优先于前面的理解）：\n" + "\n".join(f"- {n}" for n in missing)
                if task["project_dir"]:
                    mem = extras.load_project_memory(self.root, task["project_dir"])
                    if mem:
                        prompt += f"\n\n【项目长期记忆与工程规范（跨任务持久生效，请严格遵守）】\n{mem}"
                prompt += self._files_ctx(task)
            prompt = self._owner(prompt)
            def save_pid(pid):
                with self.lock: self.db.execute("UPDATE messages SET pid=? WHERE id=?", (pid, mid))
            run_model, display_model = self._resolve_model(task, name)
            if display_model:
                with self.lock:
                    self.db.execute("UPDATE messages SET model_used=? WHERE id=?", (display_model, mid))
            kwargs = {"pid_callback": save_pid}
            if task["mode"] == "discuss": kwargs["timeout"] = 240
            if project_dir:
                kwargs["timeout"] = DEV_TIMEOUT
                kwargs["project_dir"] = Path(project_dir)
            if images and self._vision(name): kwargs["images"] = images
            if getattr(self.adapters[name].run, "__func__", None) is Adapter.run:
                if run_model:
                    kwargs["model"] = run_model
                stream_file = workdir / f"{mid}.stream.json"
                def on_stream(text: str, activity: str, tools: list | tuple = ()):
                    item = {"mid": mid, "task_id": task_id, "agent": name, "text": text, "activity": activity, "tools": list(tools), "updated_at": time.time()}
                    with self.lock:
                        self._live[mid] = item
                    self._emit_event("stream", item)
                kwargs["stream_callback"] = on_stream
                kwargs["stream_file"] = stream_file
                if project_dir and task["mode"] != "arena":
                    try:
                        sess = (json.loads(task["agent_sessions"] or "{}") or {}).get(name) or ""
                    except ValueError:
                        sess = ""
                    if sess:
                        kwargs["session_id"] = sess
            if project_dir: git_snapshot(project_dir, f"[hub] {task['title'][:50]} · 第 {(m['step_index'] or 0) + 1} 步 {name} 开始前")
            pre_step_tree = git_ops.worktree_fingerprint(project_dir) if (project_dir and task["verify_cmd"] and (m["kind"] or "") == "chat") else ""
            result = self.adapters[name].run(prompt, workdir, **kwargs)
            artifact = workdir / f"{mid}.txt"
            artifact.write_text(result.output, encoding="utf-8")
            verify_info = None
            kind_str = m["kind"] or ""
            if result.status == "done" and project_dir and self._toolless(name) and (result.output or "").strip():
                if kind_str == "arena_work":
                    try: (Path(project_dir) / f"{name}-方案.md").write_text(result.output, encoding="utf-8")
                    except OSError: pass
                elif kind_str == "work":
                    plan_tmp = self._plan_of(task)
                    if 0 <= m["sub_index"] < len(plan_tmp):
                        try: (Path(project_dir) / self._deliverable_name(plan_tmp[m["sub_index"]], m["sub_index"])).write_text(result.output, encoding="utf-8")
                        except OSError: pass
            chat_touched_code = bool(pre_step_tree and git_ops.worktree_fingerprint(project_dir) != pre_step_tree)
            is_work_step = task["mode"] in ("pipeline", "relay") or kind_str in ("work", "arena_work") or chat_touched_code
            if result.status == "done" and project_dir and task["verify_cmd"] and is_work_step:
                verify_info = git_ops.run_verify_command(task["verify_cmd"], project_dir, timeout=120)
                with self.lock:
                    if (m["kind"] or "") == "work":
                        prev_v = self.db.execute(
                            "SELECT count(*) FROM messages WHERE task_id=? AND kind='work' AND sub_index=? AND verify_result!=''",
                            (task_id, m["sub_index"]),
                        ).fetchone()[0]
                    elif (m["kind"] or "") == "arena_work":
                        prev_v = self.db.execute(
                            "SELECT count(*) FROM messages WHERE task_id=? AND kind='arena_work' AND to_agent=? AND verify_result!=''",
                            (task_id, name),
                        ).fetchone()[0]
                    else:
                        prev_v = self.db.execute(
                            "SELECT count(*) FROM messages WHERE task_id=? AND step_index=? AND to_agent=? AND verify_result!=''",
                            (task_id, m["step_index"] or 0, name),
                        ).fetchone()[0]
                verify_info["attempt"] = int(prev_v) + 1
            with self.lock:
                meta_updates = {}
                if verify_info:
                    meta_updates["verify_result"] = json.dumps(verify_info, ensure_ascii=False)
                if getattr(result, "usage", None):
                    meta_updates["usage_json"] = json.dumps(result.usage, ensure_ascii=False)
                if getattr(result, "tools", None):
                    meta_updates["tools_json"] = json.dumps(result.tools, ensure_ascii=False)
                if meta_updates:
                    cols = ",".join(f"{k}=?" for k in meta_updates)
                    self.db.execute(f"UPDATE messages SET {cols} WHERE id=?", (*meta_updates.values(), mid))
                    m = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                if getattr(result, "session_id", "") and project_dir and task["mode"] != "arena":
                    cur_t = self.db.execute("SELECT agent_sessions FROM tasks WHERE id=?", (task_id,)).fetchone()
                    try: sessions = json.loads((cur_t["agent_sessions"] if cur_t else "") or "{}")
                    except ValueError: sessions = {}
                    sessions[name] = result.session_id
                    self.db.execute("UPDATE tasks SET agent_sessions=? WHERE id=?", (json.dumps(sessions, ensure_ascii=False), task_id))
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self._finish_invocation(mid, m, result, artifact)
                    self.db.execute("COMMIT")
                except Exception:
                    self.db.execute("ROLLBACK")
                    raise
                self._export_thread(task_id)
                after = self.db.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
                cur_m = self.db.execute("SELECT status FROM messages WHERE id=?", (mid,)).fetchone()
                was_steered = bool(cur_m and cur_m["status"] == "cancelled")
            if not was_steered and project_dir and ((m["kind"] or "") == "arena_work" or (after and after["status"] not in ("queued", "running"))):
                git_snapshot(project_dir, f"[hub] {task['title'][:50]} · 第 {(m['step_index'] or 0) + 1} 步 {name} 之后（{after['status'] if after else 'done'}）")
            if not was_steered:
                self._maybe_notify_webhook(task_id)
        except Exception as exc:
            logging.exception("Invocation bookkeeping failed")
            if task_id is None: return
            with self.lock:
                cur_m = self.db.execute("SELECT status FROM messages WHERE id=?", (mid,)).fetchone()
                if cur_m and cur_m["status"] == "cancelled":
                    return
                self.db.execute("UPDATE messages SET status='failed',finished_at=?,stderr_tail=?,pid=NULL WHERE id=?",
                                (now(), f"Internal error: {type(exc).__name__}", mid))
                task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if task["mode"] == "discuss" and task["status"] not in ("cancelled", "done"):
                    message = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                    self._advance_discuss(task, message, "failed")
                    self._export_thread(task_id)
                elif task["mode"] != "discuss":
                    self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task_id))
            self._maybe_notify_webhook(task_id)
        finally:
            if stream_file is not None:
                try: stream_file.unlink()
                except OSError: pass
            if name is not None:
                with self.lock:
                    self.active.discard(name)
                    self._live.pop(mid, None)
            if task_id is not None:
                self._emit_event("refresh", {"task_id": task_id})

    def _finish_invocation(self, mid, m, result, artifact):
        cur_m = self.db.execute("SELECT status FROM messages WHERE id=?", (mid,)).fetchone()
        if cur_m and cur_m["status"] == "cancelled":
            return
        task_id, name = m["task_id"], m["to_agent"]
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if task["status"] == "cancelled" or (task["mode"] == "discuss" and task["status"] == "done"):
            self.db.execute("UPDATE messages SET status='cancelled',finished_at=?,duration=?,pid=NULL WHERE id=?", (now(), result.duration, mid))
            return
        status = result.status
        if task["mode"] == "discuss" and status in ("failed", "timeout") and m["attempts"] < DISCUSS_MAX_ATTEMPTS \
                and NETWORK_RE.search("\n".join((result.stderr_tail or "").splitlines()[-40:])):
            # Network blip (EOF / TLS / reconnect): retry this turn once before counting it as a failure.
            status = "queued"
            backoff = DISCUSS_RETRY_BACKOFF
            result.stderr_tail = ((result.stderr_tail or "") + "\n[hub] 检测到网络错误，自动重试一次")[-3000:]
        elif status == "failed" and result.retryable and m["attempts"] < MAX_ATTEMPTS:
            status = "queued"
            backoff = 2 ** (m["attempts"] - 1)
        else: backoff = 0
        self.db.execute("UPDATE messages SET status=?,finished_at=?,duration=?,output=?,stderr_tail=?,artifact_path=?,pid=NULL,available_at=? WHERE id=?",
                        (status, now(), result.duration, result.output, result.stderr_tail, str(artifact), time.time() + backoff, mid))
        if status == "queued": return
        if status == "needs_login":
            detail = "Check minimax.env" if name == "minimax" else "Sign in manually"
            self.db.execute("UPDATE agents SET status='needs_login',detail=?,checked_at=?,reason='auth' WHERE name=?", (detail, now(), name))
        elif result.disable_agent:
            self.db.execute("UPDATE agents SET status='unavailable',detail='Provider rejected this CLI; manually check entry/account',checked_at=?,reason='provider_rejected' WHERE name=?", (now(), name))
        if task["mode"] == "discuss":
            self._advance_discuss(task, m, status)
        elif task["mode"] == "auto":
            self._auto_finish(task, m, status, result.output)
        elif task["mode"] == "arena":
            if status == "done" and (m["kind"] or "") == "arena_work" and self._maybe_autofix_verify(task, m, result.output):
                return
            self._arena_after(task, m, status, result.output)
        elif status != "done" and task["mode"] == "leader":
            self._leader_failed(task, m, status)
        elif status != "done":
            self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task_id))
            self.db.execute("UPDATE messages SET status='cancelled',finished_at=? WHERE task_id=? AND status='queued'", (now(), task_id))
        else:
            self._after_step(task, m, result.output)

    def _maybe_autofix_verify(self, task, message, output: str) -> bool:
        """If verify_cmd failed on a dev work step, automatically let the coding agent self-heal up to 2 times."""
        first = next((line for line in (output or "").splitlines() if line.strip()), "")
        if QUESTION_RE.match(first) or not message["verify_result"]:
            return False
        try:
            vr = json.loads(message["verify_result"])
        except ValueError:
            return False
        if not vr.get("ran") or vr.get("passed"):
            return False
        agent = message["to_agent"]
        if not agent or self._toolless(agent) or agent == "gemini":
            return False
        step_idx = message["step_index"] or 0
        sub_idx = message["sub_index"]
        prior = self.db.execute(
            "SELECT count(*) FROM messages WHERE task_id=? AND from_agent='自动门禁' AND to_agent=? AND step_index=? AND sub_index=?",
            (task["id"], agent, step_idx, sub_idx),
        ).fetchone()[0]
        if prior >= 2:
            return False
        if task["mode"] == "leader":
            total = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND to_agent!=''", (task["id"],)).fetchone()[0]
            if total >= LEADER_MAX_MESSAGES:
                return False
        elif (message["hop"] or 0) >= max(MAX_HOPS, len(json.loads(task["agents"] or "[]")) + 2):
            return False
        base = (message["prompt"] or "").split("\n\n【自动门禁未通过")[0]
        err_tail = self._clip(vr.get("output") or "（无输出）", 3000)
        fix_prompt = (
            f"{base}\n\n【自动门禁未通过 · 第 {prior + 1}/2 次自动自愈修复】\n"
            f"你刚才完成修改后，平台自动运行验收命令 `{vr.get('command')}` 未通过（exit {vr.get('exit_code')}）：\n"
            f"```\n{err_tail}\n```\n"
            "请直接在项目目录里定位根因、修复代码并自行验证通过后汇报，不要跳过报错。"
        )
        self.db.execute(
            "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, task["id"], "自动门禁", agent, fix_prompt[:40000], "queued", (message["hop"] or 0) + 1, step_idx, message["kind"] or "", sub_idx),
        )
        self.db.execute("UPDATE tasks SET status='queued',finished_at=NULL WHERE id=?", (task["id"],))
        return True

    @staticmethod
    def _is_unpassed_verify(message) -> dict | None:
        raw = message["verify_result"] if message else ""
        if not raw:
            return None
        try:
            vr = json.loads(raw)
        except ValueError:
            return None
        if vr.get("ran") and not vr.get("passed") and not vr.get("manual_override"):
            return vr
        return None

    def _arena_contender_exec_done(self, task_id: str, agent: str, slot: dict | None = None) -> tuple[bool, str]:
        """Verify that an Arena contender genuinely finished Agent execution (status=='done'), not failed/cancelled/running."""
        if not agent:
            return False, "missing"
        row = self.db.execute(
            "SELECT status FROM messages WHERE task_id=? AND kind='arena_work' AND to_agent=? ORDER BY rowid DESC LIMIT 1",
            (task_id, agent),
        ).fetchone()
        msg_st = (row["status"] if row else "") or ""
        slot_st = str((slot or {}).get("status") or "")
        if msg_st != "done":
            return False, (slot_st if slot_st and slot_st not in ("done", "verify_failed", "verify_stale") else (msg_st or "missing"))
        if slot_st not in ("done", "verify_failed", "verify_stale"):
            return False, (slot_st or "missing")
        return True, "done"

    def _task_verify_gate_info(self, task, arena_agent: str = "", arena_meta: dict | None = None) -> dict:
        """Return objective verify_cmd gate status (including code-snapshot staleness) for a task or Arena contender."""
        cmd = (task["verify_cmd"] or "").strip() if task else ""
        if not cmd:
            return {
                "configured": False,
                "passed": None,
                "failed": False,
                "stale": False,
                "overridden": False,
                "exit_code": None,
                "attempts": 0,
                "command": "",
                "override_reason": "",
                "stale_reason": "",
            }
        mode = task["mode"]
        tid = task["id"]
        vrs: list[dict] = []
        target_dir = ""
        is_merged = False
        reverify_superseded = False
        if mode == "arena":
            meta = arena_meta if arena_meta is not None else self._arena_of(task)
            slots = meta.get("slots") or {}
            pick = arena_agent or meta.get("winner") or meta.get("recommended") or next(iter(slots), "")
            slot = slots.get(pick) or {}
            target_dir = slot.get("worktree_dir") or task["project_dir"] or ""
            is_merged = (task["merge_status"] in ("merged", "merged_unverified")) and (meta.get("winner") == pick)
            slot_v = slot.get("verify")
            if isinstance(slot_v, dict) and slot_v.get("ran"):
                vrs.append(dict(slot_v))
            else:
                row = self.db.execute(
                    "SELECT verify_result FROM messages WHERE task_id=? AND kind='arena_work' AND to_agent=? AND verify_result!='' ORDER BY rowid DESC LIMIT 1",
                    (tid, pick),
                ).fetchone()
                if row:
                    try: vrs.append(json.loads(row["verify_result"]))
                    except ValueError: pass
            if meta.get("manual_override") and meta.get("winner") in ("", pick) and vrs and not vrs[-1].get("manual_override"):
                vrs[-1] = {**vrs[-1], "manual_override": meta["manual_override"]}
        else:
            target_dir = task["worktree_dir"] or task["project_dir"] or ""
            is_merged = task["merge_status"] in ("merged", "merged_unverified")
            rev_row = self.db.execute(
                "SELECT rowid, verify_result FROM messages WHERE task_id=? AND kind='reverify' AND verify_result!='' ORDER BY rowid DESC LIMIT 1",
                (tid,),
            ).fetchone()
            max_work_rowid = (
                self.db.execute(
                    "SELECT coalesce(max(rowid), 0) FROM messages WHERE task_id=? AND to_agent!='' AND verify_result!=''",
                    (tid,),
                ).fetchone()[0]
                or 0
            )
            if rev_row and int(rev_row["rowid"]) > int(max_work_rowid):
                try:
                    vrs = [json.loads(rev_row["verify_result"])]
                    reverify_superseded = True
                except ValueError:
                    vrs = []
            if not reverify_superseded:
                if mode == "leader":
                    plan = self._plan_of(task)
                    for idx in range(len(plan)):
                        row = self.db.execute(
                            "SELECT verify_result FROM messages WHERE task_id=? AND kind='work' AND sub_index=? AND verify_result!='' ORDER BY rowid DESC LIMIT 1",
                            (tid, idx),
                        ).fetchone()
                        if row:
                            try: vrs.append(json.loads(row["verify_result"]))
                            except ValueError: pass
                    for crow in self.db.execute(
                        "SELECT verify_result FROM messages WHERE task_id=? AND kind='chat' AND verify_result!='' ORDER BY rowid",
                        (tid,),
                    ):
                        try: vrs.append(json.loads(crow["verify_result"]))
                        except ValueError: pass
                else:
                    rows = self.db.execute(
                        "SELECT step_index, verify_result FROM messages WHERE task_id=? AND verify_result!='' AND to_agent!='' ORDER BY rowid",
                        (tid,),
                    ).fetchall()
                    by_step: dict[int, dict] = {}
                    for r in rows:
                        try: by_step[int(r["step_index"] or 0)] = json.loads(r["verify_result"])
                        except ValueError: pass
                    vrs = [by_step[k] for k in sorted(by_step)]

        if not vrs:
            return {
                "configured": True,
                "passed": False,
                "failed": True,
                "stale": False,
                "overridden": False,
                "exit_code": -1,
                "attempts": 0,
                "command": cmd,
                "override_reason": "",
                "stale_reason": "",
            }

        latest_vr = vrs[-1]
        max_att = max(int(v.get("attempt") or 1) for v in vrs)
        stale = False
        stale_reason = ""
        if not is_merged and target_dir:
            cur_tree = git_ops.worktree_fingerprint(target_dir) if Path(target_dir).is_dir() else ""
            ver_tree = str(latest_vr.get("tree_sha") or "")
            ver_cmd = str(latest_vr.get("command") or "").strip()
            if ver_cmd and ver_cmd != cmd:
                stale = True
                stale_reason = "验收门禁命令已变更，原验收记录已过期，需要重新验收"
            elif not cur_tree or not ver_tree or cur_tree != ver_tree:
                stale = True
                stale_reason = "工作区代码在上次验收后已发生变更，原验收结果已过期，需要重新验收"

        if stale:
            return {
                "configured": True,
                "passed": False,
                "failed": True,
                "stale": True,
                "overridden": False,
                "exit_code": latest_vr.get("exit_code"),
                "attempts": max_att,
                "command": cmd,
                "override_reason": "",
                "stale_reason": stale_reason,
            }

        failed_vrs = [v for v in vrs if not v.get("passed")]
        if not failed_vrs:
            return {
                "configured": True,
                "passed": True,
                "failed": False,
                "stale": False,
                "overridden": False,
                "exit_code": 0,
                "attempts": max_att,
                "command": cmd,
                "override_reason": "",
                "stale_reason": "",
            }
        all_overridden = all(bool(v.get("manual_override")) for v in failed_vrs)
        last_f = failed_vrs[-1]
        ov_reason = ((last_f.get("manual_override") or {}).get("reason") or "") if isinstance(last_f.get("manual_override"), dict) else ""
        return {
            "configured": True,
            "passed": False,
            "failed": True,
            "stale": False,
            "overridden": all_overridden,
            "exit_code": last_f.get("exit_code"),
            "attempts": max_att,
            "command": cmd,
            "override_reason": ov_reason,
            "stale_reason": "",
        }

    def _after_step(self, task, message, output: str):
        first = next((line for line in (output or "").splitlines() if line.strip()), "")
        if QUESTION_RE.match(first):
            if task["mode"] == "leader":
                self._leader_after(task, message, output)
            else:
                self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind='question' WHERE id=?", (message["id"], task["id"]))
            return
        if self._maybe_autofix_verify(task, message, output):
            return
        failed_vr = self._is_unpassed_verify(message)
        if failed_vr is not None:
            failed_vr["autofix_exhausted"] = True
            self.db.execute("UPDATE messages SET verify_result=? WHERE id=?", (json.dumps(failed_vr, ensure_ascii=False), message["id"]))
            active_dir = self._active_dir(task)
            if task["mode"] == "leader" and (message["kind"] or "") == "work":
                plan = self._plan_of(task)
                i = message["sub_index"]
                if 0 <= i < len(plan):
                    if self._toolless(message["to_agent"]) and active_dir and (output or "").strip():
                        try: (Path(active_dir) / self._deliverable_name(plan[i], i)).write_text(output, encoding="utf-8")
                        except OSError: pass
                    plan[i]["status"] = "verify_failed"
                    self._save_plan(task["id"], plan)
            self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind='verify_failed' WHERE id=?", (message["id"], task["id"]))
            return
        if task["mode"] == "leader":
            self._leader_after(task, message, output)
            return
        kind = "review" if task["confirm_steps"] else None
        if kind:
            self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind=? WHERE id=?", (message["id"], kind, task["id"]))
            return
        self._advance(task, message, output)

    @staticmethod
    def _notes_text(task) -> str:
        notes = json.loads(task["notes"] or "[]")
        return ("多多哥中途补充的要求（优先于前面的理解）：\n" + "\n".join(f"- {n}" for n in notes) + "\n") if notes else ""

    def _resume_after_verify_resolved(self, task, m):
        """Continue normal task flow once a verify_failed step either re-verified green or received manual_override."""
        fresh_m = self.db.execute("SELECT * FROM messages WHERE id=?", (m["id"],)).fetchone()
        out = fresh_m["output"] or ""
        if task["mode"] == "leader":
            self._leader_after(task, fresh_m, out)
        elif task["confirm_steps"] and not (json.loads(fresh_m["verify_result"] or "{}").get("manual_override")):
            self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind='review' WHERE id=?", (fresh_m["id"], task["id"]))
        else:
            self._advance(task, fresh_m, out)

    def _handle_verify_failed_step(self, task, m, action: str, content: str) -> dict:
        """Handle reverify / redo / reassign / force_pass on a hard verify_cmd gate failure."""
        task_id = task["id"]
        try:
            old_vr = json.loads(m["verify_result"] or "{}")
        except ValueError:
            old_vr = {}
        active_dir = self._active_dir(task)
        if action == "reverify":
            if not active_dir or not task["verify_cmd"]:
                raise ValueError("当前任务未关联工作区或验收命令")
            new_vr = git_ops.run_verify_command(task["verify_cmd"], active_dir, timeout=120)
            new_vr["attempt"] = int(old_vr.get("attempt") or 1) + 1
            if not new_vr.get("passed"):
                new_vr["autofix_exhausted"] = True
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("UPDATE messages SET verify_result=? WHERE id=?", (json.dumps(new_vr, ensure_ascii=False), m["id"]))
                tag = f"✅ 重试验收通过（exit 0，第 {new_vr['attempt']} 次）" if new_vr.get("passed") else f"❌ 重试验收仍未通过（exit {new_vr.get('exit_code')}，第 {new_vr['attempt']} 次）"
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task_id, "自动门禁", "", "", "done", 0, m["step_index"] or 0, "note", m["sub_index"], tag, now()),
                )
                if new_vr.get("passed"):
                    self.db.execute("UPDATE tasks SET status='queued',pending_mid=NULL,pending_kind=NULL,finished_at=NULL WHERE id=?", (task_id,))
                    fresh_t = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    self._resume_after_verify_resolved(fresh_t, m)
                else:
                    self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind='verify_failed' WHERE id=?", (m["id"], task_id))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            return {"ok": True, "passed": bool(new_vr.get("passed")), "verify": new_vr}

        if action == "force_pass":
            if not content:
                raise ValueError("人工放行必须填写明确原因与风险说明（系统将留存审计记录）")
            owner = self.settings.get("owner_name") or settings_mod.DEFAULTS["owner_name"]
            override_meta = {
                "by": owner,
                "reason": content,
                "at": now(),
                "exit_code": old_vr.get("exit_code"),
                "attempts": int(old_vr.get("attempt") or 1),
            }
            updated_vr = {**old_vr, "manual_override": override_meta}
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("UPDATE messages SET verify_result=? WHERE id=?", (json.dumps(updated_vr, ensure_ascii=False), m["id"]))
                audit_line = (
                    f"⚠️ 人工放行验收门禁：命令 `{old_vr.get('command')}` 未通过（exit {old_vr.get('exit_code')}，"
                    f"共尝试 {override_meta['attempts']} 次），由 {owner} 人工放行。原因：{content}"
                )
                notes = json.loads(task["notes"] or "[]") + [audit_line]
                self.db.execute("UPDATE tasks SET notes=?,status='queued',pending_mid=NULL,pending_kind=NULL,finished_at=NULL WHERE id=?",
                                (json.dumps(notes, ensure_ascii=False), task_id))
                if task["mode"] == "leader":
                    plan = self._plan_of(task)
                    if 0 <= m["sub_index"] < len(plan):
                        plan[m["sub_index"]]["verify_overridden"] = True
                        plan[m["sub_index"]]["override_reason"] = content
                        self._save_plan(task_id, plan)
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task_id, "多多哥", "", "", "done", 0, m["step_index"] or 0, "note", m["sub_index"], audit_line, now()),
                )
                fresh_t = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                self._resume_after_verify_resolved(fresh_t, m)
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            return {"ok": True, "overridden": True}

        if action in ("redo", "reassign"):
            err_tail = self._clip(old_vr.get("output") or "（无输出）", 3000)
            att = int(old_vr.get("attempt") or 1)
            target = m["to_agent"]
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if action == "reassign":
                    if task["mode"] != "leader":
                        raise ValueError("只有 Leader 模式支持改派其他成员")
                    cand = content.strip()
                    if cand not in self._team(task) or cand == target:
                        raise ValueError("改派对象必须是团队里的其他成员")
                    arow = self.db.execute("SELECT status FROM agents WHERE name=?", (cand,)).fetchone()
                    if not arow or arow["status"] in ("manual", "unavailable", "needs_login"):
                        raise ValueError(f"{cand} 现在不可用")
                    target = cand
                    user_hint = ""
                else:
                    user_hint = content
                if user_hint:
                    notes = json.loads(task["notes"] or "[]") + [f"验收失败后补充修复提示：{user_hint}"]
                    self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task_id))
                self.db.execute("UPDATE tasks SET status='queued',pending_mid=NULL,pending_kind=NULL,finished_at=NULL WHERE id=?", (task_id,))
                fresh_t = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                gate_msg = (
                    f"【验收门禁未通过 · 人工要求继续修复（此前已尝试 {att} 次，exit {old_vr.get('exit_code')}）】\n"
                    f"验收命令：`{old_vr.get('command')}`\n报错输出：\n```\n{err_tail}\n```\n"
                    + (f"\n补充修复指示：\n{user_hint}\n" if user_hint else "\n请定位根因并彻底修复，自行运行验收命令确认 exit 0 后再提交。\n")
                )
                if fresh_t["mode"] == "leader":
                    plan = self._plan_of(fresh_t)
                    i = m["sub_index"]
                    if 0 <= i < len(plan):
                        plan[i]["agent"] = target
                        plan[i]["status"] = "rework"
                        self._save_plan(task_id, plan)
                    extra = gate_msg + REDO_MARK + self._clip(m["output"] or "", 3500)
                    self._leader_queue(fresh_t, target, self._work_prompt(fresh_t, plan, i, extra), "work", i, frm="多多哥")
                else:
                    base = (m["prompt"] or "").split("\n\n【自动门禁未通过")[0].split(REDO_MARK)[0]
                    req = base + REDO_MARK + self._clip(m["output"] or "", 3500) + "\n\n" + gate_msg
                    self.db.execute(
                        "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index) VALUES(?,?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, task_id, "多多哥", target, req[:40000], "queued", (m["hop"] or 0) + 1, m["step_index"] or 0),
                    )
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            return {"ok": True, "action": action, "agent": target}

        raise ValueError("自动验收门禁未通过，不能直接标记为验收通过；请选择「重试验收」「继续修复」，或填写原因执行「人工放行」")

    def step_action(self, task_id: str, action: str, content: str = "", target_agent: str = "") -> dict:
        """User decision on a paused task step: approve / redo / edit / answer / reassign / reverify / force_pass."""
        content = str(content or "").strip()
        target_agent = str(target_agent or "").strip().lower()
        recommend = action == "recommend"
        if recommend: action, content = "answer", RECOMMEND_TEXT
        if action not in ("approve", "redo", "edit", "answer", "reassign", "reverify", "force_pass"):
            raise ValueError("Unknown action")
        if len(content) > 20000: raise ValueError("内容太长（上限 2 万字）")
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] == "discuss" or task["status"] != "waiting_user" or not task["pending_mid"]:
                raise ValueError("这个任务现在没有等你确认的步骤")
            m = self.db.execute("SELECT * FROM messages WHERE id=?", (task["pending_mid"],)).fetchone()
            if task["pending_kind"] == "verify_failed":
                res = self._handle_verify_failed_step(task, m, action, content)
                self._export_thread(task_id)
                self._emit_event("refresh", {"task_id": task_id})
                return res
            if task["mode"] == "arena" and task["pending_kind"] == "arena" and action in ("reverify", "redo", "force_pass"):
                res = self._arena_gate_action(task, m, action, content, target_agent)
                self._export_thread(task_id)
                self._emit_event("refresh", {"task_id": task_id})
                return res
            allow_empty_redo = bool(task["mode"] == "leader" and task["pending_kind"] == "review" and action == "redo" and self._parse_verdict(m["output"] or "") == "打回")
            if action not in ("approve", "reverify") and not content and not allow_empty_redo:
                raise ValueError("请先写内容")
            if recommend and task["pending_kind"] != "question" and not (task["mode"] == "leader" and task["pending_kind"] == "review") and not (task["mode"] == "arena" and task["pending_kind"] == "arena"):
                raise ValueError("现在不是 AI 提问的步骤")
            if task["mode"] == "leader" and task["pending_kind"] == "failed" and action not in ("approve", "answer"):
                raise ValueError("失败的步骤只能重试，或改派给别的成员")
            if task["mode"] == "leader" and task["pending_kind"] == "plan" and action not in ("approve", "redo"):
                raise ValueError("计划只能确认执行，或带意见让 Leader 重新拆")
            if action == "approve" and task["pending_kind"] == "question":
                raise ValueError("AI 在等你回答问题，请回答，或直接写这一步的产出")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("UPDATE tasks SET status='queued',pending_mid=NULL,pending_kind=NULL,finished_at=NULL WHERE id=?", (task_id,))
                if task["mode"] == "leader":
                    self._leader_step(task, m, action, content, recommend)
                elif task["mode"] == "arena":
                    self._arena_step(task, m, action, content, recommend, target_agent=target_agent)
                elif action in ("redo", "answer"):
                    step = (m["step_index"] or 0) + 1
                    label = ("回答（按推荐来）" if recommend else "回答") if action == "answer" else "意见"
                    notes = json.loads(task["notes"] or "[]") + [f"第 {step} 步（{m['to_agent']}）后的{label}：{content}"]
                    self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task_id))
                    task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    base = (m["prompt"] or "").split(REDO_MARK)[0]
                    output = m["output"] or ""
                    excerpt = output if len(output) <= 6000 else output[:2000] + "\n[中间省略]\n" + output[-3500:]
                    tail = ("你刚才提的问题，多多哥回答如下。请据此完成这一步：\n" if action == "answer"
                            else "多多哥对上一版不满意，意见如下。请据此重做这一步，直接给出完整的新版本：\n") + content
                    request = base + REDO_MARK + excerpt + "\n\n" + self._notes_text(task) + tail
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index) VALUES(?,?,?,?,?,?,?,?)",
                                    (uuid.uuid4().hex, task_id, "多多哥", m["to_agent"], request[:40000], "queued", m["hop"], m["step_index"]))
                elif action == "edit":
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (uuid.uuid4().hex, task_id, "多多哥", "", "多多哥改写了第 %d 步的产出" % ((m["step_index"] or 0) + 1), "done", m["hop"], m["step_index"], content, now()))
                    self._advance(task, m, content)
                else:
                    self._advance(task, m, m["output"] or "")
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            self._export_thread(task_id)
        self._emit_event("refresh", {"task_id": task_id})
        return {"ok": True}

    # ================================================================ Leader mode
    def _owner(self, text: str) -> str:
        name = self.settings.get("owner_name") or settings_mod.DEFAULTS["owner_name"]
        return text if name == "多多哥" else text.replace("多多哥", name)

    def _vision(self, name: str) -> bool:
        spec = self.custom.get(name)
        return bool(spec.get("vision")) if spec else name in VISION_AGENTS

    def _toolless(self, name: str) -> bool:
        return name in TOOLLESS or name in self.custom

    def _persona_of(self, name: str) -> str:
        return str((self.settings.get("personas") or {}).get(name) or "").strip()

    def _caps(self, name: str, task=None) -> str:
        role = self._persona_of(name)
        _, active_m = self._resolve_model(task, name)
        m_tag = f"（当前选用模型：{active_m}）" if active_m else ""
        role_note = f"（当前岗位角色：{role[:140]}）" if role else ""
        if name in LEADER_CAPS: return LEADER_CAPS[name] + m_tag + role_note
        spec = self.custom.get(name)
        if not spec: return name + m_tag + role_note
        if spec.get("type") == "cli":
            return f"{name}（显示名 {spec['label']}）：命令行订阅 AI。{spec.get('caps') or '通用 AI'}" + m_tag + role_note
        return (f"{name}（显示名 {spec['label']}）：{spec.get('caps') or '通用 AI'}。没有任何工具：不能读写文件、不能联网、不能运行命令，"
                "只能根据提示里给它的文字写文字；开发模式下平台会把它的回复存成项目里的 Markdown 文件，也会把项目里现有的 Markdown 文档附给它。" + m_tag + role_note)

    # ---------------------------------------------------------------- settings & custom AIs
    def settings_view(self) -> dict:
        return settings_mod.public_view(self.settings)

    def update_settings(self, data: dict) -> dict:
        has_general = any(k in data for k in ("owner_name", "dev_root", "forbidden_paths"))
        if has_general:
            owner, root, forbidden = settings_mod.validate_general(
                data.get("owner_name", self.settings.get("owner_name")),
                data.get("dev_root", str(self.dev_root)),
                data.get("forbidden_paths", self.settings.get("forbidden_paths")),
            )
        else:
            owner, root, forbidden = self.settings["owner_name"], str(self.dev_root), self.settings["forbidden_paths"]
        personas = settings_mod.validate_personas(data["personas"]) if "personas" in data else dict(self.settings.get("personas") or {})
        default_models = settings_mod.validate_model_map(data["default_models"]) if "default_models" in data else dict(self.settings.get("default_models") or {})
        if any(k in data for k in ("max_discuss_agents", "max_task_agents", "max_rework")):
            max_d, max_t, max_r = settings_mod.validate_limits(
                data.get("max_discuss_agents", self._max_discuss_agents()),
                data.get("max_task_agents", self._max_task_agents()),
                data.get("max_rework", self._max_rework()),
            )
        else:
            max_d, max_t, max_r = self._max_discuss_agents(), self._max_task_agents(), self._max_rework()
        if "webhook_url" in data:
            settings_mod.save_webhook(data.get("webhook_url") or "")
        elif data.get("clear_webhook") is True:
            settings_mod.save_webhook("")
        with self.lock:
            self._remember_models(default_models)
            self.settings.update(
                owner_name=owner, dev_root=root, forbidden_paths=forbidden, personas=personas,
                default_models=default_models,
                max_discuss_agents=max_d, max_task_agents=max_t, max_rework=max_r,
            )
            settings_mod.save(self.settings)
            self.dev_root = Path(root)
            adapters_mod.OWNER_NAME = owner
            adapters_mod.set_forbidden(forbidden)
        return self.settings_view()

    def test_webhook(self, data: dict) -> dict:
        url = str(data.get("webhook_url") or "").strip() or settings_mod.load_webhook()
        if not url:
            raise ValueError("请先填写或保存 Webhook 地址")
        if not (url.startswith("https://") or settings_mod.LOCAL_URL.fullmatch(url)):
            raise ValueError("Webhook 地址需要以 https:// 开头")
        ok, msg = settings_mod.send_webhook(url, "🔔 Webhook 连通测试", "恭喜！当任务完成或需要你拍板确认时，你会收到这条推送。")
        if not ok:
            raise ValueError(msg)
        return {"ok": True, "detail": msg}

    def save_custom_agent(self, data: dict) -> dict:
        spec = settings_mod.validate_agent(data)
        key = str(data.get("api_key") or "").strip()
        with self.lock:
            name = spec["name"]
            if name in self.active: raise ValueError(f"{name} 正在干活，等它做完再改")
            if name in self.adapters and name not in self.custom: raise ValueError(f"{name} 已被占用")
            if key and spec["type"] == "openai": settings_mod.save_key(name, key)
            others = [a for a in self.settings["custom_agents"] if a["name"] != name]
            self.settings["custom_agents"] = others + [spec]
            settings_mod.save(self.settings)
            self.custom[name] = spec
            self.adapters[name] = custom_adapter(spec, settings_mod.key_file(name))
            status, detail = self.adapters[name].check()
            reason = "auth" if status == "needs_login" else ("probe_failed" if status == "unavailable" else "")
            self.db.execute("INSERT INTO agents(name,status,detail,checked_at,reason) VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET status=excluded.status,detail=excluded.detail,checked_at=excluded.checked_at,reason=excluded.reason",
                            (name, status, detail, now(), reason))
        return self.settings_view()

    def list_models(self, data: dict) -> dict:
        """Ask the provider for its model list in an isolated worker; the key goes over stdin, never argv."""
        url = str(data.get("base_url", "")).strip().rstrip("/")
        protocol, auth = data.get("protocol") or "openai", data.get("auth") or "bearer"
        if protocol not in ("openai", "anthropic") or auth not in ("bearer", "x-api-key"): raise ValueError("协议或鉴权方式不对")
        if not (url.startswith("https://") or settings_mod.LOCAL_URL.fullmatch(url)) or len(url) > 300: raise ValueError("接口地址要以 https:// 开头")
        key = str(data.get("api_key") or "").strip()
        name = str(data.get("name") or "").strip()
        source = "-"
        if not key and name in self.custom and settings_mod.key_file(name).is_file(): source = str(settings_mod.key_file(name))
        worker = settings_mod.worker_command("openai", "--list-models", "--protocol", protocol, "--auth", auth, source, url)
        env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_TOKEN"))}
        try:
            p = subprocess.run(worker, input=key + "\n", capture_output=True, text=True, timeout=40, env=env)
        except subprocess.TimeoutExpired:
            raise ValueError("获取模型列表超时，请手填模型名")
        if p.returncode != 0: raise ValueError((p.stderr.strip().splitlines() or ["获取模型列表失败"])[-1][:200])
        ids = [m for m in p.stdout.splitlines() if m.strip()][:500]
        if name:
            adapters_mod._DISCOVERED_MODELS[f"api:{name}"] = [{"id": i, "label": i} for i in ids[:150]]
        return {"models": ids}

    def _list_builtin_minimax_models(self) -> list[str]:
        ad = self.adapters.get("minimax")
        kf = getattr(ad, "key_file", None) if ad is not None else None
        if kf is None or not Path(kf).is_file():
            return []
        worker = settings_mod.worker_command("minimax", "--list-models", str(kf))
        env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_TOKEN"))}
        try:
            p = subprocess.run(worker, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, env=env)
        except (OSError, subprocess.TimeoutExpired):
            return []
        if p.returncode != 0:
            return []
        ids = [m.strip() for m in (p.stdout or "").splitlines() if m.strip()][:200]
        if ids:
            adapters_mod._DISCOVERED_MODELS["api:minimax"] = [{"id": i, "label": i} for i in ids[:150]]
        return ids

    def discover_agent_models(self, name: str) -> dict:
        if name not in self.adapters:
            raise ValueError(f"未知的 AI 成员：{name}")
        import providers as providers_mod
        spec = self.custom.get(name)
        note = ""
        if name == "minimax" and not spec:
            fetched = self._list_builtin_minimax_models()
            if fetched:
                with self.lock:
                    for mid in reversed(fetched[:30]):
                        self._remember_models({name: mid})
            providers_mod.refresh_public_catalog(self._catalog_cache_path, force=True)
            saved = list((self.settings.get("saved_models") or {}).get(name) or [])
            info = adapters_mod.discover_agent_models(name, self.adapters.get(name), spec, saved_ids=saved, live_refresh=False)
            self._emit_event("refresh", {})
            return {"agent": name, "count": len(info.get("models") or []), "note": note, **info}
        if spec and spec.get("type") == "openai":
            fetched: list[str] = []
            try:
                res = self.list_models({
                    "name": name,
                    "base_url": spec["base_url"],
                    "protocol": spec.get("protocol") or "openai",
                    "auth": spec.get("auth") or "bearer",
                })
                fetched = res.get("models") or []
                with self.lock:
                    for mid in reversed(fetched[:30]):
                        self._remember_models({name: mid})
            except ValueError as exc:
                # Graceful fallback for subscription Coding Plans that block /models (HTTP 404/405)
                note = str(exc)
            if not fetched:
                providers_mod.refresh_public_catalog(self._catalog_cache_path, force=True)
                if providers_mod.catalog_models_for(name, spec):
                    note = "已从公共模型目录同步最新模型列表"
            saved = list((self.settings.get("saved_models") or {}).get(name) or [])
            info = adapters_mod.discover_agent_models(name, self.adapters.get(name), spec, saved_ids=saved, live_refresh=False)
            self._emit_event("refresh", {})
            return {"agent": name, "count": len(info.get("models") or []), "note": note, **info}
        providers_mod.refresh_public_catalog(self._catalog_cache_path, force=True)
        saved = list((self.settings.get("saved_models") or {}).get(name) or [])
        info = adapters_mod.discover_agent_models(name, self.adapters.get(name), spec, saved_ids=saved, live_refresh=True)
        self._emit_event("refresh", {})
        return {"agent": name, "count": len(info.get("models") or []), "note": note, **info}

    def delete_custom_agent(self, name: str) -> dict:
        with self.lock:
            if name not in self.custom: raise ValueError("只能删除自己添加的 AI")
            if name in self.active: raise ValueError(f"{name} 正在干活，等它做完再删")
            busy = self.db.execute("SELECT 1 FROM messages WHERE to_agent=? AND status IN ('queued','running') LIMIT 1", (name,)).fetchone()
            if busy: raise ValueError(f"还有排队给 {name} 的活，先取消相关任务")
            self.settings["custom_agents"] = [a for a in self.settings["custom_agents"] if a["name"] != name]
            settings_mod.save(self.settings)
            self.custom.pop(name, None); self.adapters.pop(name, None)
            self.db.execute("DELETE FROM agents WHERE name=?", (name,))
            try: settings_mod.key_file(name).unlink()
            except OSError: pass
        return self.settings_view()

    def _leader_ctx(self, task) -> str:
        parts = [f"任务标题：{task['title']}", f"任务目标 / 任务书（始终以此为准）：\n{task['goal']}"]
        notes = self._notes_text(task)
        if notes: parts.append(notes.strip())
        active = self._active_dir(task)
        if active: parts.append(f"开发模式：项目目录 {active}（交付物应写进这个目录）")
        else: parts.append("普通模式：没有项目目录，交付物就是你回复的文字。")
        if task["verify_cmd"]: parts.append(f"自动验收门禁命令：{task['verify_cmd']}（执行者完成后平台会自动运行并附上真实结果）")
        return "\n".join(parts)

    @staticmethod
    def _plan_of(task) -> list:
        try: return json.loads(task["plan"] or "{}").get("subtasks", [])
        except (TypeError, ValueError): return []

    def _save_plan(self, task_id, plan, index=None):
        self.db.execute("UPDATE tasks SET plan=? WHERE id=?", (json.dumps({"subtasks": plan}, ensure_ascii=False), task_id))
        if index is not None: self.db.execute("UPDATE tasks SET plan_index=? WHERE id=?", (index, task_id))

    @staticmethod
    def _plan_lines(plan) -> str:
        names = {"pending": "待做", "running": "进行中", "review": "验收中", "rework": "返工中", "passed": "已通过", "escalated": "等多多哥", "verify_failed": "门禁未过", "failed": "失败"}
        out = []
        for i, s in enumerate(plan):
            deps = s.get("depends_on")
            dep_note = (" · 可并行" if deps == [] and i > 0 else (f" · 依赖 #{',#'.join(str(d + 1) for d in deps)}" if deps else ""))
            ov_note = " · ⚠️人工放行" if s.get("verify_overridden") else ""
            out.append(f"{i + 1}. [{s['agent']}] {s['title']}（{names.get(s.get('status'), s.get('status'))}{ov_note}{dep_note}）")
        return "\n".join(out)

    def _team(self, task):
        return [a for a in json.loads(task["agents"]) if a in self.adapters]

    def _plan_prompt(self, task, feedback: str = "") -> str:
        team = self._team(task)
        caps = "\n".join(f"- {self._caps(a, task)}" for a in team)
        scap = self._subtask_cap()
        return (f"你是这个任务的 Leader（负责人）：先把任务拆成子任务、分给团队成员，之后逐个验收，最后写验收报告。现在做第一步：拆分计划。\n\n"
                f"{self._leader_ctx(task)}\n\n团队成员与能力（只能用这些编号分配）：\n{caps}\n\n"
                "要求：\n"
                f"1. 拆成 1–{scap} 个子任务；每个子任务只交给一个成员，严格按能力分配（读写文件、跑命令的活不要给做不到的成员）。你自己也可以接子任务。\n"
                "2. 每个子任务写清：要做什么（instructions，含交付物的文件名或形式）、合格标准（acceptance，必须可以检查，例如「项目目录里有 测试方案.md，含用例表、通过标准、风险三节」）。\n"
                "3. 可选填 `depends_on`（前置子任务的序号数组，从 1 开始，如 `[]` 表示无前置依赖、可与其他不同成员的子任务并行启动；`[1]` 表示等第 1 步验收通过后再跑；不填则默认按顺序串行）。\n"
                "4. 任务书里「尚未确定」的事项，按其中的推荐做法写进相关子任务，不要留给执行者去问。\n"
                "5. 子任务之间的产出会自动传给后面的人；没有工具的成员看不到文件，只能看到前面产出的文字。\n"
                '6. 先用一两句话说总体思路，然后只输出一个 ```json 代码块，格式：{"subtasks":[{"title":"","agent":"","instructions":"","acceptance":"","depends_on":[]}]}。不要输出别的代码块。'
                + (f"\n\n【需要修改】{feedback}" if feedback else ""))

    def _parse_plan(self, task, output: str, base_offset: int = 0):
        blocks = PLAN_BLOCK.findall(output or "")
        raw = blocks[-1] if blocks else (output[output.find("{"):output.rfind("}") + 1] if "{" in (output or "") else "")
        try: data = json.loads(raw)
        except ValueError: return None, "没找到可以解析的 ```json 计划代码块"
        items = data.get("subtasks") if isinstance(data, dict) else None
        scap = self._subtask_cap()
        if not isinstance(items, list) or not 1 <= len(items) <= scap:
            return None, f"subtasks 必须是 1–{scap} 个子任务的列表"
        team, plan = self._team(task), []
        for idx, it in enumerate(items):
            if not isinstance(it, dict): return None, "每个子任务必须是对象"
            title, ins, acc = (str(it.get(k) or "").strip() for k in ("title", "instructions", "acceptance"))
            if not title or not ins or not acc: return None, "每个子任务都要有 title、instructions、acceptance"
            agent = str(it.get("agent") or "").strip().lower()
            agent = {"antigravity": "gemini"}.get(agent, agent)
            if agent not in team: agent = task["leader"]
            global_i = base_offset + idx
            if "depends_on" in it and isinstance(it["depends_on"], list):
                deps = sorted({int(d) - 1 for d in it["depends_on"] if isinstance(d, int) and 1 <= d <= global_i})
            else:
                deps = [global_i - 1] if global_i > 0 else []
            plan.append({"title": title[:120], "agent": agent, "instructions": ins[:4000], "acceptance": acc[:2000],
                         "depends_on": deps, "status": "pending", "rework": 0, "asks": 0})
        return plan, ""

    def _leader_queue(self, task, to, prompt, kind, sub=-1, frm="hub"):
        count = self.db.execute("SELECT count(*) FROM messages WHERE task_id=?", (task["id"],)).fetchone()[0]
        if count >= LEADER_MAX_MESSAGES:
            self.db.execute("UPDATE tasks SET status='hop_limit',finished_at=? WHERE id=?", (now(), task["id"]))
            return None
        mid = uuid.uuid4().hex
        self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (mid, task["id"], frm, to, prompt[:60000], "queued", count + 1, max(sub, 0), kind, sub))
        self.db.execute("UPDATE tasks SET status='queued',finished_at=NULL WHERE id=? AND status NOT IN ('cancelled')", (task["id"],))
        return mid

    def _last_work(self, task_id, sub):
        return self.db.execute("SELECT * FROM messages WHERE task_id=? AND kind='work' AND sub_index=? AND status='done' ORDER BY rowid DESC LIMIT 1", (task_id, sub)).fetchone()

    @staticmethod
    def _clip(text, n):
        text = text or ""
        return text if len(text) <= n else text[:n // 3] + "\n[中间省略]\n" + text[-(n - n // 3):]

    @staticmethod
    def _deliverable_name(s, i) -> str:
        m = MD_NAME.search(s.get("instructions", "")) or MD_NAME.search(s.get("acceptance", ""))
        name = m.group(1) if m else f"子任务{i + 1}-{s['title']}.md"
        name = re.sub(r"[\\/:*?\"<>|\s]+", "_", name).lstrip(".")[:120]
        return name if name.endswith(".md") else name + ".md"

    def _project_docs(self, task, limit=12000) -> str:
        """Markdown files at the top of the project dir, newest first, for agents that cannot read files."""
        active = self._active_dir(task)
        root = Path(active)
        blocked = self._blocked_preview_paths(task, active)
        try:
            files = sorted(
                (f for f in root.glob("*.md") if f.is_file() and not f.is_symlink() and not f.name.startswith(".") and f.name not in blocked),
                key=lambda f: f.stat().st_mtime,
                reverse=True,
            )
        except OSError: return ""
        parts, size = [], 0
        for f in files:
            try: text = f.read_text(encoding="utf-8", errors="replace")
            except OSError: continue
            piece = f"===== {f.name} =====\n{self._clip(text, 4000)}"
            if size + len(piece) > limit: parts.append(f"（{f.name} 等更多文件因长度省略）"); break
            parts.append(piece); size += len(piece)
        return "\n\n".join(parts)

    def _work_prompt(self, task, plan, i, extra=""):
        s = plan[i]
        if self._toolless(s["agent"]):
            note = ("【重要】你没有任何工具：不能读写文件、不能联网、不能运行命令。不要写「我会先读取……再生成……」这类计划，那等于没有交付。"
                    "把完整的交付内容直接写在这次回复里（例如整份 Markdown 文档的全文），从标题开始写到结尾。")
            if task["project_dir"]:
                note += f"\n平台会把你的回复原样保存为项目目录里的 {self._deliverable_name(s, i)}。"
                docs = self._project_docs(task)
                if docs: note += "\n\n项目目录里现有文档的内容（供你参考，你看不到别的文件）：\n" + docs
            extra = (note + ("\n\n" + extra if extra else ""))
        prior, size = [], 0
        for j in range(i):
            w = self._last_work(task["id"], j)
            if not w: continue
            piece = f"子任务 {j + 1}（{plan[j]['agent']}）{plan[j]['title']}：\n{self._clip(w['output'], 2500)}"
            if size + len(piece) > 9000: prior.append(f"（子任务 {j + 1} 的产出过长，已省略）"); continue
            prior.append(piece); size += len(piece)
        return (f"{self._leader_ctx(task)}\n\n你是 {s['agent']}，负责子任务 {i + 1}/{len(plan)}：{s['title']}\n"
                f"要做的事：{s['instructions']}\n合格标准（Leader 会按这个验收，只说打算做、没交付会被打回）：{s['acceptance']}\n\n"
                f"整体计划：\n{self._plan_lines(plan)}\n"
                + ("\n前面已通过的子任务产出（供参考）：\n" + "\n\n".join(prior) + "\n" if prior else "")
                + (f"\n{extra}\n" if extra else "")
                + "\n直接完成并交付这个子任务。")

    def _review_prompt(self, task, plan, i, work_output, extra=""):
        s = plan[i]
        return (f"你是这个任务的 Leader，现在验收子任务 {i + 1}/{len(plan)}：{s['title']}（执行者：{s['agent']}）\n\n{self._leader_ctx(task)}\n\n"
                f"子任务要求：{s['instructions']}\n合格标准：{s['acceptance']}\n\n执行者的交付（原文）：\n{self._clip(work_output, 9000)}\n"
                + (f"\n{extra}\n" if extra else "")
                + "\n验收规则：\n- 必须拿证据：开发模式下亲自打开相关文件核对，能运行的就运行（测试、脚本）；普通模式下逐条对照文字。执行者自称「已完成」不算数。\n"
                "- 只说打算做、没有实际交付物的，一律打回。\n"
                "- 第一行必须是这三行之一：「验收：通过」「验收：打回」「验收：问多多哥」。\n"
                "- 第二行起：通过 → 列出你核对过的证据（看了哪些文件、跑了什么、结果如何）；打回 → 写清具体要改什么，让执行者照着就能改；"
                "问多多哥 → 只在必须他本人拍板时用（花钱、对外发布、账号、方向取舍、个人偏好），写成选择题（A/B/C，大白话，标【推荐】）。")

    def _answer_prompt(self, task, plan, i, question):
        s = plan[i]
        return (f"你是这个任务的 Leader。执行者 {s['agent']} 在做子任务 {i + 1}「{s['title']}」时提了问题。\n\n{self._leader_ctx(task)}\n\n"
                f"子任务要求：{s['instructions']}\n合格标准：{s['acceptance']}\n\n执行者的问题：\n{self._clip(question, 4000)}\n\n"
                "先根据任务书、计划和常识自己回答，能答就答；只有花钱、对外发布、账号、方向性取舍、明显的个人偏好这类必须多多哥本人拍板的事，才转给他。\n"
                "输出格式：能回答 → 第一行写「回答：」，后面逐条给出明确答复；必须多多哥拍板 → 整条以「需要多多哥确认：」开头，写成选择题（A/B/C，大白话，标【推荐】）。")

    def _report_prompt(self, task, plan):
        rows = []
        for i, s in enumerate(plan):
            rv = self.db.execute("SELECT output FROM messages WHERE task_id=? AND kind='review' AND sub_index=? AND status='done' ORDER BY rowid DESC LIMIT 1", (task["id"], i)).fetchone()
            ov_warn = f"（⚠️ 自动门禁未通过，由人工放行：{s.get('override_reason','')}——严禁写成测试通过）" if s.get("verify_overridden") else ""
            rows.append(f"{i + 1}. {s['title']}（{s['agent']}）：{'已通过' if s.get('status') == 'passed' else s.get('status')}{ov_warn}；验收记录摘要：{self._clip(rv['output'] if rv else '多多哥直接确认', 600)}")
        return (f"你是这个任务的 Leader，所有子任务都已验收。请给多多哥写最终验收报告。\n\n{self._leader_ctx(task)}\n\n子任务与验收结论：\n" + "\n".join(rows) +
                "\n\n格式：## 交付物（文件路径或内容位置）\n## 已验证（附证据）\n## 未验证 / 风险\n## 建议的下一步\n用大白话、简洁。开发模式下可以再快速核对一遍交付文件是否都在。")

    def _leader_schedule(self, task, plan, start_index: int | None = None):
        """Dispatch all pending subtasks whose DAG dependencies are satisfied (supporting parallel independent subtasks)."""
        if all(s.get("status") == "passed" for s in plan):
            has_report = self.db.execute(
                "SELECT 1 FROM messages WHERE task_id=? AND kind='report' AND status IN ('queued','running')",
                (task["id"],),
            ).fetchone()
            if not has_report:
                fresh = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                self._leader_queue(fresh, fresh["leader"], self._report_prompt(fresh, plan), "report")
            return

        busy_agents = {s["agent"] for s in plan if s.get("status") in ("running", "rework")}
        dev_writer_busy = bool(task["project_dir"]) and any(
            not self._toolless(s["agent"]) for s in plan if s.get("status") in ("running", "rework")
        )
        started_any = False
        first_started = None
        for k, s in enumerate(plan):
            if start_index is not None and k < start_index:
                continue
            if s.get("status") != "pending":
                continue
            deps = s.get("depends_on") if isinstance(s.get("depends_on"), list) else ([k - 1] if k > 0 else [])
            if not all(0 <= d < len(plan) and plan[d].get("status") == "passed" for d in deps):
                continue
            ag = s["agent"]
            if ag in busy_agents:
                continue
            is_dev_writer = bool(task["project_dir"]) and not self._toolless(ag)
            if is_dev_writer and dev_writer_busy:
                continue
            s["status"] = "running"
            busy_agents.add(ag)
            if is_dev_writer:
                dev_writer_busy = True
            if first_started is None:
                first_started = k
            started_any = True
            self._save_plan(task["id"], plan, first_started)
            fresh = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            self._leader_queue(fresh, ag, self._work_prompt(fresh, plan, k), "work", k, frm=fresh["leader"])
        if not started_any:
            self._save_plan(task["id"], plan)

    def _leader_start(self, task, plan, i):
        self._leader_schedule(task, plan, start_index=i)

    def _leader_next(self, task, plan, i):
        plan[i]["status"] = "passed"
        self._save_plan(task["id"], plan)
        self._leader_schedule(task, plan)

    def _leader_wait(self, task, mid, kind):
        self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind=? WHERE id=?", (mid, kind, task["id"]))

    def _leader_after(self, task, m, output: str):
        kind, i, plan = m["kind"] or "", m["sub_index"], self._plan_of(task)
        first = next((line for line in (output or "").splitlines() if line.strip()), "")
        if kind == "chat":
            offset = len(plan)
            is_launch = (m["speaker"] or "") in ("launch", "launch_auto")
            parsed, err = self._parse_plan(task, output, base_offset=offset) if (is_launch or PLAN_BLOCK.search(output or "")) else (None, "")
            if parsed:
                self._save_plan(task["id"], plan + parsed, offset)
                if (m["speaker"] or "") == "launch_auto":
                    self._leader_start(task, plan + parsed, offset)
                else:
                    self._leader_wait(task, m["id"], "plan")
            elif is_launch:
                tries = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND kind='chat' AND speaker IN ('launch','launch_auto')", (task["id"],)).fetchone()[0]
                if tries < 3:
                    mid = self._leader_queue(task, task["leader"], (m["prompt"] or "") + f"\n\n【需要修改】上一版未能解析出子任务 JSON 计划（{err}）。请先用一句话说明思路，然后输出 ```json {{\"subtasks\":[...]}} ``` 代码块。", "chat", offset, frm="多多哥")
                    if mid:
                        self.db.execute("UPDATE messages SET speaker=? WHERE id=?", (m["speaker"], mid))
                else:
                    self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task["id"]))
            else:
                self.db.execute("UPDATE tasks SET status=?,finished_at=? WHERE id=?", (m["speaker"] if m["speaker"] in ("done", "failed", "hop_limit") else "done", now(), task["id"]))
            return
        if kind == "plan":
            parsed, err = self._parse_plan(task, output)
            if parsed is None:
                tries = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND kind='plan'", (task["id"],)).fetchone()[0]
                if tries >= 3:
                    self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task["id"])); return
                self._leader_queue(task, task["leader"], self._plan_prompt(task, f"上一版计划无法解析（{err}）。请按格式重新输出完整计划。"), "plan"); return
            self._save_plan(task["id"], parsed, 0)
            if task["confirm_steps"]: self._leader_wait(task, m["id"], "plan")
            else: self._leader_start(task, parsed, 0)
            return
        if not plan or not 0 <= i < len(plan) and kind != "report":
            self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task["id"])); return
        if kind == "work":
            if QUESTION_RE.match(first):
                plan[i]["asks"] = plan[i].get("asks", 0) + 1
                self._save_plan(task["id"], plan)
                if plan[i]["asks"] <= LEADER_MAX_ASKS:
                    self._leader_queue(task, task["leader"], self._answer_prompt(task, plan, i, output), "answer", i, frm=m["to_agent"])
                else: self._leader_wait(task, m["id"], "question")
                return
            plan[i]["status"] = "review"
            self._save_plan(task["id"], plan)
            saved = ""
            active_dir = self._active_dir(task)
            if self._toolless(m["to_agent"]) and active_dir and (output or "").strip():
                target = Path(active_dir) / self._deliverable_name(plan[i], i)
                try:
                    target.write_text(output, encoding="utf-8")
                    saved = f"（{m['to_agent']} 没有工具，平台已把它的回复原样保存为 {target}，请核对这个文件。）"
                except OSError: saved = f"（平台尝试把 {m['to_agent']} 的回复保存为 {target} 失败。）"
            if m["verify_result"]:
                try:
                    vr = json.loads(m["verify_result"])
                    ov = vr.get("manual_override")
                    att_s = f"，共尝试 {vr.get('attempt', 1)} 次" if vr.get("attempt") else ""
                    if vr.get("passed"):
                        verdict_tag = f"通过 (exit 0{att_s})"
                    elif ov:
                        verdict_tag = f"⚠️ 未通过 (exit {vr.get('exit_code')}{att_s}) · 已由用户带警告人工放行（原因：{ov.get('reason','')}）【重要：报告与结论中必须如实注明门禁未通过，不得写成测试通过】"
                    else:
                        verdict_tag = f"未通过 (exit {vr.get('exit_code')}{att_s})"
                    saved = (saved + "\n\n" if saved else "") + (
                        f"【平台自动执行验收门禁结果（客观事实）】\n命令：{vr.get('command')}\n"
                        f"结论：{verdict_tag}（耗时 {vr.get('duration')}s）\n"
                        f"终端输出末尾：\n{self._clip(vr.get('output') or '（无输出）', 2500)}"
                    )
                except ValueError:
                    pass
            self._leader_queue(task, task["leader"], self._review_prompt(task, plan, i, output, saved), "review", i, frm=m["to_agent"])
        elif kind == "answer":
            if ESCALATE_RE.match(first):
                plan[i]["status"] = "escalated"; self._save_plan(task["id"], plan)
                self._leader_wait(task, m["id"], "question"); return
            question = (self.db.execute("SELECT output FROM messages WHERE task_id=? AND kind='work' AND sub_index=? ORDER BY rowid DESC LIMIT 1", (task["id"], i)).fetchone() or {"output": ""})["output"]
            extra = f"你上次提的问题：\n{self._clip(question, 2000)}\n\nLeader 的回答（据此直接完成，不要再问同样的问题）：\n{self._clip(output, 3000)}"
            self._leader_queue(task, plan[i]["agent"], self._work_prompt(task, plan, i, extra), "work", i, frm=task["leader"])
        elif kind == "review":
            verdict = self._parse_verdict(output)
            if verdict == "通过": self._leader_next(task, plan, i)
            elif verdict == "打回":
                plan[i]["rework"] = plan[i].get("rework", 0) + 1
                if plan[i]["rework"] > self._max_rework():
                    plan[i]["status"] = "escalated"; self._save_plan(task["id"], plan)
                    self._leader_wait(task, m["id"], "review"); return
                plan[i]["status"] = "rework"; self._save_plan(task["id"], plan)
                prev = self._last_work(task["id"], i)
                extra = (f"Leader 验收没通过（第 {plan[i]['rework']} 次打回），意见如下，据此修改并交出完整的新版本：\n{self._clip(output, 4000)}"
                         + REDO_MARK + self._clip(prev["output"] if prev else "", 4000))
                self._leader_queue(task, plan[i]["agent"], self._work_prompt(task, plan, i, extra), "work", i, frm=task["leader"])
            else:   # 问多多哥, or the Leader broke the verdict format: let 多多哥 decide rather than guess
                plan[i]["status"] = "escalated"; self._save_plan(task["id"], plan)
                self._leader_wait(task, m["id"], "review")
        elif kind == "report":
            self.db.execute("UPDATE tasks SET status='done',finished_at=? WHERE id=?", (now(), task["id"]))

    def say(self, task_id: str, content: str, attachments: list | None = None) -> dict:
        """多多哥 talks to a (non-discussion) task at any stage."""
        content, names = str(content or "").strip(), attachments or []
        if not content and not names: raise ValueError("请先写内容或加文件")
        if len(content) > 20000: raise ValueError("内容太长（上限 2 万字）")
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] == "discuss": raise ValueError("Not a task")
            if task["status"] == "cancelled": raise ValueError("任务已取消")
            if names: self.attachment_paths(task_id, names)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                labels = [self.display_name(p) for p in self.attachment_paths(task_id, names)] if names else []
                text = content + (("\n（附件：" + "、".join(labels) + "）") if labels else "")
                self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at,attachments) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (uuid.uuid4().hex, task_id, "多多哥", "", "", "done", 0, 0, "note", -1, text, now(), json.dumps(names)))
                if names: self.db.execute("UPDATE tasks SET files=? WHERE id=?", (json.dumps(json.loads(task["files"] or "[]") + names), task_id))
                notes = json.loads(task["notes"] or "[]") + [f"多多哥补充：{text}"]
                self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task_id))
                task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                finished = task["status"] in ("done", "failed", "hop_limit")
                result = {"mode": "note"}
                if task["mode"] == "leader" and finished:
                    prev = task["status"]
                    mid = self._leader_queue(task, task["leader"], self._chat_prompt(task, text), "chat", len(self._plan_of(task)), frm="多多哥")
                    if mid: self.db.execute("UPDATE messages SET speaker=? WHERE id=?", (prev, mid)); result = {"mode": "leader_chat"}
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            if names and task["project_dir"]: self._copy_to_project(task, names)
            self._export_thread(task_id)
            return result

    def _chat_prompt(self, task, text) -> str:
        plan = self._plan_of(task)
        report = self.db.execute("SELECT output FROM messages WHERE task_id=? AND kind IN ('report','chat') AND status='done' ORDER BY rowid DESC LIMIT 1", (task["id"],)).fetchone()
        caps = "\n".join(f"- {self._caps(a)}" for a in self._team(task))
        state = {"done": "已经全部完成", "failed": "中途失败停下了", "hop_limit": "到了步数上限停下了"}.get(task["status"], task["status"])
        return (f"你是这个任务的 Leader。任务{state}。多多哥看了结果，现在对你说：\n{text}\n\n{self._leader_ctx(task)}\n\n"
                f"目前的计划与结果：\n{self._plan_lines(plan) or '（还没有计划）'}\n\n"
                + (f"你上一次给他的报告 / 回复（摘要）：\n{self._clip(report['output'], 3000)}\n\n" if report else "")
                + f"团队成员与能力：\n{caps}\n\n怎么回应：\n"
                "- 如果他是在提问、讨论、要你解释或出主意：直接用大白话回答；需要他做决定的，给 2–3 个下一步选项并标【推荐】。这种情况不要输出 json。\n"
                "- 如果他明确要你们继续干活（新需求、下一阶段、修改某个交付物）：先用一两句话说明安排，然后输出一个 ```json 代码块，"
                '格式：{"subtasks":[{"title":"","agent":"","instructions":"","acceptance":""}]}，只列新增的子任务（会接在原计划后面，执行前先给他过目）。'
                "最多 " + f"{LEADER_MAX_SUBTASKS} 个，按能力分配，合格标准要能检查。")

    def _collect_task_deliverables(self, task) -> list[tuple[str, str]]:
        """Collect all accepted/latest deliverables of a task as (filename, markdown_body) pairs."""
        files: list[tuple[str, str]] = []
        notes = self._notes_text(task)
        goal_doc = f"# {task['title']}\n\n## 任务目标\n\n{(task['goal'] or '').strip()}\n"
        if notes:
            goal_doc += f"\n## 补充说明与过程记录\n\n{notes.strip()}\n"
        files.append(("00-任务目标与补充要求.md", goal_doc))

        plan = self._plan_of(task)
        if plan:
            for idx, s in enumerate(plan):
                w = self._last_work(task["id"], idx)
                if w and (w["output"] or "").strip():
                    slug = re.sub(r"[\\/:*?\"<>|\s]+", "_", str(s.get("title") or "子任务")).strip("._")[:50] or f"subtask_{idx + 1}"
                    body = f"# 子任务 {idx + 1}：{s.get('title', '')}（执行：{s.get('agent', '')}）\n\n{w['output'].strip()}\n"
                    files.append((f"{idx + 1:02d}-{slug}.md", body))
        elif task["mode"] == "arena":
            try:
                meta = json.loads(task["arena_meta"] or "{}")
            except ValueError:
                meta = {}
            winner = meta.get("winner") or meta.get("recommended") or ""
            aws = self.db.execute("SELECT * FROM messages WHERE task_id=? AND kind='arena_work' AND status='done' ORDER BY rowid", (task["id"],)).fetchall()
            picked = [m for m in aws if m["to_agent"] == winner] if winner else list(aws)
            for idx, m in enumerate(picked or aws):
                if (m["output"] or "").strip():
                    tag = "采纳方案" if m["to_agent"] == winner else "参赛方案"
                    files.append((f"{idx + 1:02d}-{tag}-{m['to_agent']}.md", f"# {tag}（{m['to_agent']}）\n\n{m['output'].strip()}\n"))
            jdg = self.db.execute("SELECT * FROM messages WHERE task_id=? AND kind='arena_judge' AND status='done' ORDER BY rowid DESC LIMIT 1", (task["id"],)).fetchone()
            if jdg and (jdg["output"] or "").strip():
                files.append(("90-裁判评审结论.md", f"# 裁判评审结论（{jdg['to_agent']}）\n\n{jdg['output'].strip()}\n"))
        else:
            steps = self.db.execute(
                "SELECT * FROM messages WHERE task_id=? AND status='done' AND from_agent!='多多哥' AND kind NOT IN ('triage','report','note') ORDER BY rowid",
                (task["id"],),
            ).fetchall()
            for idx, m in enumerate(steps):
                if (m["output"] or "").strip():
                    ag = m["to_agent"] or m["from_agent"]
                    files.append((f"{idx + 1:02d}-步骤{idx + 1}-{ag}.md", f"# 第 {idx + 1} 步交付（{ag}）\n\n{m['output'].strip()}\n"))

        rep = self.db.execute("SELECT * FROM messages WHERE task_id=? AND kind='report' AND status='done' ORDER BY rowid DESC LIMIT 1", (task["id"],)).fetchone()
        if rep and (rep["output"] or "").strip():
            files.append(("99-最终验收报告.md", f"# 最终验收报告（{rep['to_agent']}）\n\n{rep['output'].strip()}\n"))
        return files

    def _materialize_deliverables(self, task, target_dir: str) -> list[str]:
        items = self._collect_task_deliverables(task)
        out_dir = Path(target_dir) / "docs" / "上游交付"
        out_dir.mkdir(parents=True, exist_ok=True)
        rels: list[str] = []
        for fname, body in items:
            clean = safe_filename(fname, "deliverable.md")
            if not clean.endswith(".md"):
                clean += ".md"
            (out_dir / clean).write_text(body, encoding="utf-8")
            rels.append(f"docs/上游交付/{clean}")
        return rels

    def _launch_plan_prompt(self, task, instructions: str, rel_docs: list[str], digest: str = "") -> str:
        team = self._team(task)
        caps = "\n".join(f"- {self._caps(a, task)}" for a in team)
        scap = self._subtask_cap()
        active = self._active_dir(task)
        ws_brief = self._workspace_brief(active) if active else ""
        doc_hint = (
            "上游阶段的完整交付文档已由平台自动归档写入当前工作区：\n"
            + "\n".join(f"- `{p}`" for p in rel_docs)
            + "\n请在拆分子任务时明确要求执行者先阅读 `docs/上游交付/` 下的对应规格文档，再按规格落地编写代码与测试。\n\n"
            if rel_docs
            else ""
        )
        return (
            "你是这个任务的 Leader（负责人）。本任务的前序交付阶段已经全部完成，现在多多哥在「交付落地台」点击了【启动工程实装阶段】！\n\n"
            f"【多多哥本次实装指令】\n{instructions}\n\n"
            f"{self._leader_ctx(task)}\n\n"
            + (f"当前工作区目录快照：\n{ws_brief}\n\n" if ws_brief else "")
            + doc_hint
            + (f"上游交付核心内容摘要：\n{digest}\n\n" if digest else "")
            + f"当前可用团队成员与能力（只能用这些编号分配）：\n{caps}\n\n"
            "请立即拆分出**落地实装阶段**的子任务计划：\n"
            f"1. 拆成 1–{scap} 个实装子任务（如核心模块实现、前后端联调、自动化测试验证等）；读写文件与跑命令的工作必须分配给有读写工具的成员，绝不要分给无工具纯文本成员。\n"
            "2. 每个子任务写清 `instructions`（具体要创建/修改哪些文件、依据哪份上游交付文档）和可客观检验的 `acceptance`（如文件存在、接口可调通、单测命令通过）。\n"
            "3. 互不冲突的独立模块可填 `depends_on: []` 并行开发；有前后依赖的填对应序号（注意序号是接在总计划后的全局序号，或留空默认串行）。\n"
            '4. 先用一两句话说明实装总体安排，然后只输出一个 ```json 代码块，格式：{"subtasks":[{"title":"","agent":"","instructions":"","acceptance":"","depends_on":[]}]}。'
        )

    def launch_execution(self, task_id: str, data: dict) -> dict:
        """Transition completed deliverables into real execution/coding (in-place Phase 2 or a new linked dev task)."""
        action = str(data.get("action") or "continue").strip()
        if action not in ("continue", "new_task"):
            raise ValueError("action 必须是 continue 或 new_task")
        instructions = str(data.get("instructions") or "").strip()[:15000]
        if not instructions:
            instructions = "请严格依据上游阶段已通过的全部方案与交付物，在工程目录中完成实际代码落地、配置与自测验证。"
        confirm_steps = bool(data.get("confirm_steps", True))
        use_worktree = bool(data.get("use_worktree", True))
        verify_cmd = str(data.get("verify_cmd") or "").strip()
        if len(verify_cmd) > 500 or "\x00" in verify_cmd:
            raise ValueError("验收命令格式无效（上限 500 字符）")

        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] == "discuss":
                raise ValueError("任务不存在或不支持交付落地")
            if task["status"] == "cancelled":
                raise ValueError("任务已取消")
            if task["status"] not in ("done", "hop_limit", "failed"):
                raise ValueError("请先等当前阶段执行完毕，再从交付落地台启动实装")
            raw_dir = str(data.get("project_dir")).strip() if ("project_dir" in data and data.get("project_dir") is not None) else task["project_dir"]
            project_dir = validate_project_dir(raw_dir, self.dev_root, (ROOT, self.root), create=False) if raw_dir else ""
            if verify_cmd and not project_dir:
                raise ValueError("只有填写了落地项目目录（开发模式）才能配置自动验收门禁命令")
            if not verify_cmd and project_dir and task["verify_cmd"] and "verify_cmd" not in data:
                verify_cmd = task["verify_cmd"]
            req_inherit = git_ops.validate_inherit_files(data.get("inherit_files"))
            if req_inherit and not project_dir:
                raise ValueError("只有填写了落地项目目录才能选择继承本地文件")
            if req_inherit and not use_worktree:
                raise ValueError("未开启 Git Worktree 沙盒时无需选择继承本地文件")

            deliverables = self._collect_task_deliverables(task)
            digest_parts: list[str] = []
            used_chars = 0
            for fname, body in deliverables[1:] or deliverables:
                snippet = f"### {fname}\n{self._clip(body, 2200)}"
                if used_chars + len(snippet) > 8500:
                    digest_parts.append(f"（其余交付文档如 {fname} 已完整保存在 docs/上游交付/ 目录中）")
                    break
                digest_parts.append(snippet)
                used_chars += len(snippet)
            digest = "\n\n".join(digest_parts)

            max_t = self._max_task_agents()
            avail = [
                r["name"]
                for r in self.db.execute("SELECT name, status FROM agents ORDER BY name")
                if r["name"] in self.adapters and r["status"] in ("available", "busy")
            ]
            if not avail:
                raise ValueError("当前没有可用的 AI 成员")
            req_agents = data.get("agents")
            if isinstance(req_agents, list) and req_agents:
                agents = [a for a in req_agents if a in avail][:max_t]
            else:
                agents = [a for a in json.loads(task["agents"] or "[]") if a in avail]
                if project_dir:
                    coders = [a for a in ("claude", "codex", "gemini") if a in avail and not self._toolless(a)] + [
                        a for a in avail if not self._toolless(a) and a not in ("claude", "codex", "gemini")
                    ]
                    if coders and not any(not self._toolless(a) for a in agents):
                        for c in coders:
                            if c not in agents and len(agents) < max_t:
                                agents.append(c)
                if not agents:
                    agents = avail[:max_t]

            cur_leader = task["leader"] or ""
            if cur_leader in agents and (not project_dir or not self._toolless(cur_leader)):
                leader = cur_leader
            else:
                leader = self._pick_router_agent(agents, "", bool(project_dir))
            if leader not in agents:
                agents = [leader] + [a for a in agents if a != leader][: max_t - 1]
            try:
                base_overrides = json.loads(task["model_overrides"] or "{}")
            except ValueError:
                base_overrides = {}
            if isinstance(data.get("model_overrides"), dict):
                base_overrides.update(data["model_overrides"])
            clean_models = settings_mod.validate_model_map(base_overrides)

        if action == "new_task":
            rel_docs: list[str] = []
            if project_dir:
                Path(project_dir).mkdir(parents=True, exist_ok=True)
                rel_docs = self._materialize_deliverables(task, project_dir)
            new_title = str(data.get("title") or f"【落地实装】{task['title']}")[:200]
            doc_block = (
                "## 上游已归档交付文档（位于项目目录 `docs/上游交付/`，编码前请先阅读）\n"
                + "\n".join(f"- `{p}`" for p in rel_docs)
                + "\n\n"
                if rel_docs
                else ""
            )
            new_goal = (
                f"本任务由已完成的上游任务「{task['title']}」（ID: {task_id}）一键发起工程落地实装。\n\n"
                f"## 本阶段实装目标与要求\n{instructions}\n\n"
                + doc_block
                + f"## 上游交付核心摘要\n{self._clip(digest, 11000)}"
            )[:19000]
            task_mode = str(data.get("task_mode") or "auto").strip()
            if task_mode not in ("auto", "leader"):
                task_mode = "auto"
            new_tid = self.create_task(
                title=new_title,
                goal=new_goal,
                agents=[] if task_mode == "auto" and not req_agents else agents,
                mode=task_mode,
                initiator=self.settings.get("owner_name") or "多多哥",
                confirm_steps=confirm_steps,
                project_dir=project_dir,
                leader=leader if task_mode == "leader" else "",
                use_worktree=bool(project_dir and use_worktree),
                verify_cmd=verify_cmd if project_dir else "",
                model_overrides=clean_models,
                inherit_files=req_inherit if (project_dir and use_worktree) else None,
            )
            with self.lock:
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task_id, "多多哥", "", "", "done", 0, 0, "note", -1, f"📦 已将本单交付物归档并新建独立实装任务：「{new_title}」（ID: {new_tid}）", now()),
                )
            self._emit_event("refresh", {"task_id": task_id})
            return {"ok": True, "action": "new_task", "task_id": new_tid, "docs": rel_docs}

        # action == "continue": upgrade & continue Phase 2 implementation inside this task
        rel_docs = []
        worktree_dir = worktree_branch = base_commit = git_note = merge_status = ""
        reuse_wt = bool(
            project_dir
            and project_dir == task["project_dir"]
            and task["worktree_dir"]
            and Path(task["worktree_dir"]).exists()
            and task["merge_status"] != "merged"
            and use_worktree
        )
        if reuse_wt:
            worktree_dir = task["worktree_dir"]
            worktree_branch = task["worktree_branch"]
            base_commit = task["base_commit"]
            git_note = task["git_note"]
            merge_status = task["merge_status"]
            saved_inherit_json = task["inherit_files"] or "[]"
        elif project_dir:
            Path(project_dir).mkdir(parents=True, exist_ok=True)
            if req_inherit and use_worktree:
                req_inherit = git_ops.validate_inherit_files(req_inherit, project_dir)
            else:
                req_inherit = []
            git_note = ensure_project_repo(project_dir, protect=req_inherit)
            git_ops.protect_local_paths(project_dir, req_inherit)
            git_ops.assert_protected(project_dir, "实装阶段开始前快照")
            git_snapshot(project_dir, f"[hub] 实装阶段开始前：{task['title'][:50]}")
            info = git_ops.repo_info(project_dir)
            base_commit = info.get("head") or ""
            if use_worktree:
                wt = git_ops.create_worktree(project_dir, self.root, task_id, suffix=f"exec{int(time.time()) % 10000}", inherit_files=req_inherit)
                worktree_dir, worktree_branch, base_commit, git_note = wt["worktree_dir"], wt["branch"], wt["base_commit"], wt["note"]
            saved_inherit_json = json.dumps(req_inherit, ensure_ascii=False)
        else:
            saved_inherit_json = "[]"

        active_dir = worktree_dir or project_dir
        if active_dir:
            rel_docs = self._materialize_deliverables(task, active_dir)
            git_snapshot(active_dir, "[hub] 归档上游阶段交付物")

        with self.lock:
            fresh = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not fresh or fresh["status"] == "cancelled":
                raise ValueError("任务已取消")
            self._remember_models(clean_models)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                note_entry = f"🚀 启动工程实装阶段：{instructions}"
                if rel_docs:
                    note_entry += "\n上游交付物已归档至工作区：" + "、".join(rel_docs)
                elif digest:
                    note_entry += "\n上游阶段核心交付摘要：\n" + self._clip(digest, 3500)
                notes = json.loads(fresh["notes"] or "[]") + [note_entry]
                self.db.execute(
                    "UPDATE tasks SET mode='leader',agents=?,leader=?,confirm_steps=?,project_dir=?,worktree_dir=?,worktree_branch=?,base_commit=?,git_note=?,verify_cmd=?,merge_status=?,model_overrides=?,inherit_files=?,notes=?,pending_mid=NULL,pending_kind=NULL WHERE id=?",
                    (
                        json.dumps(agents),
                        leader,
                        1 if confirm_steps else 0,
                        project_dir,
                        worktree_dir,
                        worktree_branch,
                        base_commit,
                        git_note,
                        verify_cmd if project_dir else "",
                        merge_status,
                        json.dumps(clean_models, ensure_ascii=False),
                        saved_inherit_json,
                        json.dumps(notes, ensure_ascii=False),
                        task_id,
                    ),
                )
                banner = f"🚀 启动工程实装阶段\n要求：{instructions}" + (
                    f"\n📁 工作区：{project_dir}" + ("（Git Worktree 隔离沙盒）" if worktree_dir else "") + f"\n📄 已自动归档 {len(rel_docs)} 份上游交付文档至 `docs/上游交付/`"
                    if project_dir
                    else ""
                )
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task_id, "多多哥", "", "", "done", 0, 0, "note", -1, banner, now()),
                )
                updated = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                offset = len(self._plan_of(updated))
                mid = self._leader_queue(updated, leader, self._launch_plan_prompt(updated, instructions, rel_docs, digest), "chat", offset, frm="多多哥")
                if mid:
                    self.db.execute("UPDATE messages SET speaker=? WHERE id=?", ("launch" if confirm_steps else "launch_auto", mid))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            if active_dir and updated["files"]:
                self._copy_to_project(updated, json.loads(updated["files"] or "[]"), active_dir)
            self._export_thread(task_id)
        self._emit_event("refresh", {"task_id": task_id})
        return {"ok": True, "action": "continue", "task_id": task_id, "docs": rel_docs, "worktree_dir": worktree_dir}

    def _leader_failed(self, task, m, status):
        """A step failed for good (after automatic retries): pause and let 多多哥 retry or reassign, instead of killing the task."""
        plan, i = self._plan_of(task), m["sub_index"]
        if (m["kind"] or "") == "work" and 0 <= i < len(plan):
            plan[i]["status"] = "failed"; self._save_plan(task["id"], plan)
        self.db.execute("UPDATE messages SET status='cancelled',finished_at=? WHERE task_id=? AND status='queued'", (now(), task["id"]))
        self._leader_wait(task, m["id"], "failed")

    def _leader_step(self, task, m, action, content, recommend):
        """多多哥's decision on a paused Leader-mode task (plan review, escalated question, escalated verdict, failed step)."""
        plan, kind, i = self._plan_of(task), task["pending_kind"], m["sub_index"]
        if kind == "failed":
            if action == "approve":     # retry the same step as-is
                if (m["kind"] or "") == "work" and 0 <= i < len(plan): plan[i]["status"] = "running"; self._save_plan(task["id"], plan)
                self._leader_queue(task, m["to_agent"], m["prompt"], m["kind"] or "work", i, frm="多多哥")
                return
            agent = content.strip()
            if (m["kind"] or "") != "work" or not 0 <= i < len(plan): raise ValueError("只有执行步骤可以改派")
            if agent not in self._team(task) or agent == m["to_agent"]: raise ValueError("改派对象必须是团队里的其他成员")
            row = self.db.execute("SELECT status FROM agents WHERE name=?", (agent,)).fetchone()
            if not row or row["status"] in ("manual", "unavailable", "needs_login"): raise ValueError(f"{agent} 现在不可用")
            plan[i]["agent"], plan[i]["status"] = agent, "running"; self._save_plan(task["id"], plan)
            notes = json.loads(task["notes"] or "[]") + [f"子任务 {i + 1} 原执行者 {m['to_agent']} 失败，多多哥改派给 {agent}"]
            self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task["id"]))
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            self._leader_queue(task, agent, self._work_prompt(task, plan, i), "work", i, frm="多多哥")
            return
        def note(text):
            notes = json.loads(task["notes"] or "[]") + [text]
            self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task["id"]))
            return self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
        if kind == "plan":
            start = task["plan_index"] if (m["kind"] or "") == "chat" else 0
            if action == "approve": self._leader_start(task, plan, start)
            elif (m["kind"] or "") == "chat":   # rework a follow-up plan: drop the proposed tail, ask again
                self._save_plan(task["id"], plan[:start])
                task = note(f"对下一阶段计划的意见：{content}")
                mid = self._leader_queue(task, task["leader"], self._chat_prompt(task, f"（对你刚才拆的下一阶段计划的意见）{content}"), "chat", start, frm="多多哥")
                if mid and (m["speaker"] or "").startswith("launch"):
                    self.db.execute("UPDATE messages SET speaker='launch' WHERE id=?", (mid,))
            else:
                task = note(f"对拆分计划的意见：{content}")
                self._leader_queue(task, task["leader"], self._plan_prompt(task, f"多多哥看了上一版计划，意见：{content}\n上一版计划：\n{self._plan_lines(plan)}"), "plan", frm="多多哥")
            return
        if action == "edit":   # 多多哥 hands in the deliverable himself: accept it as-is
            self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (uuid.uuid4().hex, task["id"], "多多哥", "", f"多多哥直接交付了子任务 {i + 1}", "done", 0, max(i, 0), "work", i, content, now()))
            self._leader_next(task, plan, i); return
        if kind == "question":
            label = "（按推荐来）" if recommend else ""
            task = note(f"子任务 {i + 1} 的问题，多多哥回答{label}：{content}")
            question = m["output"] or ""
            plan[i]["status"] = "running"; self._save_plan(task["id"], plan)
            extra = f"之前的问题：\n{self._clip(question, 2000)}\n\n多多哥的回答（据此直接完成）：\n{content}"
            self._leader_queue(task, plan[i]["agent"], self._work_prompt(task, plan, i, extra), "work", i, frm="多多哥")
            return
        # kind == "review": either rework count hit cap on a 打回 verdict, or Leader asked 问多多哥
        was_reject = self._parse_verdict(m["output"] or "") == "打回"
        if action == "approve":
            self._leader_next(task, plan, i)
        elif action == "reassign":
            agent = content.strip()
            old_ag = plan[i]["agent"]
            if agent not in self._team(task) or agent == old_ag:
                raise ValueError("改派对象必须是团队里的其他成员")
            row = self.db.execute("SELECT status FROM agents WHERE name=?", (agent,)).fetchone()
            if not row or row["status"] in ("manual", "unavailable", "needs_login"):
                raise ValueError(f"{agent} 现在不可用")
            plan[i]["agent"], plan[i]["rework"], plan[i]["status"] = agent, 0, "rework"
            self._save_plan(task["id"], plan)
            task = note(f"子任务 {i + 1} 原执行者 {old_ag} 多次返工未过，多多哥改派给 {agent}")
            prev = self._last_work(task["id"], i)
            extra = (f"原执行者（{old_ag}）的产出未通过 Leader 验收，现在改派由你（{agent}）接手完成。Leader 的打回修改清单如下，请逐项落实并交付完整新版本：\n"
                     f"{self._clip(m['output'], 4000)}" + REDO_MARK + self._clip(prev["output"] if prev else "", 4000))
            self._leader_queue(task, agent, self._work_prompt(task, plan, i, extra), "work", i, frm="多多哥")
        elif action == "redo" or was_reject:
            # Never loop back to Leader when the review was already a 打回: always send to the Worker AI!
            user_tip = "" if (recommend or not content) else content
            if user_tip:
                task = note(f"子任务 {i + 1} 多多哥补充返工要求：{user_tip}")
            plan[i]["rework"], plan[i]["status"] = 0, "rework"
            self._save_plan(task["id"], plan)
            prev = self._last_work(task["id"], i)
            leader_fb = f"Leader 上一轮打回意见（必须逐条改到位）：\n{self._clip(m['output'], 4000)}" if (m["output"] or "").strip() else ""
            tip_fb = f"\n\n多多哥额外补充要求：\n{user_tip}" if user_tip else "\n\n多多哥确认：请严格按照上面 Leader 的打回意见直接修改交付物，完成后再交验。"
            extra = leader_fb + tip_fb + REDO_MARK + self._clip(prev["output"] if prev else "", 4000)
            self._leader_queue(task, plan[i]["agent"], self._work_prompt(task, plan, i, extra), "work", i, frm="多多哥")
        else:   # Leader explicitly asked 问多多哥 (or ambiguous non-reject): answer goes back to Leader
            task = note(f"子任务 {i + 1} 验收时多多哥的答复：{content}")
            plan[i]["status"] = "review"; self._save_plan(task["id"], plan)
            prev = self._last_work(task["id"], i)
            extra = f"你上次验收时问了多多哥：\n{self._clip(m['output'], 2000)}\n\n多多哥的答复：{content}\n请据此给出最终验收结论。"
            self._leader_queue(task, task["leader"], self._review_prompt(task, plan, i, prev["output"] if prev else "", extra), "review", i, frm="多多哥")

    # ================================================================ Arena (Parallel Multi-AI PK) mode
    def _arena_work_prompt(self, task, agent: str) -> str:
        active = self._active_dir(task, agent)
        extra = ""
        if self._toolless(agent):
            extra = "\n【重要】你没有任何工具，请直接给出完整的最终方案或完整代码正文。"
            if active:
                extra += f"\n平台会把你的回复保存为隔离工作区中的 {agent}-方案.md。"
        return (f"【同题竞技场（PK 模式）】多位 AI 正在各自独立的环境中并行完成同一项任务，完成后裁判（{task['leader']}）将横向对比质量、完整度与验证结果。\n\n"
                f"任务标题：{task['title']}\n任务目标：\n{task['goal']}\n"
                + (f"\n你的独立工作目录：{active}\n" if active else "")
                + (f"平台自动验收命令：{task['verify_cmd']}（你完成后平台会自动运行此命令检验）\n" if task["verify_cmd"] else "")
                + extra
                + "\n请直接交付你最扎实、可验证的完整成果。")

    def _arena_qualified_contenders(self, task, meta: dict) -> list[str]:
        contenders = meta.get("contenders") or []
        slots = meta.get("slots") or {}
        has_gate = bool((task["verify_cmd"] or "").strip())
        out: list[str] = []
        for c in contenders:
            s = slots.get(c) or {}
            exec_ok, _ = self._arena_contender_exec_done(task["id"], c, s)
            if not exec_ok or s.get("status") != "done":
                continue
            if has_gate:
                gate = self._task_verify_gate_info(task, c, arena_meta=meta)
                if not gate.get("passed") or gate.get("stale"):
                    continue
            out.append(c)
        return out

    @staticmethod
    def _bounded_text(text: str, budget: int, label: str) -> str:
        raw = (text or "").strip()
        if not raw:
            return f"（无{label}）"
        if len(raw) <= budget:
            return raw
        head = int(budget * 0.72)
        tail = max(200, budget - head)
        omitted = len(raw) - head - tail
        return (
            raw[:head]
            + f"\n\n... ⚠️ [{label}已截断：原始共 {len(raw)} 字符，中间省略 {omitted} 字符，以下为末尾片段] ...\n\n"
            + raw[-tail:]
        )

    def _arena_judge_prompt(self, task, meta: dict) -> str:
        contenders = meta.get("contenders") or []
        slots = meta.get("slots") or {}
        diff_budget = max(2500, 12000 // max(len(contenders), 1))
        blocks = []
        for c in contenders:
            row = self.db.execute(
                "SELECT * FROM messages WHERE task_id=? AND kind='arena_work' AND to_agent=? ORDER BY rowid DESC LIMIT 1",
                (task["id"], c),
            ).fetchone()
            slot = slots.get(c) or {}
            status = slot.get("status") or (row["status"] if row else "missing")
            v_block = "未配置自动验收门禁命令"
            if row and row["verify_result"]:
                try:
                    vr = json.loads(row["verify_result"])
                    v_out = self._bounded_text(vr.get("output") or "", 1200, "门禁终端输出")
                    v_block = (
                        f"命令 `{vr.get('command')}` → {'✅ 通过' if vr.get('passed') else '❌ 失败'} "
                        f"(exit {vr.get('exit_code')}, 尝试 {vr.get('attempt', 1)} 次, 耗时 {vr.get('duration')}s)\n"
                        f"测试输出：\n{v_out}"
                    )
                except ValueError:
                    pass

            evidence_lines: list[str] = []
            wdir = slot.get("worktree_dir") or ""
            if wdir and Path(wdir).is_dir():
                gi = git_ops.inspect_git(task["project_dir"], wdir, slot.get("base_commit") or "", slot.get("branch") or "")
                if gi.get("enabled"):
                    files = gi.get("files") or []
                    shown_files = [f"{f['status']} {f['path']} (+{f['additions']}/-{f['deletions']})" for f in files[:15]]
                    trunc_f = f" ⚠️ [文件列表已截断：共 {len(files)} 个改动文件，仅列前 15 个]" if len(files) > 15 else ""
                    evidence_lines.append(
                        f"文件变更摘要（共 {len(files)} 个文件，+{gi['total_additions']} / -{gi['total_deletions']}）："
                        + (", ".join(shown_files) if shown_files else "无任何代码文件改动")
                        + trunc_f
                    )
                    raw_diff = (gi.get("diff") or "").strip()
                    if raw_diff:
                        diff_txt = self._bounded_text(raw_diff, diff_budget, "Git Diff")
                        if gi.get("truncated") and "已截断" not in diff_txt:
                            diff_txt += "\n⚠️ [Git Diff 在底层采集时已超过 200 KB 上限被截断]"
                        evidence_lines.append(f"实际代码 Diff（客观证据，优先级高于 Agent 自述）：\n```diff\n{diff_txt}\n```")
                    else:
                        evidence_lines.append("实际代码 Diff：（无文件改动 Diff）")

            self_stmt = self._bounded_text(row["output"] if row else "", 1800, "Agent 自述")
            blocks.append(
                f"### 参赛者：{c}（执行状态：{status}）\n"
                f"【客观测试与门禁结果】\n{v_block}\n\n"
                + ("\n\n".join(evidence_lines) + "\n\n" if evidence_lines else "")
                + f"【Agent 自述（仅供参考，若与实际 Diff / 测试结果矛盾，一律以客观证据为准）】\n{self_stmt}"
            )

        qualified = self._arena_qualified_contenders(task, meta)
        if not qualified:
            pick_rule = (
                "1. **当前所有参赛方案均未通过自动验收门禁（或无有效交付）**！第一行必须严格写：`推荐方案：暂无合格方案`（严禁伪造推荐任何未过门禁的方案）。\n"
            )
        else:
            pick_rule = (
                f"1. 第一行必须严格写：`推荐方案：<编号>`（只能从已通过门禁的合格方案 `{', '.join(qualified)}` 中选最优的一位；若确实全部不合格写 `推荐方案：暂无合格方案`）。\n"
            )
        return (
            f"你是本场【同题竞技场】的裁判（{task['leader']}）。请严格依据下方提供的**实际代码 Diff、测试门禁结果与文件变更摘要**客观评审，绝不能只听信参赛 AI 的自述。\n\n"
            f"任务标题：{task['title']}\n任务目标：\n{task['goal']}\n\n"
            + "\n\n---\n\n".join(blocks)
            + "\n\n---\n\n评审硬性规范：\n"
            + pick_rule
            + "2. 必须严格按固定四个维度输出 Markdown 对比表格：`| 参赛者 | 正确性 | 需求覆盖 | 测试结果 | 回归风险 |`（若某项证据因截断无法完全确认，请在表中据实注明）。\n"
            + "3. 给出简明采用或修复建议（若暂无合格方案，请指出哪位选手的改动离修通最近、差在哪一步）。"
        )

    def _arena_after(self, task, m, status: str, output: str):
        meta = self._arena_of(task)
        kind = m["kind"] or ""
        if kind == "arena_work":
            agent = m["to_agent"]
            slots = meta.setdefault("slots", {})
            slot = slots.setdefault(agent, {})
            unpassed = self._is_unpassed_verify(m) if status == "done" else None
            if unpassed is not None:
                unpassed["autofix_exhausted"] = True
                self.db.execute("UPDATE messages SET verify_result=? WHERE id=?", (json.dumps(unpassed, ensure_ascii=False), m["id"]))
                slot["status"] = "verify_failed"
                slot["verify"] = unpassed
            else:
                slot["status"] = status
                if m["verify_result"]:
                    try: slot["verify"] = json.loads(m["verify_result"])
                    except ValueError: pass
            if slot.get("worktree_dir"):
                gi = git_ops.inspect_git(task["project_dir"], slot["worktree_dir"], slot.get("base_commit") or "", slot.get("branch") or "")
                if gi.get("enabled"):
                    slot["files_changed"] = len(gi["files"])
                    slot["additions"] = gi["total_additions"]
                    slot["deletions"] = gi["total_deletions"]
            self._save_arena(task["id"], meta)
            pending = self.db.execute(
                "SELECT count(*) FROM messages WHERE task_id=? AND kind='arena_work' AND status IN ('queued','running')",
                (task["id"],),
            ).fetchone()[0]
            if pending > 0:
                running = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND status='running'", (task["id"],)).fetchone()[0]
                self.db.execute("UPDATE tasks SET status=? WHERE id=?", ("running" if running else "queued", task["id"]))
                return
            contenders = meta.get("contenders") or []
            any_ran = any((slots.get(c) or {}).get("status") in ("done", "verify_failed") for c in contenders)
            if not any_ran:
                self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task["id"]))
                return
            judge = task["leader"] or contenders[0]
            mid = uuid.uuid4().hex
            self.db.execute(
                "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (mid, task["id"], "hub", judge, self._arena_judge_prompt(task, meta), "queued", len(contenders) + 1, len(contenders), "arena_judge", -1),
            )
            self.db.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
            return
        if kind == "arena_judge":
            if status != "done":
                self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task["id"]))
                return
            qualified = self._arena_qualified_contenders(task, meta)
            if not qualified:
                meta["recommended"] = ""
                meta["no_qualified"] = True
                meta["judge_parse_error"] = False
            else:
                meta["no_qualified"] = False
                head_text = "\n".join((output or "").splitlines()[:12])
                match = ARENA_PICK_RE.search(head_text)
                raw_rec = match.group(1).strip().lower() if match else ""
                raw_rec = {"antigravity": "gemini"}.get(raw_rec, raw_rec)
                if raw_rec in qualified:
                    meta["recommended"] = raw_rec
                    meta["judge_parse_error"] = False
                elif raw_rec in ("暂无合格方案", "无", "none", "null"):
                    meta["recommended"] = ""
                    meta["no_qualified"] = True
                    meta["judge_parse_error"] = False
                else:
                    # Never fabricate a recommendation when Judge output format is broken or points to an unqualified contender!
                    meta["recommended"] = ""
                    meta["judge_parse_error"] = True
            self._save_arena(task["id"], meta)
            self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind='arena' WHERE id=?", (m["id"], task["id"]))

    def _arena_gate_action(self, task, m, action: str, content: str, target_agent: str) -> dict:
        """Handle reverify / redo / force_pass on an Arena decision step."""
        meta = self._arena_of(task)
        contenders = meta.get("contenders") or []
        slots = meta.setdefault("slots", {})
        if action == "reverify":
            if not task["verify_cmd"] or not task["project_dir"]:
                raise ValueError("当前竞技场未配置自动验收命令")
            targets = [target_agent] if target_agent in contenders else list(contenders)
            parts: list[str] = []
            ran_any = False
            for c in targets:
                slot = slots.setdefault(c, {})
                exec_ok, exec_st = self._arena_contender_exec_done(task["id"], c, slot)
                if not exec_ok:
                    parts.append(f"{c}: 未完成执行（{exec_st}，跳过验收）")
                    continue
                ran_any = True
                wdir = slot.get("worktree_dir") or task["project_dir"]
                vr = git_ops.run_verify_command(task["verify_cmd"], wdir, timeout=120)
                prev_att = int(((slot.get("verify") or {}).get("attempt")) or 1)
                vr["attempt"] = prev_att + 1
                if not vr.get("passed"):
                    vr["autofix_exhausted"] = True
                slot["verify"] = vr
                slot["status"] = "done" if vr.get("passed") else "verify_failed"
                parts.append(f"{c}: {'通过' if vr.get('passed') else '未过'}")
                last_m = self.db.execute(
                    "SELECT id FROM messages WHERE task_id=? AND kind='arena_work' AND to_agent=? ORDER BY rowid DESC LIMIT 1",
                    (task["id"], c),
                ).fetchone()
                if last_m:
                    self.db.execute("UPDATE messages SET verify_result=? WHERE id=?", (json.dumps(vr, ensure_ascii=False), last_m["id"]))
            if target_agent and not ran_any:
                raise ValueError(f"选手 {target_agent} 未完成执行，无法对其重新运行验收")
            qualified = self._arena_qualified_contenders(task, meta)
            meta["no_qualified"] = len(qualified) == 0
            if meta.get("recommended") and meta["recommended"] not in qualified:
                meta["recommended"] = ""
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self._save_arena(task["id"], meta)
                summary = "、".join(parts)
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task["id"], "自动门禁", "", "", "done", 0, 0, "note", -1, f"🔄 竞技场重试验收结果：{summary}", now()),
                )
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            return {"ok": True, "qualified": qualified}

        if action == "redo":
            ag = target_agent or (content.split(":", 1)[0].strip().lower() if ":" in content else "")
            hint = (content.split(":", 1)[1].strip() if (not target_agent and ":" in content) else content).strip()
            if ag not in contenders:
                raise ValueError(f"请指定要继续修复的参赛选手：{', '.join(contenders)}")
            slot = slots.setdefault(ag, {})
            vr = slot.get("verify") or {}
            err_tail = self._clip(vr.get("output") or "（无输出）", 2500)
            exec_ok, exec_st = self._arena_contender_exec_done(task["id"], ag, slot)
            if not exec_ok:
                reason_hdr = f"\n\n【上轮执行未完成（状态：{exec_st}）· 人工要求重新执行】\n"
            else:
                reason_hdr = (
                    f"\n\n【门禁未通过 · 人工要求继续修复（此前尝试 {vr.get('attempt', 1)} 次，exit {vr.get('exit_code')}）】\n"
                    + (f"报错输出：\n```\n{err_tail}\n```\n" if vr else "")
                )
            prompt = (
                self._arena_work_prompt(task, ag)
                + reason_hdr
                + (f"\n补充修复要求：{hint}\n" if hint else "\n请定位并完整交付，确保验收通过后再汇报。\n")
            )
            self.db.execute("BEGIN IMMEDIATE")
            try:
                slot["status"] = "running"
                meta["recommended"] = ""
                self._save_arena(task["id"], meta)
                idx_c = contenders.index(ag)
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task["id"], "多多哥", ag, prompt[:40000], "queued", len(contenders) + 2, idx_c, "arena_work", idx_c),
                )
                self.db.execute("UPDATE tasks SET status='queued',pending_mid=NULL,pending_kind=NULL,finished_at=NULL WHERE id=?", (task["id"],))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            return {"ok": True, "agent": ag}

        # action == "force_pass"
        chosen = target_agent
        if chosen not in contenders:
            raise ValueError(f"请指定要人工放行采纳的参赛选手：{', '.join(contenders)}")
        exec_ok, exec_st = self._arena_contender_exec_done(task["id"], chosen, slots.get(chosen))
        if not exec_ok:
            raise ValueError(
                f"选手 {chosen} 未完成执行（当前状态：{exec_st}），不能通过「人工放行」采纳；"
                "人工放行仅适用于已完成交付但验收门禁未通过（或已过期）的方案"
            )
        if not (task["verify_cmd"] or "").strip():
            raise ValueError("当前任务未配置自动验收门禁，无需使用人工放行")
        if not content:
            raise ValueError("人工放行采纳未过门禁方案必须填写明确原因与风险说明")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("UPDATE tasks SET status='queued',pending_mid=NULL,pending_kind=NULL,finished_at=NULL WHERE id=?", (task["id"],))
            self._arena_step(task, m, "force_pass", content, False, target_agent=chosen)
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return {"ok": True, "winner": chosen, "overridden": True}

    def _arena_step(self, task, m, action: str, content: str, recommend: bool, target_agent: str = ""):
        meta = self._arena_of(task)
        contenders = meta.get("contenders") or []
        ai_rec_id = meta.get("recommended") or ""
        if recommend:
            if not ai_rec_id:
                raise ValueError("当前暂无裁判推荐的合格方案，无法按推荐自动采纳；请重试验收、继续修复或指定具体选手处理")
            chosen = ai_rec_id
        elif action == "force_pass":
            chosen = target_agent.strip().lower()
        elif action == "approve" and not content and not target_agent:
            if not ai_rec_id:
                raise ValueError("当前暂无合格推荐方案，请明确指定处理方式")
            chosen = ai_rec_id
        else:
            chosen = (target_agent or content).strip().lower()
        if chosen not in contenders:
            raise ValueError(f"请选择参赛 AI 之一：{', '.join(contenders)}")

        slot = (meta.get("slots") or {}).get(chosen) or {}
        exec_ok, exec_st = self._arena_contender_exec_done(task["id"], chosen, slot)
        if not exec_ok:
            raise ValueError(
                f"选手 {chosen} 未完成执行（当前状态：{exec_st}），不能作为交付方案采纳或合并"
            )

        gate = self._task_verify_gate_info(task, chosen)
        has_gate = bool(gate.get("configured"))
        gate_passed = (gate.get("passed") is True and not gate.get("stale")) if has_gate else True
        if not has_gate and slot.get("status") != "done":
            raise ValueError(f"选手 {chosen} 当前状态为 {slot.get('status')}，不能直接采纳")
        if has_gate and not gate_passed and action != "force_pass":
            if gate.get("stale"):
                raise ValueError(
                    f"{chosen} 的工作区代码在上次验收通过后已被修改，原验收结果已过期，需要重新验收通过后才能作为合格交付采纳；"
                    "请先点击「重新验收」，或填写原因执行「人工放行」"
                )
            exit_c = gate.get("exit_code")
            raise ValueError(f"{chosen} 的方案未通过自动验收门禁（exit {exit_c}），不能作为合格交付直接采纳合并；请先修复重验，或填写原因执行「人工放行」")
        if action == "force_pass":
            if not has_gate:
                raise ValueError("当前任务未配置验收门禁，无需人工放行")
            if not content:
                raise ValueError("人工放行必须填写明确原因")

        owner = self.settings.get("owner_name") or settings_mod.DEFAULTS["owner_name"]
        ai_rec_label = ai_rec_id or ("暂无合格方案" if meta.get("no_qualified") else ("裁判格式未识别" if meta.get("judge_parse_error") else "无"))
        user_overrode_ai = (ai_rec_id != chosen)
        meta["ai_recommended"] = ai_rec_label
        meta["winner"] = chosen
        meta["user_overrode_ai"] = user_overrode_ai
        if not gate_passed:
            meta["manual_override"] = {
                "by": owner,
                "reason": content,
                "at": now(),
                "exit_code": gate.get("exit_code"),
                "stale": bool(gate.get("stale")),
                "attempts": int(gate.get("attempts") or 1),
            }

        merge_note = ""
        m_status = "merged_unverified" if not gate_passed else "merged"
        if task["project_dir"] and slot.get("worktree_dir"):
            res = git_ops.merge_worktree_into_project(task["project_dir"], slot["worktree_dir"], slot.get("branch") or "", f"{task['title']} ({chosen})")
            self.db.execute("UPDATE tasks SET merge_status=?,worktree_dir=?,worktree_branch=? WHERE id=?",
                            (m_status, slot["worktree_dir"], slot.get("branch") or "", task["id"]))
            merge_note = f"（{res['note']}）"
        self._save_arena(task["id"], meta)

        diff_tag = "与裁判 AI 推荐一致" if not user_overrode_ai else f"不同于裁判 AI 推荐 [{ai_rec_label}]，以人工拍板为准"
        if not gate_passed:
            audit_txt = f"⚠️ 人工放行采纳 {chosen} 的未过门禁方案（{diff_tag}；放行原因：{content}）{merge_note}"
        else:
            audit_txt = f"✅ 已采纳 {chosen} 的方案（{diff_tag}）{merge_note}"
        notes = json.loads(task["notes"] or "[]") + [audit_txt]
        self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task["id"]))
        self.db.execute(
            "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, task["id"], "多多哥", "", "竞技场最终采纳", "done", 0, 0, "note", -1, audit_txt, now()),
        )
        self.db.execute("UPDATE tasks SET status='done',finished_at=? WHERE id=?", (now(), task["id"]))

    # ================================================================ Auto Orchestration (Complexity Triage & Dynamic Topology)
    def _auto_triage_prompt(self, task, pool: list[str]) -> str:
        caps_lines = []
        for a in pool:
            persona = self._persona_of(a)
            p_tag = f"；岗位人设：{persona[:80]}" if persona else ""
            caps_lines.append(f"- {self._caps(a, task)}{p_tag}")
        ws = self._workspace_brief(task["project_dir"])
        scap = self._subtask_cap()
        return (
            "你是平台的【首席调度架构师】。本步只做「任务复杂度评估 + 自组串并联模型拓扑」，不要在这一步直接执行具体开发。\n\n"
            f"任务标题：{task['title']}\n任务目标：\n{task['goal']}\n"
            + (f"\n{ws}\n" if ws else "\n普通模式（无项目目录，交付物为回复正文）。\n")
            + (f"自动验收门禁命令：{task['verify_cmd']}\n" if task["verify_cmd"] else "")
            + "\n当前可用候选 AI 池与各自能力边界（只能从这些编号中选人）：\n"
            + "\n".join(caps_lines)
            + "\n\n请按以下四档复杂度评估，并选出最经济且高可靠的结构：\n"
            "- `L1` + `strategy: \"single\"`（轻量单兵直出）：单一明确问答、单文件小修改、短文案或简单脚本，选 1 位最匹配的 AI 一步直接完成（避免过度拆解浪费耗时）。\n"
            "- `L2` + `strategy: \"pipeline\"`（串行流水线接力）：适合 2–4 个严格先后递进阶段（如：先方案设计 → 再代码实现 → 再审查润色），按顺序选 2–4 位互补 AI 依次传递。\n"
            f"- `L3` + `strategy: \"dag\"`（复杂工程 · 串并联混合 DAG + 组长验收）：多模块任务，既能拆出无前置依赖的并行子任务（`depends_on: []`），又有汇聚整合节点（如 `depends_on: [1, 2]`），由 `leader` 逐项验收把关。选 `dag` 时请直接一并填好 `subtasks`（1–{scap} 个）。\n"
            "- `L4` + `strategy: \"arena\"`（高风险/开放设计 · 多路隔离并行比稿 PK）：存在明显架构/算法取舍或比稿需求（且候选池至少 2 位 AI），选 2–4 位 AI 在各自独立隔离环境并行同题实现，再由 `leader` 担任裁判横向对比选优。\n\n"
            "硬约束：\n"
            "1. 开发模式下需要读写文件或运行命令的活，绝不能派给「没有工具」的成员。\n"
            "2. 若候选池只有 1 位成员，禁止选 `arena` 或跨人并行。\n"
            "3. 先用 1–2 句话简述复杂度判断与选人逻辑，然后只输出一个 ```json 代码块，格式严格如下：\n"
            '```json\n'
            '{"level":"L1|L2|L3|L4","strategy":"single|pipeline|dag|arena","reason":"一句话说明评估与串并联依据","leader":"编号","agents":["编号"],'
            '"subtasks":[{"title":"","agent":"","instructions":"","acceptance":"","depends_on":[]}]}\n'
            '```\n'
            "（注：仅 `strategy` 为 `dag` 时需要填 `subtasks`，其余填 `[]` 即可。）"
        )

    def _parse_auto_triage(self, task, output: str, pool: list[str], router: str) -> dict:
        blocks = PLAN_BLOCK.findall(output or "")
        raw = blocks[-1] if blocks else (output[output.find("{"):output.rfind("}") + 1] if "{" in (output or "") else "")
        preamble = (output or "").split("```")[0].strip()
        data = None
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data = parsed
            except ValueError:
                data = None

        def norm_ag(x) -> str:
            s = str(x or "").strip().lower()
            return {"antigravity": "gemini"}.get(s, s)

        has_dev = bool(task["project_dir"])
        if data:
            strat_raw = str(data.get("strategy") or "").strip().lower()
            strategy = {"single": "single", "pipeline": "pipeline", "serial": "pipeline", "dag": "dag", "leader": "dag", "parallel": "dag", "arena": "arena", "pk": "arena"}.get(strat_raw, "")
            level = str(data.get("level") or "").strip().upper()
            reason = str(data.get("reason") or preamble or "").strip().replace("\n", " ")
            raw_ags = data.get("agents") if isinstance(data.get("agents"), list) else []
            ags: list[str] = []
            for item in raw_ags:
                na = norm_ag(item)
                if na in pool and na not in ags:
                    ags.append(na)
            if isinstance(data.get("subtasks"), list):
                for st in data["subtasks"]:
                    if isinstance(st, dict):
                        sa = norm_ag(st.get("agent"))
                        if sa in pool and sa not in ags:
                            ags.append(sa)
            lead = norm_ag(data.get("leader"))
            if lead not in pool:
                lead = self._pick_router_agent(pool, router, has_dev)
            if strategy in ("single", "pipeline", "dag", "arena"):
                if level not in ("L1", "L2", "L3", "L4"):
                    level = {"single": "L1", "pipeline": "L2", "dag": "L3", "arena": "L4"}[strategy]
                return {"level": level, "strategy": strategy, "reason": reason or "已按目标复杂度完成自动编排", "agents": ags, "leader": lead}

        # Deterministic heuristic fallback if model output had no valid JSON
        best_single = self._pick_router_agent(pool, router, has_dev)
        short_goal = len(task["goal"]) < 180 and task["goal"].count("\n") < 2 and not task["verify_cmd"]
        if len(pool) == 1 or short_goal:
            return {
                "level": "L1",
                "strategy": "single",
                "reason": "目标聚焦明确，自动指派最匹配的单模型直接完成交付",
                "agents": [best_single],
                "leader": best_single,
            }
        return {
            "level": "L3",
            "strategy": "dag",
            "reason": "多步骤综合任务，自动启用串并联 DAG 拆解与组长验收模式",
            "agents": list(pool[: self._max_task_agents()]),
            "leader": best_single,
        }

    def _auto_finish(self, task, m, status: str, output: str):
        auto_meta = self._auto_of(task)
        pool_all = [a for a in (auto_meta.get("pool") or json.loads(task["agents"] or "[]")) if a in self.adapters]
        avail_pool = []
        for a in pool_all:
            r = self.db.execute("SELECT status FROM agents WHERE name=?", (a,)).fetchone()
            if r and r["status"] in ("available", "busy"):
                avail_pool.append(a)
        if status != "done":
            tried = list(auto_meta.get("tried") or [m["to_agent"]])
            Untried = [a for a in avail_pool if a not in tried]
            if Untried and len(tried) < 2:
                nxt_router = self._pick_router_agent(Untried, "", bool(task["project_dir"]))
                tried.append(nxt_router)
                auto_meta["router"] = nxt_router
                auto_meta["tried"] = tried
                self._save_auto(task["id"], auto_meta)
                self.db.execute("UPDATE tasks SET leader=?,status='queued' WHERE id=?", (nxt_router, task["id"]))
                fresh = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task["id"], "hub", nxt_router, self._auto_triage_prompt(fresh, avail_pool), "queued", (m["hop"] or 1) + 1, 0, "triage", -1),
                )
                return
            self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task["id"]))
            return

        active_pool = avail_pool or pool_all or [m["to_agent"]]
        decision = self._parse_auto_triage(task, output, active_pool, m["to_agent"])
        strategy = decision["strategy"]
        level = decision["level"]
        reason = decision["reason"][:400]
        agents = list(decision["agents"])
        chosen_leader = decision["leader"] if decision["leader"] in active_pool else self._pick_router_agent(active_pool, m["to_agent"], bool(task["project_dir"]))
        max_d, max_t = self._max_discuss_agents(), self._max_task_agents()
        has_dev = bool(task["project_dir"])
        tool_pool = [a for a in active_pool if not self._toolless(a)]

        if strategy == "arena":
            if has_dev and tool_pool:
                agents = [a for a in agents if a in tool_pool] or list(tool_pool[: min(3, max_d)])
            if len(agents) < 2:
                cand_src = tool_pool if (has_dev and len(tool_pool) >= 2) else active_pool
                for a in cand_src:
                    if a not in agents:
                        agents.append(a)
                    if len(agents) >= 2:
                        break
            agents = agents[:max_d]
            if len(agents) < 2:
                strategy, level = "single", "L1"

        if strategy == "pipeline":
            agents = (agents or active_pool[: min(2, len(active_pool))])[:max_t]
            if has_dev and tool_pool and not any(a in tool_pool for a in agents):
                agents = [tool_pool[0]] + [a for a in agents if a != tool_pool[0]][: max_t - 1]
            if len(agents) <= 1:
                strategy, level = "single", "L1"

        if strategy == "single":
            level = "L1"
            pick = agents[0] if agents else self._pick_router_agent(active_pool, m["to_agent"], has_dev)
            if has_dev and tool_pool and self._toolless(pick) and task["verify_cmd"]:
                pick = tool_pool[0]
            agents = [pick]
            chosen_leader = ""
        elif strategy == "pipeline":
            chosen_leader = ""
        elif strategy == "dag":
            if has_dev and tool_pool and self._toolless(chosen_leader):
                chosen_leader = tool_pool[0]
            if not agents:
                agents = list(active_pool[:max_t])
            else:
                agents = agents[:max_t]
            if has_dev and tool_pool and not any(a in tool_pool for a in agents):
                agents = [tool_pool[0]] + agents[: max_t - 1]
            if chosen_leader not in agents:
                agents = list(agents) + [chosen_leader]

        auto_meta.update({
            "routed": True,
            "level": level,
            "strategy": strategy,
            "reason": reason,
            "selected_agents": list(agents),
            "leader": chosen_leader,
        })
        names = json.loads(task["files"] or "[]")
        try:
            task_inherit = json.loads(task["inherit_files"] or "[]") or []
        except (TypeError, ValueError, IndexError):
            task_inherit = []
        wt_dir, wt_branch, base_sha, git_note = task["worktree_dir"], task["worktree_branch"], task["base_commit"], task["git_note"]

        if strategy == "arena":
            contenders = list(agents)
            all_ags = list(contenders) + ([chosen_leader] if chosen_leader and chosen_leader not in contenders else [])
            slots: dict = {}
            if has_dev:
                created_wts: list[dict] = []
                inherit_err = ""
                for c in contenders:
                    try:
                        wt = git_ops.create_worktree(task["project_dir"], self.root, task["id"], suffix=c, inherit_files=task_inherit)
                        created_wts.append(wt)
                        slots[c] = {"worktree_dir": wt["worktree_dir"], "branch": wt["branch"], "base_commit": wt["base_commit"], "status": "queued"}
                    except Exception as exc:
                        if task_inherit:
                            inherit_err = str(exc)[:200]
                            break
                        slots[c] = {"status": "queued"}
                if inherit_err:
                    for wt_done in created_wts:
                        git_ops.cleanup_worktree(task["project_dir"], wt_done["worktree_dir"])
                        git_ops.run_git(task["project_dir"], "branch", "-D", wt_done["branch"], timeout=15)
                    self._fail_inherit(task, inherit_err)
                    return
                inh_tag = f"；已按选择复制本地文件：{', '.join(task_inherit[:5])}" if task_inherit else "；默认未复制 .env* 与本地私有文件"
                git_note = f"竞技场隔离沙盒：已自动为 {', '.join(contenders)} 创建独立 Git Worktree 分支并行比稿{inh_tag}"
            else:
                slots = {c: {"status": "queued"} for c in contenders}
            arena_meta = {"contenders": contenders, "judge": chosen_leader, "slots": slots, "winner": "", "recommended": ""}
            self.db.execute(
                "UPDATE tasks SET mode='arena',agents=?,leader=?,arena_meta=?,auto_meta=?,git_note=?,status='queued' WHERE id=?",
                (json.dumps(all_ags), chosen_leader, json.dumps(arena_meta, ensure_ascii=False), json.dumps(auto_meta, ensure_ascii=False), git_note, task["id"]),
            )
            fresh = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            if names and has_dev:
                for c in contenders:
                    self._copy_to_project(fresh, names, self._active_dir(fresh, c))
            for idx_c, c in enumerate(contenders):
                self.db.execute(
                    "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task["id"], m["to_agent"], c, self._arena_work_prompt(fresh, c), "queued", idx_c + 1, idx_c, "arena_work", idx_c),
                )
            return

        if has_dev and auto_meta.get("use_worktree") and not wt_dir:
            try:
                wt = git_ops.create_worktree(task["project_dir"], self.root, task["id"], inherit_files=task_inherit)
                wt_dir, wt_branch, base_sha, git_note = wt["worktree_dir"], wt["branch"], wt["base_commit"], wt["note"]
            except Exception as exc:
                if task_inherit:
                    self._fail_inherit(task, str(exc)[:200])
                    return
                git_note = f"Worktree 创建跳过，直接在项目目录运行（{str(exc)[:80]}）"

        if strategy in ("single", "pipeline"):
            self.db.execute(
                "UPDATE tasks SET mode='pipeline',agents=?,leader='',auto_meta=?,worktree_dir=?,worktree_branch=?,base_commit=?,git_note=?,status='queued' WHERE id=?",
                (json.dumps(agents), json.dumps(auto_meta, ensure_ascii=False), wt_dir, wt_branch, base_sha, git_note, task["id"]),
            )
            fresh = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            if names and has_dev:
                self._copy_to_project(fresh, names)
            pipe_note = (
                f"\n（智能自评 {level} · 串行流水线：{' → '.join(agents)}，你负责第 1/{len(agents)} 步）"
                if len(agents) > 1
                else ""
            )
            self.db.execute(
                "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,round,speaker) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, task["id"], m["to_agent"], agents[0], f"Title: {task['title']}\nGoal: {task['goal']}{pipe_note}", "queued", 1, 0, 0, agents[0]),
            )
            return

        # strategy == "dag" -> Leader mode (reuse inline subtasks if already valid!)
        self.db.execute(
            "UPDATE tasks SET mode='leader',agents=?,leader=?,auto_meta=?,worktree_dir=?,worktree_branch=?,base_commit=?,git_note=?,status='queued' WHERE id=?",
            (json.dumps(agents), chosen_leader, json.dumps(auto_meta, ensure_ascii=False), wt_dir, wt_branch, base_sha, git_note, task["id"]),
        )
        fresh = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
        if names and has_dev:
            self._copy_to_project(fresh, names)
        inline_plan, _err = self._parse_plan(fresh, output)
        if inline_plan:
            self._save_plan(fresh["id"], inline_plan, 0)
            if fresh["confirm_steps"]:
                self._leader_wait(fresh, m["id"], "plan")
            else:
                self._leader_start(fresh, inline_plan, 0)
        else:
            self._leader_queue(fresh, chosen_leader, self._plan_prompt(fresh), "plan", frm=m["to_agent"])

    # ================================================================ Git inspection, Diff, Rollback, Merge, PR & Line Review
    def _fail_inherit(self, task, reason: str):
        """Fail closed when selected local files cannot be safely protected in a new worktree."""
        note = f"⛔ 本地文件继承保护失败，已中止任务并清理新建 Worktree（不会自动快照、合并或提 PR）：{reason}"
        self.db.execute("UPDATE tasks SET status='failed',finished_at=?,git_note=? WHERE id=?", (now(), note, task["id"]))
        self.db.execute(
            "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, task["id"], "自动门禁", "", "", "done", 0, 0, "note", -1, note, now()),
        )

    def task_git(self, task_id: str, agent: str = "") -> dict:
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise ValueError("任务不存在")
            if not task["project_dir"]:
                return {"enabled": False, "reason": "非开发模式任务"}
            wt_dir, wt_branch, base_sha, m_status = task["worktree_dir"], task["worktree_branch"], task["base_commit"], task["merge_status"]
            meta = self._arena_of(task) if task["mode"] == "arena" else {}
        if task["mode"] == "arena":
            slots = meta.get("slots") or {}
            pick = agent if agent in slots else (meta.get("winner") or meta.get("recommended") or next(iter(slots), ""))
            slot = slots.get(pick) or {}
            eff_m_status = m_status if meta.get("winner") == pick else ""
            info = git_ops.inspect_git(task["project_dir"], slot.get("worktree_dir") or "", slot.get("base_commit") or base_sha, slot.get("branch") or "", eff_m_status)
            with self.lock:
                exec_ok, exec_st = self._arena_contender_exec_done(task_id, pick, slot)
                gate = self._task_verify_gate_info(task, pick)
            info["verify_gate"] = gate
            info["contender_exec_ok"] = exec_ok
            info["contender_status"] = slot.get("status") or exec_st
            info["can_reverify"] = bool(gate.get("configured") and exec_ok and eff_m_status not in ("merged", "merged_unverified"))
            if not exec_ok:
                info["can_merge"] = False
                info["can_force_merge"] = False
            elif gate.get("failed"):
                has_changes = bool(info.get("files") or info.get("commits"))
                info["can_force_merge"] = bool(info.get("mode") == "worktree" and eff_m_status not in ("merged", "merged_unverified") and has_changes)
                info["can_merge"] = False
            else:
                info["can_force_merge"] = False
            info["arena_agent"] = pick
            info["arena_contenders"] = list(slots.keys())
            info["arena_winner"] = meta.get("winner") or ""
            return info
        info = git_ops.inspect_git(task["project_dir"], wt_dir, base_sha, wt_branch, m_status)
        with self.lock:
            gate = self._task_verify_gate_info(task)
        info["verify_gate"] = gate
        info["can_reverify"] = bool(gate.get("configured") and m_status not in ("merged", "merged_unverified") and task["status"] != "running")
        if gate.get("failed"):
            has_changes = bool(info.get("files") or info.get("commits"))
            info["can_force_merge"] = bool(info.get("mode") == "worktree" and m_status not in ("merged", "merged_unverified") and has_changes)
            info["can_merge"] = False
        else:
            info["can_force_merge"] = False
        return info

    def task_git_action(self, task_id: str, data: dict) -> dict:
        action = str(data.get("action") or "").strip()
        agent = str(data.get("agent") or "").strip()
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or not task["project_dir"]:
                raise ValueError("该任务未开启开发模式")
            if task["status"] == "running" and action in ("rollback", "merge", "reverify"):
                raise ValueError("AI 正在运行中，请等当前步骤结束或先取消后再操作")
            meta = self._arena_of(task) if task["mode"] == "arena" else {}
            if task["mode"] == "arena":
                slots = meta.get("slots") or {}
                pick = agent if agent in slots else (meta.get("winner") or meta.get("recommended") or next(iter(slots), ""))
                slot = slots.get(pick) or {}
                wt_dir, wt_branch = slot.get("worktree_dir") or "", slot.get("branch") or ""
            else:
                pick = ""
                slot = {}
                wt_dir, wt_branch = task["worktree_dir"], task["worktree_branch"]
            active_dir = wt_dir or task["project_dir"]
            title = task["title"]

        if action == "reverify":
            cmd = (task["verify_cmd"] or "").strip()
            if not cmd:
                raise ValueError("该任务未配置自动验收门禁命令")
            if task["status"] == "waiting_user" and task["pending_kind"] == "verify_failed":
                res = self.step_action(task_id, "reverify")
                with self.lock:
                    ft = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    gate = self._task_verify_gate_info(ft)
                return {**res, "verify_gate": gate}
            if task["mode"] == "arena" and task["status"] == "waiting_user" and task["pending_kind"] == "arena":
                res = self.step_action(task_id, "reverify", target_agent=pick)
                with self.lock:
                    ft = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    gate = self._task_verify_gate_info(ft, pick)
                return {**res, "verify_gate": gate}
            if task["mode"] == "arena":
                with self.lock:
                    exec_ok, exec_st = self._arena_contender_exec_done(task_id, pick, slot)
                if not exec_ok:
                    raise ValueError(f"选手 {pick} 未完成执行（当前状态：{exec_st}），无法对其运行验收")
            vr = git_ops.run_verify_command(cmd, active_dir, timeout=120)
            with self.lock:
                fresh_t = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                prev_gate = self._task_verify_gate_info(fresh_t, pick)
                vr["attempt"] = int(prev_gate.get("attempts") or 0) + 1
                if not vr.get("passed"):
                    vr["autofix_exhausted"] = True
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    if fresh_t["mode"] == "arena":
                        f_meta = self._arena_of(fresh_t)
                        f_slots = f_meta.setdefault("slots", {})
                        f_slot = f_slots.setdefault(pick, {})
                        f_slot["verify"] = vr
                        f_slot["status"] = "done" if vr.get("passed") else "verify_failed"
                        if f_meta.get("manual_override") and f_meta.get("winner") in ("", pick):
                            f_meta.pop("manual_override", None)
                        last_m = self.db.execute(
                            "SELECT id FROM messages WHERE task_id=? AND kind='arena_work' AND to_agent=? ORDER BY rowid DESC LIMIT 1",
                            (task_id, pick),
                        ).fetchone()
                        if last_m:
                            self.db.execute("UPDATE messages SET verify_result=? WHERE id=?", (json.dumps(vr, ensure_ascii=False), last_m["id"]))
                        qual = self._arena_qualified_contenders(fresh_t, f_meta)
                        f_meta["no_qualified"] = len(qual) == 0
                        if f_meta.get("recommended") and f_meta["recommended"] not in qual:
                            f_meta["recommended"] = ""
                        self._save_arena(task_id, f_meta)
                        tag = f"✅ 重新验收通过（{pick}，exit 0，第 {vr['attempt']} 次）" if vr.get("passed") else f"❌ 重新验收未通过（{pick}，exit {vr.get('exit_code')}，第 {vr['attempt']} 次）"
                        self.db.execute(
                            "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (uuid.uuid4().hex, task_id, "自动门禁", "", "", "done", 0, 0, "note", -1, tag, now()),
                        )
                    else:
                        tag = f"✅ 重新验收当前工作区代码通过（exit 0，第 {vr['attempt']} 次）" if vr.get("passed") else f"❌ 重新验收当前工作区代码未通过（exit {vr.get('exit_code')}，第 {vr['attempt']} 次）"
                        self.db.execute(
                            "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,verify_result,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (uuid.uuid4().hex, task_id, "自动门禁", "", "", "done", 0, 0, "reverify", -1, tag, json.dumps(vr, ensure_ascii=False), now()),
                        )
                    self.db.execute("COMMIT")
                except Exception:
                    self.db.execute("ROLLBACK")
                    raise
                updated_t = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                new_gate = self._task_verify_gate_info(updated_t, pick)
            self._emit_event("refresh", {"task_id": task_id})
            return {"ok": True, "passed": bool(vr.get("passed")), "verify": vr, "verify_gate": new_gate}

        if action == "rollback":
            short = git_ops.rollback_to(active_dir, str(data.get("commit") or ""))
            self._emit_event("refresh", {"task_id": task_id})
            return {"ok": True, "detail": f"已回滚到快照 {short}"}

        if action == "merge":
            if not wt_dir:
                raise ValueError("当前任务直接在项目目录运行，无需合并")
            with self.lock:
                fresh_task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if fresh_task["mode"] == "arena":
                    f_meta = self._arena_of(fresh_task)
                    f_slot = (f_meta.get("slots") or {}).get(pick) or {}
                    exec_ok, exec_st = self._arena_contender_exec_done(task_id, pick, f_slot)
                    if not exec_ok:
                        raise ValueError(f"选手 {pick} 未完成执行（当前状态：{exec_st}），不能合并其工作区代码")
                gate = self._task_verify_gate_info(fresh_task, pick)
            force_merge = bool(data.get("force") is True)
            fallback_reason = "" if gate.get("stale") else (gate.get("override_reason") or "")
            force_reason = str(data.get("reason") or fallback_reason or "").strip()
            if gate.get("stale"):
                if not force_merge or not force_reason:
                    raise ValueError(
                        "工作区代码在上次验收通过后已被修改，原验收结果已过期失效，需要重新验收通过后才能作为合格交付合并；"
                        "请先点击「重新运行验收」，或填写风险原因执行「人工放行合并」"
                    )
            elif gate.get("failed"):
                if not force_merge or not force_reason:
                    raise ValueError(
                        f"当前方案自动验收门禁未通过（exit {gate.get('exit_code')}），不能作为合格交付一键合并；"
                        "请先修复并重试验收，或在确认风险后填写原因执行「人工放行合并」"
                    )
            res = git_ops.merge_worktree_into_project(task["project_dir"], wt_dir, wt_branch, f"{title}" + (f" ({pick})" if pick else ""))
            final_m_status = "merged_unverified" if gate.get("failed") else "merged"
            with self.lock:
                self.db.execute("UPDATE tasks SET merge_status=? WHERE id=?", (final_m_status, task_id))
                if gate.get("failed"):
                    cur_t = self.db.execute("SELECT notes FROM tasks WHERE id=?", (task_id,)).fetchone()
                    warn_note = f"⚠️ 带门禁警告人工放行合并至主目录（原门禁 exit {gate.get('exit_code')}，放行原因：{force_reason}）"
                    notes = json.loads((cur_t["notes"] if cur_t else "") or "[]") + [warn_note]
                    self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task_id))
                    self.db.execute(
                        "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, task_id, "多多哥", "", "", "done", 0, 0, "note", -1, warn_note, now()),
                    )
                if pick:
                    meta["winner"] = pick
                    if gate.get("failed"):
                        meta["manual_override"] = {"reason": force_reason, "at": now(), "exit_code": gate.get("exit_code")}
                    self._save_arena(task_id, meta)
            self._emit_event("refresh", {"task_id": task_id})
            return {"ok": True, "merge_status": final_m_status, **res}

        if action == "pr":
            if not wt_dir or not wt_branch:
                raise ValueError("只有开启了 Git 隔离工作区（Worktree）的任务才能一键创建分支 PR")
            res = git_ops.create_pull_request(wt_dir, wt_branch, str(data.get("title") or title), str(data.get("body") or ""))
            return {"ok": True, **res}

        if action == "review_lines":
            comments = data.get("comments") or []
            summary = str(data.get("summary") or "").strip()
            if not isinstance(comments, list) or (not comments and not summary):
                raise ValueError("请先点击代码行添加至少一条批注或填写总体修改意见")
            lines = ["【代码 Diff 行级审阅修改要求】请严格针对以下位置修改代码并验证："]
            for idx, c in enumerate(comments[:30], 1):
                if not isinstance(c, dict): continue
                p = str(c.get("path") or "")[:200]
                ln = c.get("line") or "?"
                code = str(c.get("code") or "").strip()[:200]
                note = str(c.get("comment") or "").strip()[:1000]
                if p and note:
                    lines.append(f"{idx}. `{p}` 第 {ln} 行" + (f"（`{code}`）" if code else "") + f"：\n   修改意见：{note}")
            if summary:
                lines.append(f"\n补充说明：{summary[:2000]}")
            feedback = "\n".join(lines)
            with self.lock:
                cur = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if cur["status"] == "waiting_user" and cur["pending_kind"] in ("review", "question"):
                    pass_to_step = True
                else:
                    pass_to_step = False
            if pass_to_step:
                self.step_action(task_id, "redo", feedback)
                return {"ok": True, "mode": "redo", "detail": "已将行级批注发回当前执行者返工"}
            if cur["mode"] == "leader":
                r = self.say(task_id, feedback)
                return {"ok": True, "mode": r.get("mode", "note"), "detail": "已将行级批注发给 Leader 安排修改"}
            # For finished pipeline / relay dev tasks, queue a targeted fix step directly to the last dev agent!
            with self.lock:
                last_m = self.db.execute(
                    "SELECT * FROM messages WHERE task_id=? AND to_agent!='' ORDER BY rowid DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if last_m and cur["status"] in ("done", "failed", "hop_limit"):
                    target_agent = pick or last_m["to_agent"]
                    mid = uuid.uuid4().hex
                    req = f"Title: {cur['title']}\nGoal: {cur['goal']}\n\n{feedback}"
                    self.db.execute(
                        "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index) VALUES(?,?,?,?,?,?,?,?)",
                        (mid, task_id, "多多哥", target_agent, req[:40000], "queued", (last_m["hop"] or 0) + 1, (last_m["step_index"] or 0) + 1),
                    )
                    self.db.execute("UPDATE tasks SET status='queued',finished_at=NULL,merge_status='' WHERE id=?", (task_id,))
                    self._export_thread(task_id)
                    self._emit_event("refresh", {"task_id": task_id})
                    return {"ok": True, "mode": "followup", "detail": f"已派发给 {target_agent} 按行级批注修改"}
            r = self.say(task_id, feedback)
            return {"ok": True, "mode": r.get("mode", "note"), "detail": "已记录行级批注，后续步骤会自动带上"}

        raise ValueError("未知的 Git 操作")

    # ================================================================ Pin, Mid-Run Steer, Memory, Schedules & Deliverable Preview
    def toggle_pin(self, mid: str) -> dict:
        with self.lock:
            row = self.db.execute("SELECT id,task_id,pinned FROM messages WHERE id=?", (mid,)).fetchone()
            if not row:
                raise ValueError("消息不存在")
            new_val = 0 if row["pinned"] else 1
            self.db.execute("UPDATE messages SET pinned=? WHERE id=?", (new_val, mid))
            task_id = row["task_id"]
        self._emit_event("refresh", {"task_id": task_id})
        return {"ok": True, "id": mid, "pinned": bool(new_val)}

    def archive_task(self, task_id: str, archived: bool | None = None) -> dict:
        with self.lock:
            row = self.db.execute("SELECT id, status, archived FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise ValueError("对话不存在")
            new_val = (0 if row["archived"] else 1) if archived is None else (1 if archived else 0)
            if new_val and row["status"] in ("running", "queued"):
                raise ValueError("正在运行或排队的对话请先等本轮结束或取消后再归档")
            self.db.execute("UPDATE tasks SET archived=? WHERE id=?", (new_val, task_id))
        self._emit_event("refresh", {"task_id": task_id})
        return {"ok": True, "id": task_id, "archived": bool(new_val)}

    def steer_message(self, mid: str, content: str, reset_files: bool = False) -> dict:
        content = str(content or "").strip()
        if not content:
            raise ValueError("请填写纠偏指令（例如：换个思路 / 不要改某文件）")
        if len(content) > 10000:
            raise ValueError("纠偏指令最多 1 万字")
        with self.lock:
            m = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if not m or m["status"] not in ("running", "queued"):
                raise ValueError("该步骤当前已不在运行或排队中")
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (m["task_id"],)).fetchone()
            if not task or task["status"] in ("cancelled", "done"):
                raise ValueError("该任务已结束")
            was_running = m["status"] == "running"
            pid = m["pid"]
            agent = m["to_agent"]
            task_id = m["task_id"]
            self.db.execute(
                "UPDATE messages SET status='cancelled',finished_at=?,stderr_tail=?,pid=NULL WHERE id=?",
                (now(), "[hub] 已被中途打断并纠偏", mid),
            )
            self._live.pop(mid, None)
        if was_running and pid:
            _terminate_pid_tree(pid)
        if was_running:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with self.lock:
                    if agent not in self.active:
                        break
                time.sleep(0.05)
        did_reset = False
        if reset_files and task["project_dir"] and task["mode"] != "discuss":
            active_dir = self._active_dir(task, agent if (m["kind"] or "") == "arena_work" else "")
            if active_dir:
                try:
                    gd = _git(active_dir, "rev-parse", "--absolute-git-dir", timeout=15)
                    if gd.returncode == 0 and (Path(gd.stdout.strip()) / GIT_MARK).exists():
                        _git(active_dir, "checkout", "--", ".", timeout=30)
                        _git(active_dir, "clean", "-fd", timeout=30)
                        did_reset = True
                except (OSError, subprocess.SubprocessError):
                    pass
        with self.lock:
            fresh_task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not fresh_task or fresh_task["status"] == "cancelled":
                raise ValueError("任务已取消")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if fresh_task["mode"] == "discuss":
                    self.db.execute(
                        "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, task_id, "多多哥", "", content, "done", 0, m["round"], "多多哥", f"✋ 打断纠偏（@{agent}）：{content}", now(), time.time()),
                    )
                    self._queue_discuss(task_id, agent, m["round"], m["step_index"], kind=m["kind"] or "")
                    self.db.execute("UPDATE tasks SET status='queued',finished_at=NULL WHERE id=?", (task_id,))
                    new_mid = self.db.execute("SELECT id FROM messages WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (task_id,)).fetchone()["id"]
                else:
                    reset_tag = "（已还原未提交文件改动）" if did_reset else ""
                    note_txt = f"✋ 中途打断 {agent} 并纠偏{reset_tag}：{content}"
                    self.db.execute(
                        "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index,output,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, task_id, "多多哥", "", "", "done", 0, m["step_index"] or 0, "note", m["sub_index"], note_txt, now()),
                    )
                    notes = json.loads(fresh_task["notes"] or "[]") + [f"对 {agent} 的中途纠偏：{content}"]
                    self.db.execute("UPDATE tasks SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), task_id))
                    base = (m["prompt"] or "").split("\n\n【中途纠偏指令")[0]
                    new_prompt = f"{base}\n\n【中途纠偏指令（最高优先级：你刚才的执行已被打断，请严格按此最新要求重新执行本步）】\n{content}"
                    new_mid = uuid.uuid4().hex
                    self.db.execute(
                        "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (new_mid, task_id, "多多哥", agent, new_prompt[:40000], "queued", m["hop"], m["step_index"] or 0, m["kind"] or "", m["sub_index"]),
                    )
                    self.db.execute("UPDATE tasks SET status='queued',finished_at=NULL,pending_mid=NULL,pending_kind=NULL WHERE id=?", (task_id,))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            self._export_thread(task_id)
        self._emit_event("refresh", {"task_id": task_id})
        return {"ok": True, "new_mid": new_mid, "did_reset": did_reset}

    def get_project_memory(self, project_dir: str) -> dict:
        pdir = validate_project_dir(project_dir, self.dev_root, (ROOT, self.root), create=False)
        if not pdir:
            raise ValueError("请先选择或填写有效的项目目录")
        return {"project_dir": pdir, "content": extras.load_project_memory(self.root, pdir)}

    def set_project_memory(self, data: dict) -> dict:
        pdir = validate_project_dir(data.get("project_dir"), self.dev_root, (ROOT, self.root), create=False)
        if not pdir:
            raise ValueError("请先选择或填写有效的项目目录")
        saved = extras.save_project_memory(self.root, pdir, data.get("content") or "")
        return {"ok": True, "project_dir": pdir, "content": saved}

    def distill_task_memory(self, task_id: str) -> dict:
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or not task["project_dir"]:
                raise ValueError("只有关联了项目目录的任务才能提炼项目记忆")
            pdir = task["project_dir"]
            candidates = ([task["leader"]] if task["leader"] else []) + json.loads(task["agents"] or "[]") + list(BRIEF_ORDER)
            writer = None
            for cand in candidates:
                if cand and cand in self.adapters:
                    st = self.db.execute("SELECT status FROM agents WHERE name=?", (cand,)).fetchone()
                    if st and st["status"] == "available":
                        writer = cand
                        break
            if not writer:
                raise ValueError("当前没有空闲可用的 AI 来提炼经验")
            msgs = self.db.execute(
                "SELECT from_agent,to_agent,kind,output,verify_result FROM messages WHERE task_id=? AND status='done' ORDER BY rowid",
                (task_id,),
            ).fetchall()
            notes = json.loads(task["notes"] or "[]")
            existing = extras.load_project_memory(self.root, pdir)

        excerpts = []
        if notes:
            excerpts.append("【中途补充/纠偏记录】\n" + "\n".join(f"- {n}" for n in notes[-10:]))
        for m in msgs[-10:]:
            vr_note = ""
            if m["verify_result"]:
                try:
                    vr = json.loads(m["verify_result"])
                    if vr.get("ran") and not vr.get("passed"):
                        vr_note = f"（门禁曾报错：{(vr.get('output') or '')[-300:]}）"
                except ValueError:
                    pass
            excerpts.append(f"[{m['from_agent']}→{m['to_agent']} {m['kind']}]{vr_note}：{(m['output'] or '')[:700]}")

        req_prompt = (
            "你是资深工程效能总结官。请根据下面这次项目任务的执行与返工记录，把值得**以后每次在这个项目干活都遵守的硬规矩、目录结构约定、命令用法或踩坑红线**"
            "提炼并合并进【现有项目记忆】里。\n"
            "严格要求：\n"
            "1. 只保留跨任务长期有用的客观规范与防坑提示（例如测试运行方式、编码边界、架构入口、禁止事项）；一次性具体业务细节不要写。\n"
            "2. 与现有记忆去重合并，分点列出（Markdown 列表），总长控制在 600 字以内，精炼直接。\n"
            "3. 不要调用任何工具，不要解释，直接输出更新后的完整项目记忆正文。\n\n"
            f"【现有项目记忆】\n{existing or '（暂无）'}\n\n"
            f"【本次任务：{task['title']}】\n" + "\n".join(excerpts)
        )
        res = self.adapters[writer].run(self._owner(req_prompt), self.root / "runs" / task_id / "distill", timeout=180)
        text = (res.output or "").strip()
        if res.status != "done" or not text:
            raise ValueError(f"提炼失败（{writer}: {res.status}）")
        saved = extras.save_project_memory(self.root, pdir, text[:4000])
        return {"ok": True, "project_dir": pdir, "content": saved, "writer": writer}

    def search_tasks(self, query: str) -> dict:
        q = str(query or "").strip()[:120]
        if not q:
            return {"matches": {}}
        esc_q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pat = f"%{esc_q}%"
        low = q.lower()
        matches: dict[str, str] = {}
        with self.lock:
            for r in self.db.execute(
                "SELECT id, title, goal, notes FROM tasks WHERE title LIKE ? ESCAPE '\\' OR goal LIKE ? ESCAPE '\\' OR notes LIKE ? ESCAPE '\\' ORDER BY created_at DESC LIMIT 80",
                (pat, pat, pat),
            ):
                hay = f"{r['title']} · {r['goal']} · {r['notes']}"
                pos = hay.lower().find(low)
                if pos >= 0 and low not in r["title"].lower():
                    st = max(0, pos - 16)
                    matches[r["id"]] = hay[st:st + 76].replace("\n", " ")
                else:
                    matches[r["id"]] = ""
            for r in self.db.execute(
                "SELECT task_id, speaker, to_agent, output FROM messages WHERE output LIKE ? ESCAPE '\\' ORDER BY rowid DESC LIMIT 150",
                (pat,),
            ):
                tid = r["task_id"]
                if tid in matches and matches[tid]:
                    continue
                out = r["output"] or ""
                pos = out.lower().find(low)
                st = max(0, pos - 18) if pos >= 0 else 0
                who = r["speaker"] or r["to_agent"] or "内容"
                matches[tid] = f"{who}：{out[st:st + 72].replace(chr(10), ' ')}"
        return {"matches": matches}

    def _format_schedule(self, row) -> dict:
        d = dict(row)
        d["agents"] = json.loads(d["agents"] or "[]")
        d["enabled"] = bool(d["enabled"])
        d["use_worktree"] = bool(d["use_worktree"])
        try:
            d["model_overrides"] = json.loads(d.get("model_overrides") or "{}") or {}
        except (TypeError, ValueError):
            d["model_overrides"] = {}
        try:
            d["inherit_files"] = json.loads(d.get("inherit_files") or "[]") or []
        except (TypeError, ValueError):
            d["inherit_files"] = []
        d["spec_label"] = extras.describe_schedule(d["spec"])
        return d

    def list_schedules(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM schedules ORDER BY created_at DESC").fetchall()
            return [self._format_schedule(r) for r in rows]

    def create_schedule(self, data: dict) -> dict:
        title = str(data.get("title") or "").strip()
        goal = str(data.get("goal") or "").strip()
        agents = data.get("agents") or []
        mode = str(data.get("mode") or "pipeline").strip()
        leader = str(data.get("leader") or "").strip()
        if not title or len(title) > 200 or not goal or len(goal) > 20000:
            raise ValueError("请先填写任务标题与目标说明")
        if mode not in ("pipeline", "relay", "leader", "arena", "auto") or not isinstance(agents, list) or len(set(agents)) != len(agents):
            raise ValueError("定时任务仅支持任务模式（智能自组队 / 流水线 / 自由接力 / Leader / 竞技场），且成员不能重复")
        if mode != "auto" and not agents:
            raise ValueError("请至少选择一位参与 AI（或改用「智能自组队」模式）")
        if mode == "arena" and len(agents) < 2:
            raise ValueError("竞技场模式请至少选 2 位参赛 AI")
        if mode == "leader" and not leader:
            raise ValueError("Leader 模式请先选择一位负责人")
        if mode not in ("leader", "arena", "auto"):
            leader = ""
        elif mode == "arena" and not leader:
            leader = agents[0]
        pdir = validate_project_dir(data.get("project_dir"), self.dev_root, (ROOT, self.root), create=False)
        verify_cmd = str(data.get("verify_cmd") or "").strip()
        if verify_cmd and not pdir:
            raise ValueError("只有填写了项目目录才能配置自动验收命令")
        spec = extras.validate_schedule_spec(data.get("spec") or "")
        clean_models = settings_mod.validate_model_map(data.get("model_overrides"))
        use_wt = bool(pdir and (data.get("use_worktree") or mode == "arena"))
        sched_inherit = git_ops.validate_inherit_files(data.get("inherit_files"), pdir if (pdir and Path(pdir).is_dir() and use_wt) else None) if use_wt else []
        next_ts = extras.compute_next_run(spec)
        sid = uuid.uuid4().hex[:16]
        with self.lock:
            for a in agents + ([leader] if leader and leader not in agents else []):
                if a not in self.adapters:
                    raise ValueError(f"未知的 AI 成员：{a}")
            self._remember_models(clean_models)
            self.db.execute(
                "INSERT INTO schedules(id,title,goal,agents,mode,leader,project_dir,use_worktree,verify_cmd,spec,enabled,next_run_at,created_at,model_overrides,inherit_files) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, title, goal, json.dumps(agents), mode, leader, pdir, 1 if data.get("use_worktree") else 0, verify_cmd, spec, 1, next_ts, now(), json.dumps(clean_models, ensure_ascii=False), json.dumps(sched_inherit, ensure_ascii=False)),
            )
            row = self.db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            out = self._format_schedule(row)
        self._emit_event("refresh", {"schedule_id": sid})
        return out

    def toggle_schedule(self, sid: str, enabled: bool | None = None) -> dict:
        with self.lock:
            row = self.db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            if not row:
                raise ValueError("定时任务不存在")
            new_en = (0 if row["enabled"] else 1) if enabled is None else (1 if enabled else 0)
            next_ts = extras.compute_next_run(row["spec"]) if new_en else row["next_run_at"]
            self.db.execute("UPDATE schedules SET enabled=?,next_run_at=? WHERE id=?", (new_en, next_ts, sid))
            updated = self.db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            out = self._format_schedule(updated)
        self._emit_event("refresh", {"schedule_id": sid})
        return out

    def delete_schedule(self, sid: str) -> dict:
        with self.lock:
            self.db.execute("DELETE FROM schedules WHERE id=?", (sid,))
        self._emit_event("refresh", {"schedule_id": sid})
        return {"ok": True}

    def _spawn_scheduled_task(self, row) -> str:
        agents = json.loads(row["agents"] or "[]")
        try:
            m_ov = json.loads(row["model_overrides"] or "{}") or {}
        except (TypeError, ValueError, IndexError):
            m_ov = {}
        try:
            inh_files = json.loads(row["inherit_files"] or "[]") or []
        except (TypeError, ValueError, IndexError):
            inh_files = []
        stamp = datetime.now().astimezone().strftime("%m-%d %H:%M")
        t_title = f"{row['title'][:170]} · {stamp}"
        tid = self.create_task(
            t_title,
            row["goal"],
            agents,
            row["mode"],
            initiator="定时自动",
            project_dir=row["project_dir"] or None,
            leader=row["leader"] or None,
            use_worktree=bool(row["use_worktree"]),
            verify_cmd=row["verify_cmd"] or "",
            model_overrides=m_ov,
            inherit_files=inh_files if (row["project_dir"] and (row["use_worktree"] or row["mode"] == "arena")) else None,
        )
        with self.lock:
            self.db.execute("UPDATE schedules SET last_run_at=?,last_task_id=? WHERE id=?", (now(), tid, row["id"]))
        return tid

    def run_schedule_now(self, sid: str) -> dict:
        with self.lock:
            row = self.db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            if not row:
                raise ValueError("定时任务不存在")
        tid = self._spawn_scheduled_task(row)
        self._emit_event("refresh", {"task_id": tid})
        return {"ok": True, "task_id": tid}

    def _check_schedules(self):
        now_ts = time.time()
        with self.lock:
            due = self.db.execute("SELECT * FROM schedules WHERE enabled=1 AND next_run_at<=?", (now_ts,)).fetchall()
            for row in due:
                nxt = extras.compute_next_run(row["spec"], now_ts)
                self.db.execute("UPDATE schedules SET next_run_at=? WHERE id=?", (nxt, row["id"]))
        for row in due:
            try:
                self._spawn_scheduled_task(row)
            except Exception as exc:
                logging.warning("Scheduled task %s skipped: %s", row["id"], exc)

    def _resolve_task_workspace(self, task_id: str, agent: str = "") -> tuple[str, str, list[str], set[str]]:
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise ValueError("任务不存在")
            if not task["project_dir"]:
                return "", "", [], set()
            meta = self._arena_of(task) if task["mode"] == "arena" else {}
            wt_dir, wt_branch, base_sha = task["worktree_dir"], task["worktree_branch"], task["base_commit"]
            pdir = task["project_dir"]
            mode = task["mode"]
        if mode == "arena":
            slots = meta.get("slots") or {}
            pick = agent if agent in slots else (meta.get("winner") or meta.get("recommended") or next(iter(slots), ""))
            slot = slots.get(pick) or {}
            wdir = slot.get("worktree_dir") or pdir
            gi = git_ops.inspect_git(pdir, slot.get("worktree_dir") or "", slot.get("base_commit") or base_sha, slot.get("branch") or "")
            changed = {f["path"] for f in (gi.get("files") or [])} if gi.get("enabled") else set()
            return wdir, pick, list(slots.keys()), changed
        wdir = wt_dir or pdir
        gi = git_ops.inspect_git(pdir, wt_dir, base_sha, wt_branch)
        changed = {f["path"] for f in (gi.get("files") or [])} if gi.get("enabled") else set()
        return wdir, "", [], changed

    def _blocked_preview_paths(self, task_row, workspace_dir: str = "") -> set[str]:
        if not task_row:
            return set()
        blocked: set[str] = set()
        try:
            for rel_p in json.loads(task_row["inherit_files"] or "[]") or []:
                if isinstance(rel_p, str) and rel_p:
                    blocked.add(rel_p)
        except (TypeError, ValueError, IndexError):
            pass
        if workspace_dir:
            blocked.update(git_ops.load_inherited_manifest(workspace_dir))
        if task_row["project_dir"]:
            blocked.update(git_ops.untracked_sensitive_paths(task_row["project_dir"]))
        return blocked

    def task_files(self, task_id: str, agent: str = "") -> dict:
        wdir, pick, contenders, changed = self._resolve_task_workspace(task_id, agent)
        if not wdir:
            return {"enabled": False, "files": [], "arena_agent": "", "arena_contenders": []}
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        blocked = self._blocked_preview_paths(task, wdir)
        return {
            "enabled": True,
            "workspace": wdir,
            "files": extras.list_workspace_files(wdir, changed_paths=changed, blocked_paths=blocked),
            "arena_agent": pick,
            "arena_contenders": contenders,
        }

    def task_file_preview(self, task_id: str, rel_path: str, agent: str = "") -> dict:
        wdir, *_ = self._resolve_task_workspace(task_id, agent)
        if not wdir:
            raise ValueError("该任务未关联项目目录")
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return extras.read_workspace_preview(wdir, rel_path, blocked_paths=self._blocked_preview_paths(task, wdir))

    def task_file_raw(self, task_id: str, rel_path: str, agent: str = "") -> Path:
        wdir, *_ = self._resolve_task_workspace(task_id, agent)
        if not wdir:
            raise ValueError("该任务未关联项目目录")
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return extras.resolve_safe_file(wdir, rel_path, blocked_paths=self._blocked_preview_paths(task, wdir))

    def _sessions_dir(self) -> Path | None:
        if self._is_prod or os.environ.get("AGENT_HUB_CONFIG"):
            return None
        return self.root / "config"

    @staticmethod
    def _describe_device_ua(ua: str) -> str:
        s = str(ua or "")
        os_tag = (
            "iPhone" if "iPhone" in s else
            "iPad" if "iPad" in s else
            "Android" if "Android" in s else
            "macOS" if ("Macintosh" in s or "Mac OS" in s) else
            "Windows" if "Windows" in s else
            "Linux" if "Linux" in s else
            "Mobile/Web"
        )
        br_tag = (
            "WebClip/Safari" if ("Mobile/" in s and "Safari" not in s and ("iPhone" in s or "iPad" in s)) else
            "Chrome" if ("CriOS" in s or "Chrome/" in s) else
            "Firefox" if ("FxiOS" in s or "Firefox/" in s) else
            "Safari" if "Safari/" in s else
            "Browser"
        )
        return f"{os_tag} · {br_tag}"[:60]

    def _persist_remote_sessions(self) -> None:
        settings_mod.save_remote_sessions(
            self._remote_sessions,
            self._sessions_dir(),
            revoked_bearer_hashes=self._revoked_bearer_hashes,
            revoked_bearer_overflow=self._bearer_revocation_fail_closed,
        )
        self._sessions_dirty_at = time.monotonic()

    def _is_bearer_revoked(self, digest: str | None) -> bool:
        d = str(digest or "").strip().lower()
        if not d:
            return False
        with self.lock:
            if self._bearer_revocation_fail_closed:
                return True
            return any(hmac.compare_digest(d, r) for r in self._revoked_bearer_hashes)

    def _current_remote_bearer_hash_locked(self) -> str | None:
        if self._bearer_revocation_fail_closed:
            return None
        bh = self._remote_bearer_hash
        if not bh and self._remote_server is not None:
            cls = self._remote_server.RequestHandlerClass
            bh = getattr(cls, "remote_bearer_hash", None)
            if not bh and getattr(cls, "remote_token", None):
                bh = hashlib.sha256(str(cls.remote_token).encode("utf-8")).hexdigest()
        if bh and any(hmac.compare_digest(bh, r) for r in self._revoked_bearer_hashes):
            return None
        return bh

    def _prune_expired_sessions_locked(self, now_ts: float) -> bool:
        expired = [
            h for h, it in self._remote_sessions.items()
            if now_ts >= it["expires_at"] or (now_ts - it["last_seen_at"]) >= SESSION_IDLE_MAX
        ]
        for h in expired:
            self._remote_sessions.pop(h, None)
        return bool(expired)

    def _ensure_pairing_credential(self, refresh: bool = False) -> dict:
        with self.lock:
            now_ts = time.time()
            st = self._pair_state
            if (
                not refresh
                and st is not None
                and now_ts < st["expires_at"]
                and st["attempts"] < PAIR_MAX_ATTEMPTS
            ):
                return dict(st)
            ticket = secrets.token_urlsafe(24)
            raw_code = "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(8))
            code_display = f"{raw_code[:4]}-{raw_code[4:]}"
            st = {
                "ticket": ticket,
                "ticket_sha256": hashlib.sha256(ticket.encode("utf-8")).hexdigest(),
                "code_display": code_display,
                "code_sha256": hashlib.sha256(raw_code.encode("utf-8")).hexdigest(),
                "created_at": now_ts,
                "expires_at": now_ts + PAIR_TTL_SEC,
                "attempts": 0,
            }
            self._pair_state = st
            return dict(st)

    def _issue_remote_session(self, user_agent: str = "") -> str:
        raw_sess = secrets.token_urlsafe(32)
        sess_hash = hashlib.sha256(raw_sess.encode("utf-8")).hexdigest()
        now_ts = time.time()
        with self.lock:
            self._prune_expired_sessions_locked(now_ts)
            if len(self._remote_sessions) >= MAX_REMOTE_SESSIONS:
                oldest = min(self._remote_sessions.values(), key=lambda x: x["last_seen_at"])["sha256"]
                self._remote_sessions.pop(oldest, None)
            self._remote_sessions[sess_hash] = {
                "id": sess_hash[:12],
                "sha256": sess_hash,
                "created_at": now_ts,
                "expires_at": now_ts + SESSION_MAX_AGE,
                "last_seen_at": now_ts,
                "label": self._describe_device_ua(user_agent),
            }
            self._persist_remote_sessions()
        return raw_sess

    def _valid_remote_session(self, raw_sess: str, touch: bool = True) -> str | None:
        if settings_mod._is_windows():
            return None
        if not raw_sess or len(raw_sess) < 20:
            return None
        sess_hash = hashlib.sha256(raw_sess.encode("utf-8")).hexdigest()
        now_ts = time.time()
        with self.lock:
            pruned = self._prune_expired_sessions_locked(now_ts)
            matched_key = None
            for h in self._remote_sessions:
                if hmac.compare_digest(h, sess_hash):
                    matched_key = h
                    break
            if matched_key is None:
                if pruned:
                    self._persist_remote_sessions()
                return None
            if touch:
                self._remote_sessions[matched_key]["last_seen_at"] = now_ts
                if pruned or (time.monotonic() - self._sessions_dirty_at) >= 60.0:
                    self._persist_remote_sessions()
            elif pruned:
                self._persist_remote_sessions()
            return matched_key

    def _has_session_hash(self, sess_hash: str) -> bool:
        if settings_mod._is_windows():
            return False
        if not sess_hash:
            return False
        now_ts = time.time()
        with self.lock:
            it = self._remote_sessions.get(sess_hash)
            if not it:
                return False
            if now_ts >= it["expires_at"] or (now_ts - it["last_seen_at"]) >= SESSION_IDLE_MAX:
                self._remote_sessions.pop(sess_hash, None)
                self._persist_remote_sessions()
                return False
            return True

    def _wake_sse_waiters(self) -> None:
        with self._event_cond:
            self._sse_wake_gen += 1
            self._event_cond.notify_all()

    def logout_remote_session(self, raw_sess: str) -> bool:
        if not raw_sess:
            return False
        sess_hash = hashlib.sha256(raw_sess.encode("utf-8")).hexdigest()
        removed = False
        with self.lock:
            for h in list(self._remote_sessions):
                if hmac.compare_digest(h, sess_hash):
                    self._remote_sessions.pop(h, None)
                    removed = True
            if removed:
                self._persist_remote_sessions()
        if removed:
            self._wake_sse_waiters()
        return removed

    def revoke_remote_session(self, public_id: str) -> bool:
        clean_id = str(public_id or "").strip().lower()
        if not clean_id:
            return False
        removed = False
        with self.lock:
            for h, it in list(self._remote_sessions.items()):
                if it.get("id") == clean_id:
                    self._remote_sessions.pop(h, None)
                    removed = True
            if removed:
                self._persist_remote_sessions()
        if removed:
            self._wake_sse_waiters()
        return removed

    def revoke_all_remote_sessions(self) -> int:
        with self.lock:
            n = len(self._remote_sessions)
            self._remote_sessions.clear()
            self._pair_state = None
            cur_bh = self._current_remote_bearer_hash_locked()
            if cur_bh:
                if not any(hmac.compare_digest(cur_bh, r) for r in self._revoked_bearer_hashes):
                    if len(self._revoked_bearer_hashes) >= settings_mod.MAX_REVOKED_BEARER_HASHES:
                        self._bearer_revocation_fail_closed = True
                        self._bearer_revocation_reason = (
                            f"revoked CLI Bearer ledger reached max capacity ({settings_mod.MAX_REVOKED_BEARER_HASHES}); "
                            "CLI Bearer auth locked fail-closed to prevent evicting historical revocations"
                        )
                        logging.warning("%s", self._bearer_revocation_reason)
                    else:
                        self._revoked_bearer_hashes.append(cur_bh)
                n += 1
            self._remote_bearer_hash = None
            if self._remote_server is not None:
                self._remote_server.RequestHandlerClass.remote_bearer_hash = None
                self._remote_server.RequestHandlerClass.remote_token = None
            self._persist_remote_sessions()
        self._wake_sse_waiters()
        return n

    def list_remote_sessions_public(self) -> list[dict]:
        now_ts = time.time()
        with self.lock:
            if self._prune_expired_sessions_locked(now_ts):
                self._persist_remote_sessions()
            rows = sorted(self._remote_sessions.values(), key=lambda x: x["last_seen_at"], reverse=True)
            return [
                {
                    "id": r["id"],
                    "label": r["label"],
                    "created_at": datetime.fromtimestamp(r["created_at"], timezone.utc).isoformat(timespec="seconds"),
                    "last_seen_at": datetime.fromtimestamp(r["last_seen_at"], timezone.utc).isoformat(timespec="seconds"),
                    "expires_at": datetime.fromtimestamp(r["expires_at"], timezone.utc).isoformat(timespec="seconds"),
                }
                for r in rows
            ]

    def redeem_pairing_credential(self, ticket: str, code: str, client_ip: str, user_agent: str = "") -> tuple[int, dict, str]:
        if settings_mod._is_windows():
            return (
                403,
                {"error": "Windows 远程会话文件 ACL 校验尚未实现，远程配对已 fail-closed 禁用 / Remote pairing is disabled (fail-closed) on Windows until ACL verification is implemented"},
                "",
            )
        now_m = time.monotonic()
        now_ts = time.time()
        ip_key = str(client_ip or "unknown")
        with self.lock:
            for k in (ip_key, "__global__"):
                hits = [t for t in self._pair_rate.get(k, []) if now_m - t < PAIR_RATE_WINDOW_SEC]
                self._pair_rate[k] = hits
            if (
                len(self._pair_rate[ip_key]) >= PAIR_RATE_BURST
                or len(self._pair_rate["__global__"]) >= PAIR_RATE_BURST * 2
            ):
                return 429, {"error": "配对尝试过于频繁，请稍后再试 / Too many pairing attempts"}, ""
            self._pair_rate[ip_key].append(now_m)
            self._pair_rate["__global__"].append(now_m)

            st = self._pair_state
            if st is None or now_ts >= st["expires_at"]:
                self._pair_state = None
                return 403, {"error": "配对码不存在、已使用或已过期，请在本机刷新配对码 / Pairing credential expired or already used"}, ""

            clean_ticket = str(ticket or "").strip()
            norm_code = re.sub(r"[\s-]+", "", str(code or "")).upper()
            matched = False
            if clean_ticket:
                th = hashlib.sha256(clean_ticket.encode("utf-8")).hexdigest()
                matched = hmac.compare_digest(th, st["ticket_sha256"])
            elif norm_code:
                ch = hashlib.sha256(norm_code.encode("utf-8")).hexdigest()
                matched = hmac.compare_digest(ch, st["code_sha256"])

            if not matched:
                st["attempts"] += 1
                if st["attempts"] >= PAIR_MAX_ATTEMPTS:
                    self._pair_state = None
                    return 403, {"error": "错误次数已达上限，该配对码已作废，请在本机重新生成 / Pairing code invalidated after max failed attempts"}, ""
                return 403, {"error": "配对凭证无效 / Invalid pairing credential"}, ""

            # Single-use: burn immediately on successful redemption
            self._pair_state = None
            raw_sess = self._issue_remote_session(user_agent=user_agent)
            return 200, {"ok": True}, raw_sess

    def _resolve_remote_bind_address(self, bind_mode: str = "", bind_host: str = "") -> tuple[str, str]:
        mode = str(bind_mode or "tailscale").strip().lower()
        host = str(bind_host or "").strip()
        if host in ("0.0.0.0", "::", "*") or mode in ("0.0.0.0", "all", "wildcard", "*"):
            raise ValueError("安全策略禁止绑定通配地址 0.0.0.0 / ::；必须指定单一的 Tailscale 或局域网网卡 IP")
        if mode not in ("tailscale", "lan", "loopback"):
            raise ValueError(f"不支持的远程绑定模式：{mode}")
        if mode == "loopback":
            if host and host != "127.0.0.1":
                raise ValueError("loopback 模式仅允许绑定 127.0.0.1")
            return "loopback", "127.0.0.1"
        ips = extras.detect_network_ips()
        if mode == "tailscale":
            ts_ips = ips.get("tailscale") or []
            if not ts_ips:
                raise ValueError(
                    "未检测到可用的 Tailscale 网卡地址（100.x.x.x）。默认安全策略严格禁止自动回退到 0.0.0.0 或普通局域网明文 HTTP；"
                    "请先启动并登录 Tailscale，或在确认处于受信任家庭/私有网络后显式选择具体的「局域网 Wi-Fi 网卡 IP」"
                )
            if host:
                if host not in ts_ips:
                    raise ValueError(f"选定的 Tailscale IP ({host}) 当前不在本机在线网卡列表中（可用：{', '.join(ts_ips)}），已拒绝监听")
                return "tailscale", host
            return "tailscale", ts_ips[0]
        # mode == "lan": explicit opt-in only, must specify an active LAN IP
        lan_ips = ips.get("lan") or []
        if not lan_ips:
            raise ValueError("未检测到本机可用的局域网 IPv4 地址，无法开启局域网监听")
        if not host:
            raise ValueError("开启普通局域网明文 HTTP 监听必须明确指定要绑定的本机局域网网卡 IP（如 192.168.x.x）")
        if host not in lan_ips:
            raise ValueError(f"选定的局域网 IP ({host}) 当前不在本机在线网卡列表中（可用：{', '.join(lan_ips)}），已拒绝监听")
        return "lan", host

    def _sync_remote_server(
        self,
        enabled: bool,
        port: int,
        rotate: bool = False,
        bind_mode: str = "",
        bind_host: str = "",
        bearer_hash: str | None = None,
    ) -> int:
        old_to_stop = None
        with self.lock:
            if not enabled:
                self._pair_state = None
                old_to_stop = self._remote_server
                self._remote_server = None
                self._remote_port_bound = 0
                self._remote_host_bound = ""
                self._remote_mode_bound = ""
                if old_to_stop is not None:
                    old_to_stop.RequestHandlerClass.remote_bearer_hash = None
                    old_to_stop.RequestHandlerClass.remote_token = None
        if not enabled:
            self._wake_sse_waiters()
            if old_to_stop is not None:
                old_to_stop.shutdown()
                old_to_stop.server_close()
            return 0
        eff_mode, eff_host = self._resolve_remote_bind_address(
            bind_mode or str(self.settings.get("remote_bind_mode") or "tailscale"),
            bind_host if bind_host != "" else str(self.settings.get("remote_bind_host") or ""),
        )
        if rotate:
            self.revoke_all_remote_sessions()
        reuse_port = 0
        need_wake = False
        with self.lock:
            if bearer_hash is not None:
                if self._is_bearer_revoked(bearer_hash):
                    logging.warning("Refusing to activate previously revoked CLI --remote-token; rotate token to re-enable Bearer auth.")
                    eff_bearer_hash = None
                    self._remote_bearer_hash = None
                else:
                    eff_bearer_hash = bearer_hash
                    self._remote_bearer_hash = bearer_hash
            else:
                eff_bearer_hash = None if self._is_bearer_revoked(self._remote_bearer_hash) else self._remote_bearer_hash
            self._ensure_pairing_credential(refresh=rotate)
            if (
                self._remote_server is not None
                and self._remote_host_bound == eff_host
                and self._remote_mode_bound == eff_mode
                and (port == 0 or self._remote_port_bound == port)
            ):
                if bearer_hash is not None or rotate:
                    self._remote_server.RequestHandlerClass.remote_bearer_hash = eff_bearer_hash
                    if eff_bearer_hash is None:
                        self._remote_server.RequestHandlerClass.remote_token = None
                    need_wake = True
                reuse_port = self._remote_port_bound
            else:
                old_to_stop = self._remote_server
                self._remote_server = None
                self._remote_port_bound = 0
                self._remote_host_bound = ""
                self._remote_mode_bound = ""
                if old_to_stop is not None:
                    old_to_stop.RequestHandlerClass.remote_bearer_hash = None
                    old_to_stop.RequestHandlerClass.remote_token = None
        if reuse_port:
            if need_wake:
                self._wake_sse_waiters()
            return reuse_port
        if old_to_stop is not None:
            self._wake_sse_waiters()
            old_to_stop.shutdown()
            old_to_stop.server_close()
        with self.lock:
            remote_cls = type(
                "RemoteHandler",
                (Handler,),
                {"hub": self, "remote_token": None, "remote_bearer_hash": eff_bearer_hash, "_remote_listener": True},
            )
            try:
                srv = ThreadingHTTPServer((eff_host, port), remote_cls)
            except OSError as exc:
                raise ValueError(
                    f"无法在选定网卡 {eff_host}:{port} 启动监听：{exc.strerror or exc}（安全策略不回退到 0.0.0.0 或其他网卡）"
                ) from exc
            actual_port = srv.server_port
            self._remote_server = srv
            self._remote_port_bound = actual_port
            self._remote_host_bound = eff_host
            self._remote_mode_bound = eff_mode
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, name="remote-companion", daemon=True).start()
            return actual_port

    def remote_status(self, preferred_target: str = "", refresh_pair: bool = False) -> dict:
        enabled = self._remote_server is not None
        port = self._remote_port_bound or int(self.settings.get("remote_port") or 8788)
        ips = extras.detect_network_ips()
        interfaces: list[dict] = []
        for ip in ips["tailscale"]:
            interfaces.append({
                "mode": "tailscale",
                "host": ip,
                "encrypted": True,
                "label": f"Tailscale 加密隧道 ({ip})",
                "label_en": f"Tailscale Encrypted ({ip})",
            })
        for ip in ips["lan"]:
            interfaces.append({
                "mode": "lan",
                "host": ip,
                "encrypted": False,
                "label": f"局域网 Wi-Fi 明文 HTTP ({ip})",
                "label_en": f"LAN Wi-Fi Plain HTTP ({ip})",
            })
        urls: list[dict] = []
        if enabled and self._remote_host_bound:
            pair = self._ensure_pairing_credential(refresh=refresh_pair)
            ticket = pair["ticket"]
            pair_code = pair["code_display"]
            ttl_left = max(0, int(round(pair["expires_at"] - time.time())))
            bound_h = self._remote_host_bound
            bound_m = self._remote_mode_bound or "tailscale"
            lbl = (
                f"Tailscale 加密隧道 ({bound_h})"
                if bound_m == "tailscale"
                else (f"局域网明文 HTTP ({bound_h})" if bound_m == "lan" else f"本机回环 ({bound_h})")
            )
            chosen = f"http://{bound_h}:{port}/?pair={ticket}"
            urls.append({"kind": bound_m, "host": bound_h, "label": lbl, "url": chosen})
            qr_svg = extras.render_qr_svg(chosen)
        else:
            chosen = ""
            qr_svg = ""
            pair_code = ""
            ttl_left = 0
        cfg_mode = self._remote_mode_bound or str(self.settings.get("remote_bind_mode") or "tailscale")
        cfg_host = self._remote_host_bound or str(self.settings.get("remote_bind_host") or "")
        return {
            "enabled": enabled,
            "port": port,
            "bind_mode": cfg_mode,
            "bind_host": cfg_host,
            "bound_host": self._remote_host_bound,
            "transport_encrypted": bool(enabled and self._remote_mode_bound == "tailscale"),
            "tailscale_ips": ips["tailscale"],
            "lan_ips": ips["lan"],
            "interfaces": interfaces,
            "urls": urls,
            "selected_url": chosen,
            "qr_svg": qr_svg,
            "pair_code": pair_code,
            "pair_ttl": ttl_left,
            "bearer_active": bool(enabled and self._current_remote_bearer_hash_locked()),
            "sessions": self.list_remote_sessions_public(),
        }

    def configure_remote(self, data: dict) -> dict:
        target = str(data.get("target") or data.get("selected_url") or "")
        if data.get("revoke_session"):
            self.revoke_remote_session(str(data.get("revoke_session") or ""))
            self._emit_event("refresh", {})
            if "enabled" not in data:
                return self.remote_status(target, refresh_pair=bool(data.get("refresh_pair")))
        enabled = bool(data.get("enabled", self._remote_server is not None))
        rotate = bool(data.get("rotate_token") or data.get("revoke_all"))
        refresh_pair = bool(data.get("refresh_pair"))
        raw_port = data.get("port", self.settings.get("remote_port") or 8788)
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            raise ValueError("远程端口必须是整数") from None
        if port != 0 and not (1024 <= port <= 65535) or port == 8787:
            raise ValueError("远程伴侣端口需在 1024–65535 之间，且不能与主控端口 8787 相同")
        req_mode = str(data.get("bind_mode") or "").strip().lower()
        req_host = str(data.get("bind_host") or "").strip()
        if not req_mode and os.environ.get("HUB_REMOTE_LOOPBACK") == "1":
            req_mode, req_host = "loopback", "127.0.0.1"
        eff_mode = req_mode or str(self.settings.get("remote_bind_mode") or "tailscale")
        eff_host = req_host if ("bind_host" in data or req_mode) else str(self.settings.get("remote_bind_host") or "")
        actual_port = self._sync_remote_server(
            enabled,
            port,
            rotate=rotate,
            bind_mode=eff_mode,
            bind_host=eff_host,
        )
        self.settings["remote_enabled"] = enabled
        if enabled:
            self.settings["remote_bind_mode"] = self._remote_mode_bound
            self.settings["remote_bind_host"] = self._remote_host_bound if self._remote_mode_bound != "loopback" else ""
        if actual_port:
            self.settings["remote_port"] = actual_port
        elif port:
            self.settings["remote_port"] = port
        if self._is_prod:
            settings_mod.save(self.settings)
        self._emit_event("refresh", {})
        return self.remote_status(target, refresh_pair=refresh_pair)

    def import_github(self, data: dict) -> dict:
        ref = str(data.get("ref") or "").strip()
        pdir = str(data.get("project_dir") or "").strip()
        return git_ops.import_github_ref(ref, self.dev_root, pdir)

    def export_markdown(self, task_id: str) -> tuple[str, bytes]:
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise ValueError("任务不存在")
            order = "CASE WHEN event_at IS NULL THEN 1 ELSE 0 END,event_at,rowid" if task["mode"] == "discuss" else "rowid"
            msgs = self.db.execute(f"SELECT * FROM messages WHERE task_id=? ORDER BY {order}", (task_id,)).fetchall()
        lines = [
            f"# {task['title']}",
            "",
            f"- **ID**: `{task['id']}`",
            f"- **模式**: `{task['mode']}`" + (f"（负责人/裁判：{task['leader']}）" if task["leader"] else ""),
            f"- **状态**: `{task['status']}`",
            f"- **创建时间**: {task['created_at']}",
        ]
        if task["project_dir"]:
            lines.append(f"- **项目目录**: `{task['project_dir']}`" + (f"（隔离分支 `{task['worktree_branch']}`）" if task["worktree_branch"] else ""))
        if task["verify_cmd"]:
            lines.append(f"- **自动门禁**: `{task['verify_cmd']}`")
        lines += ["", "## 目标 / 议题", "", task["goal"], ""]
        plan = self._plan_of(task)
        if plan:
            lines += ["## 子任务计划", "", self._plan_lines(plan), ""]
        lines.append("## 对话与执行全记录")
        lines.append("")
        for m in msgs:
            who = m["speaker"] if task["mode"] == "discuss" else f"{m['from_agent']} → {m['to_agent']}"
            head = f"### 第 {m['round']} 轮 · {who}（{m['status']}）" if task["mode"] == "discuss" else (
                f"### {who}" + (f" · {m['kind']}" if m["kind"] else f" · hop {m['hop']}") + f"（{m['status']}，{(m['duration'] or 0):.1f}s）"
            )
            lines.append(head)
            if m["tools_json"] and m["tools_json"] != "[]":
                try:
                    tls = json.loads(m["tools_json"])
                    if tls:
                        lines.append("- **工具轨迹**: " + " → ".join(f"`{x}`" for x in tls))
                except ValueError:
                    pass
            if m["usage_json"]:
                try:
                    u = json.loads(m["usage_json"])
                    if u:
                        lines.append(f"- **Token 用量**: 输入 {u.get('input_tokens', 0)} / 输出 {u.get('output_tokens', 0)}")
                except ValueError:
                    pass
            if m["verify_result"]:
                try:
                    vr = json.loads(m["verify_result"])
                    if vr.get("ran"):
                        lines.append(f"- **自动门禁 (`{vr.get('command')}`)**: {'✅ 通过' if vr.get('passed') else '❌ 失败'} (exit {vr.get('exit_code')})")
                except ValueError:
                    pass
            lines += ["", m["output"] or "（无输出）", ""]
        fname = safe_filename(task["title"], task_id[:12]) + ".md"
        return fname, "\n".join(lines).encode("utf-8")

    def _advance_discuss(self, task, message, status):
        task_id, name = task["id"], message["to_agent"]
        agents = json.loads(task["agents"])
        removed = set(json.loads(task["removed_agents"]))
        if status != "done":
            recent = self.db.execute("SELECT status,round FROM messages WHERE task_id=? AND speaker=? AND status NOT IN ('queued','running') ORDER BY rowid DESC LIMIT 2", (task_id, name)).fetchall()
            if len(recent) == 2 and all(r["status"] != "done" for r in recent) and recent[0]["round"] != recent[1]["round"]:
                removed.add(name)
                self.db.execute("UPDATE tasks SET removed_agents=? WHERE id=?", (json.dumps([a for a in agents if a in removed]), task_id))
                self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                (uuid.uuid4().hex, task_id, "系统", "", "", "done", 0, message["round"], "系统", f"{name} 已移出本场", now(), time.time()))
        count = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND speaker NOT IN ('多多哥','系统')", (task_id,)).fetchone()[0]
        if count >= MAX_DISCUSS_MESSAGES:
            self.db.execute("UPDATE tasks SET status='hop_limit',finished_at=? WHERE id=?", (now(), task_id))
            return
        if len(removed) == len(agents):
            self.db.execute("UPDATE tasks SET status='done',finished_at=? WHERE id=?", (now(), task_id))
            return
        if (message["kind"] or "") == "direct":
            still = self.db.execute("SELECT 1 FROM messages WHERE task_id=? AND status IN ('queued','running') LIMIT 1", (task_id,)).fetchone()
            if not still:
                self.db.execute("UPDATE tasks SET status='waiting_user',round=? WHERE id=?", (message["round"], task_id))
            return
        index = message["step_index"] + 1
        round_no = message["round"]
        while index < len(agents) and agents[index] in removed: index += 1
        if index >= len(agents):
            if round_no >= task["round_limit"]:
                self.db.execute("UPDATE tasks SET status='waiting_user',round=? WHERE id=?", (round_no, task_id))
                return
            index, round_no = 0, round_no + 1
            self.db.execute("UPDATE tasks SET round=? WHERE id=?", (round_no, task_id))
            while index < len(agents) and agents[index] in removed: index += 1
        self._queue_discuss(task_id, agents[index], round_no, index)
        self.db.execute("UPDATE tasks SET status='queued' WHERE id=?", (task_id,))

    def _advance(self, task, message, output: str):
        agents = json.loads(task["agents"])
        next_name, request = None, output
        if task["mode"] == "pipeline":
            idx = message["step_index"] + 1
            if idx < len(agents):
                next_name = agents[idx]
                excerpt = output if len(output) <= 8000 else output[:2000] + "\n[中间省略] \n" + output[-5000:]
                prefix = (f"Title: {task['title']}\nGoal (原始目标，始终以此为准): {task['goal']}\n" + self._notes_text(task) +
                          f"You are step {idx + 1}/{len(agents)}, role: {next_name}.\n"
                          "Previous agent response:\n")
                request = prefix + excerpt
        else:
            matches = HANDOFF.findall(output)
            if matches:
                candidate, request = matches[-1]
                if candidate in agents: next_name = candidate; request = f"Title: {task['title']}\nGoal: {task['goal']}\n" + self._notes_text(task) + request
                else:
                    self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task["id"]))
                    self.db.execute("UPDATE messages SET status='cancelled',finished_at=? WHERE task_id=? AND status='queued'", (now(), task["id"]))
                    return
        if next_name:
            hop_cap = max(MAX_HOPS, len(agents))
            if message["hop"] >= hop_cap:
                self.db.execute("UPDATE tasks SET status='hop_limit',finished_at=? WHERE id=?", (now(), task["id"]))
                self.db.execute("UPDATE messages SET status='cancelled',finished_at=? WHERE task_id=? AND status='queued'", (now(), task["id"]))
                return
            mid = uuid.uuid4().hex
            self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index) VALUES(?,?,?,?,?,?,?,?)",
                            (mid, task["id"], message["to_agent"], next_name, request, "queued", message["hop"] + 1, message["step_index"] + 1))
        else:
            pending = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND status IN ('queued','running')", (task["id"],)).fetchone()[0]
            if pending:
                running = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND status='running'", (task["id"],)).fetchone()[0]
                self.db.execute("UPDATE tasks SET status=? WHERE id=?", ("running" if running else "queued", task["id"]))
            else:
                self.db.execute("UPDATE tasks SET status='done',finished_at=? WHERE id=?", (now(), task["id"]))

    def _export_thread(self, task_id: str):
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        order = "event_at,rowid" if task["mode"] == "discuss" else "rowid"
        msgs = self.db.execute(f"SELECT * FROM messages WHERE task_id=? ORDER BY {order}", (task_id,)).fetchall()
        lines = [f"# {task['title']}", "", f"Task: {task_id}", f"Status: {task['status']}", f"Goal: {task['goal']}", ""]
        if task["project_dir"]: lines[-1:-1] = [f"Project dir (dev mode): {task['project_dir']}"]
        for m in msgs:
            if task["mode"] == "discuss":
                lines += [f"## 第 {m['round']} 轮 · {m['speaker']} · {m['status']}", "", m["output"] or "无输出", "",
                          "Attachments: " + (", ".join(json.loads(m["attachments"])) or "—"), "",
                          f"Visible transcript hash: {m['visible_transcript_hash'] or '—'}", "",
                          "Error tail:", m["stderr_tail"] or "", ""]
                continue
            lines += [f"## {m['from_agent']} → {m['to_agent']} · hop {m['hop']}" + (f" · {m['kind']}" + (f" #{m['sub_index'] + 1}" if m['sub_index'] >= 0 else "") if m['kind'] else "") + f" · {m['status']}", "",
                      "Request:", m["prompt"], "", "Response:", m["output"] or "", "",
                      "Error tail:", m["stderr_tail"] or "", ""]
        path = self.root / "runs" / task_id / "thread.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        tmp.replace(path)

    def _process_inbox(self):
        for path in sorted((self.root / "inbox").glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("type") == "task":
                    self.create_task(data["title"], data["goal"], data["agents"], data.get("mode", "pipeline"), data.get("initiator", "inbox"), project_dir=data.get("project_dir"))
                elif data.get("type") == "message":
                    self.add_message(data["task_id"], data["to"], data["content"], data.get("from", "inbox"))
                else: raise ValueError("Unknown inbox type")
                path.replace(self.root / "inbox" / "processed" / (uuid.uuid4().hex + "-" + path.name))
            except Exception as exc:
                if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
                    # A writer may still be mid-write (non-atomic write_text): give a fresh
                    # file a short grace period and retry on the next tick instead of rejecting.
                    try:
                        if time.time() - path.stat().st_mtime < INBOX_PARTIAL_GRACE_SECONDS:
                            continue
                    except OSError:
                        continue
                logging.warning("Rejected inbox file %s: %s", path.name, type(exc).__name__)
                path.replace(self.root / "inbox" / "rejected" / (uuid.uuid4().hex + "-" + path.name))

    def cancel(self, task_id: str):
        with self.lock:
            task = self.db.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task: raise ValueError("No task")
            if task["status"] in ("done", "failed", "cancelled", "hop_limit"): return
            rows = self.db.execute("SELECT pid FROM messages WHERE task_id=? AND status='running'", (task_id,)).fetchall()
            for row in rows:
                if row["pid"]:
                    _terminate_pid_tree(row["pid"])
            self.db.execute("UPDATE messages SET status='cancelled',finished_at=? WHERE task_id=? AND status='queued'", (now(), task_id))
            self.db.execute("UPDATE tasks SET status='cancelled',finished_at=? WHERE id=?", (now(), task_id))
            self._export_thread(task_id)

    def retry(self, mid: str):
        with self.lock:
            m = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if not m or m["status"] not in ("failed", "timeout", "needs_login"): raise ValueError("Message not retryable")
            task = self.db.execute("SELECT mode FROM tasks WHERE id=?", (m["task_id"],)).fetchone()
            if task and task["mode"] == "discuss": raise ValueError("Discussion failures are skipped")
            a = self.db.execute("SELECT status FROM agents WHERE name=?", (m["to_agent"],)).fetchone()
            if not a or a["status"] != "available": raise ValueError("Agent unavailable; complete manual sign-in, then recheck")
            # A manual retry is the user's decision: give the step a fresh set of automatic attempts.
            self.db.execute("UPDATE messages SET status='queued',attempts=0,available_at=?,pid=NULL WHERE id=?", (time.time(), mid))
            self.db.execute("UPDATE tasks SET status='queued',finished_at=NULL,pending_mid=NULL,pending_kind=NULL WHERE id=?", (m["task_id"],))

    def snapshot(self, task_id: str | None = None, viewer_role: str = "local"):
        with self.lock:
            agents = [dict(x) for x in self.db.execute("SELECT * FROM agents ORDER BY name")]
            agents = [a for a in agents if a["name"] in self.adapters]
            stat_rows = {
                r["to_agent"]: dict(r)
                for r in self.db.execute(
                    "SELECT to_agent, count(*) AS calls, sum(CASE WHEN status='done' THEN 1 ELSE 0 END) AS ok, "
                    "avg(duration) AS avg_s FROM messages WHERE to_agent!='' AND status IN ('done','failed','timeout','needs_login') GROUP BY to_agent"
                )
            }
            tok_totals: dict[str, int] = {}
            for r in self.db.execute("SELECT to_agent, usage_json FROM messages WHERE usage_json!='' AND to_agent!=''"):
                try:
                    u = json.loads(r["usage_json"])
                    tok_totals[r["to_agent"]] = tok_totals.get(r["to_agent"], 0) + int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
                except ValueError:
                    pass
            def_models = self.settings.get("default_models") or {}
            saved_models = self.settings.get("saved_models") or {}
            for a in agents:
                if a["name"] in self.active and a["status"] == "available": a["status"] = "busy"
                spec = self.custom.get(a["name"])
                a["label"] = spec["label"] if spec else {"gemini": "Antigravity"}.get(a["name"], a["name"])
                a["custom"] = bool(spec)
                a["vision"] = self._vision(a["name"])
                a["persona"] = self._persona_of(a["name"])
                if spec: a["kind"] = spec["type"]
                m_info = adapters_mod.discover_agent_models(
                    a["name"], self.adapters.get(a["name"]), spec, saved_ids=saved_models.get(a["name"]) or (), live_refresh=False
                )
                a["models"] = m_info["models"]
                a["native_default"] = m_info["native_default"]
                a["default_model"] = str(def_models.get(a["name"]) or "")
                sr = stat_rows.get(a["name"]) or {}
                calls = int(sr.get("calls") or 0)
                ok_cnt = int(sr.get("ok") or 0)
                a["stats"] = {
                    "calls": calls,
                    "pass_rate": round(ok_cnt * 100 / calls) if calls else None,
                    "avg_s": round(float(sr["avg_s"]), 1) if sr.get("avg_s") is not None else None,
                    "tokens": tok_totals.get(a["name"], 0),
                }
            active_tasks = [dict(x) for x in self.db.execute("SELECT * FROM tasks WHERE archived=0 ORDER BY created_at DESC LIMIT 120")]
            archived_tasks = [dict(x) for x in self.db.execute("SELECT * FROM tasks WHERE archived=1 ORDER BY created_at DESC LIMIT 80")]
            tasks = active_tasks + archived_tasks
            task_row = self.db.execute("SELECT mode FROM tasks WHERE id=?", (task_id,)).fetchone() if task_id else None
            order = "CASE WHEN event_at IS NULL THEN 1 ELSE 0 END,event_at,rowid" if task_row and task_row["mode"] == "discuss" else "rowid"
            messages = [dict(x) for x in self.db.execute(f"SELECT * FROM messages WHERE task_id=? ORDER BY {order}", (task_id,))] if task_id else []
            out_cap = 200000 if task_id else 16000
            for m in messages:
                if m["output"] and len(m["output"]) > out_cap:
                    head_n = int(out_cap * 0.8)
                    tail_n = out_cap - head_n
                    omitted = len(m["output"]) - out_cap
                    m["output"] = (
                        m["output"][:head_n]
                        + f"\n\n[...中间省略 {omitted:,} 字；完整全文可点右上角「导出报告」查看...]\n\n"
                        + m["output"][-tail_n:]
                    )
            if task_id:
                labels = {}
                folder = self.root / "runs" / task_id / "attachments"
                for m in messages:
                    for n in json.loads(m.get("attachments") or "[]"): labels[n] = self.display_name(folder / n)
                for t in tasks:
                    if t["id"] == task_id:
                        for n in json.loads(t.get("files") or "[]"): labels[n] = self.display_name(folder / n)
                        t_row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                        if t_row and t_row["project_dir"]:
                            t["verify_gate"] = self._task_verify_gate_info(t_row)
                            if t_row["mode"] == "arena":
                                am = self._arena_of(t_row)
                                t["arena_gates"] = {c: self._task_verify_gate_info(t_row, c) for c in (am.get("contenders") or [])}
                                t["arena_exec_ok"] = {c: self._arena_contender_exec_done(task_id, c, (am.get("slots") or {}).get(c))[0] for c in (am.get("contenders") or [])}
                file_labels = labels
            else: file_labels = {}
            heartbeat = self.db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()[0]
            queue = self.db.execute("SELECT count(*) FROM messages WHERE status='queued'").fetchone()[0]
            live = [v for v in self._live.values() if not task_id or v.get("task_id") == task_id]
            res = {"agents": agents, "tasks": tasks, "messages": messages, "heartbeat": heartbeat, "queue": queue, "file_labels": file_labels,
                   "live": live, "schedules": self.list_schedules(), "personas": dict(self.settings.get("personas") or {}),
                   "limits": {"max_discuss_agents": self._max_discuss_agents(), "max_task_agents": self._max_task_agents(), "max_rework": self._max_rework()},
                   "remote_active": self._remote_server is not None,
                   "viewer_role": "remote" if viewer_role == "remote" else "local",
                   "owner_name": self.settings.get("owner_name") or settings_mod.DEFAULTS["owner_name"]}
            if viewer_role != "remote":
                res["instance_meta"] = {
                    "service": "agent-team-hub",
                    "instance_id": self._instance_id,
                    "pid": os.getpid(),
                    "data_dir": str(self.root),
                }
            return res

    def close(self):
        self.stop_event.set()
        srv = self._remote_server
        self._remote_server = None
        self._remote_port_bound = 0
        self._remote_host_bound = ""
        self._remote_mode_bound = ""
        if srv is not None:
            srv.RequestHandlerClass.remote_bearer_hash = None
            srv.RequestHandlerClass.remote_token = None
        self._wake_sse_waiters()
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        if self.thread: self.thread.join(timeout=3)
        with self.lock:
            for row in self.db.execute("SELECT pid FROM messages WHERE status='running' AND pid IS NOT NULL"):
                _terminate_pid_tree(row["pid"])
        deadline = time.monotonic() + 15
        while self.active and time.monotonic() < deadline: time.sleep(.05)
        with self.lock: self.db.close()


PAIR_TTL_SEC = 300
PAIR_MAX_ATTEMPTS = 5
PAIR_RATE_WINDOW_SEC = 10.0
PAIR_RATE_BURST = 6
PAIR_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
SESSION_COOKIE_NAME = "ath_session"
SESSION_MAX_AGE = 7 * 24 * 3600
SESSION_IDLE_MAX = 72 * 3600
MAX_REMOTE_SESSIONS = 16
_RE_REM_ATTACHMENT = re.compile(r"^/api/attachments/[0-9a-f]{32}/[^/]+$")
_RE_REM_TASK_READ = re.compile(r"^/api/tasks/[0-9a-f]{32}(?:/(?:git|files|file|export))?$")
_RE_REM_TASK_SITE = re.compile(r"^/api/tasks/[0-9a-f]{32}/site/.+$")
_RE_REM_TASK_CTRL = re.compile(r"^/api/tasks/[0-9a-f]{32}/(?:cancel|end|archive)$")
_RE_REM_MSG_PIN = re.compile(r"^/api/messages/[0-9a-f]{32}/pin$")
REMOTE_DENY_MSG = (
    "远程伴侣处于方案 1 最小权限模式：仅开放实时监看、只读审阅导出、取消/结束、归档/置顶与登出；"
    "可能触发本机工具、命令或 Git 写入的操作请回本机 127.0.0.1 执行"
)
PAIRING_PAGE_CSP = (
    "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
)
_LOG_QUERY_RE = re.compile(r"\?[^\s\"'<>]*")
_LOG_ENC_QUERY_RE = re.compile(r"(?i)%3f[^\s\"'<>]*")


def sanitize_log_line(text: str) -> str:
    s = _LOG_ENC_QUERY_RE.sub("%3F[REDACTED]", str(text or ""))
    return _LOG_QUERY_RE.sub("?[REDACTED]", s)


def render_remote_pairing_html() -> bytes:
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Agent Team Hub · 远程伴侣配对 / Remote Pairing</title>
<style>
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#F4F6FA;color:#15171C;font:14px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:18px;box-sizing:border-box}
  .card{width:100%;max-width:420px;background:#fff;border-radius:18px;padding:24px;box-shadow:0 12px 32px rgba(21,23,28,.08)}
  .top{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px}
  h1{font-size:18px;margin:0}
  p{margin:6px 0;color:#525B6C;font-size:13px}
  .warn{background:#FFF8E6;color:#7A4F01;border-radius:12px;padding:10px 12px;font-size:12px;margin:12px 0}
  input{width:100%;box-sizing:border-box;height:44px;border:1px solid #D5DCE6;border-radius:12px;padding:0 14px;font:600 18px/1 monospace;letter-spacing:2px;text-transform:uppercase;text-align:center;margin:8px 0}
  button{width:100%;height:42px;border:0;border-radius:12px;font:600 14px/1 inherit;cursor:pointer;margin-top:8px}
  .pri{background:#1E55D6;color:#fff}
  .sec{background:#EEF2F8;color:#273043}
  .lang{width:auto;height:28px;padding:0 10px;margin:0;font-size:12px;background:#EEF2F8;color:#273043}
  #msg{min-height:20px;color:#A82E2E;font-weight:500;margin-top:8px}
</style>
</head>
<body>
<main class="card">
  <div class="top"><h1 id="tTitle">📱 远程伴侣安全配对</h1><button id="langBtn" class="lang" type="button">EN</button></div>
  <p id="tDesc">一次性配对凭证不会在打开页面时自动消耗；点击下方按钮或输入本机弹窗显示的 8 位配对码完成绑定。</p>
  <div id="tWarn" class="warn">提示：优先使用 Tailscale (100.x) 加密直连。若通过局域网明文 HTTP 连接，请确保处于受信任家庭/私有网络；iOS「添加到主屏幕」图标与 Safari Cookie 相互独立，在主屏幕首次打开时直接输入本机配对码即可绑定。</div>
  <div id="qrBox" hidden>
    <button id="pairTicketBtn" class="pri" type="button">✓ 确认配对此设备</button>
    <button id="toggleCodeBtn" class="sec" type="button">改用 8 位配对码手动输入</button>
  </div>
  <div id="codeBox">
    <input id="codeInput" maxlength="9" autocomplete="one-time-code" placeholder="XXXX-XXXX" aria-label="Pairing Code">
    <button id="pairCodeBtn" class="pri" type="button">配对并进入只读伴侣</button>
  </div>
  <p id="msg" role="alert"></p>
</main>
<script>
(() => {
  const qs = new URLSearchParams(location.search);
  const qrTicket = (qs.get('pair') || '').trim();
  if (location.search) history.replaceState(null, '', '/');
  let lang = localStorage.getItem('hub.lang') || 'zh';
  const T = {
    zh: {
      title: '📱 远程伴侣安全配对',
      desc: '一次性配对凭证不会在打开页面时自动消耗；点击下方按钮或输入本机弹窗显示的 8 位配对码完成绑定。',
      warn: '提示：优先使用 Tailscale (100.x) 加密直连。若通过局域网明文 HTTP 连接，请确保处于受信任家庭/私有网络；iOS「添加到主屏幕」与 Safari 会话独立，在主屏幕打开后输入本机新刷新的 8 位配对码即可绑定。',
      confirm: '✓ 确认配对此设备',
      useCode: '改用 8 位配对码手动输入',
      submitCode: '配对并进入远程伴侣',
      empty: '请输入 8 位配对码',
      busy: '正在验证配对凭证…',
      langBtn: 'EN'
    },
    en: {
      title: '📱 Remote Companion Pairing',
      desc: 'One-time credentials are not consumed on page load. Tap Confirm below or enter the 8-character code shown on your computer.',
      warn: 'Note: Tailscale (100.x) encrypts traffic with WireGuard. Plain LAN HTTP is unencrypted — use only on trusted private Wi-Fi. iOS Home Screen Web Clips use a separate cookie store from Safari; open from Home Screen and enter a fresh 8-char code to pair.',
      confirm: '✓ Pair This Device',
      useCode: 'Enter 8-Character Code Instead',
      submitCode: 'Pair & Open Companion',
      empty: 'Please enter the 8-character code',
      busy: 'Verifying pairing credential…',
      langBtn: '中文'
    }
  };
  const $ = id => document.getElementById(id);
  function syncLang() {
    const d = T[lang] || T.zh;
    document.documentElement.lang = lang === 'en' ? 'en' : 'zh-CN';
    $('tTitle').textContent = d.title;
    $('tDesc').textContent = d.desc;
    $('tWarn').textContent = d.warn;
    $('pairTicketBtn').textContent = d.confirm;
    $('toggleCodeBtn').textContent = d.useCode;
    $('pairCodeBtn').textContent = d.submitCode;
    $('langBtn').textContent = d.langBtn;
  }
  if (qrTicket) {
    $('qrBox').hidden = false;
    $('codeBox').hidden = true;
  }
  $('toggleCodeBtn').onclick = () => { $('codeBox').hidden = !$('codeBox').hidden; if (!$('codeBox').hidden) $('codeInput').focus(); };
  $('langBtn').onclick = () => { lang = lang === 'zh' ? 'en' : 'zh'; localStorage.setItem('hub.lang', lang); syncLang(); };
  async function redeem(payload) {
    const d = T[lang] || T.zh;
    $('msg').textContent = d.busy;
    $('pairTicketBtn').disabled = $('pairCodeBtn').disabled = true;
    try {
      const r = await fetch('/api/remote/pair', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-ATH-Requested-With': 'web'},
        body: JSON.stringify(payload)
      });
      const x = await r.json().catch(() => ({}));
      if (!r.ok) throw Error(x.error || ('HTTP ' + r.status));
      location.replace('/');
    } catch (e) {
      $('msg').textContent = e.message;
      $('pairTicketBtn').disabled = $('pairCodeBtn').disabled = false;
    }
  }
  $('pairTicketBtn').onclick = () => redeem({ticket: qrTicket});
  $('pairCodeBtn').onclick = () => {
    const v = $('codeInput').value.trim();
    if (!v) { $('msg').textContent = (T[lang] || T.zh).empty; $('codeInput').focus(); return; }
    redeem({code: v});
  };
  $('codeInput').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); $('pairCodeBtn').click(); } });
  syncLang();
})();
</script>
</body>
</html>""".encode("utf-8")


DELIVERABLE_HTML_CSP = (
    "sandbox allow-scripts; connect-src 'none'; form-action 'none'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'self'"
)
DELIVERABLE_STATIC_CSP = (
    "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "script-src 'none'; connect-src 'none'; form-action 'none'; frame-ancestors 'self'"
)


class Handler(BaseHTTPRequestHandler):
    hub: Hub
    remote_token: str | None = None
    remote_bearer_hash: str | None = None
    _remote_listener: bool = False

    def _send(self, code, data, content_type="application/json", extra_headers: dict | None = None):
        body = json.dumps(data, ensure_ascii=False).encode() if content_type == "application/json" else data
        self.send_response(code)
        self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _is_local(self) -> bool:
        if self._remote_listener:
            return False
        host = self.headers.get("Host", "")
        port = self.server.server_port
        return self.client_address[0] in ("127.0.0.1", "::1") and host in (f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost")

    def _active_bearer_hash(self) -> str | None:
        bh = None
        if self._remote_listener:
            if self.hub._remote_server is not self.server:
                return None
            bh = self.hub._remote_bearer_hash or self.remote_bearer_hash
            if not bh and self.remote_token:
                bh = hashlib.sha256(self.remote_token.encode("utf-8")).hexdigest()
        else:
            if self.remote_bearer_hash:
                bh = self.remote_bearer_hash
            elif self.remote_token:
                bh = hashlib.sha256(self.remote_token.encode("utf-8")).hexdigest()
        if bh and self.hub._is_bearer_revoked(bh):
            return None
        return bh

    def _remote_listener_active(self) -> bool:
        if self._remote_listener:
            return self.hub._remote_server is self.server
        return bool(self._active_bearer_hash())

    @staticmethod
    def _remote_route_allowed(method: str, path: str) -> bool:
        if method == "GET":
            if path in ("/", "/api/events", "/api/state", "/api/search", "/api/schedules"):
                return True
            return bool(
                _RE_REM_ATTACHMENT.fullmatch(path)
                or _RE_REM_TASK_READ.fullmatch(path)
                or _RE_REM_TASK_SITE.match(path)
            )
        if method == "POST":
            if path in ("/api/remote/pair", "/api/remote/logout"):
                return True
            return bool(_RE_REM_TASK_CTRL.fullmatch(path) or _RE_REM_MSG_PIN.fullmatch(path))
        return False

    def _extract_session_cookie(self) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
            if SESSION_COOKIE_NAME in jar:
                return jar[SESSION_COOKIE_NAME].value
        except Exception:
            pass
        return ""

    def _remote_auth_kind(self, touch: bool = True) -> tuple[str, str]:
        """Return (kind, digest): kind in ('cookie', 'bearer', ''). Never accepts legacy ath_token or URL params."""
        auth = self.headers.get("Authorization", "")
        bh = self._active_bearer_hash()
        if bh and auth.startswith("Bearer "):
            cand = auth[7:].strip()
            if cand:
                ch = hashlib.sha256(cand.encode("utf-8")).hexdigest()
                if hmac.compare_digest(ch, bh):
                    return "bearer", bh
        raw_sess = self._extract_session_cookie()
        if raw_sess:
            sh = self.hub._valid_remote_session(raw_sess, touch=touch)
            if sh:
                return "cookie", sh
        return "", ""

    def _token_ok(self) -> bool:
        kind, _ = self._remote_auth_kind(touch=True)
        return bool(kind)

    def _query_has_forbidden_auth(self, parsed) -> str | None:
        if not parsed.query:
            return None
        qs = parse_qs(parsed.query, keep_blank_values=True)
        if "token" in qs:
            return "URL ?token= 鉴权已停用，请重新扫码配对 / Legacy ?token= URLs are disabled"
        if "pair" in qs and not (self.command == "GET" and parsed.path == "/"):
            return "配对参数禁止用于业务接口 / ?pair= is not valid on API routes"
        return None

    def _host_ok(self):
        if self._is_local():
            return True
        if not self._remote_listener_active():
            return False
        return self._token_ok()

    def _origin_ok(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs != "same-origin":
            return False
        origin = self.headers.get("Origin")
        if origin is not None and (not origin.strip() or origin.strip().lower() == "null"):
            return False
        if not origin:
            return self._is_local()
        if self._is_local() and origin in (f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"):
            return True
        if not self._is_local() and self._remote_listener_active():
            host = self.headers.get("Host", "")
            parsed_o = urlparse(origin)
            return parsed_o.scheme in ("http", "https") and bool(host) and parsed_o.netloc == host
        return False

    def _validate_remote_write(self, auth_kind: str, path: str) -> str | None:
        """Distinct CSRF & request-header rules for Remote Cookie vs Bearer script writes."""
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs != "same-origin":
            return "Cross-site fetch rejected"
        origin = self.headers.get("Origin")
        host = self.headers.get("Host") or ""
        if auth_kind == "cookie":
            if not origin or origin.strip().lower() == "null":
                return "Cookie write requests require same-origin Origin header"
            parsed_o = urlparse(origin)
            if parsed_o.scheme not in ("http", "https") or not host or parsed_o.netloc != host:
                return "Cookie write Origin mismatch"
            if self.headers.get("X-ATH-Requested-With") != "web":
                return "Cookie write requests require X-ATH-Requested-With: web"
            return None
        if auth_kind == "bearer":
            if path == "/api/remote/logout":
                return "Bearer script tokens do not hold a browser session to log out"
            if origin is not None:
                if not origin.strip() or origin.strip().lower() == "null":
                    return "Invalid Origin on Bearer request"
                parsed_o = urlparse(origin)
                if parsed_o.scheme not in ("http", "https") or not host or parsed_o.netloc != host:
                    return "Bearer request Origin mismatch"
            return None
        return "Unauthorized remote write"

    def _serve_sse(self):
        is_local_sse = self._is_local()
        auth_kind, auth_digest = ("", "") if is_local_sse else self._remote_auth_kind(touch=False)

        def sse_still_valid() -> bool:
            if self.hub.stop_event.is_set():
                return False
            if is_local_sse:
                return True
            if not self._remote_listener_active():
                return False
            if auth_kind == "cookie":
                return self.hub._has_session_hash(auth_digest)
            if auth_kind == "bearer":
                cur_bh = self._active_bearer_hash()
                return bool(cur_bh and auth_digest and hmac.compare_digest(cur_bh, auth_digest))
            return False

        if not sse_still_valid():
            return self._send(403, {"error": "Session expired or revoked"})

        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        with self.hub._event_cond:
            cursor = self.hub._event_seq
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while sse_still_valid():
                batch = []
                with self.hub._event_cond:
                    wake_gen = self.hub._sse_wake_gen
                if not sse_still_valid():
                    break
                with self.hub._event_cond:
                    if self.hub._sse_wake_gen != wake_gen:
                        continue
                    if not self.hub._event_buf or self.hub._event_buf[-1][0] <= cursor:
                        self.hub._event_cond.wait(timeout=15.0)
                    if self.hub._sse_wake_gen != wake_gen:
                        continue
                    batch = [(seq, kind, payload) for seq, kind, payload in self.hub._event_buf if seq > cursor]
                    if batch:
                        cursor = batch[-1][0]
                if not sse_still_valid():
                    break
                if not batch:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                for seq, kind, payload in batch:
                    if not sse_still_valid():
                        return
                    msg = f"id: {seq}\nevent: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_GET(self):
        parsed = urlparse(self.path)
        if not self._is_local():
            q_err = self._query_has_forbidden_auth(parsed)
            if q_err:
                return self._send(403, {"error": q_err})
            if parsed.path == "/" and self._remote_listener_active() and not self._token_ok():
                return self._send(
                    200,
                    render_remote_pairing_html(),
                    "text/html",
                    extra_headers={"Content-Security-Policy": PAIRING_PAGE_CSP},
                )
        if not self._host_ok(): return self._send(403, {"error": "Local host only"})
        if not self._is_local() and not self._remote_route_allowed("GET", parsed.path):
            return self._send(403, {"error": REMOTE_DENY_MSG})
        if parsed.path == "/":
            return self._send(200, (self.hub.resource_root / "static" / "index.html").read_bytes(), "text/html")
        if parsed.path == "/api/events":
            return self._serve_sse()
        if parsed.path == "/api/state":
            return self._send(200, self.hub.snapshot(viewer_role="local" if self._is_local() else "remote"))
        if parsed.path.startswith("/api/attachments/"):
            parts = parsed.path.split("/")
            if len(parts) != 5: return self._send(404, {"error": "Not found"})
            try:
                path = self.hub.attachment_paths(parts[3], [parts[4]])[0]
                if not self.hub.db.execute("SELECT 1 FROM tasks WHERE id=?", (parts[3],)).fetchone():
                    raise ValueError("No task")
                ext = path.suffix[1:].lower()
                if ext in IMAGE_EXTS:
                    return self._send(
                        200,
                        path.read_bytes(),
                        IMAGE_TYPES["jpeg" if ext == "jpg" else ext],
                        extra_headers={"Content-Security-Policy": DELIVERABLE_STATIC_CSP},
                    )
                body = path.read_bytes()
                att_mime = FILE_TYPES.get(ext, "application/octet-stream")
                return self._send(
                    200,
                    body,
                    att_mime,
                    extra_headers={
                        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(self.hub.display_name(path)),
                        "Content-Security-Policy": DELIVERABLE_STATIC_CSP,
                    },
                )
            except ValueError: return self._send(404, {"error": "Attachment not found"})
        if parsed.path == "/api/settings":
            return self._send(200, self.hub.settings_view())
        if parsed.path == "/api/remote":
            if not self._is_local():
                return self._send(403, {"error": "远程配对二维码与令牌仅限本机 127.0.0.1 查看"})
            qs_rem = parse_qs(parsed.query)
            target = qs_rem.get("target", [""])[0] or qs_rem.get("url", [""])[0]
            return self._send(200, self.hub.remote_status(target))
        if parsed.path == "/api/dirs":
            try: return self._send(200, self.hub.list_dirs(parse_qs(parsed.query).get("path", [""])[0]))
            except ValueError as exc: return self._send(400, {"error": str(exc)[:200]})
        if parsed.path == "/api/worktree-files":
            try: return self._send(200, self.hub.list_worktree_candidates(parse_qs(parsed.query).get("project_dir", [""])[0]))
            except ValueError as exc: return self._send(400, {"error": str(exc)[:200]})
        if parsed.path == "/api/memory":
            try: return self._send(200, self.hub.get_project_memory(parse_qs(parsed.query).get("project_dir", [""])[0]))
            except ValueError as exc: return self._send(400, {"error": str(exc)[:200]})
        if parsed.path == "/api/schedules":
            return self._send(200, {"schedules": self.hub.list_schedules()})
        if parsed.path == "/api/search":
            return self._send(200, self.hub.search_tasks(parse_qs(parsed.query).get("q", [""])[0]))
        if parsed.path.startswith("/api/tasks/") and "/site/" in parsed.path:
            prefix, rel_raw = parsed.path.split("/site/", 1)
            tid = prefix.split("/")[3]
            qs = parse_qs(parsed.query)
            ag = qs.get("agent", [""])[0]
            inspect = qs.get("inspect", [""])[0] == "1"
            try:
                fp = self.hub.task_file_raw(tid, unquote(rel_raw), ag)
                ext = fp.suffix.lower().lstrip(".")
                site_mimes = {
                    "html": "text/html", "htm": "text/html", "css": "text/css",
                    "js": "application/javascript", "mjs": "application/javascript",
                    "json": "application/json", "svg": "image/svg+xml",
                }
                mime = site_mimes.get(ext) or IMAGE_TYPES.get("jpeg" if ext == "jpg" else ext) or FILE_TYPES.get(ext, "application/octet-stream")
                headers = {
                    "Content-Security-Policy": DELIVERABLE_STATIC_CSP if ext == "svg" else DELIVERABLE_HTML_CSP,
                }
                if ext in ("html", "htm"):
                    text = fp.read_text(encoding="utf-8", errors="replace")
                    if inspect:
                        text = extras.inject_design_inspector(text)
                    return self._send(200, text.encode("utf-8"), "text/html", extra_headers=headers)
                return self._send(200, fp.read_bytes(), mime, extra_headers=headers)
            except ValueError as exc:
                return self._send(400, {"error": str(exc)[:200]})
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/files"):
            tid = parsed.path.split("/")[3]
            ag = parse_qs(parsed.query).get("agent", [""])[0]
            try: return self._send(200, self.hub.task_files(tid, ag))
            except ValueError as exc: return self._send(400, {"error": str(exc)[:200]})
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/file"):
            tid = parsed.path.split("/")[3]
            qs = parse_qs(parsed.query)
            rel_p = qs.get("path", [""])[0]
            ag = qs.get("agent", [""])[0]
            is_raw = qs.get("raw", [""])[0] == "1"
            is_dl = qs.get("download", [""])[0] == "1"
            try:
                if is_dl:
                    fp = self.hub.task_file_raw(tid, rel_p, ag)
                    extra = {
                        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(fp.name),
                        "Content-Security-Policy": DELIVERABLE_STATIC_CSP,
                    }
                    return self._send(200, fp.read_bytes(), "application/octet-stream", extra_headers=extra)
                if is_raw:
                    fp = self.hub.task_file_raw(tid, rel_p, ag)
                    ext = fp.suffix.lower().lstrip(".")
                    if ext in IMAGE_EXTS or ext == "jpeg":
                        mime = IMAGE_TYPES["jpeg" if ext in ("jpg", "jpeg") else ext]
                        extra = {"Content-Security-Policy": DELIVERABLE_STATIC_CSP}
                    elif ext == "svg":
                        mime = "image/svg+xml"
                        extra = {"Content-Security-Policy": DELIVERABLE_STATIC_CSP}
                    else:
                        mime = "application/octet-stream"
                        extra = {
                            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(fp.name),
                            "Content-Security-Policy": DELIVERABLE_STATIC_CSP,
                        }
                    return self._send(200, fp.read_bytes(), mime, extra_headers=extra)
                return self._send(200, self.hub.task_file_preview(tid, rel_p, ag))
            except ValueError as exc:
                return self._send(400, {"error": str(exc)[:200]})
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/export"):
            tid = parsed.path.split("/")[3]
            try:
                fname, body = self.hub.export_markdown(tid)
                return self._send(
                    200,
                    body,
                    "text/markdown",
                    extra_headers={
                        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(fname),
                        "Content-Security-Policy": DELIVERABLE_STATIC_CSP,
                    },
                )
            except ValueError as exc:
                return self._send(404, {"error": str(exc)[:200]})
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/git"):
            tid = parsed.path.split("/")[3]
            ag = parse_qs(parsed.query).get("agent", [""])[0]
            try:
                gdata = self.hub.task_git(tid, ag)
                if not self._is_local() and isinstance(gdata, dict):
                    gdata = {
                        **gdata,
                        "can_merge": False,
                        "can_force_merge": False,
                        "can_pr": False,
                        "can_rollback": False,
                        "can_reverify": False,
                        "remote_readonly": True,
                    }
                return self._send(200, gdata)
            except ValueError as exc:
                return self._send(400, {"error": str(exc)[:200]})
        if parsed.path.startswith("/api/tasks/"):
            return self._send(
                200,
                self.hub.snapshot(
                    parsed.path.rsplit("/", 1)[-1],
                    viewer_role="local" if self._is_local() else "remote",
                ),
            )
        self._send(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if not self._is_local():
            q_err = self._query_has_forbidden_auth(parsed)
            if q_err:
                return self._send(403, {"error": q_err})
            if parsed.path == "/api/remote/pair" and self._remote_listener_active():
                origin = self.headers.get("Origin") or ""
                host = self.headers.get("Host") or ""
                sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                parsed_o = urlparse(origin) if origin else None
                if (
                    not origin
                    or origin.strip().lower() == "null"
                    or (sfs and sfs != "same-origin")
                    or not parsed_o
                    or parsed_o.scheme not in ("http", "https")
                    or parsed_o.netloc != host
                    or self.headers.get("X-ATH-Requested-With") != "web"
                ):
                    return self._send(403, {"error": "Invalid pairing request origin or headers"})
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    return self._send(415, {"error": "JSON only"})
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    if n < 2 or n > 4096:
                        raise ValueError("Invalid body size")
                    payload = json.loads(self.rfile.read(n))
                    if not isinstance(payload, dict):
                        raise ValueError("Invalid JSON payload")
                except (ValueError, TypeError, json.JSONDecodeError):
                    return self._send(400, {"error": "Invalid pairing payload"})
                status_c, resp_b, raw_sess = self.hub.redeem_pairing_credential(
                    str(payload.get("ticket") or ""),
                    str(payload.get("code") or ""),
                    self.client_address[0],
                    self.headers.get("User-Agent", ""),
                )
                extra = (
                    {"Set-Cookie": f"{SESSION_COOKIE_NAME}={raw_sess}; HttpOnly; Path=/; SameSite=Strict; Max-Age={SESSION_MAX_AGE}"}
                    if status_c == 200 and raw_sess
                    else None
                )
                return self._send(status_c, resp_b, extra_headers=extra)
        if self._is_local():
            if not self._origin_ok():
                return self._send(403, {"error": "Invalid origin"})
        else:
            if not self._remote_listener_active():
                return self._send(403, {"error": "Local host only"})
            auth_kind, _ = self._remote_auth_kind(touch=True)
            if not auth_kind:
                return self._send(403, {"error": "Local host only"})
            if not self._remote_route_allowed("POST", parsed.path):
                return self._send(403, {"error": REMOTE_DENY_MSG})
            csrf_err = self._validate_remote_write(auth_kind, parsed.path)
            if csrf_err:
                return self._send(403, {"error": csrf_err})
            if parsed.path == "/api/remote/logout":
                raw_sess = self._extract_session_cookie()
                self.hub.logout_remote_session(raw_sess)
                return self._send(
                    200,
                    {"ok": True},
                    extra_headers={"Set-Cookie": f"{SESSION_COOKIE_NAME}=; HttpOnly; Path=/; SameSite=Strict; Max-Age=0"},
                )
        if parsed.path == "/api/uploads":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n < 1 or n > MAX_UPLOAD: return self._send(413, {"error": "文件为空或超过 20 MB"})
                query = parse_qs(parsed.query)
                task_id, filename = query.get("task", [""])[0], query.get("name", [""])[0]
                declared = self.headers.get("Content-Type", "").split(";")[0].lower()
                name = self.hub.upload(task_id, self.rfile.read(n), declared if declared.startswith("image/") else "", filename)
                return self._send(200, {"id": name, "task": task_id})
            except (ValueError, OSError) as exc:
                logging.warning("Upload rejected (%s): %s", safe_filename(filename if 'filename' in locals() else "", "file")[:80], str(exc)[:200])
                return self._send(400, {"error": str(exc)[:200]})
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self._send(415, {"error": "JSON only"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n < 1 or n > 1024 * 1024: raise ValueError("Invalid body size")
            data = json.loads(self.rfile.read(n))
            path = urlparse(self.path).path
            if path == "/api/tasks":
                raw_agents = data.get("agents") if "agents" in data else ([] if data.get("mode") == "auto" else None)
                result = {"id": self.hub.create_task(data["title"], data["goal"], raw_agents, data["mode"], data.get("initiator", "web"), data.get("rounds", 2), data.get("task_id"), data.get("attachments"), data.get("confirm_steps") is True, data.get("project_dir"), data.get("leader"), data.get("source_chat"), data.get("use_worktree") is True, data.get("verify_cmd") or "", data.get("model_overrides"), data.get("inherit_files"))}
            elif path.startswith("/api/tasks/") and path.endswith("/git"):
                result = self.hub.task_git_action(path.split("/")[3], data)
            elif path.startswith("/api/tasks/") and path.endswith("/launch"):
                result = self.hub.launch_execution(path.split("/")[3], data)
            elif path.endswith("/reply"):
                result = {"id": self.hub.discuss_reply(path.split("/")[3], data["content"], data.get("attachments"), data.get("target_agent") or "")}
            elif path.startswith("/api/messages/") and path.endswith("/pin"):
                result = self.hub.toggle_pin(path.split("/")[3])
            elif path.startswith("/api/messages/") and path.endswith("/steer"):
                result = self.hub.steer_message(path.split("/")[3], data.get("content") or "", data.get("reset_files") is True)
            elif path == "/api/memory":
                result = self.hub.set_project_memory(data)
            elif path.startswith("/api/tasks/") and path.endswith("/distill_memory"):
                result = self.hub.distill_task_memory(path.split("/")[3])
            elif path.startswith("/api/tasks/") and path.endswith("/archive"):
                result = self.hub.archive_task(path.split("/")[3], data.get("archived") if "archived" in data else None)
            elif path == "/api/schedules":
                result = self.hub.create_schedule(data)
            elif path.startswith("/api/schedules/") and path.endswith("/toggle"):
                result = self.hub.toggle_schedule(path.split("/")[3], data.get("enabled") if "enabled" in data else None)
            elif path.startswith("/api/schedules/") and path.endswith("/run"):
                result = self.hub.run_schedule_now(path.split("/")[3])
            elif path.startswith("/api/schedules/") and path.endswith("/delete"):
                result = self.hub.delete_schedule(path.split("/")[3])
            elif path.endswith("/resume"):
                result = {"id": self.hub.resume_discussion(path.split("/")[3])}
            elif path.endswith("/step"):
                result = self.hub.step_action(
                    path.split("/")[3],
                    data.get("action", ""),
                    data.get("content") or data.get("note") or "",
                    data.get("agent") or data.get("target_agent") or "",
                )
            elif path.endswith("/brief"):
                result = self.hub.task_brief(path.split("/")[3])
            elif path.endswith("/continue"):
                result = {"id": self.hub.continue_discussion(path.split("/")[3])}
            elif path == "/api/github/import":
                result = self.hub.import_github(data)
            elif path == "/api/remote":
                if not self._is_local():
                    return self._send(403, {"error": "远程伴侣开关与令牌仅限本机 127.0.0.1 配置"})
                result = self.hub.configure_remote(data)
            elif path == "/api/settings":
                if not self._is_local():
                    return self._send(403, {"error": "系统安全设置仅限本机 127.0.0.1 修改"})
                result = self.hub.update_settings(data)
            elif path == "/api/settings/webhook/test":
                if not self._is_local():
                    return self._send(403, {"error": "仅限本机操作"})
                result = self.hub.test_webhook(data)
            elif path == "/api/agents/custom":
                if not self._is_local():
                    return self._send(403, {"error": "自定义 AI 与密钥仅限本机 127.0.0.1 修改"})
                result = self.hub.save_custom_agent(data)
            elif path == "/api/agents/models":
                if not self._is_local():
                    return self._send(403, {"error": "模型拉取探测仅限本机 127.0.0.1 操作"})
                result = self.hub.list_models(data)
            elif path.startswith("/api/agents/") and path.endswith("/discover_models"):
                result = self.hub.discover_agent_models(path.split("/")[3])
            elif path.startswith("/api/agents/custom/") and path.endswith("/delete"):
                if not self._is_local():
                    return self._send(403, {"error": "自定义 AI 与密钥仅限本机 127.0.0.1 修改"})
                result = self.hub.delete_custom_agent(path.split("/")[4])
            elif path.endswith("/say"):
                result = self.hub.say(path.split("/")[3], data.get("content", ""), data.get("attachments"))
            elif path.endswith("/rejoin"):
                self.hub.rejoin_agent(path.split("/")[3], data["agent"]); result = {"ok": True}
            elif path.endswith("/end"):
                self.hub.end_discussion(path.split("/")[3]); result = {"ok": True}
            elif path.endswith("/cancel"):
                self.hub.cancel(path.split("/")[3]); result = {"ok": True}
            elif path.endswith("/retry"):
                self.hub.retry(path.split("/")[3]); result = {"ok": True}
            elif path.endswith("/ping"):
                name = path.split("/")[3]
                adapter = self.hub.adapters.get(name)
                with self.hub.lock:
                    row = self.hub.db.execute("SELECT status FROM agents WHERE name=?", (name,)).fetchone()
                    if not adapter or not row:
                        raise ValueError("Unknown agent")
                    if name in self.hub.active:
                        raise ValueError("Agent is busy")
                    if row["status"] not in ("available", "unavailable", "needs_login"):
                        raise ValueError("Agent does not support manual ping")
                    self.hub.active.add(name)
                try:
                    result = adapter.run("Reply with exactly OK. Do not use tools.", self.hub.root / "runs" / "manual-pings" / name, timeout=30)
                finally:
                    with self.hub.lock: self.hub.active.discard(name)
                if result.status == "needs_login":
                    with self.hub.lock:
                        detail = "Check minimax.env" if name == "minimax" else "Sign in manually"
                        self.hub.db.execute("UPDATE agents SET status='needs_login',detail=?,checked_at=?,reason='auth' WHERE name=?", (detail, now(), name))
                elif result.status == "done":
                    with self.hub.lock:
                        self.hub.db.execute("UPDATE agents SET status='available',detail='Manual model ping passed',checked_at=?,reason='' WHERE name=?", (now(), name))
                elif result.disable_agent:
                    with self.hub.lock:
                        self.hub.db.execute("UPDATE agents SET status='unavailable',detail='Provider rejected this CLI',checked_at=?,reason='provider_rejected' WHERE name=?", (now(), name))
                result_detail = result.output[-160:] if result.status == "done" else result.stderr_tail[-160:]
                result = {"status": result.status, "detail": result_detail}
            elif path.endswith("/check"):
                name = path.split("/")[3]
                if name not in self.hub.adapters: raise ValueError("Unknown agent")
                status, detail = self.hub.adapters[name].auth_check()
                reason = "auth" if status == "needs_login" else ("probe_failed" if status == "unavailable" else "")
                with self.hub.lock:
                    old = self.hub.db.execute("SELECT status, reason FROM agents WHERE name=?", (name,)).fetchone()
                    if old and old["status"] == "unavailable" and (old["reason"] or "") == "provider_rejected" and status == "available":
                        status, detail, reason = "unavailable", "Use manual model ping to confirm provider access", "provider_rejected"
                    self.hub.db.execute("UPDATE agents SET status=?,detail=?,checked_at=?,reason=? WHERE name=?", (status, detail, now(), reason, name))
                result = {"status": status, "detail": detail}
            else: return self._send(404, {"error": "Not found"})
            self._send(200, result)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._send(400, {"error": str(exc)[:200]})

    def log_message(self, fmt, *args):
        if self.command == "GET" and urlparse(self.path).path in ("/api/state", "/api/events") and len(args) > 1 and args[1] == "200":
            return
        logging.info("HTTP %s %s", self.address_string(), sanitize_log_line(fmt % args))


def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--ready-file", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--instance-lock-fd", type=int, default=-1, help=argparse.SUPPRESS)
    parser.add_argument("--instance-lock-file", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--instance-info-file", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--remote", action="store_true", help="Enable isolated remote companion listener (Tailscale by default)")
    parser.add_argument("--remote-port", type=int, default=8788, help="Port for isolated remote companion listener (default: 8788)")
    parser.add_argument("--remote-bind", choices=("tailscale", "lan", "loopback"), default="tailscale", help="Interface mode for --remote (default: tailscale, fail-closed)")
    parser.add_argument("--remote-host", default="", help="Specific Tailscale or LAN IPv4 address to bind (0.0.0.0 is forbidden)")
    parser.add_argument("--remote-token", default="", help="Optional Bearer token (>=16 chars) for headless Scheme-1 read/cancel scripts")
    parser.add_argument("--fake-agents", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.host != "127.0.0.1":
        parser.error("Primary admin listener (--host) must remain 127.0.0.1; use --remote with --remote-bind/--remote-host for remote companion access")
    if args.remote_host in ("0.0.0.0", "::", "*"):
        parser.error("Wildcard 0.0.0.0 / :: binding is prohibited; specify a single Tailscale or LAN interface IP")
    bearer_hash = None
    if args.remote:
        if args.remote_port != 0 and (not (1024 <= args.remote_port <= 65535) or args.remote_port == args.port):
            parser.error("--remote-port must be in 1024..65535 and different from --port")
        raw_btok = args.remote_token.strip()
        if raw_btok:
            if len(raw_btok) < 16:
                parser.error("--remote-token must be at least 16 characters")
            bearer_hash = hashlib.sha256(raw_btok.encode("utf-8")).hexdigest()
            print("[Agent Team Hub] Warning: --remote-token on CLI argv may be visible in local process listings; Bearer shares the read-only/cancel companion boundary.", file=sys.stderr, flush=True)
    Handler.remote_token = None
    Handler.remote_bearer_hash = None
    if args.fake_agents and os.environ.get("HUB_TEST_MODE") != "1": parser.error("Fake agents require HUB_TEST_MODE=1")
    runtime_root = (args.root or default_runtime_root()).resolve()
    if getattr(sys, "frozen", False) and _is_inside_resource_root(runtime_root, resource_root()):
        parser.error("Refusing to write runtime data into read-only packaged resource directory or its subdirectory")
    log_dir = runtime_root / "logs"; log_dir.mkdir(parents=True, exist_ok=True)
    if getattr(sys, "frozen", False) and not _is_windows():
        os.chmod(runtime_root, 0o700)
        os.chmod(log_dir, 0o700)
    log_file = log_dir / "hub.log"
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3)],
                        format="%(asctime)s %(levelname)s %(message)s")
    if getattr(sys, "frozen", False) and not _is_windows() and log_file.exists():
        os.chmod(log_file, 0o600)
    adapters = None
    if args.fake_agents:
        fake_cmd = settings_mod.worker_command("fake-agent")
        adapters = {name: Adapter(name, fake_cmd, timeout=3) for name in ("fake_a", "fake_b")}
    hub = None
    held_lock_fd: int | None = args.instance_lock_fd if args.instance_lock_fd >= 0 else None
    try:
        if held_lock_fd is None and args.instance_lock_file is not None:
            lock_path = Path(args.instance_lock_file)
            deadline = time.monotonic() + INSTANCE_LOCK_ACQUIRE_TIMEOUT
            while True:
                held_lock_fd = _acquire_os_file_lock(lock_path)
                if held_lock_fd is not None or time.monotonic() >= deadline:
                    break
                time.sleep(min(INSTANCE_LOCK_ACQUIRE_INTERVAL, max(0.0, deadline - time.monotonic())))
            if held_lock_fd is None:
                parser.error(f"Another Agent Team Hub server already holds lock {args.instance_lock_file}")
        hub = Hub(runtime_root, adapters=adapters)
        Handler.hub = hub
        if args.remote:
            if bearer_hash and hub._is_bearer_revoked(bearer_hash):
                if hub._bearer_revocation_fail_closed:
                    print(
                        f"[Agent Team Hub] Warning: CLI --remote-token was NOT activated (fail-closed): "
                        f"{hub._bearer_revocation_reason}. Inspect/reset remote_sessions.json and rotate --remote-token.",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    print(
                        "[Agent Team Hub] Warning: --remote-token matches a previously revoked credential (revoke_all) "
                        "and was NOT activated. Replace --remote-token with a new secret (>=16 chars) to re-enable CLI Bearer auth.",
                        file=sys.stderr,
                        flush=True,
                    )
            try:
                rport = hub._sync_remote_server(
                    True,
                    args.remote_port,
                    bind_mode=args.remote_bind,
                    bind_host=args.remote_host,
                    bearer_hash=bearer_hash,
                )
            except ValueError as exc:
                hub.close()
                parser.error(str(exc))
            st_rem = hub.remote_status()
            transport_note = (
                "Tailscale WireGuard 加密隧道 / Encrypted tailnet"
                if st_rem["transport_encrypted"]
                else "⚠️ 明文 HTTP（无传输层加密，仅限受信任网络） / Plaintext HTTP (unencrypted)"
            )
            print(
                f"\n[Agent Team Hub] 远程只读/止损伴侣已开启（精确绑定 {st_rem['bound_host']}:{rport} · {transport_note}）：\n"
                f"  一次性配对页（5 分钟有效 · 单次兑换）：{st_rem['selected_url']}\n"
                f"  手动 8 位配对码：{st_rem['pair_code']}\n",
                flush=True,
            )
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
        instance_payload = {
            "service": "agent-team-hub",
            "pid": os.getpid(),
            "server_pid": os.getpid(),
            "host": "127.0.0.1",
            "port": server.server_port,
            "url": f"http://127.0.0.1:{server.server_port}/",
            "root": str(runtime_root),
            "data_dir": str(runtime_root),
            "instance_id": hub._instance_id,
            "updated_at": time.time(),
        }
        if args.instance_info_file is not None:
            _write_private_json_atomic(Path(args.instance_info_file), instance_payload)
        if args.ready_file is not None:
            _write_private_json_atomic(Path(args.ready_file), instance_payload)
    except SystemExit:
        if held_lock_fd is not None:
            try:
                os.close(held_lock_fd)
            except OSError:
                pass
        raise
    except Exception:
        if hub is not None:
            hub.close()
        if held_lock_fd is not None:
            try:
                os.close(held_lock_fd)
            except OSError:
                pass
        logging.exception("Service startup failed")
        raise
    def stop_server(signum, frame):
        hub.stop_event.set()
        with hub._event_cond: hub._event_cond.notify_all()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop_server)
    signal.signal(signal.SIGINT, stop_server)
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is not None:
        signal.signal(sigbreak, stop_server)
    try: server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close(); hub.close()
        if held_lock_fd is not None:
            try:
                os.close(held_lock_fd)
            except OSError:
                pass


if __name__ == "__main__": main()
