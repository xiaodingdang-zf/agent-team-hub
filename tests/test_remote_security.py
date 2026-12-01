from __future__ import annotations

import http.client
import io
import json
import logging
import os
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
            # Extract loopback remote port from output URL and verify Bearer cannot POST /api/tasks (403)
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


if __name__ == "__main__":
    unittest.main()
