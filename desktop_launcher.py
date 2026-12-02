"""Desktop launcher for Agent Team Hub (zero third-party runtime dependencies).

Desktop startup contract:
1. Loopback-only: always binds 127.0.0.1 (never 0.0.0.0).
2. Conflict-free: avoids colliding with an existing 127.0.0.1:8787 service by falling back to an OS-assigned free port.
3. Ready-before-open: discovers the actual bound port via --ready-file and waits for GET /api/state -> HTTP 200 before opening the system browser.
4. Scoped cleanup: closing the launcher terminates ONLY the child server process it spawned, never touching pre-existing services.
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Callable

import hub as hub_mod
import settings as settings_mod


def is_loopback_port_in_use(port: int) -> bool:
    if port <= 0 or port > 65535:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as binder:
        try:
            binder.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def choose_launch_port(preferred_port: int = 8787) -> int:
    """Return preferred_port if free on 127.0.0.1, otherwise 0 (OS-assigned ephemeral loopback port)."""
    if preferred_port <= 0:
        return 0
    return 0 if is_loopback_port_in_use(preferred_port) else preferred_port


def wait_for_ready_file(ready_file: Path, proc: subprocess.Popen, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Hub process exited early with code {proc.returncode}")
        if ready_file.is_file():
            try:
                data = json.loads(ready_file.read_text(encoding="utf-8"))
                port = int(data.get("port") or 0)
                host = str(data.get("host") or "")
                if host == "127.0.0.1" and 1 <= port <= 65535:
                    return data
            except (OSError, ValueError, TypeError):
                pass
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for ready file {ready_file}")


def wait_for_http_ready(url: str, proc: subprocess.Popen | None = None, timeout: float = 15.0) -> None:
    state_url = url.rstrip("/") + "/api/state"
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"Hub process exited with code {proc.returncode} before HTTP became ready")
        try:
            with urllib.request.urlopen(state_url, timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except (OSError, urllib.error.URLError) as exc:
            last_err = str(exc)
        time.sleep(0.08)
    raise TimeoutError(f"Timed out waiting for {state_url} (last error: {last_err})")


class DesktopLauncher:
    def __init__(
        self,
        *,
        preferred_port: int = 8787,
        data_dir: Path | None = None,
        config_dir: Path | None = None,
        open_browser: bool = True,
        browser_opener: Callable[[str], object] = webbrowser.open,
        fake_agents: bool = False,
        startup_timeout: float = 15.0,
    ):
        self.preferred_port = int(preferred_port)
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else settings_mod.default_data_dir().resolve()
        self.config_dir = Path(config_dir).expanduser().resolve() if config_dir is not None else None
        self.open_browser = bool(open_browser)
        self.browser_opener = browser_opener
        self.fake_agents = bool(fake_agents)
        self.startup_timeout = float(startup_timeout)
        self._proc: subprocess.Popen | None = None
        self._ready_dir: tempfile.TemporaryDirectory[str] | None = None
        self.actual_port: int = 0
        self.url: str = ""
        self.child_pid: int = 0

    def _build_child_argv(self, requested_port: int, ready_file: Path) -> list[str]:
        if getattr(sys, "frozen", False):
            base = [sys.executable, "--run-server"]
        else:
            base = [sys.executable, str(hub_mod.resource_root() / "hub.py")]
        argv = base + [
            "--host", "127.0.0.1",
            "--port", str(requested_port),
            "--root", str(self.data_dir),
            "--ready-file", str(ready_file),
        ]
        if self.fake_agents:
            argv.append("--fake-agents")
        return argv

    def start(self) -> str:
        if self._proc is not None and self._proc.poll() is None:
            return self.url
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._ready_dir = tempfile.TemporaryDirectory(prefix="ath_desktop_")
        ready_file = Path(self._ready_dir.name) / "ready.json"
        requested_port = choose_launch_port(self.preferred_port)
        env = dict(os.environ)
        env["AGENT_HUB_DATA_DIR"] = str(self.data_dir)
        if self.config_dir is not None:
            env["AGENT_HUB_CONFIG"] = str(self.config_dir)
        if self.fake_agents:
            env["HUB_TEST_MODE"] = "1"
        argv = self._build_child_argv(requested_port, ready_file)
        popen_kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self._proc = subprocess.Popen(argv, **popen_kwargs)
        self.child_pid = self._proc.pid
        try:
            info = wait_for_ready_file(ready_file, self._proc, timeout=self.startup_timeout)
            self.actual_port = int(info["port"])
            self.url = f"http://127.0.0.1:{self.actual_port}/"
            wait_for_http_ready(self.url, proc=self._proc, timeout=self.startup_timeout)
        except Exception:
            self.stop()
            raise
        if self.open_browser:
            self.browser_opener(self.url)
        return self.url

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    if os.name == "nt":
                        try:
                            subprocess.run(
                                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=5,
                            )
                        except (OSError, subprocess.SubprocessError):
                            pass
                    try:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if self._ready_dir is not None:
            try:
                self._ready_dir.cleanup()
            except OSError:
                pass
            self._ready_dir = None

    def wait(self) -> int:
        if self._proc is None:
            return 0
        return self._proc.wait()

    def __enter__(self) -> "DesktopLauncher":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch Agent Team Hub desktop session on 127.0.0.1")
    parser.add_argument("--port", type=int, default=8787, help="Preferred 127.0.0.1 port (auto-falls back if occupied)")
    parser.add_argument("--root", type=Path, default=None, help="Writable runtime data directory (defaults to OS user data dir)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the system browser after startup")
    parser.add_argument("--fake-agents", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    launcher = DesktopLauncher(
        preferred_port=args.port,
        data_dir=args.root,
        open_browser=not args.no_browser,
        fake_agents=args.fake_agents,
    )
    atexit.register(launcher.stop)

    def _handle_signal(signum, frame):
        launcher.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is not None:
        signal.signal(sigbreak, _handle_signal)

    url = launcher.start()
    print(f"[Agent Team Hub Desktop] Ready on {url} (pid={launcher.child_pid}, data={launcher.data_dir})", flush=True)
    try:
        return launcher.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        launcher.stop()


if __name__ == "__main__":
    raise SystemExit(main())
