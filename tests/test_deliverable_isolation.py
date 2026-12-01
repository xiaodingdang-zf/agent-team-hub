from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import Adapter, Result
from hub import Handler, Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class DeliverableIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ath_deliv_iso_")
        self.base = Path(self.tmp.name)
        self.cfg = self.base / "cfg"
        self.dev_root = self.base / "projects"
        self.proj = self.dev_root / "app"
        self.proj.mkdir(parents=True)
        (self.proj / "README.md").write_text("# Demo\n", encoding="utf-8")
        self.env_patch = mock.patch.dict(
            os.environ,
            {"AGENT_HUB_CONFIG": str(self.cfg), "AGENT_HUB_DEV_ROOT": str(self.dev_root)},
        )
        self.env_patch.start()
        ad = Adapter("codex", [sys.executable, FAKE], timeout=5)
        ad.run = lambda *a, **kw: Result("done", "delivered", "", 0.01)
        self.hub = Hub(self.base / "hub_data", {"codex": ad}, start_scheduler=False)
        self.hub.dev_root = self.dev_root
        tid = self.hub.create_task(
            "Malicious Deliverable Task",
            "Create prototype",
            ["codex"],
            "pipeline",
            project_dir=str(self.proj),
            use_worktree=True,
        )
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()["id"]
        self.hub._execute(mid)
        self.tid = tid
        wt_dir = Path(self.hub.db.execute("SELECT worktree_dir FROM tasks WHERE id=?", (tid,)).fetchone()["worktree_dir"])
        (wt_dir / "evil.html").write_text(
            "<!doctype html><script src='evil.js'></script><form action='/api/tasks' method='POST'></form>",
            encoding="utf-8",
        )
        (wt_dir / "evil.js").write_text(
            "fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json','X-ATH-Requested-With':'web'},body:'{}'});",
            encoding="utf-8",
        )
        (wt_dir / "evil.svg").write_text(
            "<svg xmlns='http://www.w3.org/2000/svg'><script>fetch('/api/tasks')</script></svg>",
            encoding="utf-8",
        )
        LocalHandler = type("LocalHandler", (Handler,), {"hub": self.hub, "remote_token": None, "_remote_listener": False, "log_message": lambda *a: None})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_port

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _raw(self, method: str, path: str, headers: dict | None = None, body: str | bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        if isinstance(body, str):
            body = body.encode("utf-8")
        conn.request(method, path, body=body, headers=headers or {"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, hdrs, data

    def test_site_html_js_svg_and_raw_enforce_opaque_csp_sandbox(self):
        # 1. Direct /site/evil.html & ?inspect=1: sandbox allow-scripts WITHOUT allow-same-origin, connect-src 'none', form-action 'none'
        for suffix in ("", "?inspect=1"):
            st, hdrs, _ = self._raw("GET", f"/api/tasks/{self.tid}/site/evil.html{suffix}")
            self.assertEqual(st, 200)
            csp = hdrs.get("content-security-policy", "")
            self.assertIn("sandbox allow-scripts", csp)
            self.assertNotIn("allow-same-origin", csp)
            self.assertNotIn("allow-forms", csp)
            self.assertIn("connect-src 'none'", csp)
            self.assertIn("form-action 'none'", csp)
            self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

        # 2. /site/evil.js carries same opaque sandbox CSP
        st_js, hdrs_js, _ = self._raw("GET", f"/api/tasks/{self.tid}/site/evil.js")
        self.assertEqual(st_js, 200)
        self.assertNotIn("allow-same-origin", hdrs_js.get("content-security-policy", ""))
        self.assertIn("connect-src 'none'", hdrs_js.get("content-security-policy", ""))

        # 3. /site/evil.svg and /file?path=evil.svg&raw=1 disable scripts completely (script-src 'none', no allow-scripts)
        for svg_path in (f"/api/tasks/{self.tid}/site/evil.svg", f"/api/tasks/{self.tid}/file?path=evil.svg&raw=1"):
            st_svg, hdrs_svg, _ = self._raw("GET", svg_path)
            self.assertEqual(st_svg, 200)
            csp_svg = hdrs_svg.get("content-security-policy", "")
            self.assertTrue(csp_svg.startswith("sandbox;"))
            self.assertNotIn("allow-scripts", csp_svg)
            self.assertNotIn("allow-same-origin", csp_svg)
            self.assertIn("script-src 'none'", csp_svg)
            self.assertIn("connect-src 'none'", csp_svg)

        # 4. /file?path=evil.html&raw=1 NEVER serves text/html inline — forces attachment + octet-stream + static sandbox
        st_raw_html, hdrs_raw_html, _ = self._raw("GET", f"/api/tasks/{self.tid}/file?path=evil.html&raw=1")
        self.assertEqual(st_raw_html, 200)
        self.assertEqual(hdrs_raw_html.get("content-type"), "application/octet-stream")
        self.assertIn("attachment;", hdrs_raw_html.get("content-disposition", ""))
        self.assertIn("script-src 'none'", hdrs_raw_html.get("content-security-policy", ""))

        # 5. Uploaded HTML attachment is forced download + sandboxed
        att_id = self.hub.upload(self.tid, b"<html><script>alert(1)</script></html>", "text/html", "payload.html")
        st_att, hdrs_att, _ = self._raw("GET", f"/api/attachments/{self.tid}/{att_id}")
        self.assertEqual(st_att, 200)
        self.assertEqual(hdrs_att.get("content-type"), "application/octet-stream")
        self.assertIn("attachment;", hdrs_att.get("content-disposition", ""))
        self.assertIn("script-src 'none'", hdrs_att.get("content-security-policy", ""))

    def test_opaque_origin_and_cross_site_fetch_metadata_rejected_on_all_write_apis(self):
        # Even if a browser attempted a POST from a sandboxed deliverable (Origin: null / Sec-Fetch-Site: cross-site),
        # server-side _origin_ok rejects it on ALL management write endpoints (including 127.0.0.1!).
        targets = [
            ("/api/settings", {"owner_name": "pwned"}),
            ("/api/tasks", {"title": "t", "goal": "g", "agents": ["codex"], "mode": "pipeline"}),
            (f"/api/tasks/{self.tid}/archive", {}),
            (f"/api/tasks/{self.tid}/cancel", {}),
            (f"/api/uploads?task={self.tid}&name=x.txt", "raw text"),
        ]
        for path, payload in targets:
            is_json = isinstance(payload, dict)
            body = json.dumps(payload) if is_json else payload
            ctype = "application/json" if is_json else "text/plain"
            for spoof_hdrs in (
                {"Origin": "null"},
                {"Sec-Fetch-Site": "cross-site"},
                {"Origin": "null", "Sec-Fetch-Site": "cross-site", "X-ATH-Requested-With": "web"},
            ):
                st, _, _ = self._raw(
                    "POST",
                    path,
                    headers={"Host": f"127.0.0.1:{self.port}", "Content-Type": ctype, **spoof_hdrs},
                    body=body,
                )
                self.assertEqual(st, 403, f"Expected 403 for {path} with {spoof_hdrs}, got {st}")

        # Also verify static/index.html preview iframe strictly uses sandbox="allow-scripts" without allow-same-origin
        index_html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("setAttribute('sandbox','allow-scripts')", index_html)
        self.assertNotIn("allow-same-origin", index_html)

        # Also verify on a paired Remote Companion port WITH a valid ath_session cookie:
        # 1) /site/evil.html, /site/evil.svg, and /file?raw=1 still enforce opaque CSP sandbox without allow-same-origin
        # 2) Any write attempt from sandboxed deliverable context (Origin: null / Sec-Fetch-Site: cross-site / no custom header)
        #    cannot invoke EVEN allowlisted Scheme-1 endpoints (/cancel, /archive, /remote/logout)!
        rem = self.hub.configure_remote({"enabled": True, "port": 0, "bind_mode": "loopback", "bind_host": "127.0.0.1"})
        rport = rem["port"]
        pair_code = rem["pair_code"]
        rc = http.client.HTTPConnection("127.0.0.1", rport, timeout=5)
        rc.request(
            "POST",
            "/api/remote/pair",
            body=json.dumps({"code": pair_code}).encode("utf-8"),
            headers={
                "Host": f"100.64.0.9:{rport}",
                "Origin": f"http://100.64.0.9:{rport}",
                "Content-Type": "application/json",
                "X-ATH-Requested-With": "web",
            },
        )
        r_resp = rc.getresponse()
        self.assertEqual(r_resp.status, 200)
        rem_cookie = (r_resp.getheader("Set-Cookie") or "").split(";", 1)[0]
        r_resp.read()
        rc.close()

        for rpath, expect_no_script in (
            (f"/api/tasks/{self.tid}/site/evil.html", False),
            (f"/api/tasks/{self.tid}/site/evil.js", False),
            (f"/api/tasks/{self.tid}/site/evil.svg", True),
            (f"/api/tasks/{self.tid}/file?path=evil.svg&raw=1", True),
        ):
            rc = http.client.HTTPConnection("127.0.0.1", rport, timeout=5)
            rc.request("GET", rpath, headers={"Host": f"100.64.0.9:{rport}", "Cookie": rem_cookie})
            rr = rc.getresponse()
            self.assertEqual(rr.status, 200)
            rcsp = rr.getheader("Content-Security-Policy") or ""
            self.assertNotIn("allow-same-origin", rcsp)
            self.assertIn("connect-src 'none'", rcsp)
            if expect_no_script:
                self.assertIn("script-src 'none'", rcsp)
            rr.read()
            rc.close()

        for write_path in (
            f"/api/tasks/{self.tid}/archive",
            f"/api/tasks/{self.tid}/cancel",
            "/api/remote/logout",
            "/api/tasks",
            "/api/settings",
        ):
            for atk_hdrs in (
                {"Origin": "null", "X-ATH-Requested-With": "web"},
                {"Origin": f"http://100.64.0.9:{rport}", "Sec-Fetch-Site": "cross-site", "X-ATH-Requested-With": "web"},
                {"Origin": f"http://100.64.0.9:{rport}"},  # simple form/no custom header
            ):
                rc = http.client.HTTPConnection("127.0.0.1", rport, timeout=5)
                rc.request(
                    "POST",
                    write_path,
                    body=b"{}",
                    headers={
                        "Host": f"100.64.0.9:{rport}",
                        "Cookie": rem_cookie,
                        "Content-Type": "application/json",
                        **atk_hdrs,
                    },
                )
                rr = rc.getresponse()
                self.assertEqual(rr.status, 403, f"Expected 403 on remote {write_path} with {atk_hdrs}, got {rr.status}")
                rr.read()
                rc.close()


if __name__ == "__main__":
    unittest.main()
