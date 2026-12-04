"""Non-interactive, bounded CLI adapters. No credential handling lives here."""
from __future__ import annotations

import ctypes
import logging
import os
import json
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import settings as settings_mod

MAX_CAPTURE = 4 * 1024 * 1024
LOGIN_RE = re.compile(r"(?i)(please (log ?in|sign ?in|authenticate)|not logged in|login required|authentication required|请(先)?登录|需要登录|登录后|sign in to|unauthorized|invalid api key|workspace (is )?not trusted|untrusted workspace|trust (this|the) (folder|workspace|directory)|do you trust|需要信任|目录信任)")
NETWORK_RE = re.compile(r"(?i)(connection (reset|refused|timed out)|network (error|unavailable)|econnreset|etimedout|temporarily unavailable|http (429|502|503|504)|status (429|502|503|504)|\beof\b|tls handshake|reconnecting\.\.\.|request timed out|stream disconnected|error sending request|failed to connect)")
DEV_AGENTS = ("codex", "gemini", "claude")
DEV_PRINT_TIMEOUT = 1780
CLAUDE_DEV_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
# Claude permission rules: Read/Edit take gitignore-style paths (~/ = home); Bash rules match the command text.
CLAUDE_DEV_DENY = ("Read(~/.config/**)", "Edit(~/.config/**)",
                   "Bash(*.config/*)", "Bash(*.env*)")   # rebuilt from the user's forbidden paths by set_forbidden()
OWNER_NAME = "用户"   # set by the hub from settings


class WindowsProcessJob:
    """Windows Job Object wrapper with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so descendants are cleaned up
    even after the direct child process exits 0. Falls back cleanly (returns None + warning) on failure.
    """

    def __init__(self, handle: int):
        self._handle: int | None = handle

    @classmethod
    def create_for_pid(cls, pid: int) -> "WindowsProcessJob | None":
        if os.name != "nt" or not pid or pid <= 0:
            return None
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            kernel32.SetInformationJobObject.restype = ctypes.c_int
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.AssignProcessToJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            h_job = kernel32.CreateJobObjectW(None, None)
            if not h_job:
                logging.warning("Windows CreateJobObjectW failed (err=%s); falling back to taskkill", ctypes.get_last_error())
                return None

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(h_job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                err = ctypes.get_last_error()
                kernel32.CloseHandle(h_job)
                logging.warning("Windows SetInformationJobObject failed (err=%s); falling back to taskkill", err)
                return None

            h_proc = kernel32.OpenProcess(0x0101, 0, int(pid))  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if not h_proc:
                err = ctypes.get_last_error()
                kernel32.CloseHandle(h_job)
                logging.warning("Windows OpenProcess(%s) failed (err=%s); falling back to taskkill", pid, err)
                return None
            try:
                ok = kernel32.AssignProcessToJobObject(h_job, h_proc)
                if not ok:
                    err = ctypes.get_last_error()
                    kernel32.CloseHandle(h_job)
                    logging.warning("Windows AssignProcessToJobObject(%s) failed (err=%s); falling back to taskkill", pid, err)
                    return None
            finally:
                kernel32.CloseHandle(h_proc)
            return cls(int(h_job))
        except Exception as exc:
            logging.warning("Windows Job Object setup failed for pid=%s (%s); falling back to taskkill", pid, exc)
            return None

    def terminate_and_close(self) -> bool:
        handle = self._handle
        self._handle = None
        if not handle or os.name != "nt":
            return False
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.TerminateJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            ok = bool(kernel32.TerminateJobObject(ctypes.c_void_p(handle), 1))
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return ok
        except Exception as exc:
            logging.warning("Windows TerminateJobObject failed: %s", exc)
            return False


CREATE_SUSPENDED = 0x00000004


def resume_process_threads(pid: int) -> bool:
    """Resume all threads of `pid` created with CREATE_SUSPENDED via Toolhelp32 + OpenThread + ResumeThread."""
    if os.name != "nt" or not pid or pid <= 0:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _THREADENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.c_uint32),
                ("cntUsage", ctypes.c_uint32),
                ("th32ThreadID", ctypes.c_uint32),
                ("th32OwnerProcessID", ctypes.c_uint32),
                ("tpBasePri", ctypes.c_int32),
                ("tpDeltaPri", ctypes.c_int32),
                ("dwFlags", ctypes.c_uint32),
            ]

        kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        kernel32.Thread32First.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.Thread32First.restype = ctypes.c_int
        kernel32.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.Thread32Next.restype = ctypes.c_int
        kernel32.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenThread.restype = ctypes.c_void_p
        kernel32.ResumeThread.argtypes = [ctypes.c_void_p]
        kernel32.ResumeThread.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        invalid_handle = ctypes.c_void_p(-1).value
        h_snap = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
        if not h_snap or h_snap == invalid_handle:
            return False
        resumed = 0
        try:
            te = _THREADENTRY32()
            te.dwSize = ctypes.sizeof(_THREADENTRY32)
            if not kernel32.Thread32First(ctypes.c_void_p(h_snap), ctypes.byref(te)):
                return False
            target_pid = int(pid)
            while True:
                if te.th32OwnerProcessID == target_pid:
                    h_thread = kernel32.OpenThread(0x0002, 0, te.th32ThreadID)  # THREAD_SUSPEND_RESUME
                    if not h_thread:
                        return False
                    try:
                        prev_count = kernel32.ResumeThread(ctypes.c_void_p(h_thread))
                    finally:
                        kernel32.CloseHandle(ctypes.c_void_p(h_thread))
                    if prev_count == 0xFFFFFFFF:
                        return False
                    resumed += 1
                te.dwSize = ctypes.sizeof(_THREADENTRY32)
                if not kernel32.Thread32Next(ctypes.c_void_p(h_snap), ctypes.byref(te)):
                    break
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(h_snap))
        return resumed > 0
    except Exception as exc:
        logging.warning("Windows resume_process_threads failed for pid=%s (%s)", pid, exc)
        return False


def set_forbidden(paths):
    """Rebuild Claude's dev-mode deny rules from the user's forbidden paths (always keeping ~/.config protected)."""
    global CLAUDE_DEV_DENY
    rules = []
    for p in paths:
        p = str(p).strip().rstrip("/")
        if not p: continue
        rules += [f"Read({p}/**)", f"Edit({p}/**)", f"Bash(*{p.rsplit('/', 1)[-1]}*)"]
    CLAUDE_DEV_DENY = tuple(rules) + ("Read(~/.config/**)", "Edit(~/.config/**)", "Bash(*.config/*)", "Bash(*.env*)")
UNAVAILABLE_RE = re.compile(r"(?i)(IneligibleTierError|client is no longer supported|unsupported client|account is ineligible)")


@dataclass
class Result:
    status: str
    output: str
    stderr_tail: str
    duration: float
    retryable: bool = False
    disable_agent: bool = False
    session_id: str = ""
    usage: dict | None = None
    tools: list[str] | None = None


def _short_target(inp: dict) -> str:
    for k in ("file_path", "path", "pattern", "command", "cmd"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            s = v.strip().splitlines()[0]
            return Path(s).name if ("/" in s and k in ("file_path", "path")) else s[:48]
    return ""


def parse_cli_jsonl(agent_name: str, raw: bytes) -> dict:
    """Parse Claude (--output-format stream-json) or Codex (--json) JSONL output into live text, tool activity, session & usage."""
    text_str = raw.decode("utf-8", "replace")
    lines = text_str.splitlines()
    # Only consider complete newline-terminated lines while streaming unless already complete
    if text_str and not text_str.endswith("\n") and len(lines) > 1:
        complete_lines = lines[:-1]
    else:
        complete_lines = lines

    parsed_any = False
    session_id = ""
    usage: dict = {}
    tools: list[str] = []
    activity = ""
    partial_deltas: list[str] = []
    assistant_blocks: list[str] = []
    codex_msgs: dict[str, str] = {}
    final_result = None

    for line in complete_lines:
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        parsed_any = True

        if agent_name == "claude":
            if isinstance(ev.get("session_id"), str) and ev["session_id"]:
                session_id = ev["session_id"]
            etype = ev.get("type")
            if etype == "stream_event":
                inner = ev.get("event") or {}
                if inner.get("type") == "content_block_delta":
                    delta = inner.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        partial_deltas.append(str(delta["text"]))
                        activity = f"正在实时生成（{sum(len(x) for x in partial_deltas)} 字）…"
                    elif delta.get("type") == "thinking_delta":
                        activity = "💭 正在深度思考…"
            elif etype == "assistant":
                msg = ev.get("message") or {}
                for blk in msg.get("content") or []:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text" and blk.get("text"):
                        assistant_blocks.append(str(blk["text"]))
                    elif btype == "thinking":
                        activity = "💭 正在深度思考…"
                    elif btype == "tool_use":
                        tname = str(blk.get("name") or "Tool")
                        tgt = _short_target(blk.get("input") or {})
                        badge = f"{tname} {tgt}".strip()[:56]
                        if badge not in tools:
                            tools.append(badge)
                        icons = {"Read": "📖 读取", "Edit": "✍️ 修改", "Write": "📝 写入", "Bash": "💻 执行", "Grep": "🔎 搜索", "Glob": "📂 查找"}
                        activity = f"{icons.get(tname, '🔧 调用 ' + tname)} {tgt}".strip()
            elif etype == "result":
                if isinstance(ev.get("result"), str):
                    final_result = ev["result"]
                u = ev.get("usage") or {}
                if isinstance(u, dict):
                    inp = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                    out = int(u.get("output_tokens") or 0)
                    if inp: usage["input_tokens"] = inp
                    if out: usage["output_tokens"] = out
                if isinstance(ev.get("total_cost_usd"), (int, float)) and ev["total_cost_usd"] > 0:
                    usage["cost_usd"] = round(float(ev["total_cost_usd"]), 4)
        elif agent_name == "codex":
            etype = ev.get("type")
            if etype == "thread.started" and isinstance(ev.get("thread_id"), str):
                session_id = ev["thread_id"]
            elif etype in ("item.started", "item.updated", "item.completed"):
                item = ev.get("item") or {}
                itype = item.get("type")
                if itype == "command_execution":
                    cmd = str(item.get("command") or "").strip().splitlines()[:1]
                    short_c = (cmd[0][:44] if cmd else "")
                    badge = f"Bash {short_c}".strip()
                    if badge not in tools:
                        tools.append(badge)
                    activity = f"💻 执行 {short_c}".strip()
                elif itype == "file_change":
                    changes = item.get("changes") or []
                    paths = [Path(str(c.get("path") or "")).name for c in changes if isinstance(c, dict) and c.get("path")]
                    label = ", ".join(paths[:2])
                    badge = f"Edit {label}".strip()
                    if badge not in tools:
                        tools.append(badge)
                    activity = f"✍️ 修改 {label}".strip()
                elif itype == "reasoning":
                    activity = "💭 正在思考推理…"
                elif itype == "agent_message" and isinstance(item.get("text"), str):
                    key_id = str(item.get("id") or len(codex_msgs))
                    codex_msgs[key_id] = item["text"]
                    activity = f"正在输出回复（{len(item['text'])} 字）…"
            elif etype == "turn.completed":
                u = ev.get("usage") or {}
                if isinstance(u, dict):
                    if u.get("input_tokens"): usage["input_tokens"] = int(u["input_tokens"])
                    if u.get("output_tokens"): usage["output_tokens"] = int(u["output_tokens"])

    if not parsed_any:
        return {"parsed": False, "text": text_str, "activity": "", "session_id": "", "usage": {}, "tools": []}

    if agent_name == "claude":
        text = final_result if final_result is not None else ("".join(partial_deltas) or "\n\n".join(assistant_blocks))
    else:
        text = "\n\n".join(v for v in codex_msgs.values() if v.strip())
    return {
        "parsed": True,
        "text": text,
        "activity": activity,
        "session_id": session_id,
        "usage": usage,
        "tools": tools[:30],
    }


class Adapter:
    def __init__(self, name: str, command: list[str] | None, timeout: int = 600):
        self.name, self.command, self.timeout = name, command, timeout

    def check(self) -> tuple[str, str]:
        if self.command and len(self.command) >= 3 and self.command[0] == sys.executable and self.command[1] == "--run-worker":
            return "available", f"frozen worker ({self.command[2]})"
        if not self.command or not (shutil.which(self.command[0]) or Path(self.command[0]).is_file()):
            return ("unavailable" if self.name == "gemini" or self.command is not None else "manual"), "No non-interactive entry"
        try:
            p = subprocess.run([self.command[0], "--version"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8)
            return ("available" if p.returncode == 0 else "unavailable", (p.stdout or p.stderr).strip()[:160])
        except (OSError, subprocess.TimeoutExpired):
            return "unavailable", "Version check failed or timed out"

    def auth_check(self) -> tuple[str, str]:
        """Explicit no-inference recheck after the user signs in."""
        commands = {
            "codex": [self.command[0], "login", "status"],
            "gemini": [self.command[0], "--print", "Reply with exactly OK. Do not use tools.",
                       "--disable-slash-commands", "--output-format", "text",
                       "--print-timeout", "25s"],
            "claude": [self.command[0], "auth", "status"],
        }
        if self.name not in commands:
            return self.check()
        try:
            p = subprocess.run(commands[self.name], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, timeout=30 if self.name == "gemini" else 12)
            data = p.stdout + p.stderr
            if p.returncode == 0 and (self.name != "claude" or '"loggedIn": true' in data):
                return "available", "Authentication check passed"
            return "needs_login", "Sign in manually, then recheck"
        except (OSError, subprocess.TimeoutExpired):
            return "unavailable", "Authentication check timed out"

    def argv(self, prompt: str, workdir: Path, images: list[Path] | None = None, project_dir: Path | None = None, model: str = "") -> list[str]:
        images = images or []
        if project_dir is not None and self.name in ("codex", "gemini", "claude"):
            return self.dev_argv(prompt, Path(project_dir), model=model)
        m_codex = ["-m", model] if model else []
        m_long = ["--model", model] if model else []
        if self.name == "codex":
            overrides = self._codex_mcp_overrides()
            return [*self.command, *overrides, *m_codex, "--sandbox", "workspace-write", "--skip-git-repo-check", "--ephemeral", "-C", str(workdir), prompt, *[arg for path in images for arg in ("-i", str(path))]]
        if self.name == "gemini":
            if images:
                # agy --print has no image flag; it views files itself. Expose only this task's attachment folder.
                note = ("\n\n本条消息附有图片。请用你的查看文件工具（只读）逐张打开下面这些绝对路径，依据实际看到的内容发言；"
                        "不要运行任何终端命令，不要读取其他文件。打不开时明确说明未看到图片：\n" + "\n".join(map(str, images)))
                return [*self.command, *m_long, "--print", prompt + note, "--add-dir", str(images[0].parent),
                        "--disable-slash-commands", "--output-format", "text", "--print-timeout", "540s"]
            return [*self.command, *m_long, "--print", prompt,
                    "--disable-slash-commands", "--output-format", "text", "--print-timeout", "540s"]
        if self.name == "claude":
            image_note = "\n仅可用 Read 读取本条消息列出的图片路径：\n" + "\n".join(map(str, images)) if images else ""
            guard = shlex.join(settings_mod.worker_command("claude-read-guard", str(images[0].parent))) + " || exit 2" if images else ""
            settings = json.dumps({"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": guard}]}]}}) if images else ""
            # Prevent @file expansion, which occurs before PreToolUse hooks.
            return [*self.command, *m_long, "-p", prompt.replace("@", "＠") + image_note, "--append-system-prompt",
                    f"你是{OWNER_NAME}本地 agent 团队的成员，任务包括内容选题、文案、复核与讨论，不限于编程；直接用中文给出实质回答。",
                    "--permission-mode", "dontAsk", "--tools", "Read" if images else "", *(["--allowedTools", f"Read(/{images[0].parent}/*)", "--setting-sources", "", "--strict-mcp-config", "--settings", settings] if images else []), "--disable-slash-commands", "--no-session-persistence"]
        if self.name == "minimax":
            prompt_path = workdir / "minimax-prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            if not settings_mod._is_windows():
                prompt_path.chmod(0o600)
            return [*self.command, str(prompt_path), *[str(p) for p in images]]
        return [*self.command, prompt]

    def dev_argv(self, prompt: str, project_dir: Path, model: str = "") -> list[str]:
        """Dev mode: real tools, working root = project_dir (validated by the hub)."""
        m_codex = ["-m", model] if model else []
        m_long = ["--model", model] if model else []
        if self.name == "codex":
            return [*self.command, *self._codex_mcp_overrides(), *m_codex, "-c", "sandbox_workspace_write.network_access=true",
                    "--sandbox", "workspace-write", "--skip-git-repo-check", "--ephemeral", "-C", str(project_dir), prompt]
        if self.name == "gemini":
            # accept-edits auto-approves file edits only; --sandbox restricts terminal use. No skip-permissions.
            return [*self.command, *m_long, "--print", prompt, "--mode", "accept-edits", "--sandbox", "--add-dir", str(project_dir),
                    "--disable-slash-commands", "--output-format", "text", "--print-timeout", f"{DEV_PRINT_TIMEOUT}s"]
        if self.name == "claude":
            return [*self.command, *m_long, "-p", prompt.replace("@", "＠"), "--append-system-prompt",
                    f"你是{OWNER_NAME}本地 agent 团队的成员，当前处于开发模式，工作目录是 {project_dir}；只在该目录内读写文件和运行命令，用中文汇报真实执行的命令与结果。",
                    "--permission-mode", "dontAsk", "--tools", ",".join(CLAUDE_DEV_TOOLS),
                    "--allowedTools", ",".join(CLAUDE_DEV_TOOLS), "--disallowedTools", *CLAUDE_DEV_DENY,
                    "--add-dir", str(project_dir), "--strict-mcp-config",
                    "--disable-slash-commands", "--no-session-persistence"]
        raise ValueError("Agent has no dev mode")

    @staticmethod
    def _codex_mcp_overrides() -> list[str]:
        config_path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
        try:
            servers = tomllib.loads(config_path.read_text(encoding="utf-8")).get("mcp_servers", {})
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            servers = {}
        return [arg for name in servers if re.fullmatch(r"[A-Za-z0-9_-]+", name)
                for arg in ("-c", f"mcp_servers.{name}.enabled=false")]

    def _stream_cli_argv(self, base_argv: list[str], project_dir: Path | None, session_id: str = "", model: str = "") -> tuple[list[str], bool]:
        """Upgrade real claude/codex invocations to structured JSONL streaming + optional session resume."""
        if not self.command:
            return base_argv, False
        exe_name = Path(self.command[0]).name.lower()
        if exe_name == "claude" and self.name == "claude":
            args = [a for a in base_argv if not (project_dir is not None and a == "--no-session-persistence")]
            if project_dir is not None and session_id:
                args += ["--resume", session_id]
            args += ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
            return args, True
        if exe_name == "codex" and self.name == "codex":
            prompt_arg = base_argv[-1]
            m_codex = ["-m", model] if model else []
            if project_dir is not None and session_id:
                return [
                    self.command[0], "exec", "resume", *self._codex_mcp_overrides(), *m_codex,
                    "-c", "sandbox_workspace_write.network_access=true",
                    "--skip-git-repo-check", "--json", session_id, prompt_arg,
                ], True
            args = [a for a in base_argv[:-1] if not (project_dir is not None and a == "--ephemeral")]
            args += ["--json", prompt_arg]
            return args, True
        return base_argv, False

    def run(self, prompt: str, workdir: Path, timeout: int | None = None, pid_callback=None, images: list[Path] | None = None,
            project_dir: Path | None = None, stream_callback=None, stream_file: Path | None = None,
            session_id: str = "", model: str = "") -> Result:
        if self.command is None:
            return Result("failed", "", "Manual agent has no CLI", 0)
        clean_model = str(model or "").strip()
        if clean_model.startswith("-"):
            clean_model = ""
        workdir.mkdir(parents=True, exist_ok=True)
        if self.name not in DEV_AGENTS: project_dir = None
        cwd = Path(project_dir) if project_dir is not None else workdir
        if project_dir is not None: cwd.mkdir(parents=True, exist_ok=True)
        try:
            base_argv = (
                self.argv(prompt, workdir, images, project_dir, model=clean_model)
                if project_dir is not None
                else self.argv(prompt, workdir, images, model=clean_model)
            )
        except TypeError:
            base_argv = self.argv(prompt, workdir, images, project_dir) if project_dir is not None else self.argv(prompt, workdir, images)
        use_jsonl = False
        if stream_callback is not None:
            argv, use_jsonl = self._stream_cli_argv(base_argv, project_dir, session_id=session_id, model=clean_model)
        else:
            argv = base_argv

        res = self._run_once(argv, cwd, timeout, pid_callback, project_dir, stream_callback, stream_file, use_jsonl, model=clean_model)
        # If resuming a prior CLI session failed (e.g. session expired or pruned), transparently retry fresh once!
        if session_id and use_jsonl and res.status == "failed" and project_dir is not None:
            fresh_argv, fresh_jsonl = self._stream_cli_argv(base_argv, project_dir, session_id="", model=clean_model)
            res = self._run_once(fresh_argv, cwd, timeout, pid_callback, project_dir, stream_callback, stream_file, fresh_jsonl, model=clean_model)
        return res

    def _run_once(self, argv: list[str], cwd: Path, timeout: int | None, pid_callback, project_dir: Path | None,
                  stream_callback, stream_file: Path | None, use_jsonl: bool, model: str = "") -> Result:
        start = time.monotonic()
        out, err = bytearray(), bytearray()
        overflow = [False, False]
        try:
            env = os.environ.copy()
            env.pop("MINIMAX_API_KEY", None)
            if model and (self.name == "minimax" or getattr(self, "worker_codes", False)):
                env["HUB_MODEL_OVERRIDE"] = model
            else:
                env.pop("HUB_MODEL_OVERRIDE", None)
            if stream_file is not None:
                env["HUB_STREAM_FILE"] = str(stream_file)
            popen_kw: dict = {
                "cwd": cwd,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "env": env,
            }
            if settings_mod._is_windows():
                popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | CREATE_SUSPENDED
            else:
                popen_kw["start_new_session"] = True
            p = subprocess.Popen(argv, **popen_kw)
        except OSError as exc:
            return Result("failed", "", f"Spawn failed: {type(exc).__name__}", time.monotonic() - start)
        win_job = None
        if settings_mod._is_windows():
            win_job = WindowsProcessJob.create_for_pid(p.pid)
            if not resume_process_threads(p.pid):
                Adapter._kill_group_and_children(p, win_job=win_job)
                win_job = None
                try:
                    p.wait(timeout=2)
                except Exception:
                    pass
                for pipe in (p.stdout, p.stderr):
                    if pipe:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                return Result("failed", "", "Resume suspended process failed", time.monotonic() - start)
        if pid_callback:
            pid_callback(p.pid)

        def drain(pipe, buf, index):
            fd = pipe.fileno()
            try:
                while True:
                    block = os.read(fd, 4096)
                    if not block:
                        break
                    space = MAX_CAPTURE - len(buf)
                    if len(block) > space: overflow[index] = True
                    if space > 0: buf.extend(block[:space])
            except OSError:
                pass
            finally:
                pipe.close()

        threads = [threading.Thread(target=drain, args=(p.stdout, out, 0), daemon=True),
                   threading.Thread(target=drain, args=(p.stderr, err, 1), daemon=True)]
        for t in threads: t.start()
        stop_watch = threading.Event()
        watcher = None
        if stream_callback is not None:
            def watch():
                last_sent = ("", "", ())
                while not stop_watch.wait(0.15):
                    text, activity, tools = "", "", []
                    if use_jsonl and out:
                        parsed = parse_cli_jsonl(self.name, bytes(out))
                        if parsed["parsed"]:
                            text = parsed["text"][-24000:]
                            activity = parsed["activity"]
                            tools = parsed["tools"]
                    if not text and stream_file is not None and stream_file.is_file():
                        try:
                            data = json.loads(stream_file.read_text(encoding="utf-8"))
                            text = str(data.get("text") or "")
                            activity = "💭 正在思考推理…" if data.get("thinking") else (f"正在实时生成（{len(text)} 字）…" if text else "已连接接口，等待首字…")
                        except (OSError, ValueError):
                            pass
                    if not text and not use_jsonl and out:
                        text = bytes(out[-24000:]).decode("utf-8", "replace")
                        activity = f"正在实时输出（{len(out)} B）…"
                    if not activity and err:
                        lines = [ln.strip() for ln in bytes(err[-2048:]).decode("utf-8", "replace").splitlines() if ln.strip()]
                        if lines:
                            activity = lines[-1][:100]
                    if not activity:
                        elapsed_s = int(time.monotonic() - start)
                        activity = "正在读写项目与执行工具…" if project_dir is not None else f"AI 正在处理（{elapsed_s}s）…"
                    cur = (text, activity, tuple(tools))
                    if cur != last_sent:
                        last_sent = cur
                        try:
                            stream_callback(text, activity, tools)
                        except TypeError:
                            try: stream_callback(text, activity)
                            except Exception: pass
                        except Exception:
                            pass
            watcher = threading.Thread(target=watch, name=f"stream-{self.name}", daemon=True)
            watcher.start()
        expired = False
        try:
            p.wait(timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired:
            expired = True
            self._kill_group_and_children(p, win_job=win_job)
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: pass
        # The CLI may exit while a descendant still holds stdout/stderr open.
        # A completed invocation must not leave a background process behind.
        if not expired: self._kill_group_and_children(p, win_job=win_job)
        stop_watch.set()
        if watcher is not None: watcher.join(timeout=1)
        for t in threads: t.join(timeout=5)
        duration = time.monotonic() - start

        captured_session = ""
        captured_usage: dict | None = None
        captured_tools: list[str] | None = None
        if use_jsonl and out:
            parsed = parse_cli_jsonl(self.name, bytes(out))
            if parsed["parsed"]:
                output = parsed["text"]
                captured_session = parsed["session_id"]
                captured_usage = parsed["usage"] or None
                captured_tools = parsed["tools"] or None
            else:
                output = out.decode("utf-8", "replace")
        else:
            output = out.decode("utf-8", "replace")

        if captured_usage is None and stream_file is not None and stream_file.is_file():
            try:
                sf = json.loads(stream_file.read_text(encoding="utf-8"))
                if isinstance(sf.get("usage"), dict) and sf["usage"]:
                    captured_usage = sf["usage"]
            except (OSError, ValueError):
                pass

        stderr = err.decode("utf-8", "replace")
        if overflow[0]: output += "\n[stdout truncated at 4 MiB]"
        if overflow[1]: stderr += "\n[stderr truncated at 4 MiB]"
        if expired:
            return Result("timeout", output, stderr[-3000:], duration, session_id=captured_session, usage=captured_usage, tools=captured_tools)
        if any(overflow):
            return Result("failed", output, (stderr[-2800:] + "\nOutput exceeded 4 MiB limit")[-3000:], duration)
        if p.returncode == 0:
            if not output.strip():
                return Result("failed", output, (stderr[-2986:] + "\nempty output")[-3000:], duration)
            return Result("done", output, stderr[-3000:], duration, session_id=captured_session, usage=captured_usage, tools=captured_tools)
        if self.name == "minimax" or getattr(self, "worker_codes", False):
            return Result("needs_login" if p.returncode == 10 else "failed", output,
                          stderr[-3000:], duration, retryable=p.returncode == 11)
        tail = "\n".join((stderr + "\n" + output[-1500:]).splitlines()[-25:])
        if UNAVAILABLE_RE.search(tail):
            return Result("failed", output, stderr[-3000:], duration, disable_agent=True)
        if LOGIN_RE.search(tail):
            return Result("needs_login", output, stderr[-3000:], duration)
        return Result("failed", output, stderr[-3000:], duration, bool(NETWORK_RE.search(tail)))

    @staticmethod
    def _kill_group_and_children(p, win_job: WindowsProcessJob | None = None):
        if settings_mod._is_windows():
            if win_job is not None and win_job.terminate_and_close():
                return
            try:
                res = subprocess.run(
                    ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    return
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                p.kill()
            except OSError:
                pass
            return
        # Capture descendants before killing the parent; after it exits they may be reparented.
        children = set()
        try:
            listing = subprocess.run(["ps", "-axo", "pid=,ppid="], stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, timeout=3).stdout
            pairs = [tuple(map(int, line.split())) for line in listing.splitlines() if len(line.split()) == 2]
            frontier = {p.pid}
            while frontier:
                frontier = {pid for pid, ppid in pairs if ppid in frontier and pid not in children and pid != p.pid}
                children.update(frontier)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if hasattr(os, "killpg"):
            try:
                os.killpg(p.pid, sigkill)
            except (PermissionError, ProcessLookupError, OSError):
                pass
        for pid in children:
            try: os.kill(pid, sigkill)
            except (PermissionError, ProcessLookupError, OSError): pass
        try: p.kill()
        except (PermissionError, ProcessLookupError, OSError): pass


class MiniMaxAdapter(Adapter):
    def __init__(self, key_file: Path | None = None):
        self.key_file = key_file or Path.home() / ".config/agent-team-hub/minimax.env"
        super().__init__("minimax", settings_mod.worker_command("minimax", str(self.key_file)))

    def check(self) -> tuple[str, str]:
        ok, reason = settings_mod.check_local_secret_file(self.key_file)
        if not ok:
            if reason == "bad_mode":
                return "needs_login", "Check minimax.env permissions (600 required)"
            return "needs_login", "Check minimax.env"
        return "available", "MiniMax API entry configured; model access requires manual ping"

    def auth_check(self) -> tuple[str, str]:
        return self.check()


class OpenAICompatAdapter(Adapter):
    """Any OpenAI-compatible chat API. Text in, text out: no tools."""
    worker_codes = True

    def __init__(self, name: str, base_url: str, model: str, key_file: Path, protocol: str = "openai", auth: str = "bearer"):
        self.base_url, self.model, self.key_file = base_url, model, key_file
        options = ["--protocol", protocol, "--auth", auth] if (protocol, auth) != ("openai", "bearer") else []
        super().__init__(name, settings_mod.worker_command("openai", *options, str(key_file), base_url, model))

    def argv(self, prompt, workdir, images=None, project_dir=None, model: str = ""):
        prompt_path = workdir / f"{self.name}-prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        if not settings_mod._is_windows():
            prompt_path.chmod(0o600)
        return [*self.command, str(prompt_path), *[str(p) for p in images or []]]

    def check(self) -> tuple[str, str]:
        if re.match(r"^http://(localhost|127\.0\.0\.1|\[::1\])", self.base_url): return "available", f"本机 API {self.model}；用手动 ping 测试连接"
        ok, reason = settings_mod.check_local_secret_file(self.key_file)
        if not ok:
            if reason == "bad_mode":
                return "needs_login", "API Key 文件权限必须是 600"
            return "needs_login", "还没有填 API Key"
        return "available", f"API 已配置（{self.model}）；用手动 ping 测试连接"

    def auth_check(self) -> tuple[str, str]:
        return self.check()


class CliAdapter(Adapter):
    """Any non-interactive CLI the user installed and signed in to. {prompt} marks where the prompt goes; {model} is optional."""

    def __init__(self, name: str, template: str):
        self.template = template
        super().__init__(name, shlex.split(template))

    def argv(self, prompt, workdir, images=None, project_dir=None, model: str = ""):
        if images:   # CLI agents look at files themselves: hand them the attachment paths
            prompt += "\n\n本条消息附有图片，请用你的读文件/看图能力打开这些绝对路径后再发言；打不开就明确说没看到：\n" + "\n".join(map(str, images))
        m_val = str(model or "").strip()
        if m_val.startswith("-"):
            m_val = ""
        tokens: list[str] = []
        has_model_ph = any("{model}" in part for part in self.command)
        skip_next = False
        for i, part in enumerate(self.command):
            if skip_next:
                skip_next = False
                continue
            if not m_val and part in ("-m", "--model") and i + 1 < len(self.command) and self.command[i + 1] == "{model}":
                skip_next = True
                continue
            if not m_val and (part == "{model}" or part.startswith(("--model={model}", "-m={model}"))):
                continue
            if m_val and "{model}" in part:
                part = part.replace("{model}", m_val)
            tokens.append(part)
        if m_val and not has_model_ph and tokens:
            exe = Path(tokens[0]).name.lower()
            short_flag = exe in ("codex", "opencode", "droid", "grok")
            flag_pair = ["-m", m_val] if short_flag else ["--model", m_val]
            ins_at = 2 if len(tokens) > 1 and tokens[1] in ("exec", "run") else 1
            tokens = tokens[:ins_at] + flag_pair + tokens[ins_at:]
        if any("{prompt}" in part for part in tokens):
            return [part.replace("{prompt}", prompt) for part in tokens]
        return [*tokens, prompt]

    def check(self) -> tuple[str, str]:
        exe = self.command[0] if self.command else ""
        if not exe or not (shutil.which(exe) or Path(exe).expanduser().is_file()):
            return "unavailable", f"找不到命令 {exe or '（空）'}：先在终端装好并登录"
        return "available", "命令行工具已找到；用手动 ping 测试连接"

    def auth_check(self) -> tuple[str, str]:
        return self.check()


def custom_adapter(spec: dict, key_file: Path) -> Adapter:
    if spec["type"] == "openai":
        return OpenAICompatAdapter(spec["name"], spec["base_url"], spec["model"], key_file,
                                   spec.get("protocol") or "openai", spec.get("auth") or "bearer")
    return CliAdapter(spec["name"], spec["command"])


def production_adapters() -> dict[str, Adapter]:
    def locate(name: str, *fallbacks: str) -> str | None:
        # launchd starts with a bare PATH, so also look in the usual install places (incl. any nvm Node version)
        found = shutil.which(name)
        if found: return found
        for pattern in fallbacks:
            hits = sorted(Path("/").glob(pattern.lstrip("/"))) if any(c in pattern for c in "*?[") else [Path(pattern)]
            for hit in reversed(hits):
                if hit.exists(): return str(hit)
        return None
    home = Path.home()
    codex = locate("codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex", str(home / ".nvm/versions/node/*/bin/codex"))
    claude = locate("claude", str(home / ".local/bin/claude"), str(home / ".claude/local/claude"), "/opt/homebrew/bin/claude",
                    str(home / ".nvm/versions/node/*/bin/claude"))
    agy = locate("agy", str(home / ".local/bin/agy"), "/opt/homebrew/bin/agy")
    return {
        "codex": Adapter("codex", [codex, "exec"] if codex else None),
        "gemini": Adapter("gemini", [agy or str(home / ".local/bin/agy")]),
        "claude": Adapter("claude", [claude] if claude else None),
        "minimax": MiniMaxAdapter(),
    }


_DISCOVERED_MODELS: dict[str, list[dict[str, str]]] = {}
_CURATED_CLI_MODELS: dict[str, list[tuple[str, str]]] = {
    "claude": [
        ("opus", "Claude Opus（订阅最新旗舰）"),
        ("sonnet", "Claude Sonnet（均衡主力）"),
        ("haiku", "Claude Haiku（极速轻量）"),
        ("opusplan", "Opus 规划 + Sonnet 执行"),
        ("claude-opus-4-6", "claude-opus-4-6"),
        ("claude-sonnet-4-6", "claude-sonnet-4-6"),
        ("claude-haiku-4-5", "claude-haiku-4-5"),
    ],
    "minimax": [
        ("MiniMax-M4", "MiniMax-M4（最新旗舰多模态/推理）"),
        ("MiniMax-M3", "MiniMax-M3（旗舰看图/推理）"),
        ("MiniMax-M3.1-Flash", "MiniMax-M3.1-Flash（高速看图）"),
        ("MiniMax-M3.1-Flash-Preview", "MiniMax-M3.1-Flash-Preview"),
        ("MiniMax-M2.7", "MiniMax-M2.7"),
    ],
    "codex": [
        ("gpt-5.4", "GPT-5.4"),
        ("o3", "o3"),
        ("o4-mini", "o4-mini"),
    ],
    "gemini": [
        ("gemini-2.5-pro", "Gemini 2.5 Pro"),
        ("gemini-2.5-flash", "Gemini 2.5 Flash"),
    ],
    "qwen": [("qwen3-coder-plus", "Qwen3 Coder Plus"), ("qwen-max", "Qwen Max"), ("qwen-plus", "Qwen Plus")],
    "kimi": [("kimi-for-coding", "Kimi for Coding"), ("kimi-k2-5", "Kimi K2.5"), ("kimi-latest", "Kimi Latest")],
    "copilot": [("claude-sonnet-4.5", "Claude Sonnet 4.5"), ("claude-opus-4.5", "Claude Opus 4.5"), ("gpt-5", "GPT-5"), ("o3", "o3"), ("gemini-2.5-pro", "Gemini 2.5 Pro")],
    "cursor-agent": [("claude-4.5-sonnet", "Claude 4.5 Sonnet"), ("claude-4.5-opus", "Claude 4.5 Opus"), ("gpt-5", "GPT-5"), ("gemini-2.5-pro", "Gemini 2.5 Pro"), ("grok-4", "Grok 4")],
    "droid": [("claude-sonnet-4-5", "Claude Sonnet 4.5"), ("gpt-5", "GPT-5"), ("o3", "o3")],
    "grok": [("grok-4", "Grok 4"), ("grok-code-fast-1", "Grok Code Fast 1"), ("grok-3", "Grok 3")],
}


def _read_codex_local_models() -> tuple[str, list[dict[str, str]]]:
    codex_dir = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    native_default = ""
    try:
        cfg = tomllib.loads((codex_dir / "config.toml").read_text(encoding="utf-8"))
        if isinstance(cfg.get("model"), str):
            native_default = cfg["model"].strip()
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        pass
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    try:
        cache_files = sorted(codex_dir.glob("models_cache*.json"), key=lambda p: (p.name != "models_cache.json", p.name))
    except OSError:
        cache_files = []
    for cp in cache_files[:4]:
        try:
            raw = json.loads(cp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = raw.get("models", raw) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            continue
        for m in items:
            if not isinstance(m, dict):
                continue
            if m.get("visibility") == "hide":
                continue
            mid = str(m.get("slug") or m.get("id") or m.get("name") or "").strip()
            if not mid or mid.startswith("-") or mid in seen:
                continue
            seen.add(mid)
            disp = str(m.get("display_name") or mid).strip()
            found.append({"id": mid, "label": disp if disp != mid else mid})
    return native_default, found


def refresh_cli_models(exe_path: str, kind: str) -> list[dict[str, str]]:
    """Run non-interactive model listing (`agy models` or `opencode models`) and cache results."""
    if not exe_path or not (shutil.which(exe_path) or Path(exe_path).is_file()):
        return []
    try:
        p = subprocess.run(
            [exe_path, "models"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if p.returncode != 0:
        return []
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (p.stdout or "").splitlines():
        s = line.strip()
        if not s or s.lower().startswith(("fetching ", "available ", "model", "---")):
            continue
        if "\t" in s:
            mid, label = s.split("\t", 1)
            mid, label = mid.strip(), label.strip()
        else:
            parts = s.split(None, 1)
            mid = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else mid
        if not mid or mid.startswith("-") or " " in mid or mid in seen:
            continue
        seen.add(mid)
        items.append({"id": mid, "label": label})
    if items:
        _DISCOVERED_MODELS[kind] = items[:120]
    return items[:120]


def discover_agent_models(agent_name: str, adapter: Adapter | None, custom_spec: dict | None = None,
                          saved_ids: list[str] | tuple[str, ...] = (), live_refresh: bool = False) -> dict:
    """Return {"native_default": str, "models": [{"id": str, "label": str}, ...]} without touching secrets."""
    native_default = ""
    raw_items: list[dict[str, str]] = []
    exe_name = Path(adapter.command[0]).name.lower() if (adapter and adapter.command) else ""

    if agent_name == "codex" or exe_name == "codex":
        native_default, local_codex = _read_codex_local_models()
        raw_items.extend(local_codex)
        if not local_codex:
            raw_items.extend({"id": k, "label": v} for k, v in _CURATED_CLI_MODELS["codex"])
        try:
            import providers as _prov_mod
            raw_items.extend(_prov_mod.catalog_models_for("codex", custom_spec))
        except Exception:
            pass
    elif agent_name == "gemini" or exe_name == "agy":
        if live_refresh and adapter and adapter.command:
            refresh_cli_models(adapter.command[0], "agy")
        cached = _DISCOVERED_MODELS.get("agy") or []
        raw_items.extend(cached if cached else [{"id": k, "label": v} for k, v in _CURATED_CLI_MODELS["gemini"]])
        try:
            import providers as _prov_mod
            raw_items.extend(_prov_mod.catalog_models_for("gemini", custom_spec))
        except Exception:
            pass
    elif agent_name == "claude" or exe_name == "claude":
        raw_items.extend({"id": k, "label": v} for k, v in _CURATED_CLI_MODELS["claude"])
        try:
            import providers as _prov_mod
            raw_items.extend(_prov_mod.catalog_models_for("claude", custom_spec))
        except Exception:
            pass
    elif agent_name == "minimax":
        native_default = "MiniMax-M3"
        raw_items.extend(_DISCOVERED_MODELS.get("api:minimax") or [])
        try:
            import providers as _prov_mod
            raw_items.extend(_prov_mod.catalog_models_for("minimax", custom_spec))
        except Exception:
            pass
        raw_items.extend({"id": k, "label": v} for k, v in _CURATED_CLI_MODELS["minimax"])
    elif custom_spec and custom_spec.get("type") == "openai":
        native_default = str(custom_spec.get("model") or "").strip()
        if native_default:
            raw_items.append({"id": native_default, "label": f"{native_default}（已配默认）"})
        cached = _DISCOVERED_MODELS.get(f"api:{agent_name}") or []
        raw_items.extend(cached)
        prov_id = str(custom_spec.get("provider") or agent_name).strip()
        try:
            import providers as _prov_mod
            raw_items.extend(_prov_mod.catalog_models_for(agent_name, custom_spec))
            for p in _prov_mod.PROVIDERS:
                if p.get("id") == prov_id or p.get("name") == agent_name or (p.get("base_url") and p["base_url"] == custom_spec.get("base_url")):
                    for pm in p.get("models") or ():
                        raw_items.append({"id": str(pm), "label": str(pm)})
        except Exception:
            pass
    else:
        if exe_name == "opencode":
            if live_refresh and adapter and adapter.command:
                refresh_cli_models(adapter.command[0], f"cli:{agent_name}")
            raw_items.extend(_DISCOVERED_MODELS.get(f"cli:{agent_name}") or [])
        for k, v in _CURATED_CLI_MODELS.get(exe_name, []):
            raw_items.append({"id": k, "label": v})
        try:
            import providers as _prov_mod
            raw_items.extend(_prov_mod.catalog_models_for(agent_name, custom_spec))
            if custom_spec:
                prov_id = str(custom_spec.get("provider") or "").strip()
                for p in _prov_mod.PROVIDERS:
                    if p.get("id") == prov_id:
                        for pm in p.get("models") or ():
                            raw_items.append({"id": str(pm), "label": str(pm)})
        except Exception:
            pass

    # Merge user-saved / previously used model IDs at the front or deduplicated
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for sid in saved_ids or ():
        s = str(sid or "").strip()
        if s and not s.startswith("-") and s not in seen_ids:
            seen_ids.add(s)
            existing = next((x for x in raw_items if x["id"] == s), None)
            out.append(existing or {"id": s, "label": s})
    for it in raw_items:
        mid = it["id"]
        if mid not in seen_ids:
            seen_ids.add(mid)
            out.append(it)
    return {"native_default": native_default, "models": out[:150]}
