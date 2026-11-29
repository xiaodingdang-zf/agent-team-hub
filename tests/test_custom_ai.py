import json
import os
import shlex
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import adapters as adapters_mod
import settings as settings_mod
from adapters import Adapter, CliAdapter, OpenAICompatAdapter
from hub import Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))
SECRET = "sk-TEST_ONLY_custom_key_123456789"


class FakeAPI(BaseHTTPRequestHandler):
    mode = "ok"
    seen = []

    def log_message(self, *a): pass

    def do_GET(self):
        FakeAPI.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "xkey": self.headers.get("x-api-key")})
        if self.headers.get("Authorization") != "Bearer " + SECRET and self.headers.get("x-api-key") != SECRET:
            self.send_response(401); self.end_headers(); return
        out = json.dumps({"data": [{"id": "model-b"}, {"id": "model-a"}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAPI.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "xkey": self.headers.get("x-api-key"),
                             "version": self.headers.get("anthropic-version"), "body": body})
        if self.path.endswith("/messages"):
            out = json.dumps({"content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "Claude 风格回答"}], "stop_reason": "end_turn"}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out); return
        if FakeAPI.mode == "401":
            self.send_response(401); self.end_headers(); self.wfile.write(b'{"error":"bad key ' + SECRET.encode() + b'"}'); return
        if FakeAPI.mode == "think_then_answer" and len(FakeAPI.seen) == 1:
            msg = {"content": "", "reasoning_content": "hmm"}
        elif FakeAPI.mode == "list":
            msg = {"content": [{"type": "text", "text": "分段"}, {"type": "text", "text": "回答"}]}
        elif FakeAPI.mode == "leak":
            msg = {"content": "我拿到的 key 是 " + SECRET}
        else:
            msg = {"content": "<think>想一想</think>你好，我是测试模型"}
        out = json.dumps({"choices": [{"message": msg, "finish_reason": "stop"}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)


class CustomAITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "cfg"
        self.env = mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(self.cfg)})
        self.env.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        FakeAPI.mode, FakeAPI.seen = "ok", []

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        self.env.stop(); self.tmp.cleanup()

    # ---------------- settings
    def test_validate_agent_rules(self):
        ok = settings_mod.validate_agent({"name": "deepseek", "label": "DeepSeek", "type": "openai", "base_url": "https://api.deepseek.com/", "model": "deepseek-chat"})
        self.assertEqual(ok["base_url"], "https://api.deepseek.com")
        self.assertEqual(settings_mod.validate_agent({"name": "ollama", "type": "openai", "base_url": "http://localhost:11434/v1", "model": "qwen2.5:7b"})["label"], "ollama")
        self.assertEqual(settings_mod.validate_agent({"name": "qwen", "type": "cli", "command": "qwen -p {prompt}"})["command"], "qwen -p {prompt}")
        for bad in [{"name": "claude", "type": "cli", "command": "x"}, {"name": "Bad Name", "type": "cli", "command": "x"},
                    {"name": "evil", "type": "openai", "base_url": "http://example.com/v1", "model": "m"},
                    {"name": "evil", "type": "openai", "base_url": "https://x.com", "model": "has space"},
                    {"name": "x1", "type": "cli", "command": "unclosed 'quote"}, {"name": "x2", "type": "other"}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError): settings_mod.validate_agent(bad)

    def test_settings_and_key_storage_are_private(self):
        data = settings_mod.load()
        self.assertEqual(data["owner_name"], settings_mod.DEFAULTS["owner_name"])
        data["owner_name"] = "小明"; settings_mod.save(data)
        self.assertEqual(settings_mod.load()["owner_name"], "小明")
        settings_mod.save_key("deepseek", SECRET)
        key = settings_mod.key_file("deepseek")
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.cfg / "settings.json").stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError): settings_mod.save_key("x", "has space")
        with self.assertRaises(ValueError): settings_mod.validate_general("名字", "/definitely/not/here", [])
        with self.assertRaises(ValueError): settings_mod.validate_general("名字", str(Path.home()), [])

    # ---------------- workers / adapters
    def _api_adapter(self, key=True):
        if key: settings_mod.save_key("fakeapi", SECRET)
        return OpenAICompatAdapter("fakeapi", self.url, "test-model", settings_mod.key_file("fakeapi"))

    def test_openai_adapter_roundtrip_strips_think_and_sends_key(self):
        r = self._api_adapter().run("你好", Path(self.tmp.name) / "runs")
        self.assertEqual((r.status, r.output.strip()), ("done", "你好，我是测试模型"))
        self.assertEqual(FakeAPI.seen[0]["path"], "/v1/chat/completions")
        self.assertEqual(FakeAPI.seen[0]["auth"], "Bearer " + SECRET)
        self.assertEqual(FakeAPI.seen[0]["body"]["model"], "test-model")

    def test_openai_adapter_retry_list_content_and_auth_errors(self):
        FakeAPI.mode = "think_then_answer"
        r = self._api_adapter().run("q", Path(self.tmp.name) / "runs")
        self.assertEqual(r.status, "done"); self.assertEqual(len(FakeAPI.seen), 2)
        self.assertEqual(FakeAPI.seen[1]["body"]["messages"][0]["role"], "system")
        FakeAPI.mode, FakeAPI.seen = "list", []
        self.assertEqual(self._api_adapter().run("q", Path(self.tmp.name) / "runs").output.strip(), "分段回答")
        FakeAPI.mode = "401"
        r = self._api_adapter().run("q", Path(self.tmp.name) / "runs")
        self.assertEqual(r.status, "needs_login"); self.assertNotIn(SECRET, r.output + r.stderr_tail)
        FakeAPI.mode = "leak"
        r = self._api_adapter().run("q", Path(self.tmp.name) / "runs")
        self.assertNotIn(SECRET, r.output); self.assertIn("[redacted]", r.output)

    def test_openai_adapter_local_without_key_and_remote_needs_key(self):
        self.assertEqual(self._api_adapter(key=False).check()[0], "available")       # local URL: key optional
        self.assertEqual(self._api_adapter(key=False).run("q", Path(self.tmp.name) / "runs").status, "done")
        remote = OpenAICompatAdapter("remote", "https://api.example.invalid/v1", "m", settings_mod.key_file("remote"))
        self.assertEqual(remote.check()[0], "needs_login")

    def test_cli_adapter_placeholder_and_append(self):
        script = Path(self.tmp.name) / "echo.py"
        script.write_text("import sys; print('echo:' + sys.argv[-1])")
        cli = CliAdapter("echo", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {{prompt}}")
        r = cli.run("你好 世界", Path(self.tmp.name) / "runs")
        self.assertEqual(r.output.strip(), "echo:你好 世界")
        self.assertEqual(CliAdapter("x", "tool --ask").argv("P", Path("."))[-1], "P")
        self.assertEqual(CliAdapter("x", "definitely-missing-tool-zz {prompt}").check()[0], "unavailable")


    # ---------------- provider catalog, protocols, images, model list
    def test_catalog_entries_are_valid_presets(self):
        import providers
        cat = providers.catalog()
        groups = {g["id"] for g in cat["groups"]}
        ids = [p["id"] for p in cat["providers"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 35)
        for p in cat["providers"]:
            with self.subTest(p=p["id"]):
                self.assertIn(p["group"], groups)
                if p.get("builtin") or p["group"] == "custom": continue
                spec = {"name": p["name"], "label": p["label"][:30], "type": "openai" if p["kind"] == "api" else "cli",
                        "base_url": p.get("base_url"), "model": (p.get("models") or ["m"])[0], "protocol": p.get("protocol"),
                        "auth": p.get("auth"), "command": p.get("command"), "provider": p["id"]}
                out = settings_mod.validate_agent(spec)
                self.assertEqual(out["provider"], p["id"])
        self.assertIn("catalog", settings_mod.public_view(settings_mod.load()))

    def test_anthropic_protocol_and_header_choice(self):
        settings_mod.save_key("ant", SECRET)
        base = self.url[:-3]   # .../v1 stripped -> worker appends /v1/messages
        a = OpenAICompatAdapter("ant", base, "claude-x", settings_mod.key_file("ant"), "anthropic", "x-api-key")
        r = a.run("你好", Path(self.tmp.name) / "runs")
        self.assertEqual((r.status, r.output.strip()), ("done", "Claude 风格回答"))
        seen = FakeAPI.seen[-1]
        self.assertEqual((seen["path"], seen["xkey"], seen["auth"], seen["version"]), ("/v1/messages", SECRET, None, "2023-06-01"))
        self.assertEqual(seen["body"]["max_tokens"], 8192)
        b = OpenAICompatAdapter("ant", self.url, "claude-x", settings_mod.key_file("ant"), "anthropic", "bearer")   # base ending in /v1 also works
        self.assertEqual(b.run("hi", Path(self.tmp.name) / "runs").status, "done")
        self.assertEqual((FakeAPI.seen[-1]["path"], FakeAPI.seen[-1]["auth"]), ("/v1/messages", "Bearer " + SECRET))

    def test_images_are_sent_as_parts_for_both_protocols(self):
        att = Path(self.tmp.name) / "runs" / "attachments"; att.mkdir(parents=True)
        png = att / ("a" * 32 + ".png"); png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
        a = self._api_adapter()
        self.assertEqual(a.run("看图", Path(self.tmp.name) / "runs", images=[png]).status, "done")
        parts = FakeAPI.seen[-1]["body"]["messages"][0]["content"]
        self.assertEqual(parts[0]["type"], "image_url"); self.assertTrue(parts[0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(parts[-1], {"type": "text", "text": "看图"})
        b = OpenAICompatAdapter("fakeapi", self.url, "m", settings_mod.key_file("fakeapi"), "anthropic", "bearer")
        self.assertEqual(b.run("看图", Path(self.tmp.name) / "runs", images=[png]).status, "done")
        self.assertEqual(FakeAPI.seen[-1]["body"]["messages"][0]["content"][0]["source"]["media_type"], "image/png")
        outside = Path(self.tmp.name) / "x.png"; outside.write_bytes(png.read_bytes())
        self.assertEqual(a.run("看图", Path(self.tmp.name) / "runs", images=[outside]).status, "failed")   # only hub attachments

    def test_hub_lists_models_without_key_in_argv_and_vision_flag(self):
        hub = Hub(Path(self.tmp.name) / "hub", {"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=5)}, start_scheduler=False)
        try:
            calls = []
            real = __import__("subprocess").run
            def spy(argv, *a, **k):
                calls.append(argv); return real(argv, *a, **k)
            with mock.patch("hub.subprocess.run", spy):
                self.assertEqual(hub.list_models({"base_url": self.url, "api_key": SECRET})["models"], ["model-a", "model-b"])
            self.assertNotIn(SECRET, json.dumps(calls))
            with self.assertRaises(ValueError) as bad: hub.list_models({"base_url": self.url, "api_key": "wrong"})
            self.assertIn("401", str(bad.exception))
            with self.assertRaises(ValueError): hub.list_models({"base_url": "http://evil.example.com/v1"})
            hub.save_custom_agent({"name": "seer", "type": "openai", "base_url": self.url, "model": "m", "api_key": SECRET, "vision": True})
            self.assertEqual(hub.list_models({"name": "seer", "base_url": self.url})["models"][0], "model-a")   # uses saved key
            self.assertTrue(hub._vision("seer"))
            self.assertTrue(next(a for a in hub.snapshot()["agents"] if a["name"] == "seer")["vision"])
        finally:
            hub.close()

    def test_cli_adapter_passes_image_paths_in_prompt(self):
        argv = CliAdapter("x", "tool -p {prompt}").argv("看看", Path("."), images=[Path("/tmp/runs/t/attachments/a.png")])
        self.assertIn("/tmp/runs/t/attachments/a.png", argv[-1])

    # ---------------- hub integration
    def test_hub_add_use_and_delete_custom_agent(self):
        hub = Hub(Path(self.tmp.name) / "hub", {"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=5)}, start_scheduler=False)
        try:
            view = hub.save_custom_agent({"name": "deepseek", "label": "DeepSeek", "type": "openai", "base_url": self.url, "model": "test-model",
                                          "api_key": SECRET, "caps": "中文写作强"})
            self.assertNotIn(SECRET, json.dumps(view, ensure_ascii=False))
            self.assertTrue(view["custom_agents"][0]["has_key"])
            snap = hub.snapshot()
            a = next(x for x in snap["agents"] if x["name"] == "deepseek")
            self.assertEqual((a["label"], a["custom"], a["vision"], a["status"]), ("DeepSeek", True, False, "available"))
            self.assertTrue(hub._toolless("deepseek")); self.assertIn("中文写作强", hub._caps("deepseek")); self.assertIn("没有任何工具", hub._caps("deepseek"))
            # it actually answers through the hub
            tid = hub.create_task("t", "说你好", ["deepseek"], "pipeline")
            mid = hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()[0]
            hub._execute(mid)
            self.assertEqual(hub.db.execute("SELECT output FROM messages WHERE id=?", (mid,)).fetchone()[0].strip(), "你好，我是测试模型")
            with self.assertRaises(ValueError): hub.save_custom_agent({"name": "fake_a", "type": "cli", "command": "x"})
            with self.assertRaises(ValueError): hub.delete_custom_agent("fake_a")
            hub.delete_custom_agent("deepseek")
            self.assertNotIn("deepseek", hub.adapters)
            self.assertFalse(settings_mod.key_file("deepseek").exists())
            self.assertFalse(any(x["name"] == "deepseek" for x in hub.snapshot()["agents"]))
        finally:
            hub.close()

    def test_owner_name_reaches_prompts(self):
        hub = Hub(Path(self.tmp.name) / "hub", {"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=5)}, start_scheduler=False)
        saved = adapters_mod.CLAUDE_DEV_DENY
        try:
            hub.update_settings({"owner_name": "小明", "dev_root": self.tmp.name, "forbidden_paths": ["~/secret-stuff/"]})
            self.assertEqual(hub.snapshot()["owner_name"], "小明")
            self.assertIn("Read(~/secret-stuff/**)", adapters_mod.CLAUDE_DEV_DENY)
            self.assertEqual(hub._owner("多多哥不是技术人员"), "小明不是技术人员")
            self.assertEqual(settings_mod.load()["owner_name"], "小明")
        finally:
            adapters_mod.CLAUDE_DEV_DENY = saved; adapters_mod.OWNER_NAME = settings_mod.DEFAULTS["owner_name"]
            hub.close()


if __name__ == "__main__": unittest.main()
