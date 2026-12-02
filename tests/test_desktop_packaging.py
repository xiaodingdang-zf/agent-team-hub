"""Offline tests for desktop packaging checkpoint 1:
1. Read-only resource dir vs writable user data dir separation (macOS / Windows / Linux) & frozen-mode guard.
2. Windows startup/shutdown compatibility paths (no POSIX 0o600 false fail-closed, no killpg/SIGKILL crash).
3. Desktop startup contract (127.0.0.1 only, conflict-free port fallback, HTTP ready before browser open, scoped cleanup).
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import desktop_launcher
import hub as hub_mod
import settings as settings_mod
from adapters import Adapter


FAKE = str(Path(__file__).resolve().parent / "fake_agent.py")


class _DummyPreexistingHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"preexisting": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class DesktopPackagingCheckpoint1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ath_desk_cp1_")
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_data_dirs_for_macos_windows_linux_and_overrides(self):
        fake_home = Path("/tmp/fake_user_home")

        # macOS
        self.assertEqual(
            settings_mod.default_data_dir(platform_name="darwin", env={}, home=fake_home),
            fake_home / "Library" / "Application Support" / "agent-team-hub",
        )
        # Windows with LOCALAPPDATA and fallback without LOCALAPPDATA
        self.assertEqual(
            settings_mod.default_data_dir(
                platform_name="win32",
                env={"LOCALAPPDATA": "/tmp/win_localappdata"},
                home=fake_home,
            ),
            Path("/tmp/win_localappdata") / "agent-team-hub",
        )
        self.assertEqual(
            settings_mod.default_data_dir(platform_name="win32", env={}, home=fake_home),
            fake_home / "AppData" / "Local" / "agent-team-hub",
        )
        # Linux with XDG_DATA_HOME and default ~/.local/share
        self.assertEqual(
            settings_mod.default_data_dir(
                platform_name="linux",
                env={"XDG_DATA_HOME": "/tmp/xdg_data"},
                home=fake_home,
            ),
            Path("/tmp/xdg_data") / "agent-team-hub",
        )
        self.assertEqual(
            settings_mod.default_data_dir(platform_name="linux", env={}, home=fake_home),
            fake_home / ".local" / "share" / "agent-team-hub",
        )
        # Explicit AGENT_HUB_DATA_DIR overrides all platforms
        self.assertEqual(
            settings_mod.default_data_dir(
                platform_name="darwin",
                env={"AGENT_HUB_DATA_DIR": "/tmp/custom_data_root"},
                home=fake_home,
            ),
            Path("/tmp/custom_data_root"),
        )
        # Source mode preserves ROOT unless frozen or AGENT_HUB_DATA_DIR is set
        self.assertEqual(hub_mod.default_runtime_root(frozen=False, env={}), hub_mod.ROOT)
        self.assertEqual(
            hub_mod.default_runtime_root(frozen=True, platform_name="darwin", env={}, home=fake_home),
            fake_home / "Library" / "Application Support" / "agent-team-hub",
        )
        # AGENT_HUB_CONFIG override preserved
        with mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(self.base / "cfg_override")}):
            self.assertEqual(settings_mod.config_dir(), self.base / "cfg_override")

    def test_frozen_mode_never_writes_to_readonly_resource_dir(self):
        bundle_dir = self.base / "readonly_bundle"
        (bundle_dir / "static").mkdir(parents=True)
        (bundle_dir / "config").mkdir(parents=True)
        (bundle_dir / "static" / "index.html").write_text("<html><body>packaged-ui</body></html>", encoding="utf-8")
        (bundle_dir / "config" / "initial-agent-status.json").write_text("{}", encoding="utf-8")

        data_dir = self.base / "writable_data"
        cfg_dir = self.base / "writable_cfg"
        proj_dir = self.base / "sample_proj"
        proj_dir.mkdir()
        (proj_dir / "app.py").write_text("print('ok')\n", encoding="utf-8")

        # Make bundle_dir read-only (0555) to prove zero writes occur inside packaged resources
        os.chmod(bundle_dir / "static", 0o555)
        os.chmod(bundle_dir / "config", 0o555)
        os.chmod(bundle_dir, 0o555)
        before_entries = sorted(str(p.relative_to(bundle_dir)) for p in bundle_dir.rglob("*"))
        try:
            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(bundle_dir), create=True),
                mock.patch.dict(os.environ, {"AGENT_HUB_DATA_DIR": str(data_dir), "AGENT_HUB_CONFIG": str(cfg_dir)}),
            ):
                self.assertEqual(hub_mod.resource_root(), bundle_dir.resolve())
                # Attempting to point Hub root at the read-only resource dir must fail closed
                with self.assertRaises(ValueError):
                    hub_mod.Hub(root=bundle_dir, adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}, start_scheduler=False)

                hub = hub_mod.Hub(
                    root=None,
                    adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)},
                    start_scheduler=False,
                )
                try:
                    self.assertEqual(hub.root, data_dir.resolve())
                    self.assertEqual(hub.resource_root, bundle_dir.resolve())
                    self.assertTrue((data_dir / "hub.sqlite3").is_file())
                    self.assertTrue((data_dir / "logs").is_dir())
                    # Verify HTTP GET / reads static/index.html from read-only resource_root
                    H = type("FrozenTestH", (hub_mod.Handler,), {"hub": hub, "remote_token": None, "_remote_listener": False, "log_message": lambda *a: None})
                    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
                    threading.Thread(target=srv.serve_forever, daemon=True).start()
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/", timeout=3) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertIn("packaged-ui", resp.read().decode("utf-8"))
                    finally:
                        srv.shutdown()
                        srv.server_close()
                finally:
                    hub.close()
        finally:
            os.chmod(bundle_dir, 0o755)
            os.chmod(bundle_dir / "static", 0o755)
            os.chmod(bundle_dir / "config", 0o755)

        after_entries = sorted(str(p.relative_to(bundle_dir)) for p in bundle_dir.rglob("*"))
        self.assertEqual(before_entries, after_entries)
        self.assertFalse((bundle_dir / "hub.sqlite3").exists())
        self.assertFalse((bundle_dir / "logs").exists())
        self.assertFalse((bundle_dir / "worktrees").exists())

    def test_windows_startup_and_shutdown_compatibility_paths(self):
        # 1. On Windows (os.name == "nt"), 0o666 file mode must NOT falsely fail-closed remote_sessions.json
        win_cfg = self.base / "win_cfg"
        win_cfg.mkdir()
        sf = win_cfg / "remote_sessions.json"
        sf.write_text('{"sessions": [], "revoked_bearer_hashes": []}\n', encoding="utf-8")
        os.chmod(sf, 0o644)
        self.assertTrue(settings_mod._has_private_file_mode(0o100666, os_name="nt"))
        self.assertFalse(settings_mod._has_private_file_mode(0o100644, os_name="posix"))
        with mock.patch.object(settings_mod, "_is_windows", return_value=True):
            hashes, fc, reason = settings_mod.load_revoked_bearer_state(win_cfg)
            self.assertFalse(fc, f"Unexpected fail-closed on Windows mode bits: {reason}")
            self.assertEqual(hashes, [])

        # 2. _terminate_pid_tree on simulated Windows calls taskkill without AttributeError on killpg/SIGKILL
        calls = []
        with (
            mock.patch.object(hub_mod, "_is_windows", return_value=True),
            mock.patch.object(hub_mod.subprocess, "run", side_effect=lambda cmd, **kw: calls.append(cmd)),
        ):
            hub_mod._terminate_pid_tree(42424)
        self.assertEqual(calls, [["taskkill", "/PID", "42424", "/T", "/F"]])

        # 3. Hub startup (_recover_running) and shutdown (close) with a stale running row succeed on simulated Windows
        win_root = self.base / "win_root"
        ad = {"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}
        h1 = hub_mod.Hub(win_root, adapters=ad, start_scheduler=False)
        h1.db.execute(
            "INSERT INTO tasks(id,title,goal,agents,mode,initiator,status,created_at) VALUES('t1','t','g','[\"fake_a\"]','pipeline','u','running','2026-01-01T00:00:00Z')"
        )
        h1.db.execute(
            "INSERT INTO messages(id,task_id,from_agent,to_agent,prompt,status,attempts,hop,pid) VALUES('m1','t1','u','fake_a','p','running',1,0,999999)"
        )
        h1.db.close()

        with (
            mock.patch.object(hub_mod, "_is_windows", return_value=True),
            mock.patch.object(hub_mod, "_terminate_pid_tree", side_effect=lambda pid: calls.append(["term", pid])),
        ):
            h2 = hub_mod.Hub(win_root, adapters=ad, start_scheduler=False)
            try:
                row = h2.db.execute("SELECT status, pid FROM messages WHERE id='m1'").fetchone()
                self.assertEqual(row["status"], "queued")
                self.assertIsNone(row["pid"])
            finally:
                h2.close()

    def test_desktop_launcher_contract_conflict_avoidance_readiness_and_scoped_cleanup(self):
        # Start a dummy pre-existing 127.0.0.1 server to simulate an already-running 8787 service
        pre_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DummyPreexistingHandler)
        pre_port = pre_srv.server_port
        threading.Thread(target=pre_srv.serve_forever, daemon=True).start()
        try:
            self.assertTrue(desktop_launcher.is_loopback_port_in_use(pre_port))
            self.assertEqual(desktop_launcher.choose_launch_port(pre_port), 0)

            opened_urls: list[str] = []
            ready_verified_before_open = []

            def fake_browser_open(url: str):
                # Prove HTTP /api/state is ALREADY returning 200 when browser_opener is invoked
                with urllib.request.urlopen(url.rstrip("/") + "/api/state", timeout=2) as resp:
                    ready_verified_before_open.append(resp.status)
                opened_urls.append(url)
                return True

            data_dir = self.base / "desktop_data"
            cfg_dir = self.base / "desktop_cfg"
            launcher = desktop_launcher.DesktopLauncher(
                preferred_port=pre_port,
                data_dir=data_dir,
                config_dir=cfg_dir,
                open_browser=True,
                browser_opener=fake_browser_open,
                fake_agents=True,
                startup_timeout=12.0,
            )
            url = launcher.start()
            try:
                self.assertTrue(url.startswith("http://127.0.0.1:"))
                self.assertNotEqual(launcher.actual_port, pre_port)
                self.assertEqual(opened_urls, [url])
                self.assertEqual(ready_verified_before_open, [200])
                self.assertTrue((data_dir / "hub.sqlite3").is_file())
                self.assertTrue((data_dir / "logs" / "hub.log").is_file())
                # Pre-existing server is still healthy
                with urllib.request.urlopen(f"http://127.0.0.1:{pre_port}/", timeout=2) as r_pre:
                    self.assertEqual(json.loads(r_pre.read())["preexisting"], True)
            finally:
                launcher.stop()

            # After launcher.stop(): its own child server is no longer listening, while pre-existing server is UNTOUCHED!
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                self.assertNotEqual(probe.connect_ex(("127.0.0.1", launcher.actual_port)), 0)
            with urllib.request.urlopen(f"http://127.0.0.1:{pre_port}/", timeout=2) as r_pre_after:
                self.assertEqual(r_pre_after.status, 200)
                self.assertEqual(json.loads(r_pre_after.read())["preexisting"], True)
        finally:
            pre_srv.shutdown()
            pre_srv.server_close()


if __name__ == "__main__":
    unittest.main()
