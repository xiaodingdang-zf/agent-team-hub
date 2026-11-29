import json
import http.client
import os
import struct
import zlib
import logging
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import Adapter
from hub import Handler, Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))

def png():
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\0\xff\xff\xff")) + chunk(b"IEND", b"")

class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapter = Adapter("fake_a", [sys.executable, FAKE], timeout=2)
        self.hub = Hub(Path(self.tmp.name), {"fake_a": self.adapter})
        Handler.hub = self.hub
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(timeout=2)
        self.hub.close(); self.tmp.cleanup()

    def test_manual_ping_only_and_local_http_boundary(self):
        calls = []
        original = self.adapter.run
        def spy(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)
        self.adapter.run = spy
        urllib.request.urlopen(self.url + "/api/state", timeout=3).read()
        self.assertEqual(calls, [])
        data = json.dumps({}).encode()
        req = urllib.request.Request(self.url + "/api/agents/fake_a/ping", data=data,
                                     headers={"Content-Type":"application/json"})
        with urllib.request.urlopen(req, timeout=5) as response:
            self.assertEqual(json.load(response)["status"], "done")
        self.assertEqual(len(calls), 1)
        bad_host = urllib.request.Request(self.url + "/api/state", headers={"Host":"external.example"})
        with self.assertRaises(urllib.error.HTTPError) as e: urllib.request.urlopen(bad_host, timeout=3)
        self.assertEqual(e.exception.code, 403)
        e.exception.close()
        bad_origin = urllib.request.Request(self.url + "/api/tasks", data=data,
                    headers={"Origin":"https://external.example","Content-Type":"application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e: urllib.request.urlopen(bad_origin, timeout=3)
        self.assertEqual(e.exception.code, 403)
        e.exception.close()

    def test_state_success_is_not_info_logged(self):
        with mock.patch.object(logging, "info") as info:
            with urllib.request.urlopen(self.url + "/api/state", timeout=3) as response:
                self.assertEqual(response.status, 200)
            self.assertFalse(info.called)
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(self.url + "/api/state", headers={"Host": "external.example"}), timeout=3)
            error.exception.close()
            self.assertTrue(info.called)

    def test_discussion_http_reply_next_round_and_end(self):
        def post(path, body):
            req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=3) as response: return json.load(response)
        tid = post("/api/tasks", {"title": "chat", "goal": "MODE=ok", "agents": ["fake_a"],
                                  "mode": "discuss", "rounds": 1})["id"]
        def wait_round(n):
            end = time.monotonic() + 10
            while time.monotonic() < end:
                with urllib.request.urlopen(self.url + "/api/tasks/" + tid, timeout=3) as response: state = json.load(response)
                task = next(t for t in state["tasks"] if t["id"] == tid)
                if task["status"] == "waiting_user" and task["round"] == n: return state
                time.sleep(.05)
            raise AssertionError("Discussion did not wait for user")
        self.assertEqual(wait_round(1)["messages"][0]["status"], "done")
        post("/api/tasks/" + tid + "/reply", {"content": "继续"})
        state = wait_round(2)
        self.assertEqual([m["speaker"] for m in state["messages"]], ["fake_a", "多多哥", "fake_a"])
        self.assertIn("继续", state["messages"][-1]["prompt"])
        post("/api/tasks/" + tid + "/end", {})
        with urllib.request.urlopen(self.url + "/api/tasks/" + tid, timeout=3) as response: state = json.load(response)
        self.assertEqual(next(t for t in state["tasks"] if t["id"] == tid)["status"], "done")

    def test_failed_discussion_http_resume_uses_existing_reply(self):
        def post(path, body):
            req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=3) as response: return json.load(response)
        tid = post("/api/tasks", {"title": "chat", "goal": "MODE=ok", "agents": ["fake_a"],
                                  "mode": "discuss", "rounds": 1})["id"]
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if self.hub.snapshot(tid)["tasks"][0]["status"] == "waiting_user": break
            time.sleep(.05)
        self.assertEqual(self.hub.snapshot(tid)["tasks"][0]["status"], "waiting_user")
        with self.hub.lock: self.hub.db.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
        post("/api/tasks/" + tid + "/reply", {"content": "用户已发送"})
        with self.hub.lock: self.hub.db.execute("UPDATE tasks SET status='failed' WHERE id=?", (tid,))
        before = len([m for m in self.hub.snapshot(tid)["messages"] if m["speaker"] == "多多哥"])
        post("/api/tasks/" + tid + "/resume", {})
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if self.hub.snapshot(tid)["tasks"][0]["status"] == "waiting_user": break
            time.sleep(.05)
        state = self.hub.snapshot(tid)
        self.assertEqual(state["tasks"][0]["status"], "waiting_user")
        self.assertEqual(len([m for m in state["messages"] if m["speaker"] == "多多哥"]), before)
        self.assertIn("用户已发送", state["messages"][-1]["prompt"])

    def test_image_upload_and_message_attachment(self):
        tid = os.urandom(16).hex()
        def upload(data, content_type="image/png", task=tid):
            req = urllib.request.Request(self.url + "/api/uploads?task=" + task, data=data,
                                         headers={"Content-Type": content_type, "Origin": self.url})
            return urllib.request.urlopen(req, timeout=3)
        with upload(png()) as response: name = json.load(response)["id"]
        self.assertRegex(name, r"^[0-9a-f]{32}\.png$")
        saved = Path(self.tmp.name) / "runs" / tid / "attachments" / name
        self.assertEqual(saved.read_bytes(), png())
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        # Contents decide the type: a PNG labelled image/jpeg (e.g. renamed phone photos) is accepted as .png.
        with upload(png(), "image/jpeg") as response: self.assertRegex(json.load(response)["id"], r"^[0-9a-f]{32}\.png$")
        for data, content_type, task in [(b"not an image", "image/png", tid), (png(), "image/png", "../outside")]:
            with self.assertRaises(urllib.error.HTTPError) as error: upload(data, content_type, task)
            self.assertIn(error.exception.code, (400, 413)); error.exception.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        conn.putrequest("POST", "/api/uploads?task=" + tid)
        conn.putheader("Content-Type", "image/png")
        conn.putheader("Content-Length", str(20 * 1024 * 1024 + 1))
        conn.endheaders()
        response = conn.getresponse(); self.assertEqual(response.status, 413); response.read(); conn.close()
        body = {"title": "image chat", "goal": "MODE=ok", "agents": ["fake_a"], "mode": "discuss", "rounds": 1, "task_id": tid, "attachments": [name]}
        req = urllib.request.Request(self.url + "/api/tasks", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as response: self.assertEqual(json.load(response)["id"], tid)
        with urllib.request.urlopen(self.url + "/api/tasks/" + tid, timeout=3) as response: state = json.load(response)
        self.assertEqual(json.loads(state["messages"][0]["attachments"]), [name])
        with urllib.request.urlopen(self.url + "/api/attachments/" + tid + "/" + name, timeout=3) as response:
            self.assertEqual(response.read(), png())
            self.assertEqual(response.headers["Content-Type"], "image/png")
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(self.url + "/api/attachments/" + tid + "/../" + name, timeout=3)
        error.exception.close()

if __name__ == "__main__": unittest.main()
