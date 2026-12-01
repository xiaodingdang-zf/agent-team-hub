import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import git_ops
import settings as settings_mod
from adapters import Adapter, OpenAICompatAdapter, Result
from hub import Handler, Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))
SECRET = "sk-TEST_ONLY_stream_secret_987654321"


class StreamingFakeAPI(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            chunks = [
                {"choices": [{"delta": {"reasoning_content": "先思考一下"}}]},
                {"choices": [{"delta": {"content": "第一段流式、"}}]},
                {"choices": [{"delta": {"content": "第二段含密钥 " + SECRET}, "finish_reason": "stop"}]},
            ]
            for ch in chunks:
                self.wfile.write(("data: " + json.dumps(ch, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
                time.sleep(0.16)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        out = json.dumps({"choices": [{"message": {"content": "非流式回答"}, "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)


class WebhookRecorder(BaseHTTPRequestHandler):
    received = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        WebhookRecorder.received.append(json.loads(raw))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


class V11FeaturesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.cfg = self.root / "cfg"
        self.env = mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(self.cfg)})
        self.env.start()
        self.dev_root = self.root / "Vscode"
        self.dev_root.mkdir()
        Handler.remote_token = None

    def tearDown(self):
        Handler.remote_token = None
        self.env.stop()
        self.tmp.cleanup()

    def test_sse_streaming_worker_and_events_endpoint(self):
        api_srv = ThreadingHTTPServer(("127.0.0.1", 0), StreamingFakeAPI)
        threading.Thread(target=api_srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{api_srv.server_port}/v1"
            settings_mod.save_key("stream_ai", SECRET)
            adapter = OpenAICompatAdapter("stream_ai", url, "m1", settings_mod.key_file("stream_ai"))
            hub = Hub(self.root / "hub_sse", {"stream_ai": adapter})
            Handler.hub = hub
            http_srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=http_srv.serve_forever, daemon=True).start()
            base_http = f"http://127.0.0.1:{http_srv.server_port}"
            try:
                # External host rejected on /api/events too
                bad = urllib.request.Request(base_http + "/api/events", headers={"Host": "evil.example"})
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(bad, timeout=3)
                self.assertEqual(err.exception.code, 403)
                err.exception.close()

                sse_events = []
                sse_ready = threading.Event()

                def read_sse():
                    conn = http.client.HTTPConnection("127.0.0.1", http_srv.server_port, timeout=8)
                    conn.request("GET", "/api/events")
                    resp = conn.getresponse()
                    sse_ready.set()
                    ev_type = ""
                    while len(sse_events) < 4:
                        line = resp.fp.readline().decode("utf-8", "replace").strip()
                        if line.startswith("event:"):
                            ev_type = line[6:].strip()
                        elif line.startswith("data:"):
                            sse_events.append((ev_type, json.loads(line[5:].strip())))
                            if ev_type == "stream" and "第一段" in sse_events[-1][1].get("text", ""):
                                break
                    conn.close()

                t = threading.Thread(target=read_sse, daemon=True)
                t.start()
                self.assertTrue(sse_ready.wait(3))

                tid = hub.create_task("流式测试", "请输出两段", ["stream_ai"], "pipeline")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    st = hub.snapshot(tid)
                    if st["tasks"][0]["status"] == "done":
                        break
                    time.sleep(0.05)
                t.join(timeout=3)
                final_out = hub.snapshot(tid)["messages"][0]["output"]
                self.assertIn("第一段流式、第二段含密钥 [redacted]", final_out)
                self.assertNotIn(SECRET, final_out)
                self.assertTrue(any(k in ("stream", "refresh") for k, _ in sse_events), sse_events)
                for _, payload in sse_events:
                    self.assertNotIn(SECRET, json.dumps(payload))
            finally:
                hub.stop_event.set()
                with hub._event_cond:
                    hub._event_cond.notify_all()
                http_srv.shutdown()
                http_srv.server_close()
                hub.close()
        finally:
            api_srv.shutdown()
            api_srv.server_close()

    def test_worktree_isolation_diff_rollback_line_review_and_merge(self):
        proj = self.dev_root / "my_app"
        proj.mkdir()
        git_ops.run_git(proj, "init", "-q", "-b", "main")
        (proj / "app.py").write_text("print('v1')\n", encoding="utf-8")
        git_ops.run_git(proj, "add", "app.py")
        git_ops.run_git(proj, "commit", "-q", "-m", "init v1")

        adapter = Adapter("claude", [sys.executable, FAKE], timeout=30)
        step_counter = [0]

        def fake_run(prompt, workdir, **kwargs):
            step_counter[0] += 1
            pdir = kwargs["project_dir"]
            if step_counter[0] == 1:
                (pdir / "app.py").write_text("print('v2')\n", encoding="utf-8")
                (pdir / "extra.py").write_text("X = 42\n", encoding="utf-8")
                return Result("done", "已完成初版修改", "", 0.02)
            (pdir / "app.py").write_text("import logging\nlogging.info('v3')\n", encoding="utf-8")
            return Result("done", "已按行级批注改为 logging", "", 0.02)

        adapter.run = fake_run
        hub = Hub(self.root / "hub_wt", {"claude": adapter}, start_scheduler=False)
        hub.dev_root = self.dev_root
        try:
            tid = hub.create_task("隔离改造", "升级输出", ["claude"], "pipeline", project_dir=str(proj), use_worktree=True)
            mid = hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()[0]
            hub._execute(mid)

            # User's main checkout must remain completely untouched while in isolated worktree!
            self.assertEqual((proj / "app.py").read_text(encoding="utf-8"), "print('v1')\n")
            self.assertFalse((proj / "extra.py").exists())

            gi = hub.task_git(tid)
            self.assertTrue(gi["enabled"])
            self.assertEqual(gi["mode"], "worktree")
            self.assertTrue(gi["can_merge"])
            self.assertIn("+print('v2')", gi["diff"])
            self.assertEqual({f["path"] for f in gi["files"]}, {"app.py", "extra.py"})

            # Test line-level review feedback triggering a follow-up step on finished pipeline task
            res = hub.task_git_action(tid, {
                "action": "review_lines",
                "comments": [{"path": "app.py", "line": 1, "code": "print('v2')", "comment": "改用 logging.info"}],
                "summary": "保持简洁",
            })
            self.assertEqual(res["mode"], "followup")
            mid2 = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()[0]
            hub._execute(mid2)
            gi2 = hub.task_git(tid)
            self.assertIn("logging.info('v3')", gi2["diff"])

            # Dirty main checkout refuses merge safely without data loss
            (proj / "dirty.txt").write_text("uncommitted", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                hub.task_git_action(tid, {"action": "merge"})
            self.assertIn("未提交", str(ctx.exception))
            (proj / "dirty.txt").unlink()

            # Clean main checkout merges cleanly!
            mres = hub.task_git_action(tid, {"action": "merge"})
            self.assertTrue(mres["merged"])
            self.assertIn("logging.info('v3')", (proj / "app.py").read_text(encoding="utf-8"))
            self.assertTrue((proj / "extra.py").exists())
            self.assertEqual(hub.snapshot(tid)["tasks"][0]["merge_status"], "merged")

            # Rollback inside worktree also works cleanly
            commits = hub.task_git(tid)["commits"]
            self.assertGreaterEqual(len(commits), 2)
            rb = hub.task_git_action(tid, {"action": "rollback", "commit": gi["base_commit"]})
            self.assertTrue(rb["ok"])
            self.assertEqual(hub.task_git(tid)["files"], [])
        finally:
            hub.close()

    def test_arena_parallel_worktrees_verify_gate_and_winner_merge(self):
        proj = self.dev_root / "arena_proj"
        proj.mkdir()
        git_ops.run_git(proj, "init", "-q", "-b", "main")
        (proj / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        git_ops.run_git(proj, "add", "calc.py")
        git_ops.run_git(proj, "commit", "-q", "-m", "broken calc")

        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=30) for n in ("claude", "codex", "minimax")}

        def claude_run(prompt, workdir, **kw):
            # Intentionally buggy implementation -> verify_cmd will FAIL
            (kw["project_dir"] / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            return Result("done", "Claude 实现了 calc.py", "", 0.02)

        def codex_run(prompt, workdir, **kw):
            # Correct implementation -> verify_cmd will PASS
            (kw["project_dir"] / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            return Result("done", "Codex 正确实现了 add(a, b)", "", 0.02)

        judge_prompts = []

        def judge_run(prompt, workdir, **kw):
            judge_prompts.append(prompt)
            return Result("done", "推荐方案：codex\n\n| 选手 | 门禁 |\n|---|---|\n| claude | 失败 |\n| codex | 通过 |", "", 0.02)

        ads["claude"].run = claude_run
        ads["codex"].run = codex_run
        ads["minimax"].run = judge_run

        hub = Hub(self.root / "hub_arena", ads)
        hub.dev_root = self.dev_root
        for n in ads:
            hub.db.execute("UPDATE agents SET status='available' WHERE name=?", (n,))
        try:
            verify = f"{sys.executable} -c \"import calc; assert calc.add(2, 3) == 5, 'wrong sum'\""
            tid = hub.create_task(
                "修复加法函数", "让 calc.add 返回两数之和",
                ["claude", "codex"], "arena", leader="minimax",
                project_dir=str(proj), verify_cmd=verify,
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                t = hub.snapshot(tid)["tasks"][0]
                if t["status"] == "waiting_user" and t["pending_kind"] == "arena":
                    break
                time.sleep(0.05)
            snap = hub.snapshot(tid)
            t = snap["tasks"][0]
            self.assertEqual((t["status"], t["pending_kind"]), ("waiting_user", "arena"))
            self.assertTrue(judge_prompts)
            self.assertIn("wrong sum", judge_prompts[0])
            meta = json.loads(t["arena_meta"])
            self.assertEqual(meta["recommended"], "codex")
            self.assertFalse(meta["slots"]["claude"]["verify"]["passed"])
            self.assertTrue(meta["slots"]["codex"]["verify"]["passed"])

            # Main project dir is STILL untouched before user clicks adopt!
            self.assertIn("return 0", (proj / "calc.py").read_text(encoding="utf-8"))

            # User clicks "按裁判推荐采纳" -> merges codex's worktree into proj!
            hub.step_action(tid, "recommend")
            self.assertIn("return a + b", (proj / "calc.py").read_text(encoding="utf-8"))
            final_t = hub.snapshot(tid)["tasks"][0]
            self.assertEqual(final_t["status"], "done")
            self.assertEqual(final_t["merge_status"], "merged")
            self.assertEqual(json.loads(final_t["arena_meta"])["winner"], "codex")
        finally:
            hub.close()

    def test_webhook_notification_and_remote_token_auth(self):
        wh_srv = ThreadingHTTPServer(("127.0.0.1", 0), WebhookRecorder)
        threading.Thread(target=wh_srv.serve_forever, daemon=True).start()
        WebhookRecorder.received = []
        try:
            wh_url = f"http://127.0.0.1:{wh_srv.server_port}/hook/secret9999"
            adapter = Adapter("fake_a", [sys.executable, FAKE], timeout=5)
            hub = Hub(self.root / "hub_wh", {"fake_a": adapter}, start_scheduler=False)
            try:
                view = hub.update_settings({"owner_name": "多多", "dev_root": str(self.dev_root), "forbidden_paths": [], "webhook_url": wh_url})
                self.assertTrue(view["has_webhook"])
                self.assertNotIn("secret9999"[:6], view["webhook_hint"])
                self.assertEqual((self.cfg / "webhook.env").stat().st_mode & 0o777, 0o600)
                hub.test_webhook({})
                self.assertEqual(len(WebhookRecorder.received), 1)
                self.assertIn("连通测试", WebhookRecorder.received[0]["title"])

                # Verify --remote token authentication (rejects without token, accepts with Bearer or Cookie)
                Handler.hub = hub
                Handler.remote_token = "T3stRemoteToken_AbCdEf123456"
                http_srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                threading.Thread(target=http_srv.serve_forever, daemon=True).start()
                port = http_srv.server_port
                try:
                    # Simulate non-localhost Host header (e.g. phone over Tailscale 100.64.0.2)
                    unauth = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"Host": f"100.64.0.2:{port}"})
                    with self.assertRaises(urllib.error.HTTPError) as err:
                        urllib.request.urlopen(unauth, timeout=3)
                    self.assertEqual(err.exception.code, 403)
                    err.exception.close()

                    authed = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/state",
                        headers={"Host": f"100.64.0.2:{port}", "Authorization": "Bearer T3stRemoteToken_AbCdEf123456"},
                    )
                    with urllib.request.urlopen(authed, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(json.load(resp)["owner_name"], "多多")

                    # Legacy ?token= URL is rejected (403); GET /?pair= serves pairing page without consuming ticket; POST /api/remote/pair redeems once
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    conn.request("GET", "/?token=T3stRemoteToken_AbCdEf123456", headers={"Host": f"100.64.0.2:{port}"})
                    r_legacy = conn.getresponse()
                    self.assertEqual(r_legacy.status, 403)
                    r_legacy.read()
                    conn.close()

                    pair_info = hub._ensure_pairing_credential(refresh=True)
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    conn.request("GET", f"/?pair={pair_info['ticket']}", headers={"Host": f"100.64.0.2:{port}"})
                    r_page = conn.getresponse()
                    self.assertEqual(r_page.status, 200)
                    self.assertIsNone(r_page.getheader("Set-Cookie"))
                    r_page.read()
                    conn.close()

                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    conn.request(
                        "POST",
                        "/api/remote/pair",
                        body=json.dumps({"ticket": pair_info["ticket"]}).encode("utf-8"),
                        headers={
                            "Host": f"100.64.0.2:{port}",
                            "Origin": f"http://100.64.0.2:{port}",
                            "Content-Type": "application/json",
                            "X-ATH-Requested-With": "web",
                        },
                    )
                    r_pair = conn.getresponse()
                    self.assertEqual(r_pair.status, 200)
                    cookie_hdr = r_pair.getheader("Set-Cookie") or ""
                    self.assertIn("ath_session=", cookie_hdr)
                    self.assertIn("HttpOnly", cookie_hdr)
                    self.assertIn("SameSite=Strict", cookie_hdr)
                    r_pair.read()
                    conn.close()
                finally:
                    http_srv.shutdown()
                    http_srv.server_close()
            finally:
                hub.close()
        finally:
            wh_srv.shutdown()
            wh_srv.server_close()


if __name__ == "__main__":
    unittest.main()
