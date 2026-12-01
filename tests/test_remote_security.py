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


if __name__ == "__main__":
    unittest.main()
