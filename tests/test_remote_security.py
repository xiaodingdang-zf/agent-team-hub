from __future__ import annotations

import http.client
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import Adapter, Result
from hub import Handler, Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class RemoteSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ath_rem_sec_")
        self.base = Path(self.tmp.name)
        self.cfg = self.base / "cfg"
        self.dev_root = self.base / "projects"
        self.proj = self.dev_root / "demo"
        self.proj.mkdir(parents=True)
        (self.proj / "main.py").write_text("print('hi')\n", encoding="utf-8")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AGENT_HUB_CONFIG": str(self.cfg),
                "AGENT_HUB_DEV_ROOT": str(self.dev_root),
                "HUB_REMOTE_LOOPBACK": "1",
            },
        )
        self.env_patch.start()
        ad = Adapter("codex", [sys.executable, FAKE], timeout=5)
        ad.run = lambda *a, **kw: Result("done", "ok", "", 0.01)
        self.hub = Hub(self.base / "hub_data", {"codex": ad}, start_scheduler=False)
        self.hub.dev_root = self.dev_root

        LocalH = type("LocalH", (Handler,), {"hub": self.hub, "remote_token": None, "_remote_listener": False})
        self.loc_srv = ThreadingHTTPServer(("127.0.0.1", 0), LocalH)
        threading.Thread(target=self.loc_srv.serve_forever, daemon=True).start()
        self.lport = self.loc_srv.server_port

    def tearDown(self):
        self.loc_srv.shutdown()
        self.loc_srv.server_close()
        self.hub.close()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _http(self, port: int, method: str, path: str, headers: dict | None = None, body: str | bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        if isinstance(body, str):
            body = body.encode("utf-8")
        hdrs = {"Host": f"127.0.0.1:{port}", **(headers or {})}
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        out_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, out_hdrs, raw

    def test_checkpoint_a_pairing_one_time_preview_safe_rate_limit_and_log_redaction(self):
        log_buf = io.StringIO()
        root_logger = logging.getLogger()
        prev_level = root_logger.level
        root_logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(log_buf)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        root_logger.addHandler(handler)
        try:
            st, _, raw = self._http(
                self.lport,
                "POST",
                "/api/remote",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"enabled": True, "port": 0}),
            )
            self.assertEqual(st, 200)
            rem = json.loads(raw)
            rport = rem["port"]
            pair_code = rem["pair_code"]
            self.assertEqual(len(pair_code), 9)
            ticket = rem["selected_url"].split("?pair=", 1)[1]

            # 1. Legacy ?token= and API ?pair= query bypasses are strictly rejected (403)
            for mth, pth in [
                ("GET", f"/?token={ticket}"),
                ("GET", "/?token=old_legacy_master_token_123456"),
                ("GET", f"/api/state?token={ticket}"),
                ("GET", f"/api/state?pair={ticket}"),
                ("GET", f"/api/settings?pair={ticket}"),
                ("POST", f"/api/tasks?pair={ticket}"),
                ("POST", f"/api/tasks?token={ticket}"),
            ]:
                sc, hdrs, _ = self._http(
                    rport,
                    mth,
                    pth,
                    headers={"Host": f"100.64.0.9:{rport}", **({"Content-Type": "application/json"} if mth == "POST" else {})},
                    body="{}" if mth == "POST" else None,
                )
                self.assertEqual(sc, 403, f"Expected 403 for {mth} {pth}, got {sc}")
                self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

            # Also simulate nested URL query on local /api/remote
            nested_secret = "SECRET_NESTED_QUERY_VALUE_999"
            self._http(
                self.lport,
                "GET",
                f"/api/remote?url=http%3A%2F%2F100.64.0.9%3A{rport}%2F%3Ftoken%3D{nested_secret}",
            )

            # 2. Link previewers doing multiple GET /?pair=<ticket> do NOT consume the ticket!
            for _ in range(3):
                sc_get, hdrs_get, html_get = self._http(rport, "GET", f"/?pair={ticket}", headers={"Host": f"100.64.0.9:{rport}"})
                self.assertEqual(sc_get, 200)
                self.assertIsNone(hdrs_get.get("set-cookie"))
                self.assertEqual(hdrs_get.get("referrer-policy"), "no-referrer")
                self.assertIn("/api/remote/pair", html_get)

            # 3. Redeeming via POST /api/remote/pair succeeds ONCE, and replay immediately returns 403
            pair_hdrs = {
                "Host": f"100.64.0.9:{rport}",
                "Origin": f"http://100.64.0.9:{rport}",
                "Content-Type": "application/json",
                "X-ATH-Requested-With": "web",
            }
            sc_ok, hdrs_ok, _ = self._http(rport, "POST", "/api/remote/pair", headers=pair_hdrs, body=json.dumps({"ticket": ticket}))
            self.assertEqual(sc_ok, 200)
            self.assertIn("ath_session=", hdrs_ok.get("set-cookie", ""))

            sc_replay, _, _ = self._http(rport, "POST", "/api/remote/pair", headers=pair_hdrs, body=json.dumps({"ticket": ticket}))
            self.assertEqual(sc_replay, 403)
            sc_code_replay, _, _ = self._http(rport, "POST", "/api/remote/pair", headers=pair_hdrs, body=json.dumps({"code": pair_code}))
            self.assertEqual(sc_code_replay, 403)

            # 4. Expiry check: expired pairing credential is rejected with 403
            exp_pair = self.hub._ensure_pairing_credential(refresh=True)
            with self.hub.lock:
                self.hub._pair_state["expires_at"] = time.time() - 1
                self.hub._pair_rate.clear()
            sc_exp, _, _ = self._http(rport, "POST", "/api/remote/pair", headers=pair_hdrs, body=json.dumps({"code": exp_pair["code_display"]}))
            self.assertEqual(sc_exp, 403)

            # 5. Attempt cap (5 wrong guesses invalidates the code even before expiry!)
            att_pair = self.hub._ensure_pairing_credential(refresh=True)
            with self.hub.lock:
                self.hub._pair_rate.clear()
            for _ in range(5):
                sc_bad, _, _ = self._http(rport, "POST", "/api/remote/pair", headers=pair_hdrs, body=json.dumps({"code": "WWWW-WWWW"}))
                self.assertEqual(sc_bad, 403)
            with self.hub.lock:
                self.hub._pair_rate.clear()
            # Now even the real code is rejected because 5 failed attempts burned it!
            sc_burned, _, _ = self._http(rport, "POST", "/api/remote/pair", headers=pair_hdrs, body=json.dumps({"code": att_pair["code_display"]}))
            self.assertEqual(sc_burned, 403)

            # 6. Rate limiting: >6 rapid attempts in 10s returns 429
            self.hub._ensure_pairing_credential(refresh=True)
            with self.hub.lock:
                self.hub._pair_rate.clear()
            statuses = []
            for _ in range(7):
                s_try, _, _ = self._http(rport, "POST", "/api/remote/pair", headers=pair_hdrs, body=json.dumps({"code": "ZZZZ-ZZZZ"}))
                statuses.append(s_try)
            self.assertEqual(statuses[-1], 429)

            # 7. Logs contain ZERO raw query secrets (ticket, nested_secret, old_legacy_master_token_123456)
            logs = log_buf.getvalue()
            self.assertNotIn(ticket, logs)
            self.assertNotIn(nested_secret, logs)
            self.assertNotIn("old_legacy_master_token_123456", logs)
            self.assertIn("?[REDACTED]", logs)
        finally:
            root_logger.removeHandler(handler)
            root_logger.setLevel(prev_level)

    def test_checkpoint_b_hashed_sessions_0600_network_roam_revocation_and_scheme1_boundary(self):
        # Create a dev task with verify_cmd + an active discussion + an Arena task locally first
        dev_tid = self.hub.create_task(
            "Dev Task",
            "Write feature",
            ["codex"],
            "pipeline",
            confirm_steps=True,
            project_dir=str(self.proj),
            use_worktree=True,
            verify_cmd="echo SHOULD_NEVER_RUN_FROM_REMOTE",
        )
        m_dev = self.hub.db.execute("SELECT id FROM messages WHERE task_id=?", (dev_tid,)).fetchone()["id"]
        self.hub._execute(m_dev)

        chat_tid = self.hub.create_task("Group Chat", "Topic", ["codex"], "discuss", rounds=1)
        m_chat = self.hub.db.execute("SELECT id FROM messages WHERE task_id=?", (chat_tid,)).fetchone()["id"]
        self.hub._execute(m_chat)

        # Enable remote companion
        st, _, raw = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": 0}),
        )
        self.assertEqual(st, 200)
        rem1 = json.loads(raw)
        rport = rem1["port"]

        def pair_device(ua: str) -> str:
            p = self.hub._ensure_pairing_credential(refresh=True)
            sc, hdrs, _ = self._http(
                rport,
                "POST",
                "/api/remote/pair",
                headers={
                    "Host": f"100.64.0.9:{rport}",
                    "Origin": f"http://100.64.0.9:{rport}",
                    "Content-Type": "application/json",
                    "X-ATH-Requested-With": "web",
                    "User-Agent": ua,
                },
                body=json.dumps({"code": p["code_display"]}),
            )
            self.assertEqual(sc, 200)
            return hdrs["set-cookie"].split(";", 1)[0]

        cookie_dev1 = pair_device("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15E148 Safari/604.1")
        cookie_dev2 = pair_device("Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) Mobile/15E148")
        raw_tok1 = cookie_dev1.split("=", 1)[1]
        raw_tok2 = cookie_dev2.split("=", 1)[1]

        # 1. Verify 0600 file stores ONLY SHA-256 digests, NEVER raw session tokens or legacy remote.token
        sess_file = self.cfg / "remote_sessions.json"
        self.assertTrue(sess_file.is_file())
        self.assertEqual(sess_file.stat().st_mode & 0o777, 0o600)
        disk_text = sess_file.read_text(encoding="utf-8")
        self.assertNotIn(raw_tok1, disk_text)
        self.assertNotIn(raw_tok2, disk_text)
        self.assertEqual(len(json.loads(disk_text)["sessions"]), 2)
        self.assertFalse((self.cfg / "remote.token").exists())

        # Legacy Cookie: ath_token=... is rejected (403)
        sc_legacy_ck, _, _ = self._http(
            rport,
            "GET",
            "/api/state",
            headers={"Host": f"100.64.0.9:{rport}", "Cookie": f"ath_token={raw_tok1}"},
        )
        self.assertEqual(sc_legacy_ck, 403)

        # 2. Network roaming / UA change does NOT kick out paired mobile device
        sc_roam, _, _ = self._http(
            rport,
            "GET",
            "/api/state",
            headers={
                "Host": f"192.168.50.10:{rport}",
                "Cookie": cookie_dev1,
                "User-Agent": "CompletelyDifferentCellularProxy/1.0",
            },
        )
        self.assertEqual(sc_roam, 200)

        # 3. Scheme 1 Default-Deny Matrix (BOTH Cookie AND Bearer must block every tool/cmd/git write!)
        bearer_secret = "explicit_cli_bearer_secret_1234567890"
        self.hub._remote_server.RequestHandlerClass.remote_token = bearer_secret
        agent_spawns = []
        orig_run = self.hub.adapters["codex"].run
        self.hub.adapters["codex"].run = lambda *a, **kw: (agent_spawns.append(1), orig_run(*a, **kw))[1]

        forbidden_calls = [
            ("GET", "/api/remote", None),
            ("GET", "/api/settings", None),
            ("GET", "/api/dirs", None),
            ("GET", f"/api/worktree-files?project_dir={self.proj}", None),
            ("GET", f"/api/memory?project_dir={self.proj}", None),
            ("POST", "/api/tasks", {"title": "t", "goal": "g", "agents": ["codex"], "mode": "pipeline"}),
            ("POST", "/api/tasks", {"title": "c", "goal": "g", "agents": ["codex"], "mode": "discuss"}),
            ("POST", f"/api/tasks/{dev_tid}/step", {"action": "approve"}),
            ("POST", f"/api/tasks/{dev_tid}/step", {"action": "redo", "content": "fix"}),
            ("POST", f"/api/tasks/{dev_tid}/step", {"action": "reverify"}),
            ("POST", f"/api/tasks/{dev_tid}/step", {"action": "force_pass", "content": "override"}),
            ("POST", f"/api/tasks/{dev_tid}/say", {"content": "run cmd"}),
            ("POST", f"/api/tasks/{dev_tid}/launch", {"action": "continue", "project_dir": str(self.proj)}),
            ("POST", f"/api/tasks/{dev_tid}/git", {"action": "merge"}),
            ("POST", f"/api/tasks/{dev_tid}/git", {"action": "rollback", "commit": "HEAD"}),
            ("POST", f"/api/tasks/{dev_tid}/git", {"action": "pr", "title": "pr"}),
            ("POST", f"/api/tasks/{dev_tid}/git", {"action": "reverify"}),
            ("POST", f"/api/tasks/{dev_tid}/git", {"action": "review_lines", "summary": "edit"}),
            ("POST", f"/api/tasks/{chat_tid}/reply", {"content": "hello"}),
            ("POST", f"/api/tasks/{chat_tid}/continue", {}),
            ("POST", f"/api/tasks/{chat_tid}/resume", {}),
            ("POST", f"/api/tasks/{chat_tid}/brief", {}),
            ("POST", f"/api/messages/{m_dev}/steer", {"content": "steer", "reset_files": True}),
            ("POST", f"/api/messages/{m_dev}/retry", {}),
            ("POST", "/api/schedules", {"title": "s", "goal": "g", "agents": ["codex"], "mode": "pipeline", "spec": "interval:60"}),
            ("POST", "/api/memory", {"project_dir": str(self.proj), "content": "x"}),
            ("POST", f"/api/tasks/{dev_tid}/distill_memory", {}),
            ("POST", "/api/github/import", {"ref": "owner/repo#1"}),
            ("POST", "/api/agents/codex/ping", {}),
            ("POST", "/api/agents/codex/check", {}),
            ("POST", "/api/agents/codex/discover_models", {}),
            ("POST", f"/api/uploads?task={dev_tid}&name=a.txt", "raw"),
        ]
        for auth_hdr in (
            {"Cookie": cookie_dev1},
            {"Authorization": f"Bearer {bearer_secret}"},
        ):
            for mth, pth, payload in forbidden_calls:
                hdrs = {"Host": f"100.64.0.9:{rport}", **auth_hdr}
                body = None
                if mth == "POST":
                    hdrs["Origin"] = f"http://100.64.0.9:{rport}"
                    hdrs["X-ATH-Requested-With"] = "web"
                    if isinstance(payload, dict):
                        hdrs["Content-Type"] = "application/json"
                        body = json.dumps(payload)
                    else:
                        hdrs["Content-Type"] = "text/plain"
                        body = str(payload)
                sc_f, _, _ = self._http(rport, mth, pth, headers=hdrs, body=body)
                self.assertEqual(sc_f, 403, f"Expected 403 on {mth} {pth} via {list(auth_hdr.keys())}, got {sc_f}")
        self.assertEqual(agent_spawns, [])

        # Allowed Scheme 1 actions DO succeed: GET /api/tasks/<id>/git, pin, archive, end, cancel
        sc_git_ro, _, _ = self._http(rport, "GET", f"/api/tasks/{dev_tid}/git", headers={"Host": f"100.64.0.9:{rport}", "Cookie": cookie_dev1})
        self.assertEqual(sc_git_ro, 200)
        for pth_ok in (
            f"/api/messages/{m_chat}/pin",
            f"/api/tasks/{chat_tid}/end",
            f"/api/tasks/{chat_tid}/archive",
            f"/api/tasks/{dev_tid}/cancel",
        ):
            sc_allow, _, _ = self._http(
                rport,
                "POST",
                pth_ok,
                headers={
                    "Host": f"100.64.0.9:{rport}",
                    "Origin": f"http://100.64.0.9:{rport}",
                    "Cookie": cookie_dev1,
                    "Content-Type": "application/json",
                    "X-ATH-Requested-With": "web",
                },
                body="{}",
            )
            self.assertEqual(sc_allow, 200, f"Expected 200 on {pth_ok}, got {sc_allow}")

        # 4. Single-device logout revokes ONLY device 1; device 2 stays active!
        sc_lo, hdr_lo, _ = self._http(
            rport,
            "POST",
            "/api/remote/logout",
            headers={
                "Host": f"100.64.0.9:{rport}",
                "Origin": f"http://100.64.0.9:{rport}",
                "Cookie": cookie_dev1,
                "Content-Type": "application/json",
                "X-ATH-Requested-With": "web",
            },
            body="{}",
        )
        self.assertEqual(sc_lo, 200)
        self.assertIn("Max-Age=0", hdr_lo.get("set-cookie", ""))
        self.assertEqual(self._http(rport, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport}", "Cookie": cookie_dev1})[0], 403)
        self.assertEqual(self._http(rport, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport}", "Cookie": cookie_dev2})[0], 200)

        # 5. Single-device revoke from local admin by 12-char public session id, then revoke_all
        cookie_dev3 = pair_device("Android Chrome")
        _, _, st_raw = self._http(self.lport, "GET", "/api/remote")
        sess_list = json.loads(st_raw)["sessions"]
        self.assertEqual(len(sess_list), 2)
        dev2_id = next(s["id"] for s in sess_list if "iPad" in s["label"])
        self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"revoke_session": dev2_id}),
        )
        self.assertEqual(self._http(rport, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport}", "Cookie": cookie_dev2})[0], 403)
        self.assertEqual(self._http(rport, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport}", "Cookie": cookie_dev3})[0], 200)

        # Revoke all devices
        self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": rport, "revoke_all": True}),
        )
        self.assertEqual(self._http(rport, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport}", "Cookie": cookie_dev3})[0], 403)

    def test_checkpoint_c_sse_immediate_disconnect_on_revoke_rotate_and_listener_shutdown(self):
        st, _, raw = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": 0}),
        )
        self.assertEqual(st, 200)
        rport = json.loads(raw)["port"]

        def open_paired_sse():
            p = self.hub._ensure_pairing_credential(refresh=True)
            with self.hub.lock:
                self.hub._pair_rate.clear()
            sc, hdrs, _ = self._http(
                rport,
                "POST",
                "/api/remote/pair",
                headers={
                    "Host": f"100.64.0.9:{rport}",
                    "Origin": f"http://100.64.0.9:{rport}",
                    "Content-Type": "application/json",
                    "X-ATH-Requested-With": "web",
                },
                body=json.dumps({"code": p["code_display"]}),
            )
            self.assertEqual(sc, 200)
            ck = hdrs["set-cookie"].split(";", 1)[0]
            raw_tok = ck.split("=", 1)[1]
            pub_id = json.loads(self._http(self.lport, "GET", "/api/remote")[2])["sessions"][0]["id"]

            conn = http.client.HTTPConnection("127.0.0.1", rport, timeout=3)
            conn.request("GET", "/api/events", headers={"Host": f"100.64.0.9:{rport}", "Cookie": ck})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            first = resp.fp.readline().decode("utf-8", errors="replace").strip()
            self.assertEqual(first, ": connected")
            return conn, resp, ck, raw_tok, pub_id

        # Case 1: Single-device revoke closes open SSE in < 1s and leaks ZERO post-revoke events
        conn1, resp1, _, _, pub_id1 = open_paired_sse()
        t0 = time.monotonic()
        self.hub.revoke_remote_session(pub_id1)
        self.hub._emit_event("stream", {"mid": "m_sec_1", "text": "POST_REVOKE_SECRET_1"})
        rest1 = resp1.read().decode("utf-8", errors="replace")
        dt1 = time.monotonic() - t0
        conn1.close()
        self.assertLess(dt1, 1.0, f"SSE took {dt1:.3f}s to close after single-session revoke")
        self.assertNotIn("POST_REVOKE_SECRET_1", rest1)

        # Case 2: Revoke-all / rotate closes open SSE in < 1s and leaks ZERO post-rotate events
        conn2, resp2, _, _, _ = open_paired_sse()
        t0 = time.monotonic()
        self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": rport, "revoke_all": True}),
        )
        self.hub._emit_event("stream", {"mid": "m_sec_2", "text": "POST_ROTATE_SECRET_2"})
        rest2 = resp2.read().decode("utf-8", errors="replace")
        dt2 = time.monotonic() - t0
        conn2.close()
        self.assertLess(dt2, 1.0, f"SSE took {dt2:.3f}s to close after revoke_all")
        self.assertNotIn("POST_ROTATE_SECRET_2", rest2)

        # Case 3: Disabling remote listener while an SSE client is actively waiting does NOT block shutdown (< 1s)
        conn3, resp3, _, _, _ = open_paired_sse()
        t0 = time.monotonic()
        sc_off, _, _ = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": False, "port": rport}),
        )
        dt_off = time.monotonic() - t0
        self.assertEqual(sc_off, 200)
        self.assertLess(dt_off, 1.0, f"Disabling remote listener blocked for {dt_off:.3f}s on open SSE")
        self.hub._emit_event("stream", {"mid": "m_sec_3", "text": "POST_SHUTDOWN_SECRET_3"})
        rest3 = resp3.read().decode("utf-8", errors="replace")
        conn3.close()
        self.assertNotIn("POST_SHUTDOWN_SECRET_3", rest3)

    def test_checkpoint_d_exact_ip_binding_tailscale_fail_closed_no_wildcard_and_cli_parity(self):
        import subprocess
        import extras

        # Temporarily clear HUB_REMOTE_LOOPBACK to test real default Tailscale fail-closed behavior!
        with mock.patch.dict(os.environ, {"HUB_REMOTE_LOOPBACK": ""}):
            # 1. No Tailscale IP available -> default bind_mode='tailscale' MUST fail closed (400), NEVER falling back to LAN or 0.0.0.0!
            with mock.patch.object(extras, "detect_network_ips", return_value={"tailscale": [], "lan": ["192.168.1.88"]}):
                sc_fail, _, raw_fail = self._http(
                    self.lport,
                    "POST",
                    "/api/remote",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"enabled": True, "port": 0}),
                )
                self.assertEqual(sc_fail, 400)
                self.assertIn("Tailscale", json.loads(raw_fail)["error"])
                self.assertIsNone(self.hub._remote_server)

                # 2. Wildcard 0.0.0.0 or :: is unconditionally rejected
                for bad_body in (
                    {"enabled": True, "port": 0, "bind_mode": "lan", "bind_host": "0.0.0.0"},
                    {"enabled": True, "port": 0, "bind_mode": "all", "bind_host": "0.0.0.0"},
                    {"enabled": True, "port": 0, "bind_mode": "lan", "bind_host": ""},
                    {"enabled": True, "port": 0, "bind_mode": "lan", "bind_host": "192.168.1.99"},
                ):
                    sc_w, _, _ = self._http(
                        self.lport,
                        "POST",
                        "/api/remote",
                        headers={"Content-Type": "application/json"},
                        body=json.dumps(bad_body),
                    )
                    self.assertEqual(sc_w, 400, f"Expected 400 for {bad_body}, got {sc_w}")
                    self.assertIsNone(self.hub._remote_server)

            # 3. When Tailscale IP exists, default binds ONLY to that exact Tailscale IP (verified via mocked Server class, never opening 0.0.0.0!)
            bound_addrs = []

            class FakeBoundServer:
                def __init__(self, addr, handler_cls):
                    bound_addrs.append(addr)
                    self.server_port = 18991
                    self.RequestHandlerClass = handler_cls

                def serve_forever(self, **kw):
                    pass

                def shutdown(self):
                    pass

                def server_close(self):
                    pass

            with mock.patch.object(extras, "detect_network_ips", return_value={"tailscale": ["100.88.77.66"], "lan": ["192.168.1.88"]}), \
                 mock.patch("hub.ThreadingHTTPServer", FakeBoundServer):
                sc_ts, _, raw_ts = self._http(
                    self.lport,
                    "POST",
                    "/api/remote",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"enabled": True, "port": 18991}),
                )
                self.assertEqual(sc_ts, 200)
                d_ts = json.loads(raw_ts)
                self.assertEqual(bound_addrs[-1], ("100.88.77.66", 18991))
                self.assertEqual(d_ts["bound_host"], "100.88.77.66")
                self.assertTrue(d_ts["transport_encrypted"])
                self.assertTrue(d_ts["selected_url"].startswith("http://100.88.77.66:18991/?pair="))

                # Explicit LAN selection binds ONLY to that exact LAN IP and marks transport_encrypted=False
                sc_lan, _, raw_lan = self._http(
                    self.lport,
                    "POST",
                    "/api/remote",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"enabled": True, "port": 18992, "bind_mode": "lan", "bind_host": "192.168.1.88"}),
                )
                self.assertEqual(sc_lan, 200)
                d_lan = json.loads(raw_lan)
                self.assertEqual(bound_addrs[-1], ("192.168.1.88", 18992))
                self.assertFalse(d_lan["transport_encrypted"])
                self.hub._sync_remote_server(False, 0)

        # 4. CLI --remote parity: rejects --remote-host 0.0.0.0 and fails closed when Tailscale is absent!
        hub_py = str(Path(__file__).resolve().parents[1] / "hub.py")
        cli_env = {
            **os.environ,
            "HUB_TEST_MODE": "1",
            "AGENT_HUB_CONFIG": str(self.base / "cli_cfg"),
            "AGENT_HUB_DEV_ROOT": str(self.dev_root),
            "HUB_REMOTE_LOOPBACK": "",
        }
        p_wild = subprocess.run(
            [sys.executable, hub_py, "--root", str(self.base / "cli_root"), "--port", "0", "--fake-agents", "--remote", "--remote-host", "0.0.0.0"],
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertNotEqual(p_wild.returncode, 0)
        self.assertIn("0.0.0.0", p_wild.stderr)

        p_no_ts = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, unittest.mock as m; sys.path.insert(0, %r); import extras, hub; "
                    "sys.argv = ['hub.py', '--root', %r, '--port', '0', '--fake-agents', '--remote']; "
                    "p = m.patch.object(extras, 'detect_network_ips', return_value={'tailscale': [], 'lan': ['192.168.1.88']}); "
                    "p.start(); hub.main()"
                )
                % (str(Path(__file__).resolve().parents[1]), str(self.base / "cli_nots")),
            ],
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertNotEqual(p_no_ts.returncode, 0)
        self.assertIn("Tailscale", p_no_ts.stderr)

        # CLI --remote on loopback prints short-lived ?pair= URL (never ?token=) and enforces Scheme 1 on Bearer
        cli_proc = subprocess.Popen(
            [
                sys.executable,
                hub_py,
                "--root",
                str(self.base / "cli_ok"),
                "--port",
                "0",
                "--fake-agents",
                "--remote",
                "--remote-bind",
                "loopback",
                "--remote-port",
                "0",
                "--remote-token",
                "cli_bearer_test_secret_12345",
            ],
            env=cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            out_lines = []
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                ln = cli_proc.stdout.readline()
                if ln:
                    out_lines.append(ln)
                if any("手动 8 位配对码" in x for x in out_lines):
                    break
            stdout_joined = "".join(out_lines)
            self.assertIn("?pair=", stdout_joined)
            self.assertNotIn("?token=", stdout_joined)
            self.assertNotIn("cli_bearer_test_secret_12345", stdout_joined)
            import re as _re
            m_url = _re.search(r"http://127\.0\.0\.1:(\d+)/\?pair=", stdout_joined)
            self.assertIsNotNone(m_url)
            cli_rport = int(m_url.group(1))
            sc_b_state, _, _ = self._http(
                cli_rport,
                "GET",
                "/api/state",
                headers={"Host": f"127.0.0.1:{cli_rport}", "Authorization": "Bearer cli_bearer_test_secret_12345"},
            )
            self.assertEqual(sc_b_state, 200)
            sc_b_task, _, _ = self._http(
                cli_rport,
                "POST",
                "/api/tasks",
                headers={
                    "Host": f"127.0.0.1:{cli_rport}",
                    "Authorization": "Bearer cli_bearer_test_secret_12345",
                    "Content-Type": "application/json",
                },
                body=json.dumps({"title": "x", "goal": "g", "agents": ["fake_a"], "mode": "pipeline"}),
            )
            self.assertEqual(sc_b_task, 403)
        finally:
            cli_proc.terminate()
            try:
                cli_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cli_proc.kill()
            if cli_proc.stdout:
                cli_proc.stdout.close()
            if cli_proc.stderr:
                cli_proc.stderr.close()

    def test_checkpoint_e_cookie_csrf_bearer_rules_webclip_repair_and_bilingual_ui(self):
        chat_tid = self.hub.create_task("CSRF Test Chat", "Topic", ["codex"], "discuss", rounds=1)
        m_chat = self.hub.db.execute("SELECT id FROM messages WHERE task_id=?", (chat_tid,)).fetchone()["id"]
        self.hub._execute(m_chat)

        st, _, raw = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": 0, "bind_mode": "loopback", "bind_host": "127.0.0.1"}),
        )
        self.assertEqual(st, 200)
        rem = json.loads(raw)
        rport = rem["port"]
        ticket = rem["selected_url"].split("?pair=", 1)[1]

        # 1. Pairing endpoint rules: rejects missing Origin, Origin=null, mismatched Origin, or missing X-ATH-Requested-With
        for bad_pair_hdrs in (
            {"Host": f"100.64.0.9:{rport}", "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
            {"Host": f"100.64.0.9:{rport}", "Origin": "null", "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
            {"Host": f"100.64.0.9:{rport}", "Origin": f"http://127.0.0.1:{rport}", "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
            {"Host": f"100.64.0.9:{rport}", "Origin": f"http://100.64.0.9:{rport}", "Content-Type": "application/json"},
            {"Host": f"100.64.0.9:{rport}", "Origin": f"http://100.64.0.9:{rport}", "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
        ):
            sc_bp, _, _ = self._http(rport, "POST", "/api/remote/pair", headers=bad_pair_hdrs, body=json.dumps({"ticket": ticket}))
            self.assertEqual(sc_bp, 403, f"Expected 403 on /api/remote/pair with {bad_pair_hdrs}, got {sc_bp}")

        # 2. Safari QR flow: ticket wasn't burned by rejected CSRF attempts above; valid pair succeeds
        sc_saf, hdr_saf, _ = self._http(
            rport,
            "POST",
            "/api/remote/pair",
            headers={
                "Host": f"100.64.0.9:{rport}",
                "Origin": f"http://100.64.0.9:{rport}",
                "Content-Type": "application/json",
                "X-ATH-Requested-With": "web",
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) Version/18.2 Mobile/15E148 Safari/604.1",
            },
            body=json.dumps({"ticket": ticket}),
        )
        self.assertEqual(sc_saf, 200)
        ck_safari = hdr_saf["set-cookie"].split(";", 1)[0]

        # 3. iOS Home Screen Web Clip flow: isolated empty cookie jar hits GET / -> gets pairing page -> refreshes 8-char code on Mac -> pairs Web Clip independently!
        sc_wc_get, _, wc_html = self._http(rport, "GET", "/", headers={"Host": f"100.64.0.9:{rport}"})
        self.assertEqual(sc_wc_get, 200)
        self.assertIn("codeInput", wc_html)
        _, _, raw_ref = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": rport, "bind_mode": "loopback", "bind_host": "127.0.0.1", "refresh_pair": True}),
        )
        fresh_code = json.loads(raw_ref)["pair_code"]
        sc_wc_pair, hdr_wc, _ = self._http(
            rport,
            "POST",
            "/api/remote/pair",
            headers={
                "Host": f"100.64.0.9:{rport}",
                "Origin": f"http://100.64.0.9:{rport}",
                "Content-Type": "application/json",
                "X-ATH-Requested-With": "web",
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) Mobile/15E148",
            },
            body=json.dumps({"code": fresh_code.lower().replace("-", " ")}),
        )
        self.assertEqual(sc_wc_pair, 200)
        ck_webclip = hdr_wc["set-cookie"].split(";", 1)[0]
        self.assertNotEqual(ck_safari, ck_webclip)
        # Both Safari and Web Clip sessions work simultaneously and see viewer_role == 'remote'
        for ck in (ck_safari, ck_webclip):
            sc_st, _, body_st = self._http(rport, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport}", "Cookie": ck})
            self.assertEqual(sc_st, 200)
            self.assertEqual(json.loads(body_st)["viewer_role"], "remote")
        # Local admin sees viewer_role == 'local'
        self.assertEqual(json.loads(self._http(self.lport, "GET", "/api/state")[2])["viewer_role"], "local")

        # 4. Cookie write CSRF rules on an ALLOWED Scheme 1 endpoint (/pin):
        #    MUST reject missing Origin, Origin=http://127.0.0.1:<rport> on non-127 Host, Origin=evil, missing X-ATH-Requested-With, or cross-site Sec-Fetch-Site!
        for bad_ck_hdrs in (
            {"Host": f"100.64.0.9:{rport}", "Cookie": ck_safari, "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
            {"Host": f"100.64.0.9:{rport}", "Cookie": ck_safari, "Origin": f"http://127.0.0.1:{rport}", "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
            {"Host": f"100.64.0.9:{rport}", "Cookie": ck_safari, "Origin": "http://evil.example", "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
            {"Host": f"100.64.0.9:{rport}", "Cookie": ck_safari, "Origin": f"http://100.64.0.9:{rport}", "Content-Type": "application/json"},
            {"Host": f"100.64.0.9:{rport}", "Cookie": ck_safari, "Origin": f"http://100.64.0.9:{rport}", "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json", "X-ATH-Requested-With": "web"},
        ):
            sc_csrf, _, _ = self._http(rport, "POST", f"/api/messages/{m_chat}/pin", headers=bad_ck_hdrs, body="{}")
            self.assertEqual(sc_csrf, 403, f"Expected 403 for Cookie POST with {bad_ck_hdrs}, got {sc_csrf}")

        # 5. Bearer script rules: allowed without Origin for headless CLI on Scheme 1 allowlisted routes,
        #    rejected on /api/remote/logout and rejected if browser sends mismatched/null Origin!
        b_tok = "headless_script_bearer_9876543210"
        self.hub._remote_server.RequestHandlerClass.remote_bearer_hash = (
            __import__("hashlib").sha256(b_tok.encode("utf-8")).hexdigest()
        )
        sc_b_ok, _, _ = self._http(
            rport,
            "POST",
            f"/api/messages/{m_chat}/pin",
            headers={"Host": f"100.64.0.9:{rport}", "Authorization": f"Bearer {b_tok}", "Content-Type": "application/json"},
            body="{}",
        )
        self.assertEqual(sc_b_ok, 200)
        sc_b_null, _, _ = self._http(
            rport,
            "POST",
            f"/api/messages/{m_chat}/pin",
            headers={"Host": f"100.64.0.9:{rport}", "Authorization": f"Bearer {b_tok}", "Origin": "null", "Content-Type": "application/json"},
            body="{}",
        )
        self.assertEqual(sc_b_null, 403)
        sc_b_lo, _, _ = self._http(
            rport,
            "POST",
            "/api/remote/logout",
            headers={"Host": f"100.64.0.9:{rport}", "Authorization": f"Bearer {b_tok}", "Content-Type": "application/json"},
            body="{}",
        )
        self.assertEqual(sc_b_lo, 403)

        # 6. Verify bilingual (ZH & EN) UI copy in static/index.html and pairing HTML (plain HTTP risk, Web Clip, Read-Only mode)
        index_src = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("开启独立安全端口", index_src)
        for must_have in (
            "Plain LAN Wi-Fi HTTP Risk",
            "unencrypted cleartext HTTP",
            "Safari vs iOS Home Screen Web Clip",
            "普通局域网明文 HTTP 风险说明",
            "远程只读伴侣模式",
            "Remote Read-Only Companion",
            "X-ATH-Requested-With",
        ):
            self.assertIn(must_have, index_src)
        self.assertIn("iOS Home Screen Web Clips use a separate cookie store from Safari", wc_html)
        self.assertIn("Plain LAN HTTP is unencrypted", wc_html)

        # 7. Arena indirect merge side-effect check: remote Cookie & Bearer CANNOT trigger _arena_step merge!
        ad_b = Adapter("claude", [sys.executable, FAKE], timeout=5)
        ad_b.run = lambda *a, **kw: Result("done", "推荐方案：codex\n理由：ok", "", 0.01)
        self.hub.adapters["claude"] = ad_b
        self.hub.db.execute("INSERT OR REPLACE INTO agents(name,status,detail,checked_at) VALUES('claude','available','ok','2026-01-01T00:00:00Z')")
        arena_tid = self.hub.create_task(
            "Arena Merge Guard Check",
            "Implement feature",
            ["codex", "claude"],
            "arena",
            leader="claude",
            project_dir=str(self.proj),
            use_worktree=True,
        )
        while True:
            q_row = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (arena_tid,)).fetchone()
            if not q_row:
                break
            self.hub._execute(q_row["id"])
        t_arena = self.hub.db.execute("SELECT status, pending_kind, merge_status FROM tasks WHERE id=?", (arena_tid,)).fetchone()
        self.assertEqual(t_arena["status"], "waiting_user")
        self.assertEqual(t_arena["pending_kind"], "arena")
        for arena_act in (
            {"action": "recommend"},
            {"action": "approve"},
            {"action": "answer", "content": "codex", "agent": "codex"},
            {"action": "redo", "agent": "codex"},
            {"action": "reverify"},
            {"action": "force_pass", "agent": "codex", "content": "override"},
        ):
            for auth_h in (
                {"Cookie": ck_safari, "Origin": f"http://100.64.0.9:{rport}", "X-ATH-Requested-With": "web"},
                {"Authorization": f"Bearer {b_tok}"},
            ):
                sc_ar, _, _ = self._http(
                    rport,
                    "POST",
                    f"/api/tasks/{arena_tid}/step",
                    headers={"Host": f"100.64.0.9:{rport}", "Content-Type": "application/json", **auth_h},
                    body=json.dumps(arena_act),
                )
                self.assertEqual(sc_ar, 403)
        self.assertEqual(self.hub.db.execute("SELECT merge_status FROM tasks WHERE id=?", (arena_tid,)).fetchone()["merge_status"], "")

        # 8. Execute real frontend JS syntax check (node --check) + bilingual Remote Read-Only DOM rendering check
        node_bin = shutil.which("node") or "/opt/homebrew/bin/node"
        if not Path(node_bin).exists():
            matches = sorted(Path.home().glob(".nvm/versions/node/*/bin/node"))
            if matches:
                node_bin = str(matches[-1])
        self.assertTrue(Path(node_bin).exists(), "node binary required for frontend JS verification")

        main_js = re.findall(r"<script>(.*)</script>", index_src, re.S)[-1]
        pair_js = re.findall(r"<script>(.*)</script>", wc_html, re.S)[-1]
        js_main_f = self.base / "index_script.js"
        js_pair_f = self.base / "pair_script.js"
        js_main_f.write_text(main_js, encoding="utf-8")
        js_pair_f.write_text(pair_js, encoding="utf-8")
        subprocess.run([node_bin, "--check", str(js_main_f)], check=True, timeout=10)
        subprocess.run([node_bin, "--check", str(js_pair_f)], check=True, timeout=10)

        dom_harness = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
function sliceFn(name) {
  const s1 = src.indexOf('function ' + name + '(');
  const s2 = src.indexOf('async function ' + name + '(');
  const pos = s2 >= 0 && (s1 < 0 || s2 < s1) ? s2 : s1;
  if (pos < 0) throw new Error('Missing fn ' + name);
  let depth = 0, i = src.indexOf('{', pos), inStr = '', esc = false;
  for (; i < src.length; i++) {
    const ch = src[i];
    if (inStr) { if (esc) esc = false; else if (ch === '\\') esc = true; else if (ch === inStr) inStr = ''; continue; }
    if (ch === "'" || ch === '"' || ch === '`') { inStr = ch; continue; }
    if (ch === '{') depth++;
    else if (ch === '}') { depth--; if (depth === 0) return src.slice(pos, i + 1); }
  }
  throw new Error('Unclosed ' + name);
}
function mkEl(tag='div', text='', cls='') {
  return {
    tag, textContent: String(text || ''), innerHTML: '', className: cls || '', hidden: false, disabled: false, value: '',
    style: {}, dataset: {}, children: [], options: [],
    setAttribute() {}, addEventListener() {}, scrollIntoView() {}, focus() {},
    classList: { toggle() {}, add() {}, remove() {} },
    append(...xs) { for (const x of xs) if (x != null) this.children.push(typeof x === 'string' ? mkEl('#text', x) : x); },
    replaceChildren(...xs) { this.children = []; this.options = xs; this.append(...xs); },
    querySelector(sel) {
      if (sel === '[data-mp="create"]') return els.__mCreate || (els.__mCreate = mkEl('button'));
      if (sel === '[data-mp="stream"] span') return els.__mStream || (els.__mStream = mkEl('span'));
      return null;
    },
    querySelectorAll() { return []; },
    countTag(t) { return (this.tag === t ? 1 : 0) + this.children.reduce((n, c) => n + (c.countTag ? c.countTag(t) : 0), 0); },
    fullText() { return [this.textContent, this.innerHTML, ...this.children.map(c => c.fullText ? c.fullText() : '')].filter(Boolean).join(' '); }
  };
}
function Option(t, v) { const o = mkEl('option', t); o.value = v; return o; }
const DOMParser = class { parseFromString() { return { querySelector: () => null }; } };
const els = {};
const $ = id => (els[id] || (els[id] = mkEl('div')));
const document = { title: '', createElement: t => mkEl(t), createTextNode: t => mkEl('#text', t), importNode: x => x };
const node = (tag, text, cls) => mkEl(tag, text, cls);
const badge = st => mkEl('span', st, 'status-pill');
const dn = x => x;
const esc = s => String(s || '');
const arenaOf = t => JSON.parse(t.arena_meta || '{}');
const ARENA_UNFINISHED_STATES = ['failed','cancelled','timeout','needs_login','running','queued'];
const planOf = t => (JSON.parse(t.plan || '{}').subtasks || []);
const movePill = () => {};
const openFilesDialog = () => {};
const openGitReview = () => {};
const openDirPicker = () => {};
const mountInheritPicker = () => ({ getSelected: () => [], setSelected() {}, reset() {}, sync() {}, render() {}, notify() {} });
let curLang = 'zh', state = null, launchpadEl = null, stepPanelEl = null, deskNotifyOn = false, firstLoadDone = false;
const seenTaskSig = new Map();
let curPreview = { kind: 'html', path: 'evil.html' }, previewShowRaw = false, designInspectOn = true, designPicks = [{ selector: 'div' }];
let lastRemoteStatus = null;

eval([
  sliceFn('isRemoteViewer'),
  sliceFn('remoteReadonlyNotice'),
  sliceFn('steerBtnAndBox'),
  sliceFn('isGitGateVerifiedPass'),
  sliceFn('isTaskGateVerifiedPass'),
  sliceFn('taskHasUnpassedGate'),
  sliceFn('arenaStateSummary'),
  sliceFn('arenaDecisionPanel'),
  sliceFn('launchpadPanel'),
  sliceFn('stepPanel'),
  sliceFn('syncCompose'),
  sliceFn('syncDesignTray'),
  sliceFn('updateTabAlerts'),
  sliceFn('syncRemoteDialogLang'),
  sliceFn('renderRemoteStatus'),
].join('\n'));

const sampleArena = {
  id: 'a1', mode: 'arena', status: 'waiting_user', pending_mid: 'm1', pending_kind: 'arena',
  project_dir: '/tmp/p', worktree_dir: '/tmp/wt', verify_cmd: 'pytest',
  arena_meta: JSON.stringify({ contenders: ['codex'], recommended: 'codex', slots: { codex: { status: 'done', verify: { ran: true, passed: true } } } }),
  arena_gates: { codex: { configured: true, passed: true, stale: false } },
  arena_exec_ok: { codex: true }
};
const sampleDone = {
  id: 'd1', mode: 'pipeline', status: 'done', project_dir: '/tmp/p', worktree_dir: '/tmp/wt', verify_cmd: 'pytest',
  verify_gate: { configured: true, passed: true, failed: false, stale: false }
};
const samplePipeWait = {
  id: 'p1', mode: 'pipeline', status: 'waiting_user', pending_mid: 'mp1', pending_kind: 'review', agents: '["codex","claude"]'
};

const report = {};
for (const lang of ['zh', 'en']) {
  curLang = lang;
  state = { viewer_role: 'remote', schedules: [{ enabled: true }], tasks: [samplePipeWait], remote_active: true };
  launchpadEl = null; stepPanelEl = null;
  updateTabAlerts();
  syncCompose(samplePipeWait);
  syncDesignTray();
  const ap = arenaDecisionPanel(sampleArena, { messages: [] });
  stepPanelEl = null;
  const sp = stepPanel(samplePipeWait, { messages: [{ id: 'mp1', to_agent: 'codex', step_index: 0, output: 'ok' }] });
  const lp = launchpadPanel(sampleDone, { messages: [] });
  const [sBtn] = steerBtnAndBox({ id: 'mr', status: 'running', to_agent: 'codex' }, true);
  syncRemoteDialogLang();
  renderRemoteStatus({
    enabled: true, port: 8788, bind_mode: 'lan', bind_host: '192.168.1.2', bound_host: '192.168.1.2',
    transport_encrypted: false, interfaces: [{ mode: 'lan', host: '192.168.1.2', label: 'LAN', label_en: 'LAN EN' }],
    pair_code: 'ABCD-EFGH', pair_ttl: 299, selected_url: 'http://192.168.1.2:8788/?pair=xyz', qr_svg: '<svg></svg>', sessions: []
  });
  report[lang] = {
    openCreateHidden: $('openCreateBtn').hidden,
    openChatCreateHidden: $('openChatCreateBtn').hidden,
    settingsHidden: $('settingsOpen').hidden,
    remoteOpenHidden: $('remoteOpenBtn').hidden,
    schedHidden: $('schedOpenBtn').hidden,
    mobileCreateHidden: $('__mCreate').hidden,
    modeBadgeHidden: $('remoteModeBadge').hidden,
    modeBadgeText: $('remoteModeBadge').textContent,
    logoutHidden: $('remoteLogoutBtn').hidden,
    logoutText: $('remoteLogoutBtn').textContent,
    composeHidden: $('taskCompose').hidden,
    designInspectHidden: $('designInspectBtn').hidden,
    steerIsNull: sBtn === null,
    arenaBtnCount: ap.countTag('button'),
    arenaText: ap.fullText(),
    stepBtnCount: sp.countTag('button'),
    stepText: sp.fullText(),
    lpBtnCount: lp.countTag('button'), // only Deliverables + View Diff (2 read-only buttons, 0 merge/launch)
    lpText: lp.fullText(),
    lanBanner: $('remoteTransportBanner').textContent,
  };
}
console.log(JSON.stringify(report));
"""
        harness_f = self.base / "dom_harness.js"
        harness_f.write_text(dom_harness, encoding="utf-8")
        res_h = subprocess.run([node_bin, str(harness_f), str(js_main_f)], capture_output=True, text=True, timeout=15)
        self.assertEqual(res_h.returncode, 0, f"DOM harness failed:\n{res_h.stderr}")
        ui_rep = json.loads(res_h.stdout)
        for lang, expected_badge, expected_ro in (
            ("zh", "🔒 只读伴侣", "远程只读伴侣模式"),
            ("en", "🔒 Read-Only", "Remote Read-Only Companion"),
        ):
            r = ui_rep[lang]
            self.assertTrue(r["openCreateHidden"])
            self.assertTrue(r["openChatCreateHidden"])
            self.assertTrue(r["settingsHidden"])
            self.assertTrue(r["remoteOpenHidden"])
            self.assertTrue(r["schedHidden"])
            self.assertTrue(r["mobileCreateHidden"])
            self.assertFalse(r["modeBadgeHidden"])
            self.assertEqual(r["modeBadgeText"], expected_badge)
            self.assertFalse(r["logoutHidden"])
            self.assertTrue(r["composeHidden"])
            self.assertTrue(r["designInspectHidden"])
            self.assertTrue(r["steerIsNull"])
            self.assertEqual(r["arenaBtnCount"], 0)
            self.assertIn(expected_ro, r["arenaText"])
            self.assertEqual(r["stepBtnCount"], 0)
            self.assertIn(expected_ro, r["stepText"])
            self.assertEqual(r["lpBtnCount"], 2)  # Only Deliverables & View Diff!
            self.assertIn(expected_ro, r["lpText"])
            self.assertIn("HTTP", r["lanBanner"])

    def test_cli_bearer_vs_cookie_revocation_close_rebind_and_restart_matrix(self):
        import hashlib
        import socket
        import subprocess

        def free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return s.getsockname()[1]

        def pair_cookie(rport: int) -> tuple[str, str]:
            p = self.hub._ensure_pairing_credential(refresh=True)
            with self.hub.lock:
                self.hub._pair_rate.clear()
            sc, hdrs, _ = self._http(
                rport,
                "POST",
                "/api/remote/pair",
                headers={
                    "Host": f"100.64.0.9:{rport}",
                    "Origin": f"http://100.64.0.9:{rport}",
                    "Content-Type": "application/json",
                    "X-ATH-Requested-With": "web",
                },
                body=json.dumps({"code": p["code_display"]}),
            )
            self.assertEqual(sc, 200)
            ck = hdrs["set-cookie"].split(";", 1)[0]
            pub_id = json.loads(self._http(self.lport, "GET", "/api/remote")[2])["sessions"][0]["id"]
            return ck, pub_id

        def open_sse(rport: int, auth_headers: dict[str, str]):
            conn = http.client.HTTPConnection("127.0.0.1", rport, timeout=3)
            hdrs = {"Host": f"100.64.0.9:{rport}"}
            hdrs.update(auth_headers)
            conn.request("GET", "/api/events", headers=hdrs)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            first = resp.fp.readline().decode("utf-8", errors="replace").strip()
            self.assertEqual(first, ": connected")
            return conn, resp

        def read_one_sse_event(resp, needle: str):
            buf = ""
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                line = resp.fp.readline().decode("utf-8", errors="replace")
                if not line:
                    break
                buf += line
                if needle in buf:
                    return buf
            return buf

        # --- Scenario 1: Single-device revoke (Cookie A revoked; Cookie B & Bearer stay active) ---
        b1 = "fake_cli_bearer_token_phase1_0001"
        b1_hash = hashlib.sha256(b1.encode("utf-8")).hexdigest()
        rport1 = self.hub._sync_remote_server(True, 0, bind_mode="loopback", bind_host="127.0.0.1", bearer_hash=b1_hash)
        ck_a, pub_a = pair_cookie(rport1)
        ck_b, _ = pair_cookie(rport1)

        sse_a_conn, sse_a_resp = open_sse(rport1, {"Cookie": ck_a})
        sse_b_conn, sse_b_resp = open_sse(rport1, {"Cookie": ck_b})
        sse_b1_conn, sse_b1_resp = open_sse(rport1, {"Authorization": f"Bearer {b1}"})

        t0 = time.monotonic()
        sc_rv1, _, _ = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"revoke_session": pub_a}),
        )
        self.assertEqual(sc_rv1, 200)
        self.hub._emit_event("stream", {"mid": "m_cmp_1", "text": "SINGLE_REVOKE_SECRET"})
        rest_a = sse_a_resp.read().decode("utf-8", errors="replace")
        dt_a = time.monotonic() - t0
        sse_a_conn.close()
        self.assertLess(dt_a, 1.0, f"Cookie A SSE took {dt_a:.3f}s to close")
        self.assertNotIn("SINGLE_REVOKE_SECRET", rest_a)

        # Cookie A returns 403; Cookie B & Bearer still receive event and return 200
        self.assertEqual(self._http(rport1, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport1}", "Cookie": ck_a})[0], 403)
        self.assertIn("SINGLE_REVOKE_SECRET", read_one_sse_event(sse_b_resp, "SINGLE_REVOKE_SECRET"))
        self.assertIn("SINGLE_REVOKE_SECRET", read_one_sse_event(sse_b1_resp, "SINGLE_REVOKE_SECRET"))
        self.assertEqual(self._http(rport1, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport1}", "Cookie": ck_b})[0], 200)
        self.assertEqual(self._http(rport1, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport1}", "Authorization": f"Bearer {b1}"})[0], 200)

        # --- Scenario 2: revoke_all revokes BOTH Cookie B AND CLI Bearer, closes both SSE <1s, 0 leak, 403 ---
        t0 = time.monotonic()
        sc_ra, _, raw_ra = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": rport1, "revoke_all": True}),
        )
        self.assertEqual(sc_ra, 200)
        ra_status = json.loads(raw_ra)
        self.assertFalse(ra_status["bearer_active"])
        self.assertEqual(ra_status["sessions"], [])
        self.hub._emit_event("stream", {"mid": "m_cmp_2", "text": "REVOKE_ALL_SECRET"})
        rest_b = sse_b_resp.read().decode("utf-8", errors="replace")
        rest_b1 = sse_b1_resp.read().decode("utf-8", errors="replace")
        dt_ra = time.monotonic() - t0
        sse_b_conn.close()
        sse_b1_conn.close()
        self.assertLess(dt_ra, 1.0, f"SSE took {dt_ra:.3f}s to close after revoke_all")
        self.assertNotIn("REVOKE_ALL_SECRET", rest_b)
        self.assertNotIn("REVOKE_ALL_SECRET", rest_b1)
        self.assertEqual(self._http(rport1, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport1}", "Cookie": ck_b})[0], 403)
        self.assertEqual(self._http(rport1, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport1}", "Authorization": f"Bearer {b1}"})[0], 403)

        # Verify revoked bearer hash persisted in 0600 remote_sessions.json without raw secret
        sess_f = self.cfg / "remote_sessions.json"
        self.assertEqual(sess_f.stat().st_mode & 0o777, 0o600)
        raw_sf = sess_f.read_text(encoding="utf-8")
        self.assertNotIn(b1, raw_sf)
        self.assertIn(b1_hash, json.loads(raw_sf).get("revoked_bearer_hashes", []))
        # Local admin remains healthy
        self.assertEqual(self._http(self.lport, "GET", "/api/state")[0], 200)

        # --- Scenario 3: Closing remote listener disconnects BOTH Cookie and Bearer SSE <1s, 0 leak ---
        b2 = "fake_cli_bearer_token_phase2_0002"
        b2_hash = hashlib.sha256(b2.encode("utf-8")).hexdigest()
        rport2 = self.hub._sync_remote_server(True, rport1, bind_mode="loopback", bind_host="127.0.0.1", bearer_hash=b2_hash)
        ck_c, _ = pair_cookie(rport2)
        old_srv_close = self.hub._remote_server
        sse_c_conn, sse_c_resp = open_sse(rport2, {"Cookie": ck_c})
        sse_b2_conn, sse_b2_resp = open_sse(rport2, {"Authorization": f"Bearer {b2}"})

        t0 = time.monotonic()
        sc_off, _, _ = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": False}),
        )
        self.assertEqual(sc_off, 200)
        self.hub._emit_event("stream", {"mid": "m_cmp_3", "text": "CLOSE_LISTENER_SECRET"})
        rest_c = sse_c_resp.read().decode("utf-8", errors="replace")
        rest_b2 = sse_b2_resp.read().decode("utf-8", errors="replace")
        dt_off = time.monotonic() - t0
        sse_c_conn.close()
        sse_b2_conn.close()
        self.assertLess(dt_off, 1.0, f"Closing listener took {dt_off:.3f}s")
        self.assertNotIn("CLOSE_LISTENER_SECRET", rest_c)
        self.assertNotIn("CLOSE_LISTENER_SECRET", rest_b2)
        self.assertIsNone(old_srv_close.RequestHandlerClass.remote_bearer_hash)
        # Even if a residual bearer hash were manually attached to the closed handler class, it must NOT be active
        old_srv_close.RequestHandlerClass.remote_bearer_hash = b2_hash
        dummy_h = object.__new__(old_srv_close.RequestHandlerClass)
        dummy_h.server = old_srv_close
        self.assertFalse(dummy_h._remote_listener_active())
        self.assertIsNone(dummy_h._active_bearer_hash())
        self.assertEqual(self._http(self.lport, "GET", "/api/state")[0], 200)

        # --- Scenario 4: Rebinding remote listener (port P1 -> P2) kills old Cookie & Bearer SSE <1s, 0 leak ---
        b3 = "fake_cli_bearer_token_phase3_0003"
        b3_hash = hashlib.sha256(b3.encode("utf-8")).hexdigest()
        p_old = free_port()
        p_new = free_port()
        while p_new == p_old:
            p_new = free_port()
        self.hub._sync_remote_server(True, p_old, bind_mode="loopback", bind_host="127.0.0.1", bearer_hash=b3_hash)
        ck_d, _ = pair_cookie(p_old)
        old_srv_rebind = self.hub._remote_server
        sse_d_conn, sse_d_resp = open_sse(p_old, {"Cookie": ck_d})
        sse_b3_conn, sse_b3_resp = open_sse(p_old, {"Authorization": f"Bearer {b3}"})

        t0 = time.monotonic()
        sc_rb, _, _ = self._http(
            self.lport,
            "POST",
            "/api/remote",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "port": p_new, "bind_mode": "loopback", "bind_host": "127.0.0.1"}),
        )
        self.assertEqual(sc_rb, 200)
        self.hub._emit_event("stream", {"mid": "m_cmp_4", "text": "REBIND_OLD_LISTENER_SECRET"})
        rest_d = sse_d_resp.read().decode("utf-8", errors="replace")
        rest_b3 = sse_b3_resp.read().decode("utf-8", errors="replace")
        dt_rb = time.monotonic() - t0
        sse_d_conn.close()
        sse_b3_conn.close()
        self.assertLess(dt_rb, 1.0, f"Rebind took {dt_rb:.3f}s to close old SSE")
        self.assertNotIn("REBIND_OLD_LISTENER_SECRET", rest_d)
        self.assertNotIn("REBIND_OLD_LISTENER_SECRET", rest_b3)
        dummy_rb = object.__new__(old_srv_rebind.RequestHandlerClass)
        dummy_rb.server = old_srv_rebind
        old_srv_rebind.RequestHandlerClass.remote_bearer_hash = b3_hash
        self.assertFalse(dummy_rb._remote_listener_active())
        self.assertIsNone(dummy_rb._active_bearer_hash())
        # Turn off remote before subprocess test
        self.hub._sync_remote_server(False, 0)

        # --- Scenario 5: CLI --remote-token subprocess revoke_all + restart with SAME token stays 403 ---
        cli_cfg = self.base / "cli_restart_cfg"
        cli_root = self.base / "cli_restart_root"
        cli_cfg.mkdir(exist_ok=True)
        cli_root.mkdir(exist_ok=True)
        cli_tok_old = "cli_restart_revoked_token_999999"
        cli_tok_new = "cli_restart_rotated_token_888888"

        def start_cli(l_port: int, r_port: int, tok: str):
            env = {
                **os.environ,
                "AGENT_HUB_CONFIG": str(cli_cfg),
                "HUB_TEST_MODE": "1",
                "HUB_REMOTE_LOOPBACK": "1",
            }
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / "hub.py"),
                    "--port", str(l_port),
                    "--root", str(cli_root),
                    "--fake-agents",
                    "--remote",
                    "--remote-bind", "loopback",
                    "--remote-host", "127.0.0.1",
                    "--remote-port", str(r_port),
                    "--remote-token", tok,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                try:
                    sc_chk, _, _ = self._http(l_port, "GET", "/api/state")
                    if sc_chk == 200:
                        return proc
                except OSError:
                    time.sleep(0.1)
            proc.terminate()
            out, err = proc.communicate(timeout=5)
            self.fail(f"CLI hub did not start: stdout={out}\nstderr={err}")

        def stop_cli(proc):
            proc.terminate()
            try:
                _, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            return err

        lp1, rp1 = free_port(), free_port()
        p1 = start_cli(lp1, rp1, cli_tok_old)
        try:
            # Initially Bearer works (200) and SSE connects
            self.assertEqual(self._http(rp1, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rp1}", "Authorization": f"Bearer {cli_tok_old}"})[0], 200)
            c_sse, r_sse = open_sse(rp1, {"Authorization": f"Bearer {cli_tok_old}"})
            # Local admin executes revoke_all
            t0 = time.monotonic()
            sc_cli_ra, _, _ = self._http(
                lp1,
                "POST",
                "/api/remote",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"enabled": True, "port": rp1, "bind_mode": "loopback", "bind_host": "127.0.0.1", "revoke_all": True}),
            )
            self.assertEqual(sc_cli_ra, 200)
            r_sse.read()
            dt_cli = time.monotonic() - t0
            c_sse.close()
            self.assertLess(dt_cli, 1.0, f"CLI Bearer SSE took {dt_cli:.3f}s to close after revoke_all")
            self.assertEqual(self._http(rp1, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rp1}", "Authorization": f"Bearer {cli_tok_old}"})[0], 403)
        finally:
            stop_cli(p1)

        # Restart with the EXACT SAME --remote-token still in argv -> MUST remain 403!
        lp2, rp2 = free_port(), free_port()
        p2 = start_cli(lp2, rp2, cli_tok_old)
        try:
            self.assertEqual(self._http(lp2, "GET", "/api/state")[0], 200)
            self.assertEqual(self._http(rp2, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rp2}", "Authorization": f"Bearer {cli_tok_old}"})[0], 403)
            rem_st2 = json.loads(self._http(lp2, "GET", "/api/remote")[2])
            self.assertFalse(rem_st2["bearer_active"])
        finally:
            err2 = stop_cli(p2)
        self.assertIn("previously revoked", err2)

        # Restart with a NEW rotated --remote-token -> new token returns 200, old token still 403
        lp3, rp3 = free_port(), free_port()
        p3 = start_cli(lp3, rp3, cli_tok_new)
        try:
            self.assertEqual(self._http(rp3, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rp3}", "Authorization": f"Bearer {cli_tok_new}"})[0], 200)
            self.assertEqual(self._http(rp3, "GET", "/api/state", headers={"Host": f"127.0.0.1:{rp3}", "Authorization": f"Bearer {cli_tok_old}"})[0], 403)
        finally:
            stop_cli(p3)

    def test_revocation_ledger_fail_closed_capacity_and_session_dirty_throttle(self):
        import hashlib
        import socket
        import subprocess
        import settings as settings_mod

        def free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return s.getsockname()[1]

        def run_cli_bearer_check(cfg_dir: Path, root_dir: Path, tok: str) -> tuple[int, dict, str]:
            lp, rp = free_port(), free_port()
            env = {
                **os.environ,
                "AGENT_HUB_CONFIG": str(cfg_dir),
                "HUB_TEST_MODE": "1",
                "HUB_REMOTE_LOOPBACK": "1",
            }
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / "hub.py"),
                    "--port", str(lp),
                    "--root", str(root_dir),
                    "--fake-agents",
                    "--remote",
                    "--remote-bind", "loopback",
                    "--remote-host", "127.0.0.1",
                    "--remote-port", str(rp),
                    "--remote-token", tok,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                deadline = time.monotonic() + 8.0
                started = False
                while time.monotonic() < deadline:
                    try:
                        if self._http(lp, "GET", "/api/state")[0] == 200:
                            started = True
                            break
                    except OSError:
                        time.sleep(0.1)
                self.assertTrue(started, "CLI hub failed to start")
                sc_b, _, _ = self._http(
                    rp,
                    "GET",
                    "/api/state",
                    headers={"Host": f"127.0.0.1:{rp}", "Authorization": f"Bearer {tok}"},
                )
                rem_st = json.loads(self._http(lp, "GET", "/api/remote")[2])
            finally:
                proc.terminate()
                try:
                    _, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    _, err = proc.communicate(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            return sc_b, rem_st, err

        # --- 1. First-install missing file allows Bearer; wrong-mode / unreadable / corrupt JSON MUST fail closed ---
        fresh_tok = "fresh_cli_bearer_secret_12345678"
        c_fresh = self.base / "cfg_fresh"
        r_fresh = self.base / "root_fresh"
        c_fresh.mkdir()
        r_fresh.mkdir()
        sc_ok, st_ok, _ = run_cli_bearer_check(c_fresh, r_fresh, fresh_tok)
        self.assertEqual(sc_ok, 200)
        self.assertTrue(st_ok["bearer_active"])

        # 1a. Wrong permissions (0644) -> fail-closed (403 + stderr warning)
        c_perm = self.base / "cfg_bad_perm"
        r_perm = self.base / "root_bad_perm"
        c_perm.mkdir()
        r_perm.mkdir()
        sf_perm = c_perm / "remote_sessions.json"
        sf_perm.write_text('{"sessions": []}\n', encoding="utf-8")
        os.chmod(sf_perm, 0o644)
        sc_p, st_p, err_p = run_cli_bearer_check(c_perm, r_perm, fresh_tok)
        self.assertEqual(sc_p, 403)
        self.assertFalse(st_p["bearer_active"])
        self.assertIn("fail-closed", err_p)
        self.assertIn("0o644", err_p)

        # 1b. Corrupt JSON (even with 0600) -> fail-closed (403 + stderr warning)
        c_corrupt = self.base / "cfg_corrupt"
        r_corrupt = self.base / "root_corrupt"
        c_corrupt.mkdir()
        r_corrupt.mkdir()
        sf_corrupt = c_corrupt / "remote_sessions.json"
        sf_corrupt.write_text("{corrupt json", encoding="utf-8")
        os.chmod(sf_corrupt, 0o600)
        sc_c, st_c, err_c = run_cli_bearer_check(c_corrupt, r_corrupt, fresh_tok)
        self.assertEqual(sc_c, 403)
        self.assertFalse(st_c["bearer_active"])
        self.assertIn("fail-closed", err_c)

        # 1c. Unreadable file (0000) -> fail-closed (403 + stderr warning)
        c_unr = self.base / "cfg_unreadable"
        r_unr = self.base / "root_unreadable"
        c_unr.mkdir()
        r_unr.mkdir()
        sf_unr = c_unr / "remote_sessions.json"
        sf_unr.write_text('{"sessions": []}\n', encoding="utf-8")
        os.chmod(sf_unr, 0o000)
        try:
            sc_u, st_u, err_u = run_cli_bearer_check(c_unr, r_unr, fresh_tok)
            self.assertEqual(sc_u, 403)
            self.assertFalse(st_u["bearer_active"])
            self.assertIn("fail-closed", err_u)
        finally:
            os.chmod(sf_unr, 0o600)

        # 1d. Malformed revoked_bearer_hashes entry -> fail-closed
        c_mal = self.base / "cfg_malformed"
        r_mal = self.base / "root_malformed"
        c_mal.mkdir()
        r_mal.mkdir()
        sf_mal = c_mal / "remote_sessions.json"
        sf_mal.write_text('{"sessions": [], "revoked_bearer_hashes": ["not-a-sha256"]}\n', encoding="utf-8")
        os.chmod(sf_mal, 0o600)
        _, fc_mal, _ = settings_mod.load_revoked_bearer_state(c_mal)
        self.assertTrue(fc_mal)

        # --- 2. Bounded capacity (64 entries): NEVER silently evict oldest revoked hash; overflow -> fail-closed ---
        c_cap = self.base / "cfg_cap"
        r_cap = self.base / "root_cap"
        c_cap.mkdir()
        r_cap.mkdir()
        oldest_tok = "oldest_revoked_bearer_0000000000"
        oldest_h = hashlib.sha256(oldest_tok.encode("utf-8")).hexdigest()
        seeded_64 = [oldest_h] + [
            hashlib.sha256(f"revoked_tok_{i:04d}_padding_secret".encode("utf-8")).hexdigest()
            for i in range(1, settings_mod.MAX_REVOKED_BEARER_HASHES)
        ]
        self.assertEqual(len(seeded_64), settings_mod.MAX_REVOKED_BEARER_HASHES)
        settings_mod.save_remote_sessions({}, c_cap, revoked_bearer_hashes=seeded_64, revoked_bearer_overflow=False)

        with mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(c_cap), "HUB_REMOTE_LOOPBACK": "1"}):
            cap_hub = Hub(r_cap, adapters=dict(self.hub.adapters), start_scheduler=False)
            try:
                self.assertFalse(cap_hub._bearer_revocation_fail_closed)
                self.assertTrue(cap_hub._is_bearer_revoked(oldest_h))
                tok_65 = "sixty_fifth_cli_bearer_secret_65"
                h_65 = hashlib.sha256(tok_65.encode("utf-8")).hexdigest()
                cap_hub._sync_remote_server(True, 0, bind_mode="loopback", bind_host="127.0.0.1", bearer_hash=h_65)
                # Revoking the 65th distinct Bearer hits capacity -> MUST NOT evict oldest_h, MUST fail-closed!
                cap_hub.revoke_all_remote_sessions()
                self.assertTrue(cap_hub._bearer_revocation_fail_closed)
                self.assertIn(oldest_h, cap_hub._revoked_bearer_hashes)
                self.assertEqual(len(cap_hub._revoked_bearer_hashes), settings_mod.MAX_REVOKED_BEARER_HASHES)
                self.assertTrue(cap_hub._is_bearer_revoked(oldest_h))
                self.assertTrue(cap_hub._is_bearer_revoked(h_65))
                tok_66 = "sixty_sixth_brand_new_bearer_666"
                h_66 = hashlib.sha256(tok_66.encode("utf-8")).hexdigest()
                self.assertTrue(cap_hub._is_bearer_revoked(h_66))
                # Persisted JSON keeps oldest_h, stays bounded at 64, and marks revoked_bearer_overflow=True
                disk_cap = json.loads((c_cap / "remote_sessions.json").read_text(encoding="utf-8"))
                self.assertTrue(disk_cap.get("revoked_bearer_overflow"))
                self.assertEqual(len(disk_cap.get("revoked_bearer_hashes", [])), settings_mod.MAX_REVOKED_BEARER_HASHES)
                self.assertIn(oldest_h, disk_cap["revoked_bearer_hashes"])
            finally:
                cap_hub.close()

        # After restart against the overflowed ledger, BOTH oldest_tok and brand-new tok_66 remain fail-closed (403)
        sc_o, st_o, err_o = run_cli_bearer_check(c_cap, r_cap, oldest_tok)
        self.assertEqual(sc_o, 403)
        self.assertFalse(st_o["bearer_active"])
        self.assertIn("fail-closed", err_o)
        sc_66, st_66, err_66 = run_cli_bearer_check(c_cap, r_cap, "sixty_sixth_brand_new_bearer_666")
        self.assertEqual(sc_66, 403)
        self.assertFalse(st_66["bearer_active"])
        self.assertIn("fail-closed", err_66)

        # --- 3. _sessions_dirty_at throttle: normal reads within 60s do NOT write disk; revoke persists immediately ---
        rport = self.hub._sync_remote_server(True, 0, bind_mode="loopback", bind_host="127.0.0.1")
        p = self.hub._ensure_pairing_credential(refresh=True)
        with self.hub.lock:
            self.hub._pair_rate.clear()
        sc_pair, hdrs_pair, _ = self._http(
            rport,
            "POST",
            "/api/remote/pair",
            headers={
                "Host": f"100.64.0.9:{rport}",
                "Origin": f"http://100.64.0.9:{rport}",
                "Content-Type": "application/json",
                "X-ATH-Requested-With": "web",
            },
            body=json.dumps({"code": p["code_display"]}),
        )
        self.assertEqual(sc_pair, 200)
        ck = hdrs_pair["set-cookie"].split(";", 1)[0]
        pub_id = json.loads(self._http(self.lport, "GET", "/api/remote")[2])["sessions"][0]["id"]
        self.assertGreater(self.hub._sessions_dirty_at, 0.0)

        save_calls = []
        orig_save = settings_mod.save_remote_sessions

        def spy_save(*args, **kwargs):
            save_calls.append(1)
            return orig_save(*args, **kwargs)

        with mock.patch.object(settings_mod, "save_remote_sessions", side_effect=spy_save):
            # 5 normal reads within 60s must NOT trigger disk writes
            for _ in range(5):
                sc_r, _, _ = self._http(rport, "GET", "/api/state", headers={"Host": f"100.64.0.9:{rport}", "Cookie": ck})
                self.assertEqual(sc_r, 200)
            self.assertEqual(len(save_calls), 0, f"Expected 0 disk writes within 60s window, got {len(save_calls)}")

            # Single-device revoke within the same 60s window MUST persist immediately
            self.assertTrue(self.hub.revoke_remote_session(pub_id))
            self.assertEqual(len(save_calls), 1, f"Expected immediate disk write on revoke, got {len(save_calls)}")

        # Failed persistence must NOT advance _sessions_dirty_at
        prev_dirty = self.hub._sessions_dirty_at
        with mock.patch.object(settings_mod, "save_remote_sessions", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.hub._persist_remote_sessions()
        self.assertEqual(self.hub._sessions_dirty_at, prev_dirty)


if __name__ == "__main__":
    unittest.main()
