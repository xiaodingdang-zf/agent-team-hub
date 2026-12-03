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
import hmac
import json
import os
import runpy
import secrets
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


def _safe_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def dispatch_worker(kind: str, worker_args: list[str]) -> int:
    """In-process dispatcher for frozen --run-worker <kind> invocations.
    Preserves argv, stdin/stdout/stderr, exit codes, and secret-not-in-argv boundaries.
    """
    prev_argv = sys.argv
    try:
        if kind == "claude-read-guard":
            import claude_read_guard
            sys.argv = ["claude_read_guard.py", *worker_args]
            return int(claude_read_guard.main())
        if kind == "minimax":
            import minimax_worker
            sys.argv = ["minimax_worker.py", *worker_args]
            return int(minimax_worker.main())
        if kind == "openai":
            import openai_worker
            sys.argv = ["openai_worker.py", *worker_args]
            return int(openai_worker.main())
        if kind == "fake-agent":
            fake_path = hub_mod.resource_root() / "tests" / "fake_agent.py"
            sys.argv = [str(fake_path), *worker_args]
            try:
                runpy.run_path(str(fake_path), run_name="__main__")
                return 0
            except SystemExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        print(f"Unknown worker kind: {kind}", file=sys.stderr)
        return 2
    finally:
        sys.argv = prev_argv


class DesktopInstanceConflictError(RuntimeError):
    """Raised when another desktop instance already owns the same normalized data directory."""


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if hub_mod._is_windows():
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            return res.returncode == 0 and str(pid) in (res.stdout or "")
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _verify_hub_instance(
    url: str,
    expected_data_dir: Path,
    expected_instance_id: str = "",
    expected_server_pid: int = 0,
    timeout: float = 1.0,
) -> bool:
    """Verify that url serves THIS Agent Team Hub instance for expected_data_dir (defeats unrelated 200 & PID reuse)."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/state", timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return False
    if not isinstance(data, dict):
        return False
    meta = data.get("instance_meta")
    if not isinstance(meta, dict):
        return False
    if meta.get("service") != "agent-team-hub":
        return False
    raw_dir = str(meta.get("data_dir") or "").strip()
    if not raw_dir:
        return False
    try:
        if Path(raw_dir).resolve() != expected_data_dir.resolve():
            return False
    except OSError:
        return False
    if expected_instance_id:
        got_id = str(meta.get("instance_id") or "")
        if not got_id or not hmac.compare_digest(got_id, expected_instance_id):
            return False
    if expected_server_pid:
        try:
            if int(meta.get("pid") or 0) != int(expected_server_pid):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _http_state_ok(url: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/state", timeout=timeout) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError):
        return False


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
                port = _safe_int(data.get("port"), 0) if isinstance(data, dict) else 0
                host = str(data.get("host") or "") if isinstance(data, dict) else ""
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
    LOCK_FILENAME = ".desktop-instance.lock"
    SERVER_LOCK_FILENAME = ".hub-server.lock"
    STARTUP_LOCK_FILENAME = ".hub-startup.lock"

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
        graceful_timeout: float = 5.0,
        reuse_existing: bool = True,
        on_before_reclaim: Callable[[], None] | None = None,
        on_after_popen: Callable[[], None] | None = None,
    ):
        self.preferred_port = int(preferred_port)
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else settings_mod.default_data_dir().resolve()
        self.config_dir = Path(config_dir).expanduser().resolve() if config_dir is not None else None
        self.open_browser = bool(open_browser)
        self.browser_opener = browser_opener
        self.fake_agents = bool(fake_agents)
        self.startup_timeout = float(startup_timeout)
        self.graceful_timeout = float(graceful_timeout)
        self.reuse_existing = bool(reuse_existing)
        self._on_before_reclaim = on_before_reclaim
        self._on_after_popen = on_after_popen
        self._proc: subprocess.Popen | None = None
        self._ready_dir: tempfile.TemporaryDirectory[str] | None = None
        self._lock_path: Path = self.data_dir / self.LOCK_FILENAME
        self._server_lock_path: Path = self.data_dir / self.SERVER_LOCK_FILENAME
        self._startup_lock_path: Path = self.data_dir / self.STARTUP_LOCK_FILENAME
        self._lock_token: str = secrets.token_hex(16)
        self._owns_lock: bool = False
        self.reused_existing: bool = False
        self.last_cleanup_ok: bool = True
        self.actual_port: int = 0
        self.url: str = ""
        self.child_pid: int = 0
        self.instance_id: str = ""

    def _initial_lock_payload(self) -> dict:
        return {
            "lock_token": self._lock_token,
            "launcher_pid": os.getpid(),
            "server_pid": 0,
            "instance_id": "",
            "host": "127.0.0.1",
            "port": 0,
            "url": "",
            "data_dir": str(self.data_dir),
            "created_at": time.time(),
        }

    def _write_lock_atomic(self, payload: dict) -> None:
        hub_mod._write_private_json_atomic(self._lock_path, payload)

    def _read_lock(self) -> dict | None:
        try:
            raw = json.loads(self._lock_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except (OSError, ValueError):
            return None

    def _try_verify_existing(self, info: dict | None) -> bool:
        if not info:
            return False
        s_pid = _safe_int(info.get("server_pid"), 0)
        l_pid = _safe_int(info.get("launcher_pid"), 0)
        port = _safe_int(info.get("port"), 0)
        host = str(info.get("host") or "")
        inst_id = str(info.get("instance_id") or "")
        url = str(info.get("url") or (f"http://127.0.0.1:{port}/" if port else ""))
        if not (host == "127.0.0.1" and 1 <= port <= 65535 and inst_id and (_pid_alive(s_pid) or _pid_alive(l_pid))):
            return False
        if not _verify_hub_instance(url, self.data_dir, expected_instance_id=inst_id, expected_server_pid=s_pid):
            return False
        if self.reuse_existing:
            self._owns_lock = False
            self.reused_existing = True
            self.actual_port = port
            self.url = url
            self.child_pid = s_pid
            self.instance_id = inst_id
            return True
        raise DesktopInstanceConflictError(
            f"Another Agent Team Hub instance is already running for {self.data_dir} at {url}"
        )

    def _acquire_kernel_ownership(self) -> tuple[int | None, bool]:
        """Acquire kernel-enforced exclusive OS file lock on .hub-server.lock (never unlinked).
        Returns (lock_fd, False) when this launcher exclusively owns startup & must spawn Hub,
        or (None, True) when an existing live Hub instance was verified and safely reused.
        Raises DesktopInstanceConflictError if a live holder cannot be verified or reuse_existing=False.
        """
        existed = self.data_dir.exists()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not existed and getattr(sys, "frozen", False) and not hub_mod._is_windows():
            os.chmod(self.data_dir, 0o700)

        if self._on_before_reclaim is not None:
            self._on_before_reclaim()

        wait_deadline = time.monotonic() + min(self.startup_timeout, 8.0)
        while True:
            fd = hub_mod._acquire_os_file_lock(self._server_lock_path)
            if fd is not None:
                # We exclusively hold the kernel lock on .hub-server.lock.
                # Still inspect any existing metadata file so a live unverified PID / spoofed service is never ignored.
                retry_live_unverified = False
                try:
                    info = self._read_lock()
                    if info is not None:
                        if self._try_verify_existing(info):
                            os.close(fd)
                            return None, True
                        l_pid = _safe_int(info.get("launcher_pid"), 0)
                        s_pid = _safe_int(info.get("server_pid"), 0)
                        if (l_pid and l_pid != os.getpid() and _pid_alive(l_pid)) or (s_pid and _pid_alive(s_pid)):
                            if time.monotonic() >= wait_deadline:
                                raise DesktopInstanceConflictError(
                                    f"Metadata references live PID (launcher_pid={l_pid}, server_pid={s_pid}) for {self.data_dir}, "
                                    "and service identity could not be verified; refusing to reuse or start a second scheduler"
                                )
                            os.close(fd)
                            retry_live_unverified = True
                except BaseException:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
                if retry_live_unverified:
                    time.sleep(0.1)
                    continue
                self._owns_lock = True
                return fd, False

            # Kernel lock is currently held by another live launcher OR surviving Hub child process!
            # NEVER unlink the lock file; wait for the live Hub to publish & verify its metadata.
            info = self._read_lock()
            if self._try_verify_existing(info):
                return None, True
            if time.monotonic() >= wait_deadline:
                raise DesktopInstanceConflictError(
                    f"Another live Agent Team Hub launcher or server holds kernel lock {self._server_lock_path} "
                    f"for {self.data_dir}, and service identity could not be verified; refusing to start a second scheduler"
                )
            time.sleep(0.05)

    def _release_instance_lock(self) -> None:
        if not self._owns_lock:
            return
        self._owns_lock = False
        cur_info = self._read_lock()
        if not cur_info:
            return
        if str(cur_info.get("lock_token") or "") != self._lock_token:
            return
        if _safe_int(cur_info.get("launcher_pid"), 0) != os.getpid():
            return
        try:
            self._lock_path.unlink()
        except OSError:
            pass

    def _build_child_argv(self, requested_port: int, ready_file: Path, lock_fd: int | None = None) -> list[str]:
        if getattr(sys, "frozen", False):
            base = [sys.executable, "--run-server"]
        else:
            base = [sys.executable, str(hub_mod.resource_root() / "hub.py")]
        argv = base + [
            "--host", "127.0.0.1",
            "--port", str(requested_port),
            "--root", str(self.data_dir),
            "--ready-file", str(ready_file),
            "--instance-info-file", str(self._lock_path),
        ]
        if lock_fd is not None and not hub_mod._is_windows():
            argv += ["--instance-lock-fd", str(lock_fd)]
        else:
            argv += ["--instance-lock-file", str(self._server_lock_path)]
        if self.fake_agents:
            argv.append("--fake-agents")
        return argv

    def _acquire_windows_startup_lock(self) -> int:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.startup_timeout
        while True:
            fd = hub_mod._acquire_os_file_lock(self._startup_lock_path)
            if fd is not None:
                return fd
            if time.monotonic() >= deadline:
                raise DesktopInstanceConflictError(
                    f"Timed out waiting for Windows startup lock {self._startup_lock_path} for {self.data_dir}"
                )
            time.sleep(0.05)

    def start(self) -> str:
        if self._proc is not None and self._proc.poll() is None:
            return self.url
        startup_lock_fd: int | None = None
        if hub_mod._is_windows():
            startup_lock_fd = self._acquire_windows_startup_lock()
        try:
            lock_fd, reused = self._acquire_kernel_ownership()
            if reused:
                if self.open_browser:
                    self.browser_opener(self.url)
                return self.url
            self._ready_dir = tempfile.TemporaryDirectory(prefix="ath_desktop_")
            ready_file = Path(self._ready_dir.name) / "ready.json"
            requested_port = choose_launch_port(self.preferred_port)
            env = dict(os.environ)
            env["AGENT_HUB_DATA_DIR"] = str(self.data_dir)
            if self.config_dir is not None:
                env["AGENT_HUB_CONFIG"] = str(self.config_dir)
            if self.fake_agents:
                env["HUB_TEST_MODE"] = "1"
            try:
                self._write_lock_atomic(self._initial_lock_payload())
                popen_kwargs: dict = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                    "env": env,
                }
                if hub_mod._is_windows():
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    if lock_fd is not None:
                        os.close(lock_fd)
                        lock_fd = None
                    argv = self._build_child_argv(requested_port, ready_file, lock_fd=None)
                else:
                    assert lock_fd is not None
                    os.set_inheritable(lock_fd, True)
                    popen_kwargs["pass_fds"] = (lock_fd,)
                    argv = self._build_child_argv(requested_port, ready_file, lock_fd=lock_fd)
                self._proc = subprocess.Popen(argv, **popen_kwargs)
                self.child_pid = self._proc.pid
                # Parent immediately closes its copy of lock_fd; child Hub now continuously holds the kernel lock!
                if lock_fd is not None:
                    os.close(lock_fd)
                    lock_fd = None
                init_payload = self._initial_lock_payload()
                init_payload["server_pid"] = self._proc.pid
                self._write_lock_atomic(init_payload)
                if self._on_after_popen is not None:
                    self._on_after_popen()
                info = wait_for_ready_file(ready_file, self._proc, timeout=self.startup_timeout)
                self.actual_port = int(info["port"])
                self.instance_id = str(info.get("instance_id") or "")
                self.url = f"http://127.0.0.1:{self.actual_port}/"
                wait_for_http_ready(self.url, proc=self._proc, timeout=self.startup_timeout)
                self._write_lock_atomic(
                    {
                        "lock_token": self._lock_token,
                        "launcher_pid": os.getpid(),
                        "server_pid": self.child_pid,
                        "instance_id": self.instance_id,
                        "host": "127.0.0.1",
                        "port": self.actual_port,
                        "url": self.url,
                        "data_dir": str(self.data_dir),
                        "created_at": time.time(),
                    }
                )
            except Exception:
                if lock_fd is not None:
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass
                self.stop()
                raise
        finally:
            if startup_lock_fd is not None:
                try:
                    os.close(startup_lock_fd)
                except OSError:
                    pass
        if self.open_browser:
            self.browser_opener(self.url)
        return self.url

    def stop(self) -> bool:
        proc = self._proc
        self._proc = None
        cleanup_ok = True
        if proc is not None:
            if proc.poll() is None:
                # Step 1: Request graceful Hub shutdown first (CTRL_BREAK_EVENT on Windows, SIGTERM on POSIX)
                try:
                    if hub_mod._is_windows():
                        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
                        if ctrl_break is not None:
                            proc.send_signal(ctrl_break)
                        else:
                            proc.terminate()
                    else:
                        proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=self.graceful_timeout)
                except subprocess.TimeoutExpired:
                    # Step 2: Timeout fallback -> scoped termination of THIS instance's process tree only
                    tree_ok = hub_mod._terminate_pid_tree(proc.pid)
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except (OSError, subprocess.TimeoutExpired):
                            cleanup_ok = False
                    if proc.poll() is None or not tree_ok:
                        cleanup_ok = False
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
        self._release_instance_lock()
        self.last_cleanup_ok = cleanup_ok
        return cleanup_ok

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
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "--run-server":
        hub_mod.main(raw[1:])
        return 0
    if len(raw) >= 2 and raw[0] == "--run-worker":
        return dispatch_worker(raw[1], raw[2:])
    parser = argparse.ArgumentParser(description="Launch Agent Team Hub desktop session on 127.0.0.1")
    parser.add_argument("--version", action="version", version="agent-team-hub")
    parser.add_argument("--port", type=int, default=8787, help="Preferred 127.0.0.1 port (auto-falls back if occupied)")
    parser.add_argument("--root", type=Path, default=None, help="Writable runtime data directory (defaults to OS user data dir)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the system browser after startup")
    parser.add_argument("--no-reuse", action="store_true", help="Fail instead of reusing an already running instance for the same data dir")
    parser.add_argument("--fake-agents", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(raw)

    launcher = DesktopLauncher(
        preferred_port=args.port,
        data_dir=args.root,
        open_browser=not args.no_browser,
        fake_agents=args.fake_agents,
        reuse_existing=not args.no_reuse,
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
