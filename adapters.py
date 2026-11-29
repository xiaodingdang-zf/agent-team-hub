"""Non-interactive, bounded CLI adapters. No credential handling lives here."""
from __future__ import annotations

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


class Adapter:
    def __init__(self, name: str, command: list[str] | None, timeout: int = 600):
        self.name, self.command, self.timeout = name, command, timeout

    def check(self) -> tuple[str, str]:
        if not self.command or not shutil.which(self.command[0]):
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

    def argv(self, prompt: str, workdir: Path, images: list[Path] | None = None, project_dir: Path | None = None) -> list[str]:
        images = images or []
        if project_dir is not None and self.name in ("codex", "gemini", "claude"):
            return self.dev_argv(prompt, Path(project_dir))
        if self.name == "codex":
            overrides = self._codex_mcp_overrides()
            return [*self.command, *overrides, "--sandbox", "workspace-write", "--skip-git-repo-check", "--ephemeral", "-C", str(workdir), prompt, *[arg for path in images for arg in ("-i", str(path))]]
        if self.name == "gemini":
            if images:
                # agy --print has no image flag; it views files itself. Expose only this task's attachment folder.
                note = ("\n\n本条消息附有图片。请用你的查看文件工具（只读）逐张打开下面这些绝对路径，依据实际看到的内容发言；"
                        "不要运行任何终端命令，不要读取其他文件。打不开时明确说明未看到图片：\n" + "\n".join(map(str, images)))
                return [*self.command, "--print", prompt + note, "--add-dir", str(images[0].parent),
                        "--disable-slash-commands", "--output-format", "text", "--print-timeout", "540s"]
            return [*self.command, "--print", prompt,
                    "--disable-slash-commands", "--output-format", "text", "--print-timeout", "540s"]
        if self.name == "claude":
            image_note = "\n仅可用 Read 读取本条消息列出的图片路径：\n" + "\n".join(map(str, images)) if images else ""
            guard = shlex.join([sys.executable, str(Path(__file__).with_name("claude_read_guard.py")), str(images[0].parent)]) + " || exit 2" if images else ""
            settings = json.dumps({"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": guard}]}]}}) if images else ""
            # Prevent @file expansion, which occurs before PreToolUse hooks.
            return [*self.command, "-p", prompt.replace("@", "＠") + image_note, "--append-system-prompt",
                    f"你是{OWNER_NAME}本地 agent 团队的成员，任务包括内容选题、文案、复核与讨论，不限于编程；直接用中文给出实质回答。",
                    "--permission-mode", "dontAsk", "--tools", "Read" if images else "", *(["--allowedTools", f"Read(/{images[0].parent}/*)", "--setting-sources", "", "--strict-mcp-config", "--settings", settings] if images else []), "--disable-slash-commands", "--no-session-persistence"]
        if self.name == "minimax":
            prompt_path = workdir / "minimax-prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            prompt_path.chmod(0o600)
            return [*self.command, str(prompt_path), *[str(p) for p in images]]
        return [*self.command, prompt]

    def dev_argv(self, prompt: str, project_dir: Path) -> list[str]:
        """Dev mode: real tools, working root = project_dir (validated by the hub)."""
        if self.name == "codex":
            return [*self.command, *self._codex_mcp_overrides(), "-c", "sandbox_workspace_write.network_access=true",
                    "--sandbox", "workspace-write", "--skip-git-repo-check", "--ephemeral", "-C", str(project_dir), prompt]
        if self.name == "gemini":
            # accept-edits auto-approves file edits only; --sandbox restricts terminal use. No skip-permissions.
            return [*self.command, "--print", prompt, "--mode", "accept-edits", "--sandbox", "--add-dir", str(project_dir),
                    "--disable-slash-commands", "--output-format", "text", "--print-timeout", f"{DEV_PRINT_TIMEOUT}s"]
        if self.name == "claude":
            return [*self.command, "-p", prompt.replace("@", "＠"), "--append-system-prompt",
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

    def run(self, prompt: str, workdir: Path, timeout: int | None = None, pid_callback=None, images: list[Path] | None = None,
            project_dir: Path | None = None) -> Result:
        if self.command is None:
            return Result("failed", "", "Manual agent has no CLI", 0)
        workdir.mkdir(parents=True, exist_ok=True)
        if self.name not in DEV_AGENTS: project_dir = None
        cwd = Path(project_dir) if project_dir is not None else workdir
        if project_dir is not None: cwd.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        out, err = bytearray(), bytearray()
        overflow = [False, False]
        try:
            env = os.environ.copy()
            env.pop("MINIMAX_API_KEY", None)
            argv = self.argv(prompt, workdir, images, project_dir) if project_dir is not None else self.argv(prompt, workdir, images)
            p = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                 env=env)
        except OSError as exc:
            return Result("failed", "", f"Spawn failed: {type(exc).__name__}", time.monotonic() - start)
        if pid_callback:
            pid_callback(p.pid)

        def drain(pipe, buf, index):
            while True:
                block = pipe.read(65536)
                if not block:
                    break
                space = MAX_CAPTURE - len(buf)
                if len(block) > space: overflow[index] = True
                if space > 0: buf.extend(block[:space])
            pipe.close()

        threads = [threading.Thread(target=drain, args=(p.stdout, out, 0), daemon=True),
                   threading.Thread(target=drain, args=(p.stderr, err, 1), daemon=True)]
        for t in threads: t.start()
        expired = False
        try:
            p.wait(timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired:
            expired = True
            self._kill_group_and_children(p)
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: pass
        # The CLI may exit while a descendant still holds stdout/stderr open.
        # A completed invocation must not leave a background process behind.
        if not expired: self._kill_group_and_children(p)
        for t in threads: t.join(timeout=5)
        duration = time.monotonic() - start
        output = out.decode("utf-8", "replace")
        stderr = err.decode("utf-8", "replace")
        if overflow[0]: output += "\n[stdout truncated at 4 MiB]"
        if overflow[1]: stderr += "\n[stderr truncated at 4 MiB]"
        if expired:
            return Result("timeout", output, stderr[-3000:], duration)
        if any(overflow):
            return Result("failed", output, (stderr[-2800:] + "\nOutput exceeded 4 MiB limit")[-3000:], duration)
        if p.returncode == 0:
            if not output.strip():
                return Result("failed", output, (stderr[-2986:] + "\nempty output")[-3000:], duration)
            return Result("done", output, stderr[-3000:], duration)
        if self.name == "minimax" or getattr(self, "worker_codes", False):
            return Result("needs_login" if p.returncode == 10 else "failed", output,
                          stderr[-3000:], duration, retryable=p.returncode == 11)
        tail = "\n".join(stderr.splitlines()[-20:])
        if UNAVAILABLE_RE.search(tail):
            return Result("failed", output, stderr[-3000:], duration, disable_agent=True)
        if LOGIN_RE.search(tail):
            return Result("needs_login", output, stderr[-3000:], duration)
        return Result("failed", output, stderr[-3000:], duration, bool(NETWORK_RE.search(tail)))

    @staticmethod
    def _kill_group_and_children(p):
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
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (PermissionError, ProcessLookupError):
            pass
        for pid in children:
            try: os.kill(pid, signal.SIGKILL)
            except (PermissionError, ProcessLookupError): pass
        try: p.kill()
        except (PermissionError, ProcessLookupError): pass


class MiniMaxAdapter(Adapter):
    def __init__(self, key_file: Path | None = None):
        self.key_file = key_file or Path.home() / ".config/agent-team-hub/minimax.env"
        super().__init__("minimax", [sys.executable, str(Path(__file__).with_name("minimax_worker.py")), str(self.key_file)])

    def check(self) -> tuple[str, str]:
        try:
            st = self.key_file.stat()
            if not self.key_file.is_file() or (st.st_mode & 0o777) != 0o600:
                return "needs_login", "Check minimax.env permissions (600 required)"
        except OSError:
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
        super().__init__(name, [sys.executable, str(Path(__file__).with_name("openai_worker.py")), *options, str(key_file), base_url, model])

    def argv(self, prompt, workdir, images=None, project_dir=None):
        prompt_path = workdir / f"{self.name}-prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        prompt_path.chmod(0o600)
        return [*self.command, str(prompt_path), *[str(p) for p in images or []]]

    def check(self) -> tuple[str, str]:
        if re.match(r"^http://(localhost|127\.0\.0\.1|\[::1\])", self.base_url): return "available", f"本机 API {self.model}；用手动 ping 测试连接"
        try:
            if (self.key_file.stat().st_mode & 0o777) != 0o600: return "needs_login", "API Key 文件权限必须是 600"
        except OSError:
            return "needs_login", "还没有填 API Key"
        return "available", f"API 已配置（{self.model}）；用手动 ping 测试连接"

    def auth_check(self) -> tuple[str, str]:
        return self.check()


class CliAdapter(Adapter):
    """Any non-interactive CLI the user installed and signed in to. {prompt} marks where the prompt goes."""

    def __init__(self, name: str, template: str):
        self.template = template
        super().__init__(name, shlex.split(template))

    def argv(self, prompt, workdir, images=None, project_dir=None):
        if images:   # CLI agents look at files themselves: hand them the attachment paths
            prompt += "\n\n本条消息附有图片，请用你的读文件/看图能力打开这些绝对路径后再发言；打不开就明确说没看到：\n" + "\n".join(map(str, images))
        if any("{prompt}" in part for part in self.command):
            return [part.replace("{prompt}", prompt) for part in self.command]
        return [*self.command, prompt]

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
