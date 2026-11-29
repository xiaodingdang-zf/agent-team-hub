"""Local-only, SQLite-backed agent handoff service (stdlib only)."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import adapters as adapters_mod
import settings as settings_mod
from adapters import Adapter, NETWORK_RE, custom_adapter, production_adapters

ROOT = Path(__file__).resolve().parent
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
VERDICT_RE = re.compile(r"^[\s>*#_`-]*验收\s*[:：]\s*\**\s*(通过|打回|问多多哥)", re.M)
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
GITIGNORE = ("# 由 Agent Team Hub 创建；大文件和依赖不进快照\n.DS_Store\nnode_modules/\n.venv/\nvenv/\n__pycache__/\n*.pyc\ndist/\nbuild/\n.next/\n*.log\n.env\n.env.*\n"
             "*.mp4\n*.mov\n*.mkv\n*.avi\n*.wav\n*.mp3\n*.flac\n*.m4a\n*.zip\n*.tar.gz\n*.dmg\n*.psd\n")


def _git(cwd, *args, timeout=60):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", "-c", "user.name=Agent Team Hub", "-c", "user.email=agent-team-hub@localhost", "-c", "commit.gpgsign=false",
                           "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout, env=env)


def ensure_project_repo(path) -> str:
    """Make sure a dev-mode project dir is a git repo. Returns a short human note; never raises."""
    p = Path(path)
    try:
        top = _git(p, "rev-parse", "--show-toplevel", timeout=15)
        if top.returncode == 0:
            gitdir = Path(_git(p, "rev-parse", "--absolute-git-dir", timeout=15).stdout.strip() or ".")
            if (gitdir / GIT_MARK).exists(): return "平台管理的 git 仓库：每一步前后自动存快照，可回滚"
            return f"已是你自己的 git 仓库（{top.stdout.strip()}）：平台不自动提交，请自己管理"
        r = _git(p, "init", "-q", timeout=30)
        if r.returncode: return "git 初始化失败，未存快照：" + (r.stderr.strip()[-160:] or "未知原因")
        if not (p / ".gitignore").exists(): (p / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
        gitdir = Path(_git(p, "rev-parse", "--absolute-git-dir", timeout=15).stdout.strip())
        (gitdir / GIT_MARK).write_text("created by Agent Team Hub\n", encoding="utf-8")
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
    def __init__(self, root: Path = ROOT, adapters: dict[str, Adapter] | None = None, start_scheduler: bool = True):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        for d in ("runs", "inbox", "inbox/processed", "inbox/rejected", "logs"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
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
            self.settings = dict(settings_mod.DEFAULTS, custom_agents=[])
            self.custom = {}
            self.dev_root = DEV_ROOT
        self.adapters = adapters
        self.lock = threading.RLock()
        self.active: set[str] = set()
        self.stop_event = threading.Event()
        self.db = sqlite3.connect(self.root / "hub.sqlite3", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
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
        """)
        for table, columns in {
            "tasks": {"round": "INTEGER NOT NULL DEFAULT 0", "round_limit": "INTEGER NOT NULL DEFAULT 0", "removed_agents": "TEXT NOT NULL DEFAULT '[]'", "summary": "TEXT NOT NULL DEFAULT ''", "summary_upto": "REAL NOT NULL DEFAULT -1",
                      "confirm_steps": "INTEGER NOT NULL DEFAULT 0", "notes": "TEXT NOT NULL DEFAULT '[]'", "pending_mid": "TEXT", "pending_kind": "TEXT", "project_dir": "TEXT NOT NULL DEFAULT ''", "git_note": "TEXT NOT NULL DEFAULT ''",
                      "leader": "TEXT NOT NULL DEFAULT ''", "plan": "TEXT NOT NULL DEFAULT ''", "files": "TEXT NOT NULL DEFAULT '[]'", "plan_index": "INTEGER NOT NULL DEFAULT 0", "source_chat": "TEXT NOT NULL DEFAULT ''"},
            "messages": {"round": "INTEGER NOT NULL DEFAULT 0", "speaker": "TEXT", "visible_transcript_hash": "TEXT", "event_at": "REAL", "attachments": "TEXT NOT NULL DEFAULT '[]'", "kind": "TEXT NOT NULL DEFAULT ''", "sub_index": "INTEGER NOT NULL DEFAULT -1"},
        }.items():
            existing = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            for column, definition in columns.items():
                if column not in existing:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN "{column}" {definition}')
        first_seen = {name for name in self.adapters if not self.db.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone()}
        self._recover_running()
        self._check_agents()
        initial_path = self.root / "config" / "initial-agent-status.json"
        if initial_path.exists():
            initial = json.loads(initial_path.read_text(encoding="utf-8"))
            for name in first_seen:
                if name in initial and name in self.adapters:
                    item = initial[name]
                    self.db.execute("UPDATE agents SET status=?,detail=? WHERE name=?", (item["status"], item["detail"], name))
        self._heartbeat()
        self.thread = None
        if start_scheduler:
            self.thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
            self.thread.start()

    def _recover_running(self):
        with self.lock:
            rows = self.db.execute("SELECT id,to_agent,attempts,pid FROM messages WHERE status='running'").fetchall()
            for m in rows:
                pid = m["pid"]
                adapter = self.adapters.get(m["to_agent"])
                if pid and adapter and adapter.command:
                    try:
                        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], stdin=subprocess.DEVNULL,
                                             capture_output=True, text=True, timeout=3).stdout
                        marker = Path(adapter.command[0]).name
                        if os.getpgid(pid) == pid and (marker in cmd or "fake_agent.py" in cmd):
                            os.killpg(pid, signal.SIGKILL)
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
            with self.lock:
                old = self.db.execute("SELECT status FROM agents WHERE name=?", (name,)).fetchone()
                if old and old["status"] in ("needs_login", "unavailable"):
                    status = old["status"]
                    detail = self.db.execute("SELECT detail FROM agents WHERE name=?", (name,)).fetchone()[0]
                self.db.execute("INSERT INTO agents(name,status,detail,checked_at) VALUES(?,?,?,?) "
                                "ON CONFLICT(name) DO UPDATE SET status=excluded.status,detail=excluded.detail,checked_at=excluded.checked_at",
                                (name, status, detail, now()))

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

    def _copy_to_project(self, task, names: list) -> dict:
        """Dev mode: put the originals under <project>/资料/ so agents with file tools can open them."""
        out = {}
        if not task["project_dir"] or not names: return out
        dest = Path(task["project_dir"]) / "资料"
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

    def create_task(self, title: str, goal: str, agents: list[str], mode: str, initiator: str = "local", rounds: int = 2, task_id: str | None = None, attachments: list[str] | None = None, confirm_steps: bool = False, project_dir: str | None = None, leader: str | None = None, source_chat: str | None = None) -> str:
        title, goal, initiator = str(title).strip(), str(goal).strip(), str(initiator).strip()
        if not title or len(title) > 200 or not goal or len(goal) > 20000 or not initiator or len(initiator) > 100:
            raise ValueError("Invalid title, goal, or initiator")
        if mode not in ("pipeline", "relay", "discuss", "leader") or not agents or len(agents) > (4 if mode == "discuss" else MAX_HOPS) or len(set(agents)) != len(agents):
            raise ValueError("Invalid mode or agent list")
        if mode == "discuss" and (type(rounds) is not int or not 1 <= rounds <= 4):
            raise ValueError("Invalid discussion rounds")
        names = attachments or []
        if task_id is not None and not TASK_ID.fullmatch(task_id):
            raise ValueError("Invalid task id")
        if mode == "discuss" and project_dir not in (None, ""): raise ValueError("Dev mode is only for tasks, not discussions")
        leader = str(leader or "").strip()
        if mode == "leader":
            if not leader: raise ValueError("Leader 模式要先选一位 Leader")
            if leader not in agents: agents = list(agents) + [leader]
            if len(agents) > 5: raise ValueError("Invalid mode or agent list")
        elif leader: raise ValueError("Only Leader mode takes a leader")
        source_chat = str(source_chat or "").strip()
        if source_chat and (mode == "discuss" or not TASK_ID.fullmatch(source_chat)): raise ValueError("Invalid source chat")
        project_dir = validate_project_dir(project_dir, self.dev_root, (ROOT, self.root), create=False) if mode != "discuss" else ""
        git_note = ""
        if project_dir:
            Path(project_dir).mkdir(parents=True, exist_ok=True)
            git_note = ensure_project_repo(project_dir)
            git_snapshot(project_dir, f"[hub] 任务开始前：{title[:60]}")
        with self.lock:
            if task_id and self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone(): raise ValueError("Task id exists")
            if names: self.attachment_paths(task_id, names)
            for name in agents:
                row = self.db.execute("SELECT status FROM agents WHERE name=?", (name,)).fetchone()
                if name not in self.adapters or not row or row["status"] in ("manual", "unavailable", "needs_login"):
                    raise ValueError(f"Agent {name} is unavailable")
            task_id, message_id = task_id or uuid.uuid4().hex, uuid.uuid4().hex
            if project_dir: Path(project_dir).mkdir(parents=True, exist_ok=True)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO tasks(id,title,goal,agents,mode,initiator,status,created_at,round,round_limit,confirm_steps,project_dir) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                (task_id, title, goal, json.dumps(agents), mode, initiator, "queued", now(), 1 if mode == "discuss" else 0, rounds if mode == "discuss" else 0,
                                 1 if (confirm_steps is True and mode != "discuss") else 0, project_dir))
                if git_note: self.db.execute("UPDATE tasks SET git_note=? WHERE id=?", (git_note, task_id))
                if names and mode != "discuss": self.db.execute("UPDATE tasks SET files=? WHERE id=?", (json.dumps(names), task_id))
                if names and mode == "discuss":
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at,attachments) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (uuid.uuid4().hex, task_id, "多多哥", "", goal, "done", 0, 1, "多多哥", goal, now(), time.time(), json.dumps(names)))
                if source_chat:
                    chat = self.db.execute("SELECT * FROM tasks WHERE id=? AND mode='discuss'", (source_chat,)).fetchone()
                    if not chat: raise ValueError("Source chat not found")
                    self.db.execute("UPDATE tasks SET source_chat=? WHERE id=?", (source_chat, task_id))
                    note = f"本场讨论已整理成任务书，转为任务「{title[:80]}」" + (f"，由 {leader} 担任 Leader 拆活、派活、验收" if mode == "leader" else "") + "。"
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (uuid.uuid4().hex, source_chat, "系统", "", "", "done", 0, chat["round"], "系统", note, now(), time.time()))
                if mode == "leader":
                    self.db.execute("UPDATE tasks SET leader=? WHERE id=?", (leader, task_id))
                    row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,kind,sub_index) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (message_id, task_id, initiator, leader, self._plan_prompt(row), "queued", 1, 0, "plan", -1))
                else:
                    self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,round,speaker) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (message_id, task_id, initiator, agents[0], goal if mode == "discuss" else f"Title: {title}\nGoal: {goal}", "queued", 1, 0, 1 if mode == "discuss" else 0, agents[0]))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            if names and mode != "discuss" and project_dir:
                self._copy_to_project(self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone(), names)
            return task_id

    def discuss_reply(self, task_id: str, content: str, attachments: list[str] | None = None) -> str:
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
            paused = task["status"] in ("waiting_user", "failed", "hop_limit")
            next_round = task["round"] + paused
            mid = uuid.uuid4().hex
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,round,speaker,output,finished_at,event_at,attachments) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (mid, task_id, "多多哥", "", content, "done", 0, next_round, "多多哥", content, now(), time.time(), json.dumps(names)))
                if paused:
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

    def _queue_discuss(self, task_id: str, agent: str, round_no: int, index: int):
        count = self.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND speaker NOT IN ('多多哥','系统')", (task_id,)).fetchone()[0]
        mid = uuid.uuid4().hex
        self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop,step_index,round,speaker) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (mid, task_id, "群聊", agent, "", "queued", count + 1, index, round_no, agent))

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
        prompt = (f"你是多多哥本地 agent 团队成员 {message['to_agent']}。话题：{task['goal']}\n"
                  f"完整讨论记录（按时间）：\n{transcript or '（尚无发言）'}\n"
                  f"你是 {message['to_agent']}，第 {message['round']} 轮，请接着说。这是群聊发言，不要联网搜索、不要调用工具、不要读写文件；直接回答，默认不超过 400 字，除非多多哥要求详细。")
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
                   f"【群聊话题】\n{topic}\n\n【群聊记录】\n{transcript}")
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
            if max_hop >= MAX_HOPS:
                self.db.execute("UPDATE tasks SET status='hop_limit',finished_at=? WHERE id=?", (now(), task_id))
                raise ValueError("Hop limit")
            mid = uuid.uuid4().hex
            self.db.execute("INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,hop) VALUES(?,?,?,?,?,?,?)",
                            (mid, task_id, from_agent, to_agent, str(prompt)[:20000], "queued", max_hop + 1))
            return mid

    def _loop(self):
        last_check = 0.0
        while not self.stop_event.is_set():
            try:
                self._heartbeat()
                self._process_inbox()
                if time.monotonic() - last_check >= 60:
                    self._check_agents()
                    last_check = time.monotonic()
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
                threading.Thread(target=self._execute, args=(m["id"],), name=f"agent-{name}", daemon=True).start()

    def _execute(self, mid: str):
        name = task_id = None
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
            project_dir = (task["project_dir"] or "") if task["mode"] != "discuss" else ""
            boundary = DEV_BOUNDARY.format(project_dir=project_dir, forbidden="".join(p + " " for p in self.settings["forbidden_paths"])) if project_dir else BOUNDARY
            if project_dir and name == "gemini":
                boundary += ("【重要】你在本平台以无人值守方式运行，不能运行任何终端命令（包括 ls、cat、git、python 等），一调用就会被自动拒绝并导致本步失败。"
                             "只用读文件、写文件、搜索文件的工具完成工作；需要运行命令才能验证的内容，写明「未验证（需要运行命令）」，照样给出完整结果，不要停下来。")
            prompt = boundary + (ASK_HINT if task["mode"] != "discuss" and (m["kind"] or "") not in LEADER_KINDS else "") + f"\nYour role: {name}. Task ID: {task_id}.\nRequest: {m['prompt']}"
            if task["mode"] != "discuss":
                # Notes 多多哥 added after this step was queued would otherwise be missed.
                missing = [n for n in json.loads(task["notes"] or "[]") if n not in (m["prompt"] or "")]
                if missing: prompt += "\n\n多多哥最新补充（优先于前面的理解）：\n" + "\n".join(f"- {n}" for n in missing)
                prompt += self._files_ctx(task)
            prompt = self._owner(prompt)
            def save_pid(pid):
                with self.lock: self.db.execute("UPDATE messages SET pid=? WHERE id=?", (pid, mid))
            kwargs = {"pid_callback": save_pid}
            if task["mode"] == "discuss": kwargs["timeout"] = 240
            if project_dir:
                kwargs["timeout"] = DEV_TIMEOUT
                kwargs["project_dir"] = Path(project_dir)
            if images and self._vision(name): kwargs["images"] = images
            if project_dir: git_snapshot(project_dir, f"[hub] {task['title'][:50]} · 第 {(m['step_index'] or 0) + 1} 步 {name} 开始前")
            result = self.adapters[name].run(prompt, workdir, **kwargs)
            artifact = workdir / f"{mid}.txt"
            artifact.write_text(result.output, encoding="utf-8")
            with self.lock:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self._finish_invocation(mid, m, result, artifact)
                    self.db.execute("COMMIT")
                except Exception:
                    self.db.execute("ROLLBACK")
                    raise
                self._export_thread(task_id)
                after = self.db.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if project_dir and after and after["status"] not in ("queued", "running"):
                git_snapshot(project_dir, f"[hub] {task['title'][:50]} · 第 {(m['step_index'] or 0) + 1} 步 {name} 之后（{after['status']}）")
        except Exception as exc:
            logging.exception("Invocation bookkeeping failed")
            if task_id is None: return
            with self.lock:
                self.db.execute("UPDATE messages SET status='failed',finished_at=?,stderr_tail=?,pid=NULL WHERE id=?",
                                (now(), f"Internal error: {type(exc).__name__}", mid))
                task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if task["mode"] == "discuss" and task["status"] not in ("cancelled", "done"):
                    message = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                    self._advance_discuss(task, message, "failed")
                    self._export_thread(task_id)
                elif task["mode"] != "discuss":
                    self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task_id))
        finally:
            if name is not None:
                with self.lock: self.active.discard(name)

    def _finish_invocation(self, mid, m, result, artifact):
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
            self.db.execute("UPDATE agents SET status='needs_login',detail=?,checked_at=? WHERE name=?", (detail, now(), name))
        elif result.disable_agent:
            self.db.execute("UPDATE agents SET status='unavailable',detail='Provider rejected this CLI; manually check entry/account',checked_at=? WHERE name=?", (now(), name))
        if task["mode"] == "discuss":
            self._advance_discuss(task, m, status)
        elif status != "done" and task["mode"] == "leader":
            self._leader_failed(task, m, status)
        elif status != "done":
            self.db.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (now(), task_id))
            self.db.execute("UPDATE messages SET status='cancelled',finished_at=? WHERE task_id=? AND status='queued'", (now(), task_id))
        else:
            self._after_step(task, m, result.output)

    def _after_step(self, task, message, output: str):
        if task["mode"] == "leader":
            self._leader_after(task, message, output)
            return
        first = next((line for line in output.splitlines() if line.strip()), "")
        kind = "question" if QUESTION_RE.match(first) else ("review" if task["confirm_steps"] else None)
        if kind:
            self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind=? WHERE id=?", (message["id"], kind, task["id"]))
            return
        self._advance(task, message, output)

    @staticmethod
    def _notes_text(task) -> str:
        notes = json.loads(task["notes"] or "[]")
        return ("多多哥中途补充的要求（优先于前面的理解）：\n" + "\n".join(f"- {n}" for n in notes) + "\n") if notes else ""

    def step_action(self, task_id: str, action: str, content: str = ""):
        """User decision on a paused task step: approve / redo / edit / answer."""
        content = str(content or "").strip()
        recommend = action == "recommend"
        if recommend: action, content = "answer", RECOMMEND_TEXT
        if action not in ("approve", "redo", "edit", "answer"): raise ValueError("Unknown action")
        if action != "approve" and not content: raise ValueError("请先写内容")
        if len(content) > 20000: raise ValueError("内容太长（上限 2 万字）")
        with self.lock:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["mode"] == "discuss" or task["status"] != "waiting_user" or not task["pending_mid"]:
                raise ValueError("这个任务现在没有等你确认的步骤")
            m = self.db.execute("SELECT * FROM messages WHERE id=?", (task["pending_mid"],)).fetchone()
            if recommend and task["pending_kind"] != "question" and not (task["mode"] == "leader" and task["pending_kind"] == "review"):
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

    # ================================================================ Leader mode
    def _owner(self, text: str) -> str:
        name = self.settings.get("owner_name") or settings_mod.DEFAULTS["owner_name"]
        return text if name == "多多哥" else text.replace("多多哥", name)

    def _vision(self, name: str) -> bool:
        spec = self.custom.get(name)
        return bool(spec.get("vision")) if spec else name in VISION_AGENTS

    def _toolless(self, name: str) -> bool:
        return name in TOOLLESS or name in self.custom

    def _caps(self, name: str) -> str:
        if name in LEADER_CAPS: return LEADER_CAPS[name]
        spec = self.custom.get(name)
        if not spec: return name
        return (f"{name}（显示名 {spec['label']}）：{spec.get('caps') or '通用 AI'}。没有任何工具：不能读写文件、不能联网、不能运行命令，"
                "只能根据提示里给它的文字写文字；开发模式下平台会把它的回复存成项目里的 Markdown 文件，也会把项目里现有的 Markdown 文档附给它。")

    # ---------------------------------------------------------------- settings & custom AIs
    def settings_view(self) -> dict:
        return settings_mod.public_view(self.settings)

    def update_settings(self, data: dict) -> dict:
        owner, root, forbidden = settings_mod.validate_general(data.get("owner_name"), data.get("dev_root"), data.get("forbidden_paths"))
        with self.lock:
            self.settings.update(owner_name=owner, dev_root=root, forbidden_paths=forbidden)
            settings_mod.save(self.settings)
            self.dev_root = Path(root)
            adapters_mod.OWNER_NAME = owner
            adapters_mod.set_forbidden(forbidden)
        return self.settings_view()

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
            self.db.execute("INSERT INTO agents(name,status,detail,checked_at) VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET status=excluded.status,detail=excluded.detail,checked_at=excluded.checked_at",
                            (name, status, detail, now()))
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
        worker = [sys.executable, str(Path(__file__).with_name("openai_worker.py")), "--list-models", "--protocol", protocol, "--auth", auth, source, url]
        env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_TOKEN"))}
        try:
            p = subprocess.run(worker, input=key + "\n", capture_output=True, text=True, timeout=40, env=env)
        except subprocess.TimeoutExpired:
            raise ValueError("获取模型列表超时，请手填模型名")
        if p.returncode != 0: raise ValueError((p.stderr.strip().splitlines() or ["获取模型列表失败"])[-1][:200])
        return {"models": [m for m in p.stdout.splitlines() if m.strip()][:500]}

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
        if task["project_dir"]: parts.append(f"开发模式：项目目录 {task['project_dir']}（交付物应写进这个目录）")
        else: parts.append("普通模式：没有项目目录，交付物就是你回复的文字。")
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
        names = {"pending": "待做", "running": "进行中", "review": "验收中", "rework": "返工中", "passed": "已通过", "escalated": "等多多哥"}
        return "\n".join(f"{i + 1}. [{s['agent']}] {s['title']}（{names.get(s.get('status'), s.get('status'))}）" for i, s in enumerate(plan))

    def _team(self, task):
        return [a for a in json.loads(task["agents"]) if a in self.adapters]

    def _plan_prompt(self, task, feedback: str = "") -> str:
        team = self._team(task)
        caps = "\n".join(f"- {self._caps(a)}" for a in team)
        return (f"你是这个任务的 Leader（负责人）：先把任务拆成子任务、分给团队成员，之后逐个验收，最后写验收报告。现在做第一步：拆分计划。\n\n"
                f"{self._leader_ctx(task)}\n\n团队成员与能力（只能用这些编号分配）：\n{caps}\n\n"
                "要求：\n"
                f"1. 拆成 1–{LEADER_MAX_SUBTASKS} 个子任务，按执行顺序排列；每个子任务只交给一个成员，严格按能力分配（读写文件、跑命令的活不要给做不到的成员）。你自己也可以接子任务。\n"
                "2. 每个子任务写清：要做什么（instructions，含交付物的文件名或形式）、合格标准（acceptance，必须可以检查，例如「项目目录里有 测试方案.md，含用例表、通过标准、风险三节」）。\n"
                "3. 任务书里「尚未确定」的事项，按其中的推荐做法写进相关子任务，不要留给执行者去问。\n"
                "4. 子任务之间的产出会自动传给后面的人；没有工具的成员看不到文件，只能看到前面产出的文字。\n"
                '5. 先用一两句话说总体思路，然后只输出一个 ```json 代码块，格式：{"subtasks":[{"title":"","agent":"","instructions":"","acceptance":""}]}。不要输出别的代码块。'
                + (f"\n\n【需要修改】{feedback}" if feedback else ""))

    def _parse_plan(self, task, output: str):
        blocks = PLAN_BLOCK.findall(output or "")
        raw = blocks[-1] if blocks else (output[output.find("{"):output.rfind("}") + 1] if "{" in (output or "") else "")
        try: data = json.loads(raw)
        except ValueError: return None, "没找到可以解析的 ```json 计划代码块"
        items = data.get("subtasks") if isinstance(data, dict) else None
        if not isinstance(items, list) or not 1 <= len(items) <= LEADER_MAX_SUBTASKS:
            return None, f"subtasks 必须是 1–{LEADER_MAX_SUBTASKS} 个子任务的列表"
        team, plan = self._team(task), []
        for it in items:
            if not isinstance(it, dict): return None, "每个子任务必须是对象"
            title, ins, acc = (str(it.get(k) or "").strip() for k in ("title", "instructions", "acceptance"))
            if not title or not ins or not acc: return None, "每个子任务都要有 title、instructions、acceptance"
            agent = str(it.get("agent") or "").strip().lower()
            agent = {"antigravity": "gemini"}.get(agent, agent)
            if agent not in team: agent = task["leader"]
            plan.append({"title": title[:120], "agent": agent, "instructions": ins[:4000], "acceptance": acc[:2000],
                         "status": "pending", "rework": 0, "asks": 0})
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
        root = Path(task["project_dir"])
        try: files = sorted((f for f in root.glob("*.md") if f.is_file() and not f.name.startswith(".")), key=lambda f: f.stat().st_mtime, reverse=True)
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
            rows.append(f"{i + 1}. {s['title']}（{s['agent']}）：{'已通过' if s.get('status') == 'passed' else s.get('status')}；验收记录摘要：{self._clip(rv['output'] if rv else '多多哥直接确认', 600)}")
        return (f"你是这个任务的 Leader，所有子任务都已验收。请给多多哥写最终验收报告。\n\n{self._leader_ctx(task)}\n\n子任务与验收结论：\n" + "\n".join(rows) +
                "\n\n格式：## 交付物（文件路径或内容位置）\n## 已验证（附证据）\n## 未验证 / 风险\n## 建议的下一步\n用大白话、简洁。开发模式下可以再快速核对一遍交付文件是否都在。")

    def _leader_start(self, task, plan, i):
        plan[i]["status"] = "running"
        self._save_plan(task["id"], plan, i)
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
        self._leader_queue(task, plan[i]["agent"], self._work_prompt(task, plan, i), "work", i, frm=task["leader"])

    def _leader_next(self, task, plan, i):
        plan[i]["status"] = "passed"
        self._save_plan(task["id"], plan)
        if i + 1 < len(plan): self._leader_start(task, plan, i + 1)
        else:
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            self._leader_queue(task, task["leader"], self._report_prompt(task, plan), "report")

    def _leader_wait(self, task, mid, kind):
        self.db.execute("UPDATE tasks SET status='waiting_user',pending_mid=?,pending_kind=? WHERE id=?", (mid, kind, task["id"]))

    def _leader_after(self, task, m, output: str):
        kind, i, plan = m["kind"] or "", m["sub_index"], self._plan_of(task)
        first = next((line for line in (output or "").splitlines() if line.strip()), "")
        if kind == "chat":
            parsed, _ = self._parse_plan(task, output) if PLAN_BLOCK.search(output or "") else (None, "")
            if parsed:
                offset = len(plan)
                self._save_plan(task["id"], plan + parsed, offset)
                self._leader_wait(task, m["id"], "plan")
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
            if self._toolless(m["to_agent"]) and task["project_dir"] and (output or "").strip():
                target = Path(task["project_dir"]) / self._deliverable_name(plan[i], i)
                try:
                    target.write_text(output, encoding="utf-8")
                    saved = f"（{m['to_agent']} 没有工具，平台已把它的回复原样保存为 {target}，请核对这个文件。）"
                except OSError: saved = f"（平台尝试把 {m['to_agent']} 的回复保存为 {target} 失败。）"
            self._leader_queue(task, task["leader"], self._review_prompt(task, plan, i, output, saved), "review", i, frm=m["to_agent"])
        elif kind == "answer":
            if ESCALATE_RE.match(first):
                plan[i]["status"] = "escalated"; self._save_plan(task["id"], plan)
                self._leader_wait(task, m["id"], "question"); return
            question = (self.db.execute("SELECT output FROM messages WHERE task_id=? AND kind='work' AND sub_index=? ORDER BY rowid DESC LIMIT 1", (task["id"], i)).fetchone() or {"output": ""})["output"]
            extra = f"你上次提的问题：\n{self._clip(question, 2000)}\n\nLeader 的回答（据此直接完成，不要再问同样的问题）：\n{self._clip(output, 3000)}"
            self._leader_queue(task, plan[i]["agent"], self._work_prompt(task, plan, i, extra), "work", i, frm=task["leader"])
        elif kind == "review":
            match = VERDICT_RE.search("\n".join((output or "").splitlines()[:6]))
            verdict = match.group(1) if match else ""
            if verdict == "通过": self._leader_next(task, plan, i)
            elif verdict == "打回":
                plan[i]["rework"] = plan[i].get("rework", 0) + 1
                if plan[i]["rework"] > LEADER_MAX_REWORK:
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
                f"最多 {LEADER_MAX_SUBTASKS} 个，按能力分配，合格标准要能检查。")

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
                self._leader_queue(task, task["leader"], self._chat_prompt(task, f"（对你刚才拆的下一阶段计划的意见）{content}"), "chat", start, frm="多多哥")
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
        # kind == "review": the Leader escalated a verdict
        if action == "approve": self._leader_next(task, plan, i)
        elif action == "redo":
            task = note(f"子任务 {i + 1} 多多哥要求返工：{content}")
            plan[i]["rework"], plan[i]["status"] = 0, "rework"; self._save_plan(task["id"], plan)
            prev = self._last_work(task["id"], i)
            extra = f"多多哥要求返工，意见如下，据此修改并交出完整的新版本：\n{content}" + REDO_MARK + self._clip(prev["output"] if prev else "", 4000)
            self._leader_queue(task, plan[i]["agent"], self._work_prompt(task, plan, i, extra), "work", i, frm="多多哥")
        else:   # answer / recommend: back to the Leader to finish the verdict
            task = note(f"子任务 {i + 1} 验收时多多哥的答复：{content}")
            plan[i]["status"] = "review"; self._save_plan(task["id"], plan)
            prev = self._last_work(task["id"], i)
            extra = f"你上次验收时问了多多哥：\n{self._clip(m['output'], 2000)}\n\n多多哥的答复：{content}\n请据此给出最终验收结论。"
            self._leader_queue(task, task["leader"], self._review_prompt(task, plan, i, prev["output"] if prev else "", extra), "review", i, frm="多多哥")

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
            if message["hop"] >= MAX_HOPS:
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
                    try: os.killpg(row["pid"], signal.SIGKILL)
                    except ProcessLookupError: pass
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

    def snapshot(self, task_id: str | None = None):
        with self.lock:
            agents = [dict(x) for x in self.db.execute("SELECT * FROM agents ORDER BY name")]
            agents = [a for a in agents if a["name"] in self.adapters]
            for a in agents:
                if a["name"] in self.active and a["status"] == "available": a["status"] = "busy"
                spec = self.custom.get(a["name"])
                a["label"] = spec["label"] if spec else {"gemini": "Antigravity"}.get(a["name"], a["name"])
                a["custom"] = bool(spec)
                a["vision"] = self._vision(a["name"])
                if spec: a["kind"] = spec["type"]
            tasks = [dict(x) for x in self.db.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 100")]
            task_row = self.db.execute("SELECT mode FROM tasks WHERE id=?", (task_id,)).fetchone() if task_id else None
            order = "CASE WHEN event_at IS NULL THEN 1 ELSE 0 END,event_at,rowid" if task_row and task_row["mode"] == "discuss" else "rowid"
            messages = [dict(x) for x in self.db.execute(f"SELECT * FROM messages WHERE task_id=? ORDER BY {order}", (task_id,))] if task_id else []
            for m in messages:
                if m["output"] and len(m["output"]) > 16000:
                    m["output"] = "[Showing final 16,000 characters; full output in artifact_path]\n" + m["output"][-16000:]
            if task_id:
                labels = {}
                folder = self.root / "runs" / task_id / "attachments"
                for m in messages:
                    for n in json.loads(m.get("attachments") or "[]"): labels[n] = self.display_name(folder / n)
                for t in tasks:
                    if t["id"] == task_id:
                        for n in json.loads(t.get("files") or "[]"): labels[n] = self.display_name(folder / n)
                file_labels = labels
            else: file_labels = {}
            heartbeat = self.db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()[0]
            queue = self.db.execute("SELECT count(*) FROM messages WHERE status='queued'").fetchone()[0]
            return {"agents": agents, "tasks": tasks, "messages": messages, "heartbeat": heartbeat, "queue": queue, "file_labels": file_labels,
                    "owner_name": self.settings.get("owner_name") or settings_mod.DEFAULTS["owner_name"]}

    def close(self):
        self.stop_event.set()
        if self.thread: self.thread.join(timeout=3)
        with self.lock:
            for row in self.db.execute("SELECT pid FROM messages WHERE status='running' AND pid IS NOT NULL"):
                try: os.killpg(row["pid"], signal.SIGKILL)
                except ProcessLookupError: pass
        deadline = time.monotonic() + 15
        while self.active and time.monotonic() < deadline: time.sleep(.05)
        with self.lock: self.db.close()


class Handler(BaseHTTPRequestHandler):
    hub: Hub
    def _send(self, code, data, content_type="application/json"):
        body = json.dumps(data, ensure_ascii=False).encode() if content_type == "application/json" else data
        self.send_response(code)
        self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        return self.client_address[0] in ("127.0.0.1", "::1") and host in (f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok(): return self._send(403, {"error": "Local host only"})
        parsed = urlparse(self.path)
        if parsed.path == "/":
            return self._send(200, (ROOT / "static" / "index.html").read_bytes(), "text/html")
        if parsed.path == "/api/state":
            return self._send(200, self.hub.snapshot())
        if parsed.path.startswith("/api/attachments/"):
            parts = parsed.path.split("/")
            if len(parts) != 5: return self._send(404, {"error": "Not found"})
            try:
                path = self.hub.attachment_paths(parts[3], [parts[4]])[0]
                if not self.hub.db.execute("SELECT 1 FROM tasks WHERE id=?", (parts[3],)).fetchone():
                    raise ValueError("No task")
                ext = path.suffix[1:]
                if ext in IMAGE_EXTS: return self._send(200, path.read_bytes(), IMAGE_TYPES["jpeg" if ext == "jpg" else ext])
                body = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", FILE_TYPES.get(ext, "application/octet-stream") + ("; charset=utf-8" if FILE_TYPES.get(ext, "").startswith("text/") else ""))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(self.hub.display_name(path)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body); return
            except ValueError: return self._send(404, {"error": "Attachment not found"})
        if parsed.path == "/api/settings":
            return self._send(200, self.hub.settings_view())
        if parsed.path == "/api/dirs":
            try: return self._send(200, self.hub.list_dirs(parse_qs(parsed.query).get("path", [""])[0]))
            except ValueError as exc: return self._send(400, {"error": str(exc)[:200]})
        if parsed.path.startswith("/api/tasks/"):
            return self._send(200, self.hub.snapshot(parsed.path.rsplit("/", 1)[-1]))
        self._send(404, {"error": "Not found"})

    def do_POST(self):
        if not self._host_ok(): return self._send(403, {"error": "Local host only"})
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"):
            return self._send(403, {"error": "Invalid origin"})
        parsed = urlparse(self.path)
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
                result = {"id": self.hub.create_task(data["title"], data["goal"], data["agents"], data["mode"], data.get("initiator", "web"), data.get("rounds", 2), data.get("task_id"), data.get("attachments"), data.get("confirm_steps") is True, data.get("project_dir"), data.get("leader"), data.get("source_chat"))}
            elif path.endswith("/reply"):
                result = {"id": self.hub.discuss_reply(path.split("/")[3], data["content"], data.get("attachments"))}
            elif path.endswith("/resume"):
                result = {"id": self.hub.resume_discussion(path.split("/")[3])}
            elif path.endswith("/step"):
                self.hub.step_action(path.split("/")[3], data.get("action", ""), data.get("content", "")); result = {"ok": True}
            elif path.endswith("/brief"):
                result = self.hub.task_brief(path.split("/")[3])
            elif path.endswith("/continue"):
                result = {"id": self.hub.continue_discussion(path.split("/")[3])}
            elif path == "/api/settings":
                result = self.hub.update_settings(data)
            elif path == "/api/agents/custom":
                result = self.hub.save_custom_agent(data)
            elif path == "/api/agents/models":
                result = self.hub.list_models(data)
            elif path.startswith("/api/agents/custom/") and path.endswith("/delete"):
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
                    if not adapter or not row or row["status"] not in ("available", "unavailable") or name in self.hub.active:
                        raise ValueError("Agent unavailable or busy")
                    self.hub.active.add(name)
                try:
                    result = adapter.run("Reply with exactly OK. Do not use tools.", self.hub.root / "runs" / "manual-pings" / name, timeout=30)
                finally:
                    with self.hub.lock: self.hub.active.discard(name)
                if result.status == "needs_login":
                    with self.hub.lock:
                        detail = "Check minimax.env" if name == "minimax" else "Sign in manually"
                        self.hub.db.execute("UPDATE agents SET status='needs_login',detail=? WHERE name=?", (detail, name))
                elif result.status == "done":
                    with self.hub.lock:
                        self.hub.db.execute("UPDATE agents SET status='available',detail='Manual model ping passed',checked_at=? WHERE name=?", (now(), name))
                elif result.disable_agent:
                    with self.hub.lock:
                        self.hub.db.execute("UPDATE agents SET status='unavailable',detail='Provider rejected this CLI',checked_at=? WHERE name=?", (now(), name))
                result_detail = result.output[-160:] if result.status == "done" else result.stderr_tail[-160:]
                result = {"status": result.status, "detail": result_detail}
            elif path.endswith("/check"):
                name = path.split("/")[3]
                if name not in self.hub.adapters: raise ValueError("Unknown agent")
                status, detail = self.hub.adapters[name].auth_check()
                with self.hub.lock:
                    old = self.hub.db.execute("SELECT status FROM agents WHERE name=?", (name,)).fetchone()
                    if old and old["status"] == "unavailable" and status == "available":
                        status, detail = "unavailable", "Use manual model ping to confirm provider access"
                    self.hub.db.execute("UPDATE agents SET status=?,detail=?,checked_at=? WHERE name=?", (status, detail, now(), name))
                result = {"status": status, "detail": detail}
            else: return self._send(404, {"error": "Not found"})
            self._send(200, result)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._send(400, {"error": str(exc)[:200]})

    def log_message(self, fmt, *args):
        if self.command == "GET" and urlparse(self.path).path == "/api/state" and len(args) > 1 and args[1] == "200":
            return
        logging.info("HTTP %s %s", self.address_string(), fmt % args)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--fake-agents", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.host != "127.0.0.1": parser.error("Only 127.0.0.1 is allowed")
    if args.fake_agents and os.environ.get("HUB_TEST_MODE") != "1": parser.error("Fake agents require HUB_TEST_MODE=1")
    log_dir = args.root / "logs"; log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(log_dir / "hub.log", maxBytes=2_000_000, backupCount=3)],
                        format="%(asctime)s %(levelname)s %(message)s")
    adapters = None
    if args.fake_agents:
        import sys
        fake = str(ROOT / "tests" / "fake_agent.py")
        adapters = {name: Adapter(name, [sys.executable, fake], timeout=3) for name in ("fake_a", "fake_b")}
    try:
        hub = Hub(args.root, adapters=adapters)
        Handler.hub = hub
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except Exception:
        logging.exception("Service startup failed")
        raise
    def stop_server(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop_server)
    signal.signal(signal.SIGINT, stop_server)
    try: server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close(); hub.close()


if __name__ == "__main__": main()
