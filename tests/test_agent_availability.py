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
        row = hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if row and row["status"] in ("done", "failed", "cancelled", "hop_limit", "waiting_user"):
            return dict(row)
        time.sleep(0.05)
    raise TimeoutError(f"Task {tid} did not reach terminal state")


class AgentAvailabilityStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ath_agent_sm_")
        self.root = Path(self.tmp.name)
        self.adapters = {
            "fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=5),
            "fake_b": Adapter("fake_b", [sys.executable, FAKE], timeout=5),
        }
        self.hub = Hub(self.root, self.adapters, start_scheduler=True)
        H = type("AvailTestH", (Handler,), {"hub": self.hub, "remote_token": None, "_remote_listener": False, "log_message": lambda *a: None})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        self.tmp.cleanup()

    def _post(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        raw = json.dumps(body or {}).encode("utf-8")
        conn.request("POST", path, body=raw, headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def _agent_row(self, name: str) -> dict:
        row = self.hub.db.execute("SELECT name, status, detail, reason FROM agents WHERE name=?", (name,)).fetchone()
        self.assertIsNotNone(row)
        return dict(row)

    def test_probe_timeout_auto_recovers_on_next_check(self):
        # Step 1: initial available
        self.assertEqual(self._agent_row("fake_a")["status"], "available")
        self.assertEqual(self._agent_row("fake_a")["reason"], "")

        # Step 2: Adapter.check() --version times out -> unavailable with reason=probe_failed
        with mock.patch.object(adapters_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(["python", "--version"], 8)):
            self.hub._check_agents()
        r_to = self._agent_row("fake_a")
        self.assertEqual(r_to["status"], "unavailable")
        self.assertEqual(r_to["reason"], "probe_failed")

        # Step 3: Next periodic _check_agents() succeeds -> automatically recovers to available!
        self.hub._check_agents()
        r_ok = self._agent_row("fake_a")
        self.assertEqual(r_ok["status"], "available")
        self.assertEqual(r_ok["reason"], "")

        # Also verify /check endpoint recovers from probe_failed
        with mock.patch.object(adapters_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(["python", "--version"], 8)):
            self.hub._check_agents()
        self.assertEqual(self._agent_row("fake_a")["status"], "unavailable")
        sc, body = self._post("/api/agents/fake_a/check")
        self.assertEqual(sc, 200)
        self.assertEqual(body["status"], "available")
        self.assertEqual(self._agent_row("fake_a")["status"], "available")
        self.assertEqual(self._agent_row("fake_a")["reason"], "")

    def test_provider_rejected_stays_sticky_until_manual_ping_succeeds(self):
        # Trigger disable_agent via fake_agent MODE=ineligible
        tid = self.hub.create_task("ineligible test", "MODE=ineligible", ["fake_a"], "pipeline")
        wait_terminal(self.hub, tid)

        r_rej = self._agent_row("fake_a")
        self.assertEqual(r_rej["status"], "unavailable")
        self.assertEqual(r_rej["reason"], "provider_rejected")

        # Periodic _check_agents() MUST NOT auto-recover provider_rejected
        self.hub._check_agents()
        self.assertEqual(self._agent_row("fake_a")["status"], "unavailable")
        self.assertEqual(self._agent_row("fake_a")["reason"], "provider_rejected")

        # /check MUST NOT auto-recover provider_rejected
        sc_chk, body_chk = self._post("/api/agents/fake_a/check")
        self.assertEqual(sc_chk, 200)
        self.assertEqual(body_chk["status"], "unavailable")
        self.assertEqual(self._agent_row("fake_a")["status"], "unavailable")
        self.assertEqual(self._agent_row("fake_a")["reason"], "provider_rejected")

        # Manual /ping succeeds -> recovers to available and clears reason!
        sc_ping, body_ping = self._post("/api/agents/fake_a/ping")
        self.assertEqual(sc_ping, 200)
        self.assertEqual(body_ping["status"], "done")
        r_rec = self._agent_row("fake_a")
        self.assertEqual(r_rec["status"], "available")
        self.assertEqual(r_rec["reason"], "")

    def test_needs_login_stays_sticky_on_check_and_allows_manual_ping_recovery(self):
        # Trigger needs_login via fake_agent MODE=login
        tid = self.hub.create_task("login test", "MODE=login", ["fake_b"], "pipeline")
        wait_terminal(self.hub, tid)

        r_auth = self._agent_row("fake_b")
        self.assertEqual(r_auth["status"], "needs_login")
        self.assertEqual(r_auth["reason"], "auth")

        # Periodic _check_agents() keeps needs_login sticky
        self.hub._check_agents()
        self.assertEqual(self._agent_row("fake_b")["status"], "needs_login")
        self.assertEqual(self._agent_row("fake_b")["reason"], "auth")

        # Manual /ping on needs_login MUST be allowed (NOT rejected as "unavailable or busy") and recover on success!
        sc_ping, body_ping = self._post("/api/agents/fake_b/ping")
        self.assertEqual(sc_ping, 200, f"Expected manual ping on needs_login to succeed, got {sc_ping}: {body_ping}")
        self.assertEqual(body_ping["status"], "done")
        r_rec = self._agent_row("fake_b")
        self.assertEqual(r_rec["status"], "available")
        self.assertEqual(r_rec["reason"], "")


if __name__ == "__main__":
    unittest.main()
