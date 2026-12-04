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
                # Attempting to point Hub root at the read-only resource dir OR any subdirectory must fail closed
                with self.assertRaises(ValueError):
                    hub_mod.Hub(root=bundle_dir, adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}, start_scheduler=False)
                with self.assertRaises(ValueError):
                    hub_mod.Hub(root=bundle_dir / "nested" / "data", adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}, start_scheduler=False)
                with self.assertRaises(SystemExit) as cm_sub:
                    hub_mod.main(["--host", "127.0.0.1", "--port", "0", "--root", str(bundle_dir / "nested")])
                self.assertNotEqual(cm_sub.exception.code, 0)
                self.assertFalse((bundle_dir / "nested").exists())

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
        import subprocess as sp

        # 1. On Windows (ACL verification not yet implemented), remote_sessions.json MUST stay fail-closed
        win_cfg = self.base / "win_cfg"
        win_cfg.mkdir()
        sf = win_cfg / "remote_sessions.json"
        sf.write_text('{"sessions": [{"sha256": "' + ("a" * 64) + '", "created_at": 1, "expires_at": 9999999999, "last_seen_at": 1}], "revoked_bearer_hashes": []}\n', encoding="utf-8")
        os.chmod(sf, 0o600)
        self.assertFalse(settings_mod._has_private_file_mode(0o100666, os_name="nt"))
        self.assertFalse(settings_mod._has_private_file_mode(0o100644, os_name="posix"))
        self.assertTrue(settings_mod._has_private_file_mode(0o100600, os_name="posix"))
        with mock.patch.object(settings_mod, "_is_windows", return_value=True):
            hashes, fc, reason = settings_mod.load_revoked_bearer_state(win_cfg)
            self.assertTrue(fc, "Windows remote credentials must remain fail-closed until ACL verification is implemented")
            self.assertIn("Windows ACL", reason)
            self.assertEqual(hashes, [])
            self.assertEqual(settings_mod.load_remote_sessions(win_cfg), {})

        # 2. _terminate_pid_tree on simulated Windows checks taskkill returncode (0 -> True, non-zero + kill fail -> False)
        calls = []
        with (
            mock.patch.object(hub_mod, "_is_windows", return_value=True),
            mock.patch.object(
                hub_mod.subprocess,
                "run",
                side_effect=lambda cmd, **kw: (calls.append(cmd), sp.CompletedProcess(cmd, 0, "", ""))[1],
            ),
        ):
            self.assertTrue(hub_mod._terminate_pid_tree(42424))
        self.assertEqual(calls, [["taskkill", "/PID", "42424", "/T", "/F"]])

        with (
            mock.patch.object(hub_mod, "_is_windows", return_value=True),
            mock.patch.object(
                hub_mod.subprocess,
                "run",
                return_value=sp.CompletedProcess(["taskkill"], 128, "", "ERROR: not found"),
            ),
            mock.patch.object(hub_mod.os, "kill", side_effect=PermissionError("access denied")),
        ):
            self.assertFalse(hub_mod._terminate_pid_tree(42424))

        # 3. DesktopLauncher.stop() on simulated Windows requests graceful CTRL_BREAK_EVENT first, then falls back on timeout
        fake_proc = mock.MagicMock()
        fake_proc.pid = 51515
        fake_proc.poll.side_effect = [None, None]
        fake_proc.wait.side_effect = [sp.TimeoutExpired("hub", 1.0), sp.TimeoutExpired("hub", 3.0), sp.TimeoutExpired("hub", 2.0)]
        fake_proc.stdout = None
        fake_proc.stderr = None
        dl = desktop_launcher.DesktopLauncher(data_dir=self.base / "win_stop_dir", open_browser=False, graceful_timeout=0.1)
        dl._proc = fake_proc
        with (
            mock.patch.object(hub_mod, "_is_windows", return_value=True),
            mock.patch.object(desktop_launcher.signal, "CTRL_BREAK_EVENT", 21, create=True),
            mock.patch.object(hub_mod, "_terminate_pid_tree", return_value=False) as mock_tree,
        ):
            ok = dl.stop()
        fake_proc.send_signal.assert_called_once_with(21)
        mock_tree.assert_called_once_with(51515)
        self.assertFalse(ok)
        self.assertFalse(dl.last_cleanup_ok)

        # 4. Hub startup (_recover_running) and shutdown (close) with a stale running row succeed on simulated Windows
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
            mock.patch.object(hub_mod, "_terminate_pid_tree", side_effect=lambda pid: (calls.append(["term", pid]), True)[1]),
        ):
            h2 = hub_mod.Hub(win_root, adapters=ad, start_scheduler=False)
            try:
                row = h2.db.execute("SELECT status, pid FROM messages WHERE id='m1'").fetchone()
                self.assertEqual(row["status"], "queued")
                self.assertIsNone(row["pid"])
            finally:
                h2.close()

    def test_frozen_run_server_dispatch_and_single_instance_lock_concurrency_and_stale_recovery(self):
        import subprocess as sp

        # 1. Real subprocess test of desktop_launcher.py --run-server dispatch (end-to-end, not just mocked)
        rs_data = self.base / "run_server_data"
        rs_cfg = self.base / "run_server_cfg"
        rs_ready = self.base / "run_server_ready.json"
        env = {**os.environ, "AGENT_HUB_CONFIG": str(rs_cfg), "HUB_TEST_MODE": "1"}
        proc = sp.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "desktop_launcher.py"),
                "--run-server",
                "--host", "127.0.0.1",
                "--port", "0",
                "--root", str(rs_data),
                "--ready-file", str(rs_ready),
                "--fake-agents",
            ],
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            text=True,
            env=env,
        )
        try:
            info = desktop_launcher.wait_for_ready_file(rs_ready, proc, timeout=10.0)
            desktop_launcher.wait_for_http_ready(info["url"], proc=proc, timeout=10.0)
            self.assertTrue(info["url"].startswith("http://127.0.0.1:"))
            self.assertTrue((rs_data / "hub.sqlite3").is_file())
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        # Also verify frozen _build_child_argv uses --run-server
        with mock.patch.object(sys, "frozen", True, create=True):
            dl_f = desktop_launcher.DesktopLauncher(data_dir=rs_data, open_browser=False)
            argv_f = dl_f._build_child_argv(0, rs_ready)
            self.assertEqual(argv_f[:2], [sys.executable, "--run-server"])

        # 2. Single-instance lock: stale lock recovery -> verified reuse -> explicit reject -> concurrent race
        si_data = self.base / "single_inst_data"
        si_cfg = self.base / "single_inst_cfg"
        si_data.mkdir()
        lock_file = si_data / desktop_launcher.DesktopLauncher.LOCK_FILENAME

        # 2a. Stale lock (dead PID) is automatically recovered
        lock_file.write_text(
            json.dumps({"launcher_pid": 999999, "server_pid": 999998, "host": "127.0.0.1", "port": 59999, "url": "http://127.0.0.1:59999/"}),
            encoding="utf-8",
        )
        opened1: list[str] = []
        l1 = desktop_launcher.DesktopLauncher(
            preferred_port=0,
            data_dir=si_data,
            config_dir=si_cfg,
            open_browser=True,
            browser_opener=lambda u: opened1.append(u),
            fake_agents=True,
            startup_timeout=12.0,
        )
        url1 = l1.start()
        try:
            self.assertTrue(l1._owns_lock)
            self.assertFalse(l1.reused_existing)
            self.assertEqual(opened1, [url1])

            # 2b. Second launcher targeting same normalized dir (via /.) safely reuses verified instance without spawning a 2nd scheduler
            opened2: list[str] = []
            l2 = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=si_data / ".",
                config_dir=si_cfg,
                open_browser=True,
                browser_opener=lambda u: opened2.append(u),
                fake_agents=True,
                reuse_existing=True,
                startup_timeout=8.0,
            )
            url2 = l2.start()
            self.assertEqual(url2, url1)
            self.assertTrue(l2.reused_existing)
            self.assertFalse(l2._owns_lock)
            self.assertIsNone(l2._proc)
            self.assertEqual(opened2, [url1])
            # Stopping the reusing launcher must NOT kill l1 or remove l1's lockfile
            l2.stop()
            self.assertTrue(lock_file.is_file())
            self.assertTrue(desktop_launcher._http_state_ok(url1))

            # 2c. Third launcher with reuse_existing=False explicitly rejects without spawning a 2nd scheduler
            l3 = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=si_data,
                config_dir=si_cfg,
                open_browser=False,
                fake_agents=True,
                reuse_existing=False,
                startup_timeout=5.0,
            )
            with self.assertRaises(desktop_launcher.DesktopInstanceConflictError):
                l3.start()
            self.assertIsNone(l3._proc)
        finally:
            l1.stop()
        self.assertFalse(lock_file.exists())

        # 2d. Concurrent startup race on the same data_dir: exactly 1 owner + 1 safe reuse, same port, never 2 schedulers!
        race_data = self.base / "race_data"
        race_cfg = self.base / "race_cfg"
        barrier = threading.Barrier(2)
        results: list[tuple[desktop_launcher.DesktopLauncher, str | None, Exception | None]] = []
        res_lock = threading.Lock()

        def worker():
            dl_r = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=race_data,
                config_dir=race_cfg,
                open_browser=False,
                fake_agents=True,
                reuse_existing=True,
                startup_timeout=12.0,
            )
            barrier.wait()
            try:
                u = dl_r.start()
                with res_lock:
                    results.append((dl_r, u, None))
            except Exception as exc:
                with res_lock:
                    results.append((dl_r, None, exc))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start(); t2.start()
        t1.join(timeout=20); t2.join(timeout=20)
        try:
            self.assertEqual(len(results), 2)
            for _, _, err in results:
                self.assertIsNone(err, f"Concurrent launch failed: {err}")
            owners = [dl for dl, _, _ in results if dl._owns_lock]
            reusers = [dl for dl, _, _ in results if dl.reused_existing]
            self.assertEqual(len(owners), 1, "Exactly one concurrent launcher must own the lock & spawn Hub")
            self.assertEqual(len(reusers), 1, "Second concurrent launcher must reuse the verified live instance")
            self.assertEqual(results[0][1], results[1][1])
            self.assertIsNone(reusers[0]._proc)
        finally:
            for dl, _, _ in results:
                dl.stop()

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

    def test_stale_lock_race_identity_verification_frozen_perms_and_windows_remote_fail_closed(self):
        import hashlib
        import http.client

        # --- 1. Controlled-interleaving concurrent stale-lock recovery & owner-checked release ---
        race_dir = self.base / "stale_race_dir"
        race_cfg = self.base / "stale_race_cfg"
        race_dir.mkdir()
        lock_p = race_dir / desktop_launcher.DesktopLauncher.LOCK_FILENAME
        lock_p.write_text(
            json.dumps({
                "lock_token": "stale_tok_dead_0",
                "launcher_pid": 999999,
                "server_pid": 999998,
                "instance_id": "deadinst",
                "host": "127.0.0.1",
                "port": 59998,
                "url": "http://127.0.0.1:59998/",
                "data_dir": str(race_dir.resolve()),
            }),
            encoding="utf-8",
        )
        os.chmod(lock_p, 0o600)

        if os.name == "nt":
            on_before_reclaim_cb = None
        else:
            reclaim_barrier = threading.Barrier(2)
            entered = [0]
            ent_lock = threading.Lock()

            def sync_before_reclaim():
                with ent_lock:
                    if entered[0] < 2:
                        entered[0] += 1
                        should_wait = True
                    else:
                        should_wait = False
                if should_wait:
                    reclaim_barrier.wait(timeout=5.0)

            on_before_reclaim_cb = sync_before_reclaim

        race_res: list[tuple[desktop_launcher.DesktopLauncher, str | None, Exception | None]] = []
        r_lock = threading.Lock()

        def stale_worker():
            dl = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=race_dir,
                config_dir=race_cfg,
                open_browser=False,
                fake_agents=True,
                reuse_existing=True,
                startup_timeout=12.0,
                on_before_reclaim=on_before_reclaim_cb,
            )
            try:
                u = dl.start()
                with r_lock:
                    race_res.append((dl, u, None))
            except Exception as exc:
                with r_lock:
                    race_res.append((dl, None, exc))

        th1 = threading.Thread(target=stale_worker)
        th2 = threading.Thread(target=stale_worker)
        th1.start(); th2.start()
        th1.join(timeout=20); th2.join(timeout=20)
        try:
            self.assertEqual(len(race_res), 2)
            for _, _, err in race_res:
                self.assertIsNone(err, f"Controlled stale-lock race failed: {err}")
            owners = [dl for dl, _, _ in race_res if dl._owns_lock]
            reusers = [dl for dl, _, _ in race_res if dl.reused_existing]
            self.assertEqual(len(owners), 1, "At most ONE launcher may reclaim stale lock and start a scheduler")
            self.assertEqual(len(reusers), 1, "Second launcher must NOT delete the new lock and must safely reuse")
            self.assertEqual(race_res[0][1], race_res[1][1])
            self.assertIsNone(reusers[0]._proc)
            # Lockfile stays 0o600 AFTER atomic replacement on POSIX!
            if os.name != "nt":
                self.assertEqual(lock_p.stat().st_mode & 0o777, 0o600)

            # Owner-checked release: a launcher with a different lock_token MUST NOT delete the live owner's lock
            impostor = desktop_launcher.DesktopLauncher(data_dir=race_dir, open_browser=False)
            impostor._owns_lock = True
            impostor._release_instance_lock()
            self.assertTrue(lock_p.is_file(), "Non-owner launcher must never delete current owner's lockfile")
        finally:
            for dl, _, _ in race_res:
                dl.stop()

        # --- 2. Service identity & data_dir verification negative tests (unrelated 200 & PID reuse) ---
        unrel_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DummyPreexistingHandler)
        unrel_port = unrel_srv.server_port
        threading.Thread(target=unrel_srv.serve_forever, daemon=True).start()
        try:
            unrel_dir = self.base / "unrel_dir"
            unrel_dir.mkdir()
            (unrel_dir / desktop_launcher.DesktopLauncher.LOCK_FILENAME).write_text(
                json.dumps({
                    "lock_token": "tok_unrel",
                    "launcher_pid": os.getpid(),
                    "server_pid": os.getpid(),
                    "instance_id": "expected_hub_id_1234",
                    "host": "127.0.0.1",
                    "port": unrel_port,
                    "url": f"http://127.0.0.1:{unrel_port}/",
                    "data_dir": str(unrel_dir.resolve()),
                }),
                encoding="utf-8",
            )
            dl_unrel = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=unrel_dir,
                open_browser=False,
                fake_agents=True,
                reuse_existing=True,
                startup_timeout=0.4,
            )
            with self.assertRaises(desktop_launcher.DesktopInstanceConflictError):
                dl_unrel.start()
            self.assertFalse(dl_unrel.reused_existing)
            self.assertIsNone(dl_unrel._proc)
        finally:
            unrel_srv.shutdown()
            unrel_srv.server_close()

        other_dir = self.base / "other_hub_dir"
        other_cfg = self.base / "other_hub_cfg"
        dl_other = desktop_launcher.DesktopLauncher(
            preferred_port=0,
            data_dir=other_dir,
            config_dir=other_cfg,
            open_browser=False,
            fake_agents=True,
            startup_timeout=12.0,
        )
        other_url = dl_other.start()
        try:
            pid_reuse_dir = self.base / "pid_reuse_target_dir"
            pid_reuse_dir.mkdir()
            (pid_reuse_dir / desktop_launcher.DesktopLauncher.LOCK_FILENAME).write_text(
                json.dumps({
                    "lock_token": "tok_reused",
                    "launcher_pid": 999997,
                    "server_pid": dl_other.child_pid,
                    "instance_id": "stale_old_instance_id",
                    "host": "127.0.0.1",
                    "port": dl_other.actual_port,
                    "url": other_url,
                    "data_dir": str(pid_reuse_dir.resolve()),
                }),
                encoding="utf-8",
            )
            dl_spoof = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=pid_reuse_dir,
                open_browser=False,
                fake_agents=True,
                reuse_existing=True,
                startup_timeout=0.4,
            )
            with self.assertRaises(desktop_launcher.DesktopInstanceConflictError):
                dl_spoof.start()
            self.assertFalse(dl_spoof.reused_existing)
            self.assertIsNone(dl_spoof._proc)
        finally:
            dl_other.stop()

        # --- 3. Packaged/frozen POSIX private permissions (0700/0600) vs untouched source-mode permissions ---
        bundle_dir = self.base / "perm_bundle"
        (bundle_dir / "static").mkdir(parents=True)
        (bundle_dir / "static" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
        frozen_data = self.base / "frozen_priv_data"
        with (
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "_MEIPASS", str(bundle_dir), create=True),
            mock.patch.dict(os.environ, {"AGENT_HUB_DATA_DIR": str(frozen_data), "AGENT_HUB_CONFIG": str(self.base / "f_cfg")}),
        ):
            fh = hub_mod.Hub(root=None, adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}, start_scheduler=False)
            try:
                if os.name != "nt":
                    self.assertEqual(frozen_data.stat().st_mode & 0o777, 0o700)
                    self.assertEqual((frozen_data / "logs").stat().st_mode & 0o777, 0o700)
                    self.assertEqual((frozen_data / "hub.sqlite3").stat().st_mode & 0o777, 0o600)
                else:
                    self.assertTrue((frozen_data / "hub.sqlite3").is_file())
                    self.assertTrue((frozen_data / "logs").is_dir())
            finally:
                fh.close()

        # Source mode MUST NOT silently chmod an existing 0o755 directory on POSIX
        src_data = self.base / "src_mode_dir"
        src_data.mkdir()
        if os.name != "nt":
            os.chmod(src_data, 0o755)
        sh = hub_mod.Hub(root=src_data, adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}, start_scheduler=False)
        try:
            if os.name != "nt":
                self.assertEqual(src_data.stat().st_mode & 0o777, 0o755)
            else:
                self.assertTrue((src_data / "hub.sqlite3").is_file())
        finally:
            sh.close()

        # --- 4. Windows ACL unimplemented: pairing, old Cookie, new Cookie, and Bearer ALL 403; local 127.0.0.1 200 ---
        win_rem_root = self.base / "win_rem_root"
        win_rem_cfg = self.base / "win_rem_cfg"
        win_rem_cfg.mkdir()

        def req(port: int, method: str, path: str, headers: dict[str, str] | None = None, body: str = "") -> int:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            c.request(method, path, body=body.encode("utf-8") if body else None, headers=headers or {})
            r = c.getresponse()
            r.read()
            c.close()
            return r.status

        with mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(win_rem_cfg), "HUB_REMOTE_LOOPBACK": "1"}):
            # First create a persisted old Cookie session on disk (simulating pre-existing session file)
            seed_hub = hub_mod.Hub(win_rem_root, adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}, start_scheduler=False)
            try:
                old_raw = seed_hub._issue_remote_session(user_agent="Safari/17")
            finally:
                seed_hub.close()
            old_ck = f"ath_session={old_raw}"

            # Now start Hub under simulated Windows (ACL unimplemented -> all remote credentials fail-closed)
            with (
                mock.patch.object(settings_mod, "_is_windows", return_value=True),
                mock.patch.object(hub_mod, "_is_windows", return_value=True),
            ):
                wh = hub_mod.Hub(win_rem_root, adapters={"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=3)}, start_scheduler=False)
                LocalH = type("WinLocalH", (hub_mod.Handler,), {"hub": wh, "remote_token": None, "_remote_listener": False, "log_message": lambda *a: None})
                lsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalH)
                lport = lsrv.server_port
                threading.Thread(target=lsrv.serve_forever, daemon=True).start()
                try:
                    self.assertTrue(wh._bearer_revocation_fail_closed)
                    b_tok = "win_failclosed_bearer_secret_1234"
                    b_hash = hashlib.sha256(b_tok.encode("utf-8")).hexdigest()
                    rport = wh._sync_remote_server(True, 0, bind_mode="loopback", bind_host="127.0.0.1", bearer_hash=b_hash)
                    pair_cred = wh._ensure_pairing_credential(refresh=True)

                    # Local 127.0.0.1 basic startup & API works normally (200)
                    self.assertEqual(req(lport, "GET", "/api/state"), 200)
                    # Pairing POST is rejected (403)
                    self.assertEqual(
                        req(
                            rport,
                            "POST",
                            "/api/remote/pair",
                            headers={
                                "Host": f"127.0.0.1:{rport}",
                                "Origin": f"http://127.0.0.1:{rport}",
                                "Content-Type": "application/json",
                                "X-ATH-Requested-With": "web",
                            },
                            body=json.dumps({"code": pair_cred["code_display"]}),
                        ),
                        403,
                    )
                    # Old Cookie returns 403
                    self.assertEqual(
                        req(rport, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rport}", "Cookie": old_ck}),
                        403,
                    )
                    # New Cookie returns 403
                    new_ck = "ath_session=brand_new_uncertified_cookie_value_123456"
                    self.assertEqual(
                        req(rport, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rport}", "Cookie": new_ck}),
                        403,
                    )
                    # CLI Bearer returns 403
                    self.assertEqual(
                        req(rport, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rport}", "Authorization": f"Bearer {b_tok}"}),
                        403,
                    )
                finally:
                    lsrv.shutdown()
                    lsrv.server_close()
                    wh.close()

    def test_kernel_ownership_empty_corrupt_lock_and_launcher_crash_after_popen(self):
        import signal
        import subprocess as sp
        import time

        # --- 1. Empty (0-byte) & corrupt lock/metadata files with concurrent 2-launcher race ---
        for label, lock_bytes in (("empty", b""), ("corrupt", b"{truncated json")):
            c_dir = self.base / f"recover_{label}_dir"
            c_cfg = self.base / f"recover_{label}_cfg"
            c_dir.mkdir()
            (c_dir / desktop_launcher.DesktopLauncher.LOCK_FILENAME).write_bytes(lock_bytes)
            (c_dir / desktop_launcher.DesktopLauncher.SERVER_LOCK_FILENAME).write_bytes(lock_bytes)
            if os.name == "nt":
                on_before_reclaim_cb = None
            else:
                barrier = threading.Barrier(2)
                on_before_reclaim_cb = lambda: barrier.wait(timeout=5.0)
            out: list[tuple[desktop_launcher.DesktopLauncher, str | None, Exception | None]] = []
            olock = threading.Lock()

            def run_contender():
                dl = desktop_launcher.DesktopLauncher(
                    preferred_port=0,
                    data_dir=c_dir,
                    config_dir=c_cfg,
                    open_browser=False,
                    fake_agents=True,
                    reuse_existing=True,
                    startup_timeout=12.0,
                    on_before_reclaim=on_before_reclaim_cb,
                )
                try:
                    u = dl.start()
                    with olock:
                        out.append((dl, u, None))
                except Exception as exc:
                    with olock:
                        out.append((dl, None, exc))

            t1 = threading.Thread(target=run_contender)
            t2 = threading.Thread(target=run_contender)
            t1.start(); t2.start()
            t1.join(timeout=20); t2.join(timeout=20)
            try:
                self.assertEqual(len(out), 2)
                for _, _, err in out:
                    self.assertIsNone(err, f"{label} lock concurrent recovery failed: {err}")
                owners = [dl for dl, _, _ in out if dl._owns_lock]
                reusers = [dl for dl, _, _ in out if dl.reused_existing]
                self.assertEqual(len(owners), 1, f"{label}: exactly 1 launcher must spawn Hub")
                self.assertEqual(len(reusers), 1, f"{label}: 2nd launcher must reuse verified Hub")
                self.assertEqual(out[0][1], out[1][1])
                self.assertIsNone(reusers[0]._proc)
            finally:
                for dl, _, _ in out:
                    dl.stop()

        # --- 2. Crash injection: Launcher 1 exits via os._exit(99) IMMEDIATELY after Popen (before writing server_pid)! ---
        crash_dir = self.base / "crash_after_popen_dir"
        crash_cfg = self.base / "crash_after_popen_cfg"
        crash_dir.mkdir()
        crash_cfg.mkdir()
        repo_root = str(Path(__file__).resolve().parents[1])
        crash_script = (
            "import os, sys; from pathlib import Path; "
            f"sys.path.insert(0, {repo_root!r}); "
            "import desktop_launcher; "
            f"dl = desktop_launcher.DesktopLauncher(preferred_port=0, data_dir=Path({str(crash_dir)!r}), "
            f"config_dir=Path({str(crash_cfg)!r}), open_browser=False, fake_agents=True, "
            "on_after_popen=lambda: os._exit(99)); "
            "dl.start()"
        )
        crashed_launcher = sp.run(
            [sys.executable, "-c", crash_script],
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            text=True,
            timeout=15,
            env={**os.environ, "AGENT_HUB_CONFIG": str(crash_cfg), "HUB_TEST_MODE": "1"},
        )
        self.assertEqual(crashed_launcher.returncode, 99, f"Expected injected crash exit 99, got {crashed_launcher.returncode}: {crashed_launcher.stderr}")

        surviving_pid = 0
        try:
            # Launcher 2 MUST NOT treat the surviving Hub as stale or start a 2nd scheduler!
            # With reuse_existing=True, it waits for the surviving Hub to finish binding & reuses it safely.
            l2 = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=crash_dir,
                config_dir=crash_cfg,
                open_browser=False,
                fake_agents=True,
                reuse_existing=True,
                startup_timeout=12.0,
            )
            url_reused = l2.start()
            self.assertTrue(l2.reused_existing)
            self.assertFalse(l2._owns_lock)
            self.assertIsNone(l2._proc)
            surviving_pid = l2.child_pid
            self.assertGreater(surviving_pid, 0)
            self.assertTrue(desktop_launcher._verify_hub_instance(url_reused, crash_dir, expected_instance_id=l2.instance_id, expected_server_pid=surviving_pid))

            # Launcher 3 with reuse_existing=False MUST reject without spawning a 2nd scheduler
            l3 = desktop_launcher.DesktopLauncher(
                preferred_port=0,
                data_dir=crash_dir,
                config_dir=crash_cfg,
                open_browser=False,
                fake_agents=True,
                reuse_existing=False,
                startup_timeout=5.0,
            )
            with self.assertRaises(desktop_launcher.DesktopInstanceConflictError):
                l3.start()
            self.assertIsNone(l3._proc)
        finally:
            # Clean up the surviving isolated Hub child process so zero orphans remain
            if not surviving_pid:
                try:
                    info = json.loads((crash_dir / desktop_launcher.DesktopLauncher.LOCK_FILENAME).read_text(encoding="utf-8"))
                    surviving_pid = int(info.get("server_pid") or 0)
                except (OSError, ValueError):
                    surviving_pid = 0
            if surviving_pid > 0:
                try:
                    os.kill(surviving_pid, signal.SIGTERM)
                except OSError:
                    pass
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and desktop_launcher._pid_alive(surviving_pid):
                    time.sleep(0.05)
                if desktop_launcher._pid_alive(surviving_pid):
                    hub_mod._terminate_pid_tree(surviving_pid)

        # After the surviving Hub exits, kernel automatically releases .hub-server.lock -> fresh Launcher 4 succeeds!
        l4 = desktop_launcher.DesktopLauncher(
            preferred_port=0,
            data_dir=crash_dir,
            config_dir=crash_cfg,
            open_browser=False,
            fake_agents=True,
            startup_timeout=12.0,
        )
        try:
            url4 = l4.start()
            self.assertTrue(l4._owns_lock)
            self.assertFalse(l4.reused_existing)
            self.assertTrue(url4.startswith("http://127.0.0.1:"))
        finally:
            l4.stop()

    def test_stage_2a_malformed_lock_types_and_all_five_worker_dispatches(self):
        import subprocess as sp

        launcher_py = str(Path(__file__).resolve().parents[1] / "desktop_launcher.py")

        # --- 1. Valid JSON with wrong PID/port field types in .desktop-instance.lock must not crash ---
        bad_type_dir = self.base / "bad_types_dir"
        bad_type_cfg = self.base / "bad_types_cfg"
        bad_type_dir.mkdir()
        (bad_type_dir / desktop_launcher.DesktopLauncher.LOCK_FILENAME).write_text(
            json.dumps({
                "lock_token": 12345,
                "launcher_pid": "not-a-pid",
                "server_pid": [999],
                "port": True,
                "host": "127.0.0.1",
            }),
            encoding="utf-8",
        )
        dl_bt = desktop_launcher.DesktopLauncher(
            preferred_port=0,
            data_dir=bad_type_dir,
            config_dir=bad_type_cfg,
            open_browser=False,
            fake_agents=True,
            startup_timeout=12.0,
        )
        try:
            u_bt = dl_bt.start()
            self.assertTrue(u_bt.startswith("http://127.0.0.1:"))
        finally:
            dl_bt.stop()

        # --- 2. worker_command() preserves source mode vs frozen --run-worker ---
        self.assertTrue(settings_mod.worker_command("minimax", "k")[1].endswith("minimax_worker.py"))
        with mock.patch.object(sys, "frozen", True, create=True):
            self.assertEqual(settings_mod.worker_command("claude-read-guard", "/d"), [sys.executable, "--run-worker", "claude-read-guard", "/d"])
            self.assertEqual(settings_mod.worker_command("minimax", "/k"), [sys.executable, "--run-worker", "minimax", "/k"])
            self.assertEqual(settings_mod.worker_command("openai", "--list-models"), [sys.executable, "--run-worker", "openai", "--list-models"])
            self.assertEqual(settings_mod.worker_command("fake-agent"), [sys.executable, "--run-worker", "fake-agent"])

        # --- 3. Real subprocess execution of ALL 5 worker entries via desktop_launcher.py --run-worker ---
        # 3a. claude-read-guard (allow valid image inside dir -> 0; reject outside file -> 2)
        img_dir = self.base / "guard_imgs"
        img_dir.mkdir()
        good_img = img_dir / ("a" * 32 + ".png")
        good_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        outside_f = self.base / "secret.txt"
        outside_f.write_text("no", encoding="utf-8")

        p_g_ok = sp.run(
            [sys.executable, launcher_py, "--run-worker", "claude-read-guard", str(img_dir)],
            input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(good_img)}}),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p_g_ok.returncode, 0, p_g_ok.stderr)
        p_g_deny = sp.run(
            [sys.executable, launcher_py, "--run-worker", "claude-read-guard", str(img_dir)],
            input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(outside_f)}}),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p_g_deny.returncode, 2)
        self.assertIn("limited", p_g_deny.stderr)

        # 3b. minimax worker (preserves exit code 10 on missing/bad-perm key file; key never in argv)
        prompt_f = self.base / "worker_prompt.txt"
        prompt_f.write_text("hello", encoding="utf-8")
        p_mm = sp.run(
            [sys.executable, launcher_py, "--run-worker", "minimax", str(self.base / "missing_mm.env"), str(prompt_f)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p_mm.returncode, 10)
        self.assertIn("minimax.env", p_mm.stderr)

        # 3c & 3d. openai worker (chat with 0600 key_file + --list-models with key over stdin, NEVER argv)
        seen_auth: list[str] = []

        class _MockOpenAIHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_auth.append(self.headers.get("Authorization", ""))
                body = json.dumps({"data": [{"id": "m-alpha"}, {"id": "m-beta"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                seen_auth.append(self.headers.get("Authorization", ""))
                ln = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(ln)
                body = json.dumps({"choices": [{"message": {"content": "hello-from-frozen-openai"}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        oai_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
        oai_url = f"http://127.0.0.1:{oai_srv.server_port}"
        threading.Thread(target=oai_srv.serve_forever, daemon=True).start()
        try:
            key_f = self.base / "fake_oai.env"
            key_f.write_text("API_KEY=fake_sk_file_123456\n", encoding="utf-8")
            os.chmod(key_f, 0o600)
            chat_argv = [sys.executable, launcher_py, "--run-worker", "openai", str(key_f), oai_url, "test-model", str(prompt_f)]
            self.assertNotIn("fake_sk_file_123456", " ".join(chat_argv))
            p_chat = sp.run(chat_argv, capture_output=True, text=True, timeout=10)
            self.assertEqual(p_chat.returncode, 0, p_chat.stderr)
            self.assertIn("hello-from-frozen-openai", p_chat.stdout)

            list_argv = [
                sys.executable, launcher_py, "--run-worker", "openai",
                "--list-models", "--protocol", "openai", "--auth", "bearer", "-", oai_url,
            ]
            self.assertNotIn("stdin_secret_9876", " ".join(list_argv))
            p_list = sp.run(list_argv, input="stdin_secret_9876\n", capture_output=True, text=True, timeout=10)
            self.assertEqual(p_list.returncode, 0, p_list.stderr)
            self.assertEqual(p_list.stdout.strip().splitlines(), ["m-alpha", "m-beta"])
            self.assertIn("Bearer fake_sk_file_123456", seen_auth)
            self.assertIn("Bearer stdin_secret_9876", seen_auth)
        finally:
            oai_srv.shutdown()
            oai_srv.server_close()

        # 3e. fake-agent worker (exit 0 + stdout OK; exit 1 + stderr crashed)
        p_fa_ok = sp.run([sys.executable, launcher_py, "--run-worker", "fake-agent", "MODE=ok"], capture_output=True, text=True, timeout=10)
        self.assertEqual(p_fa_ok.returncode, 0, p_fa_ok.stderr)
        self.assertEqual(p_fa_ok.stdout.strip(), "OK")
        p_fa_err = sp.run([sys.executable, launcher_py, "--run-worker", "fake-agent", "MODE=crash"], capture_output=True, text=True, timeout=10)
        self.assertEqual(p_fa_err.returncode, 1)
        self.assertIn("crashed", p_fa_err.stderr)

    def test_stage_2b_windows_portability_adapters_verify_cmd_ipconfig_and_secret_checks(self):
        import subprocess as sp
        import adapters as adapters_mod
        import extras
        import git_ops

        # --- 1. adapters.py: Windows spawn uses CREATE_NEW_PROCESS_GROUP (no start_new_session) & taskkill tree cleanup ---
        fake_p = mock.MagicMock()
        fake_p.pid = 77777
        fake_p.returncode = 0
        fake_p.stdout = mock.MagicMock()
        fake_p.stderr = mock.MagicMock()
        tk_calls = []
        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(
                adapters_mod.subprocess,
                "run",
                side_effect=lambda cmd, **kw: (tk_calls.append(cmd), sp.CompletedProcess(cmd, 0, "", ""))[1],
            ),
        ):
            adapters_mod.Adapter._kill_group_and_children(fake_p)
        self.assertEqual(tk_calls, [["taskkill", "/PID", "77777", "/T", "/F"]])

        # Verify taskkill non-zero falls back to p.kill()
        fake_p2 = mock.MagicMock()
        fake_p2.pid = 77778
        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(
                adapters_mod.subprocess,
                "run",
                return_value=sp.CompletedProcess(["taskkill"], 128, "", "not found"),
            ),
        ):
            adapters_mod.Adapter._kill_group_and_children(fake_p2)
        fake_p2.kill.assert_called_once()

        # --- 2. git_ops.run_verify_command: real OS execution (pass + timeout cleanup) & Windows shell/taskkill path ---
        vdir = self.base / "verify_proj"
        vdir.mkdir()
        r_ok = git_ops.run_verify_command(f'"{sys.executable}" -c "print(\'VERIFY_OK\')"', vdir, timeout=10)
        self.assertTrue(r_ok["ran"])
        self.assertTrue(r_ok["passed"])
        self.assertIn("VERIFY_OK", r_ok["output"])

        r_sp = git_ops.run_verify_command(f'"{sys.executable}" -c "print(\'A B\')"', vdir, timeout=10)
        self.assertTrue(r_sp["ran"])
        self.assertTrue(r_sp["passed"])
        self.assertIn("A B", r_sp["output"])

        r_to = git_ops.run_verify_command(f'"{sys.executable}" -c "import time; time.sleep(10)"', vdir, timeout=1)
        self.assertTrue(r_to["ran"])
        self.assertFalse(r_to["passed"])
        self.assertEqual(r_to["exit_code"], -1)

        # Windows branch of run_verify_command passes raw cmd string ("<comspec>" /d /s /c "<cmd>") without \" escaping
        win_popen_calls = []
        win_tk_calls = []
        mock_vp = mock.MagicMock()
        mock_vp.pid = 88888
        mock_vp.communicate.side_effect = sp.TimeoutExpired("cmd", 1)
        with (
            mock.patch.object(git_ops.os, "name", "nt"),
            mock.patch.dict(git_ops.os.environ, {"COMSPEC": r"C:\Windows\System32\cmd.exe"}),
            mock.patch.object(git_ops, "worktree_fingerprint", return_value="abc"),
            mock.patch.object(adapters_mod, "resume_process_threads", return_value=True),
            mock.patch.object(git_ops.subprocess, "Popen", side_effect=lambda argv, **kw: (win_popen_calls.append((argv, kw)), mock_vp)[1]),
            mock.patch.object(git_ops.subprocess, "run", side_effect=lambda cmd, **kw: (win_tk_calls.append(cmd), sp.CompletedProcess(cmd, 0, "", ""))[1]),
        ):
            r_wto = git_ops.run_verify_command('python -c "print(\'A B\')"', str(vdir), timeout=1)
        self.assertFalse(r_wto["passed"])
        self.assertEqual(r_wto["exit_code"], -1)
        self.assertIsInstance(win_popen_calls[0][0], str)
        self.assertEqual(win_popen_calls[0][0], '"C:\\Windows\\System32\\cmd.exe" /d /s /c "python -c "print(\'A B\')""')
        self.assertNotIn('\\"', win_popen_calls[0][0])
        self.assertNotIn("start_new_session", win_popen_calls[0][1])
        self.assertIn("creationflags", win_popen_calls[0][1])
        self.assertEqual(win_tk_calls, [["taskkill", "/PID", "88888", "/T", "/F"]])

        # --- 3. extras.py: Windows English & Chinese ipconfig IPv4 parsing + Tailscale/LAN classification ---
        sample_ipconfig = (
            "Windows IP Configuration\r\n"
            "Unknown adapter Tailscale:\r\n"
            "   IPv4 Address. . . . . . . . . . . : 100.88.12.34\r\n"
            "Wireless LAN adapter WLAN:\r\n"
            "   IPv4 地址 . . . . . . . . . . . . : 192.168.50.101(首选)\r\n"
            "   Link-local IPv4 Address . . . . . : 169.254.1.2\r\n"
            "   IPv4 Address. . . . . . . . . . . : 127.0.0.1\r\n"
        )
        parsed_ips = extras._parse_ipconfig_ipv4(sample_ipconfig)
        self.assertIn("100.88.12.34", parsed_ips)
        self.assertIn("192.168.50.101", parsed_ips)
        with (
            mock.patch.object(extras.os, "name", "nt"),
            mock.patch.object(extras.subprocess, "run", return_value=sp.CompletedProcess(["ipconfig"], 0, sample_ipconfig, "")),
            mock.patch.object(extras.socket, "getaddrinfo", return_value=[]),
        ):
            net = extras.detect_network_ips()
        self.assertEqual(net["tailscale"], ["100.88.12.34"])
        self.assertEqual(net["lan"], ["192.168.50.101"])

        # --- 4. Local API key file check on Windows does not conflate POSIX 0600 with Windows ACL; remote stays fail-closed ---
        kfile = self.base / "local_api.env"
        kfile.write_text("API_KEY=fake_local_key_1234\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(kfile, 0o644)
            # POSIX strictly rejects 0644 (explicitly mock _is_windows=False so host OS never leaks)
            with mock.patch.object(settings_mod, "_is_windows", return_value=False):
                ok_posix, reason_posix = settings_mod.check_local_secret_file(kfile)
                self.assertFalse(ok_posix)
                self.assertEqual(reason_posix, "bad_mode")
        else:
            ok_win_host, reason_win_host = settings_mod.check_local_secret_file(kfile)
            self.assertTrue(ok_win_host)
            self.assertEqual(reason_win_host, "ok")
            _, fc_host, _ = settings_mod.load_revoked_bearer_state(self.base)
            self.assertTrue(fc_host)
        # Windows local key check verifies Windows ACLs without pretending 0600 is a Windows ACL
        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(settings_mod, "_windows_acl_is_private", return_value=True),
        ):
            ok_win, reason_win = settings_mod.check_local_secret_file(kfile)
            self.assertTrue(ok_win)
            self.assertEqual(reason_win, "ok")
            st_mm, _ = adapters_mod.MiniMaxAdapter(kfile).check()
            self.assertEqual(st_mm, "available")
            # Remote credentials MUST remain strictly fail-closed on Windows!
            self.assertFalse(settings_mod._has_private_file_mode(0o100600))
            _, fc_win, _ = settings_mod.load_revoked_bearer_state(self.base)
            self.assertTrue(fc_win)

    def test_stage_2c_portable_build_spec_and_fixed_runner_workflow(self):
        import importlib.util

        repo = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("build_portable", repo / "packaging" / "build_portable.py")
        assert spec and spec.loader
        bp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bp)

        cmd = bp.build_pyinstaller_cmd(self.base / "dist", self.base / "work")
        self.assertIn("--onedir", cmd)
        self.assertNotIn("--onefile", cmd)
        cmd_str = " ".join(cmd)
        self.assertIn("static", cmd_str)
        self.assertIn("config", cmd_str)
        self.assertIn("fake_agent.py", cmd_str)
        for mod in ("claude_read_guard", "minimax_worker", "openai_worker", "hub", "desktop_launcher"):
            self.assertIn(mod, cmd)

        wf = (repo / ".github" / "workflows" / "portable-desktop.yml").read_text(encoding="utf-8")
        for fixed_runner in ("macos-15", "windows-2025", "ubuntu-24.04"):
            self.assertIn(fixed_runner, wf)
        for forbidden in ("macos-14", "macos-latest", "windows-latest", "ubuntu-latest", "create-dmg", "appimagetool", "iscc", "gh release"):
            self.assertNotIn(forbidden, wf)
        self.assertIn("smoke_verify_portable.py", wf)

    def test_stage_2d_smoke_wait_timeout_on_silent_hanging_process(self):
        import importlib.util
        import subprocess as sp
        import time

        repo = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("smoke_verify_portable", repo / "packaging" / "smoke_verify_portable.py")
        assert spec and spec.loader
        sv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sv)

        proc = sp.Popen(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            text=True,
            **({"creationflags": sp.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}),
        )
        t0 = time.monotonic()
        try:
            with self.assertRaises(TimeoutError) as cm:
                sv.wait_for_ready_url(proc, timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 4.5, f"wait_for_ready_url blocked too long: {elapsed:.2f}s")
            self.assertIn("Timed out", str(cm.exception))
        finally:
            sv.stop_proc(proc)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    @unittest.skipUnless(os.name == "nt", "Windows Job Object descendant cleanup requires real Windows OS")
    def test_stage_2d_windows_job_object_cleans_grandchild_on_normal_exit_and_timeout(self):
        import time

        # 1. Normal exit path: parent spawns sleeping grandchild and exits 0 -> Job Object must kill grandchild
        wd_ok = self.base / "win_job_ok"
        wd_ok.mkdir()
        ad_ok = Adapter("fake_a", [sys.executable, FAKE], timeout=5)
        res_ok = ad_ok.run("MODE=spawn_exit", wd_ok)
        self.assertEqual(res_ok.status, "done")
        gc_pid_ok = int((wd_ok / "child.pid").read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and desktop_launcher._pid_alive(gc_pid_ok):
            time.sleep(0.05)
        self.assertFalse(desktop_launcher._pid_alive(gc_pid_ok), f"Grandchild {gc_pid_ok} survived normal exit")

        # 2. Timeout / cancel path: parent spawns sleeping grandchild and sleeps -> Job Object must kill grandchild
        wd_to = self.base / "win_job_to"
        wd_to.mkdir()
        ad_to = Adapter("fake_a", [sys.executable, FAKE], timeout=1)
        res_to = ad_to.run("MODE=child", wd_to, timeout=1)
        self.assertEqual(res_to.status, "timeout")
        gc_pid_to = int((wd_to / "child.pid").read_text(encoding="utf-8").strip())
        deadline2 = time.monotonic() + 3.0
        while time.monotonic() < deadline2 and desktop_launcher._pid_alive(gc_pid_to):
            time.sleep(0.05)
        self.assertFalse(desktop_launcher._pid_alive(gc_pid_to), f"Grandchild {gc_pid_to} survived timeout cleanup")

    def test_live_server_pid_graceful_wait_then_reuse_and_unverified_timeout(self):
        import subprocess as sp
        import time

        # 1. Server lock temporarily acquirable while metadata server_pid is alive, then becomes verifiable -> reuse
        d1 = self.base / "graceful_reuse_dir"
        d1.mkdir()
        lock_p1 = d1 / desktop_launcher.DesktopLauncher.LOCK_FILENAME
        sleeper = sp.Popen([sys.executable, "-c", "import time; time.sleep(10)"], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            lock_p1.write_text(
                json.dumps({
                    "lock_token": "tok_crash",
                    "launcher_pid": 999999,
                    "server_pid": sleeper.pid,
                    "instance_id": "",
                    "host": "127.0.0.1",
                    "port": 0,
                    "url": "",
                    "data_dir": str(d1.resolve()),
                }),
                encoding="utf-8",
            )

            def publish_later():
                time.sleep(0.35)
                lock_p1.write_text(
                    json.dumps({
                        "lock_token": "tok_live",
                        "launcher_pid": 999999,
                        "server_pid": sleeper.pid,
                        "instance_id": "inst_live",
                        "host": "127.0.0.1",
                        "port": 55555,
                        "url": "http://127.0.0.1:55555/",
                        "data_dir": str(d1.resolve()),
                    }),
                    encoding="utf-8",
                )

            pub_th = threading.Thread(target=publish_later)
            pub_th.start()
            try:
                with (
                    mock.patch.object(
                        desktop_launcher,
                        "_verify_hub_instance",
                        side_effect=lambda url, data_dir, expected_instance_id="", expected_server_pid=0: expected_instance_id == "inst_live",
                    ),
                    mock.patch.object(
                        desktop_launcher.DesktopLauncher,
                        "_build_child_argv",
                        side_effect=AssertionError("Launcher must reuse live server_pid instead of spawning a second Hub"),
                    ),
                ):
                    dl = desktop_launcher.DesktopLauncher(data_dir=d1, open_browser=False, reuse_existing=True, startup_timeout=3.0)
                    url = dl.start()
                self.assertEqual(url, "http://127.0.0.1:55555/")
                self.assertTrue(dl.reused_existing)
                self.assertIsNone(dl._proc)
            finally:
                pub_th.join(timeout=3.0)
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

        # 2. Live server_pid that never publishes verifiable identity still raises DesktopInstanceConflictError on timeout
        d2 = self.base / "unverified_timeout_dir"
        d2.mkdir()
        lock_p2 = d2 / desktop_launcher.DesktopLauncher.LOCK_FILENAME
        sleeper2 = sp.Popen([sys.executable, "-c", "import time; time.sleep(10)"], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            lock_p2.write_text(
                json.dumps({
                    "lock_token": "tok_unverified",
                    "launcher_pid": 999999,
                    "server_pid": sleeper2.pid,
                    "instance_id": "",
                    "host": "127.0.0.1",
                    "port": 0,
                    "url": "",
                    "data_dir": str(d2.resolve()),
                }),
                encoding="utf-8",
            )
            dl2 = desktop_launcher.DesktopLauncher(data_dir=d2, open_browser=False, reuse_existing=True, startup_timeout=0.4)
            with self.assertRaises(desktop_launcher.DesktopInstanceConflictError):
                dl2.start()
        finally:
            sleeper2.terminate()
            sleeper2.wait(timeout=5)

    def test_acquire_kernel_ownership_releases_lock_fd_on_metadata_exception(self):
        d3 = self.base / "fd_leak_guard_dir"
        d3.mkdir()
        dl = desktop_launcher.DesktopLauncher(data_dir=d3, open_browser=False)
        with mock.patch.object(dl, "_read_lock", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                dl._acquire_kernel_ownership()
        re_fd = hub_mod._acquire_os_file_lock(dl._server_lock_path)
        try:
            self.assertIsNotNone(re_fd, ".hub-server.lock fd must be released if metadata inspection raises")
        finally:
            if re_fd is not None:
                os.close(re_fd)

    def test_instance_lock_file_retries_and_succeeds_after_brief_contention(self):
        import subprocess as sp
        import time

        data_dir = self.base / "lock_retry_ok_data"
        cfg_dir = self.base / "lock_retry_ok_cfg"
        data_dir.mkdir()
        cfg_dir.mkdir()
        lock_file = data_dir / ".hub-server.lock"
        ready_file = self.base / "lock_retry_ok_ready.json"
        hub_py = str(Path(__file__).resolve().parents[1] / "hub.py")
        env = {**os.environ, "HUB_TEST_MODE": "1", "AGENT_HUB_CONFIG": str(cfg_dir)}

        fd = hub_mod._acquire_os_file_lock(lock_file)
        self.assertIsNotNone(fd)
        fd_box = [fd]
        fd_lock = threading.Lock()

        def _release_later():
            time.sleep(0.4)
            with fd_lock:
                if fd_box[0] is not None:
                    os.close(fd_box[0])
                    fd_box[0] = None

        rel_thread = threading.Thread(target=_release_later, daemon=True)
        rel_thread.start()
        proc = sp.Popen(
            [
                sys.executable,
                hub_py,
                "--host", "127.0.0.1",
                "--port", "0",
                "--root", str(data_dir),
                "--ready-file", str(ready_file),
                "--instance-lock-file", str(lock_file),
                "--fake-agents",
            ],
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            text=True,
            env=env,
        )
        try:
            info = desktop_launcher.wait_for_ready_file(ready_file, proc, timeout=10.0)
            self.assertTrue(info["url"].startswith("http://127.0.0.1:"))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            rel_thread.join(timeout=3)
            with fd_lock:
                if fd_box[0] is not None:
                    os.close(fd_box[0])
                    fd_box[0] = None

    def test_instance_lock_file_times_out_when_lock_held_continuously(self):
        import subprocess as sp
        import time

        data_dir = self.base / "lock_retry_timeout_data"
        cfg_dir = self.base / "lock_retry_timeout_cfg"
        data_dir.mkdir()
        cfg_dir.mkdir()
        lock_file = data_dir / ".hub-server.lock"
        ready_file = self.base / "lock_retry_timeout_ready.json"
        hub_py = str(Path(__file__).resolve().parents[1] / "hub.py")
        env = {**os.environ, "HUB_TEST_MODE": "1", "AGENT_HUB_CONFIG": str(cfg_dir)}

        fd = hub_mod._acquire_os_file_lock(lock_file)
        self.assertIsNotNone(fd)
        try:
            t0 = time.monotonic()
            res = sp.run(
                [
                    sys.executable,
                    hub_py,
                    "--host", "127.0.0.1",
                    "--port", "0",
                    "--root", str(data_dir),
                    "--ready-file", str(ready_file),
                    "--instance-lock-file", str(lock_file),
                    "--fake-agents",
                ],
                stdin=sp.DEVNULL,
                stdout=sp.PIPE,
                stderr=sp.PIPE,
                text=True,
                timeout=10,
                env=env,
            )
            elapsed = time.monotonic() - t0
            self.assertNotEqual(res.returncode, 0)
            self.assertGreaterEqual(elapsed, 4.5)
            self.assertIn("Another Agent Team Hub server already holds lock", res.stderr)
            self.assertFalse(ready_file.exists())
        finally:
            os.close(fd)

    def test_windows_acl_parsing_and_fail_closed_mocked(self):
        import subprocess as sp

        kfile = self.base / "mock_acl_key.env"
        kfile.write_text("API_KEY=test_key_1234\n", encoding="utf-8")
        user_sid = "S-1-5-21-100-200-300-1001"
        whoami_csv = f'"DESKTOP\\\\tester","{user_sid}"\n'

        def _run_whoami(cmd, **kwargs):
            self.assertEqual(cmd[0], "whoami")
            return sp.CompletedProcess(cmd, 0, whoami_csv, "")

        with (
            mock.patch.object(settings_mod.subprocess, "run", side_effect=_run_whoami),
            mock.patch.object(settings_mod, "_windows_allow_ace_sids", return_value=[user_sid, "S-1-5-18", "S-1-5-32-544"]) as ace_mock,
        ):
            settings_mod._windows_current_user_sid.cache_clear()
            self.assertTrue(settings_mod._windows_acl_is_private(kfile))
            ace_mock.assert_called_once_with(kfile)

        for bad_sids in (["S-1-1-0"], [user_sid, "S-1-5-32-545"], []):
            with (
                mock.patch.object(settings_mod.subprocess, "run", side_effect=_run_whoami),
                mock.patch.object(settings_mod, "_windows_allow_ace_sids", return_value=bad_sids),
            ):
                settings_mod._windows_current_user_sid.cache_clear()
                self.assertFalse(settings_mod._windows_acl_is_private(kfile))

        with (
            mock.patch.object(settings_mod.subprocess, "run", side_effect=_run_whoami),
            mock.patch.object(settings_mod, "_windows_allow_ace_sids", return_value=None),
        ):
            settings_mod._windows_current_user_sid.cache_clear()
            self.assertIsNone(settings_mod._windows_acl_is_private(kfile))

        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(settings_mod.subprocess, "run", side_effect=OSError("no whoami")),
        ):
            settings_mod._windows_current_user_sid.cache_clear()
            self.assertIsNone(settings_mod._windows_acl_is_private(kfile))
            ok, reason = settings_mod.check_local_secret_file(kfile)
            self.assertFalse(ok)
            self.assertEqual(reason, "windows_acl_unverified")

        settings_mod._windows_current_user_sid.cache_clear()

        target_secret = self.base / "fail_closed_secret.env"
        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(settings_mod, "_windows_harden_acl", return_value=False),
        ):
            with self.assertRaises(OSError):
                settings_mod._write_private(target_secret, "API_KEY=secret\n")
            self.assertFalse(target_secret.exists())
            self.assertFalse(target_secret.with_suffix(".env.tmp").exists())

    def test_windows_harden_acl_removes_remaining_foreign_explicit_aces(self):
        import subprocess as sp

        hfile = self.base / "harden_target.env"
        hfile.write_text("API_KEY=x\n", encoding="utf-8")
        user_sid = "S-1-5-21-100-200-300-1003"
        calls: list[list[str]] = []

        def _run(cmd, **kwargs):
            calls.append(list(cmd))
            return sp.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(settings_mod, "_windows_current_user_sid", return_value=user_sid),
            mock.patch.object(settings_mod.subprocess, "run", side_effect=_run),
            mock.patch.object(settings_mod, "_windows_allow_ace_sids", return_value=[user_sid, "S-1-5-32-545", "S-1-5-18", "S-1-1-0"]),
        ):
            self.assertTrue(settings_mod._windows_harden_acl(hfile))
        self.assertEqual(calls[0], ["icacls", str(hfile), "/inheritance:r", "/grant:r", f"*{user_sid}:F"])
        self.assertEqual(calls[1], ["icacls", str(hfile), "/remove:g", "*S-1-1-0", "*S-1-5-32-545"])

        calls.clear()
        with (
            mock.patch.object(settings_mod, "_windows_current_user_sid", return_value=user_sid),
            mock.patch.object(settings_mod.subprocess, "run", side_effect=_run),
            mock.patch.object(settings_mod, "_windows_allow_ace_sids", return_value=[user_sid]),
        ):
            self.assertTrue(settings_mod._windows_harden_acl(hfile))
        self.assertEqual(len(calls), 1)

        with (
            mock.patch.object(settings_mod, "_windows_current_user_sid", return_value=user_sid),
            mock.patch.object(settings_mod.subprocess, "run", side_effect=_run),
            mock.patch.object(settings_mod, "_windows_allow_ace_sids", return_value=None),
        ):
            self.assertFalse(settings_mod._windows_harden_acl(hfile))

    def test_windows_acl_check_is_not_cached_across_acl_only_changes(self):
        cfile = self.base / "acl_only_change_key.env"
        cfile.write_text("API_KEY=v1\n", encoding="utf-8")
        user_sid = "S-1-5-21-100-200-300-1002"
        st_before = cfile.stat()
        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(settings_mod, "_windows_current_user_sid", return_value=user_sid),
            mock.patch.object(settings_mod, "_windows_harden_acl", return_value=False),
            mock.patch.object(
                settings_mod,
                "_windows_allow_ace_sids",
                side_effect=[[user_sid, "S-1-5-18"], [user_sid, "S-1-5-32-545"]],
            ) as ace_mock,
        ):
            self.assertEqual(settings_mod.check_local_secret_file(cfile), (True, "ok"))
            # ACL widened without touching content: mtime/size unchanged, must still be detected.
            self.assertEqual((cfile.stat().st_mtime_ns, cfile.stat().st_size), (st_before.st_mtime_ns, st_before.st_size))
            self.assertEqual(settings_mod.check_local_secret_file(cfile), (False, "windows_acl_open"))
            self.assertEqual(ace_mock.call_count, 2)

    @unittest.skipUnless(os.name == "nt", "Windows-only real ACL test")
    def test_windows_real_acl_hardening_and_recheck(self):
        import subprocess as sp

        cfg = self.base / "win_acl_cfg"
        cfg.mkdir()
        with mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(cfg)}):
            settings_mod.save_key("minimax", "test_win_acl_key_123456")
            kpath = settings_mod.key_file("minimax")
            self.assertTrue(settings_mod._windows_acl_is_private(kpath))

            grant = sp.run(
                ["icacls", str(kpath), "/grant", "*S-1-5-32-545:R"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(grant.returncode, 0, grant.stderr)
            self.assertFalse(settings_mod._windows_acl_is_private(kpath))

            with mock.patch.object(settings_mod, "_windows_harden_acl", return_value=False):
                ok_fail, reason_fail = settings_mod.check_local_secret_file(kpath)
                self.assertFalse(ok_fail)
                self.assertEqual(reason_fail, "windows_acl_open")

            ok_fix, reason_fix = settings_mod.check_local_secret_file(kpath)
            self.assertTrue(ok_fix)
            self.assertEqual(reason_fix, "ok")
            self.assertTrue(settings_mod._windows_acl_is_private(kpath))


    def test_windows_suspended_popen_order_and_resume_failure_mocked(self):
        import io
        import adapters as adapters_mod

        wd = self.base / "win_suspend_mock_wd"
        wd.mkdir()
        ad = Adapter("fake_a", [sys.executable, FAKE], timeout=5)
        order: list[str] = []
        seen_flags: list[int] = []

        def _make_pipe(data: bytes):
            r_fd, w_fd = os.pipe()
            if data:
                os.write(w_fd, data)
            os.close(w_fd)
            return os.fdopen(r_fd, "rb", buffering=0)

        class _FakeProc:
            def __init__(self, pid=54321, with_pipes=True):
                self.pid = pid
                self.stdout = _make_pipe(b"resumed_output\n") if with_pipes else io.BytesIO(b"")
                self.stderr = _make_pipe(b"") if with_pipes else io.BytesIO(b"")
                self.returncode = 0
                self.killed = False

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.killed = True

            def communicate(self, timeout=None):
                return ("", "")

        def _fake_popen(argv, **kw):
            seen_flags.append(int(kw.get("creationflags", 0)))
            return _FakeProc()

        def _fake_job(pid):
            order.append("job")
            return None

        def _fake_resume_ok(pid):
            order.append("resume")
            return True

        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(adapters_mod.subprocess, "Popen", side_effect=_fake_popen),
            mock.patch.object(adapters_mod.WindowsProcessJob, "create_for_pid", side_effect=_fake_job),
            mock.patch.object(adapters_mod, "resume_process_threads", side_effect=_fake_resume_ok),
            mock.patch.object(adapters_mod.Adapter, "_kill_group_and_children"),
        ):
            res = ad.run("hello", wd, pid_callback=lambda pid: order.append(f"pid:{pid}"))
        self.assertEqual(res.status, "done")
        self.assertTrue(seen_flags and (seen_flags[0] & adapters_mod.CREATE_SUSPENDED) == adapters_mod.CREATE_SUSPENDED)
        self.assertEqual(order, ["job", "resume", "pid:54321"])

        fail_calls: list[str] = []
        with (
            mock.patch.object(settings_mod, "_is_windows", return_value=True),
            mock.patch.object(adapters_mod.subprocess, "Popen", side_effect=_fake_popen),
            mock.patch.object(adapters_mod.WindowsProcessJob, "create_for_pid", return_value=None),
            mock.patch.object(adapters_mod, "resume_process_threads", return_value=False),
            mock.patch.object(adapters_mod.Adapter, "_kill_group_and_children", side_effect=lambda p, win_job=None: fail_calls.append("killed")),
        ):
            res_fail = ad.run("hello", wd, pid_callback=lambda pid: fail_calls.append("pid_cb"))
        self.assertEqual(res_fail.status, "failed")
        self.assertEqual(fail_calls, ["killed"])

        import git_ops
        v_flags: list[int] = []
        v_proc = _FakeProc(pid=65432, with_pipes=False)
        v_proc.stdout = io.StringIO("")
        with (
            mock.patch.object(git_ops.os, "name", "nt"),
            mock.patch.object(git_ops.subprocess, "Popen", side_effect=lambda *a, **kw: (v_flags.append(int(kw.get("creationflags", 0))), v_proc)[1]),
            mock.patch.object(adapters_mod.WindowsProcessJob, "create_for_pid", return_value=None),
            mock.patch.object(adapters_mod, "resume_process_threads", return_value=False),
            mock.patch.object(git_ops, "worktree_fingerprint", return_value="sha"),
        ):
            vres = git_ops.run_verify_command("echo hi", wd, timeout=5)
        self.assertTrue(v_flags and (v_flags[0] & adapters_mod.CREATE_SUSPENDED) == adapters_mod.CREATE_SUSPENDED)
        self.assertTrue(v_proc.killed)
        self.assertFalse(vres["passed"])

    @unittest.skipUnless(os.name == "nt", "Windows-only suspended Job Object test")
    def test_windows_suspended_job_cleans_grandchild_and_captures_output(self):
        import time

        wd = self.base / "win_suspend_real_wd"
        wd.mkdir()
        ad = Adapter("fake_a", [sys.executable, FAKE], timeout=10)
        res = ad.run("MODE=spawn_exit", wd)
        self.assertEqual(res.status, "done", res.stderr_tail)
        self.assertIn("parent finished", res.output)
        gpid = int((wd / "child.pid").read_text(encoding="utf-8").strip())
        time.sleep(0.2)
        self.assertFalse(desktop_launcher._pid_alive(gpid), f"Grandchild {gpid} should be terminated by Job Object")


if __name__ == "__main__":
    unittest.main()
