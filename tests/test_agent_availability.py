"""Regression tests for AI availability state machine:
- Transient probe_failed (--version timeout) auto-recovers on next check (available -> timeout -> available).
- Sticky provider_rejected (disable_agent) does NOT auto-recover on periodic check or /check, and recovers on manual /ping.
- needs_login (reason=auth) stays sticky on periodic check, allows manual /ping, and recovers to available on ping success.
"""
from __future__ import annotations

import http.client
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import adapters as adapters_mod
from adapters import Adapter
from hub import Handler, Hub

FAKE = str(Path(__file__).resolve().parent / "fake_agent.py")


def wait_terminal(hub: Hub, tid: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with hub.lock:
            row = hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if row and row["status"] in ("done", "failed", "cancelled", "hop_limit", "waiting_user"):
            return dict(row)
        time.sleep(0.05)
    raise TimeoutError(f"Task {tid} did not reach terminal state")


class AgentAvailabilityStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ath_agent_sm_")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_hub_and_server(self, sub: str, *, start_scheduler: bool) -> tuple[Hub, int]:
        sub_root = self.root / sub
        sub_root.mkdir(parents=True, exist_ok=True)
        adapters = {
            "fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=5),
            "fake_b": Adapter("fake_b", [sys.executable, FAKE], timeout=5),
        }
        hub = Hub(sub_root, adapters, start_scheduler=start_scheduler)
        H = type(
            "AvailTestH",
            (Handler,),
            {"hub": hub, "remote_token": None, "_remote_listener": False, "log_message": lambda *a: None},
        )
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def _cleanup():
            srv.shutdown()
            srv.server_close()
            hub.close()

        self.addCleanup(_cleanup)
        return hub, srv.server_port

    def _stop_scheduler(self, hub: Hub) -> None:
        if hub.thread is not None:
            hub.stop_event.set()
            hub.thread.join(timeout=15)
            self.assertFalse(hub.thread.is_alive(), "Scheduler thread did not exit in time")

    @staticmethod
    def _post(port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        raw = json.dumps(body or {}).encode("utf-8")
        conn.request("POST", path, body=raw, headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def _agent_row(self, hub: Hub, name: str) -> dict:
        row = hub.db.execute("SELECT name, status, detail, reason FROM agents WHERE name=?", (name,)).fetchone()
        self.assertIsNotNone(row)
        return dict(row)

    def test_probe_timeout_auto_recovers_on_next_check(self):
        # Dedicated Hub with start_scheduler=False so no background scheduler thread races mocked _check_agents()
        hub, port = self._make_hub_and_server("probe", start_scheduler=False)

        # Step 1: initial available
        self.assertEqual(self._agent_row(hub, "fake_a")["status"], "available")
        self.assertEqual(self._agent_row(hub, "fake_a")["reason"], "")

        # Step 2: Adapter.check() --version times out -> unavailable with reason=probe_failed
        with mock.patch.object(adapters_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(["python", "--version"], 8)):
            hub._check_agents()
        r_to = self._agent_row(hub, "fake_a")
        self.assertEqual(r_to["status"], "unavailable")
        self.assertEqual(r_to["reason"], "probe_failed")

        # Step 3: Next periodic _check_agents() succeeds -> automatically recovers to available!
        hub._check_agents()
        r_ok = self._agent_row(hub, "fake_a")
        self.assertEqual(r_ok["status"], "available")
        self.assertEqual(r_ok["reason"], "")

        # Also verify /check endpoint recovers from probe_failed
        with mock.patch.object(adapters_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(["python", "--version"], 8)):
            hub._check_agents()
        self.assertEqual(self._agent_row(hub, "fake_a")["status"], "unavailable")
        sc, body = self._post(port, "/api/agents/fake_a/check")
        self.assertEqual(sc, 200)
        self.assertEqual(body["status"], "available")
        self.assertEqual(self._agent_row(hub, "fake_a")["status"], "available")
        self.assertEqual(self._agent_row(hub, "fake_a")["reason"], "")

    def test_provider_rejected_stays_sticky_until_manual_ping_succeeds(self):
        hub, port = self._make_hub_and_server("rej", start_scheduler=True)
        # Trigger disable_agent via fake_agent MODE=ineligible, then stop scheduler before synchronous _check_agents() assertions
        tid = hub.create_task("ineligible test", "MODE=ineligible", ["fake_a"], "pipeline")
        wait_terminal(hub, tid)
        self._stop_scheduler(hub)

        r_rej = self._agent_row(hub, "fake_a")
        self.assertEqual(r_rej["status"], "unavailable")
        self.assertEqual(r_rej["reason"], "provider_rejected")

        # Periodic _check_agents() MUST NOT auto-recover provider_rejected
        hub._check_agents()
        self.assertEqual(self._agent_row(hub, "fake_a")["status"], "unavailable")
        self.assertEqual(self._agent_row(hub, "fake_a")["reason"], "provider_rejected")

        # /check MUST NOT auto-recover provider_rejected
        sc_chk, body_chk = self._post(port, "/api/agents/fake_a/check")
        self.assertEqual(sc_chk, 200)
        self.assertEqual(body_chk["status"], "unavailable")
        self.assertEqual(self._agent_row(hub, "fake_a")["status"], "unavailable")
        self.assertEqual(self._agent_row(hub, "fake_a")["reason"], "provider_rejected")

        # Manual /ping succeeds -> recovers to available and clears reason!
        sc_ping, body_ping = self._post(port, "/api/agents/fake_a/ping")
        self.assertEqual(sc_ping, 200)
        self.assertEqual(body_ping["status"], "done")
        r_rec = self._agent_row(hub, "fake_a")
        self.assertEqual(r_rec["status"], "available")
        self.assertEqual(r_rec["reason"], "")

    def test_needs_login_stays_sticky_on_check_and_allows_manual_ping_recovery(self):
        hub, port = self._make_hub_and_server("auth", start_scheduler=True)
        # Trigger needs_login via fake_agent MODE=login, then stop scheduler before synchronous _check_agents() assertions
        tid = hub.create_task("login test", "MODE=login", ["fake_b"], "pipeline")
        wait_terminal(hub, tid)
        self._stop_scheduler(hub)

        r_auth = self._agent_row(hub, "fake_b")
        self.assertEqual(r_auth["status"], "needs_login")
        self.assertEqual(r_auth["reason"], "auth")

        # Periodic _check_agents() keeps needs_login sticky
        hub._check_agents()
        self.assertEqual(self._agent_row(hub, "fake_b")["status"], "needs_login")
        self.assertEqual(self._agent_row(hub, "fake_b")["reason"], "auth")

        # Manual /ping on needs_login MUST be allowed (NOT rejected as "unavailable or busy") and recover on success!
        sc_ping, body_ping = self._post(port, "/api/agents/fake_b/ping")
        self.assertEqual(sc_ping, 200, f"Expected manual ping on needs_login to succeed, got {sc_ping}: {body_ping}")
        self.assertEqual(body_ping["status"], "done")
        r_rec = self._agent_row(hub, "fake_b")
        self.assertEqual(r_rec["status"], "available")
        self.assertEqual(r_rec["reason"], "")

    def test_legacy_db_backfill_preserves_sticky_provider_rejected_and_recovers_probe_failed(self):
        import sqlite3

        legacy_root = self.root / "legacy_upgrade_hub"
        legacy_root.mkdir()
        # 1. Simulate a pre-3d46af9 SQLite DB (4-column agents table without reason column)
        con = sqlite3.connect(legacy_root / "hub.sqlite3")
        try:
            con.execute("CREATE TABLE agents (name TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT, checked_at TEXT)")
            con.executemany(
                "INSERT INTO agents(name, status, detail, checked_at) VALUES (?, ?, ?, '2026-01-01T00:00:00Z')",
                [
                    ("fake_a", "unavailable", "Provider rejected this CLI; manually check entry/account"),
                    ("fake_b", "unavailable", "Use manual model ping to confirm provider access"),
                    ("fake_c", "unavailable", "Version check failed or timed out"),
                    ("fake_d", "needs_login", "Sign in manually"),
                ],
            )
            con.commit()
        finally:
            con.close()

        # 2. Reopen Hub with adapters whose check() always returns ('available', 'ok')
        adapters = {
            n: Adapter(n, [sys.executable, FAKE], timeout=5)
            for n in ("fake_a", "fake_b", "fake_c", "fake_d")
        }
        upgraded = Hub(legacy_root, adapters, start_scheduler=False)
        UpH = type("UpH", (Handler,), {"hub": upgraded, "remote_token": None, "_remote_listener": False, "log_message": lambda *a: None})
        up_srv = ThreadingHTTPServer(("127.0.0.1", 0), UpH)
        up_port = up_srv.server_port
        threading.Thread(target=up_srv.serve_forever, daemon=True).start()
        try:
            rows = {
                r["name"]: dict(r)
                for r in upgraded.db.execute("SELECT name, status, detail, reason FROM agents").fetchall()
            }
            # Both legacy provider-rejected rows remain sticky unavailable with reason='provider_rejected'
            self.assertEqual(rows["fake_a"]["status"], "unavailable")
            self.assertEqual(rows["fake_a"]["reason"], "provider_rejected")
            self.assertEqual(rows["fake_b"]["status"], "unavailable")
            self.assertEqual(rows["fake_b"]["reason"], "provider_rejected")
            # Ordinary legacy probe-failure row ('Version check failed or timed out') auto-recovers to available!
            self.assertEqual(rows["fake_c"]["status"], "available")
            self.assertEqual(rows["fake_c"]["reason"], "")
            # Legacy needs_login row is backfilled to reason='auth' and stays sticky
            self.assertEqual(rows["fake_d"]["status"], "needs_login")
            self.assertEqual(rows["fake_d"]["reason"], "auth")

            # Manual /ping on both backfilled provider_rejected agents recovers them to available
            for target_name in ("fake_a", "fake_b"):
                c = http.client.HTTPConnection("127.0.0.1", up_port, timeout=10)
                c.request("POST", f"/api/agents/{target_name}/ping", body=b"{}", headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{up_port}"})
                resp = c.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                c.close()
                self.assertEqual(resp.status, 200)
                self.assertEqual(body["status"], "done")
                after = dict(upgraded.db.execute("SELECT status, reason FROM agents WHERE name=?", (target_name,)).fetchone())
                self.assertEqual(after["status"], "available")
                self.assertEqual(after["reason"], "")
        finally:
            up_srv.shutdown()
            up_srv.server_close()
            upgraded.close()


if __name__ == "__main__":
    unittest.main()
