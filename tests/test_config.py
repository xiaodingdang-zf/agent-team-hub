import plistlib
import logging
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import Adapter, LOGIN_RE, MiniMaxAdapter, production_adapters
import claude_read_guard
import minimax_worker

ROOT = Path(__file__).resolve().parents[1]

class ConfigTests(unittest.TestCase):
    def test_official_noninteractive_argv(self):
        adapters = production_adapters()
        for name in ("codex", "claude"):
            if adapters[name].command is None: continue   # CLI not installed on this machine
            args = adapters[name].argv("TEST", ROOT / "runs" / "test")
            self.assertNotIn("tmux", " ".join(args))
            self.assertNotIn("pty", " ".join(args))
            self.assertIn("TEST", args)
        gemini_args = adapters["gemini"].argv("TEST", ROOT / "runs" / "test")
        self.assertEqual(Path(gemini_args[0]).name, "agy")
        self.assertIn("--print", gemini_args)
        self.assertIn("--output-format", gemini_args)
        self.assertNotIn("--mode", gemini_args)
        self.assertNotIn("plan", gemini_args)
        self.assertIn("TEST", gemini_args)
        self.assertNotIn("--dangerously-skip-permissions", gemini_args)
        self.assertIsInstance(adapters["minimax"], MiniMaxAdapter)
        if adapters["codex"].command: self.assertIn("exec", adapters["codex"].command)
        if adapters["claude"].command:
            claude_args = adapters["claude"].argv("TEST", ROOT)
            self.assertIn("-p", claude_args)
            self.assertIn("--append-system-prompt", claude_args)
            self.assertIn("--tools", claude_args)
        with tempfile.TemporaryDirectory() as tmp:
            args = adapters["minimax"].argv("TEST", Path(tmp))
            self.assertIn("minimax_worker.py", args[1])
            self.assertEqual(Path(args[-1]).read_text(), "TEST")

    def test_image_argv_uses_only_confirmed_inputs(self):
        image = ROOT / "runs" / ("0" * 32) / "attachments" / ("1" * 32 + ".png")
        codex = Adapter("codex", ["codex", "exec"]).argv("TEST", ROOT, [image])
        self.assertLess(codex.index("TEST"), codex.index("-i"))
        self.assertEqual(codex[codex.index("-i") + 1], str(image))
        claude = Adapter("claude", ["claude"]).argv("TEST", ROOT, [image])
        self.assertIn("--tools", claude)
        self.assertEqual(claude[claude.index("--tools") + 1], "Read")
        self.assertIn(str(image), claude[claude.index("-p") + 1])
        self.assertIn(f"Read(/{image.parent}/*)", claude)
        self.assertIn("--setting-sources", claude)
        self.assertIn("--strict-mcp-config", claude)
        self.assertIn("--settings", claude)
        self.assertIn("PreToolUse", claude[claude.index("--settings") + 1])
        self.assertNotIn("Bash", claude)

    def test_claude_read_guard_limits_to_task_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "attachments"; folder.mkdir()
            image = folder / ("a" * 32 + ".png"); image.write_bytes(b"fixture")
            outside = Path(tmp) / "outside.txt"; outside.write_text("NO_ACCESS")
            for path, expected in ((image, 0), (outside, 2), (folder / "../outside.txt", 2)):
                with mock.patch.object(sys, "argv", ["guard", str(folder)]), \
                     mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(path)}}))), \
                     contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(claude_read_guard.main(), expected)

    def test_codex_disables_configured_mcp_for_invocation_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config.toml").write_text('[mcp_servers.paybox]\nurl = "https://example.invalid"\n'
                '[mcp_servers.other-server]\ncommand = "echo"\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
                args = Adapter("codex", ["codex", "exec"]).argv("TEST", home)
            self.assertIn("mcp_servers.paybox.enabled=false", args)
            self.assertIn("mcp_servers.other-server.enabled=false", args)
            self.assertEqual(args.count("-c"), 2)
            self.assertNotIn("enabled=false", (home / "config.toml").read_text())

    def test_minimax_completion_budget_and_empty_final_text(self):
        secret = "TEST_ONLY_MINIMAX_SECRET_123456789"
        cases = [
            ({"finish_reason": "length", "message": {"content": "", "reasoning_content": "thinking"}}, "budget exhausted"),
            ({"finish_reason": "stop", "message": {"content": "", "reasoning_content": "thinking"}}, "reasoning only"),
            ({"finish_reason": "stop", "message": {"content": ""}}, "no final text"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            key_file, prompt_file = Path(tmp) / "minimax.env", Path(tmp) / "prompt.txt"
            key_file.write_text("MINIMAX_API_KEY=" + secret + "\nMINIMAX_MODE=payg\n")
            key_file.chmod(0o600)
            prompt_file.write_text("hello")
            for choice, expected in cases:
                body = json.dumps({"base_resp": {"status_code": 0}, "choices": [choice]}).encode()
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file)]), \
                     mock.patch.object(minimax_worker.urllib.request, "urlopen", side_effect=[io.BytesIO(body), io.BytesIO(body)]) as post, \
                     contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = minimax_worker.main()
                self.assertEqual(code, 12)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(expected, err.getvalue())
                self.assertIn("已自动重试一次", err.getvalue())
                self.assertNotIn(secret, err.getvalue())
                first, second = (json.loads(c.args[0].data) for c in post.call_args_list)
                self.assertEqual((first["max_completion_tokens"], second["max_completion_tokens"]), (8192, 16384))
                self.assertEqual(second["messages"][0]["role"], "system")

    def test_minimax_retry_recovers_final_text(self):
        secret = "TEST_ONLY_MINIMAX_SECRET_123456789"
        with tempfile.TemporaryDirectory() as tmp:
            key_file, prompt_file = Path(tmp) / "minimax.env", Path(tmp) / "prompt.txt"
            key_file.write_text("MINIMAX_API_KEY=" + secret + "\nMINIMAX_MODE=payg\n"); key_file.chmod(0o600); prompt_file.write_text("hello")
            empty = json.dumps({"base_resp": {"status_code": 0}, "choices": [{"finish_reason": "stop", "message": {"content": "", "reasoning_content": "thinking"}}]}).encode()
            good = json.dumps({"base_resp": {"status_code": 0}, "choices": [{"finish_reason": "stop", "message": {"content": "最终答案"}}]}).encode()
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file)]), \
                 mock.patch.object(minimax_worker.urllib.request, "urlopen", side_effect=[io.BytesIO(empty), io.BytesIO(good)]), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = minimax_worker.main()
            self.assertEqual((code, out.getvalue().strip()), (0, "最终答案"))

    def test_minimax_key_is_not_inherited_by_other_agents(self):
        secret = "TEST_ONLY_MINIMAX_SECRET_123456789"
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "env_check.py"
            script.write_text("import os; print('LEAK' if 'MINIMAX_API_KEY' in os.environ else 'CLEAN')")
            with mock.patch.dict(os.environ, {"MINIMAX_API_KEY": secret}):
                for name in ("codex", "claude", "gemini"):
                    adapter = Adapter(name, [sys.executable, str(script)])
                    result = adapter.run("TEST", Path(tmp) / name)
                    self.assertEqual((result.status, result.output.strip()), ("done", "CLEAN"))
                    self.assertNotIn(secret, result.output + result.stderr_tail)

    def test_minimax_failed_request_never_exposes_key(self):
        secret = "TEST_ONLY_MINIMAX_SECRET_123456789"
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "minimax.env"
            key_file.write_text("MINIMAX_API_KEY=" + secret + "\nMINIMAX_MODE=payg\n")
            key_file.chmod(0o600)
            prompt_file = Path(tmp) / "prompt.txt"
            prompt_file.write_text("hello")
            error = urllib.error.HTTPError(minimax_worker.URL, 401, secret, {}, None)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file)]), \
                 mock.patch.object(minimax_worker.urllib.request, "urlopen", side_effect=error), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = minimax_worker.main()
            error.close()
            self.assertEqual(code, 10)
            self.assertNotIn(secret, out.getvalue() + err.getvalue())
            self.assertNotIn(secret[:12], out.getvalue() + err.getvalue())
            self.assertIn("minimax.env", err.getvalue())

    def test_minimax_provider_response_redacts_key(self):
        secret = "TEST_ONLY_MINIMAX_SECRET_123456789"
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "minimax.env"
            key_file.write_text("MINIMAX_API_KEY=" + secret + "\nMINIMAX_MODE=payg\n")
            key_file.chmod(0o600)
            prompt_file = Path(tmp) / "prompt.txt"
            prompt_file.write_text("hello")
            response = io.BytesIO(json.dumps({"base_resp": {"status_code": 0},
                "choices": [{"message": {"content": "reply " + secret}}]}).encode())
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file)]), \
                 mock.patch.object(minimax_worker.urllib.request, "urlopen", return_value=response), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = minimax_worker.main()
            self.assertEqual(code, 0)
            self.assertNotIn(secret, out.getvalue() + err.getvalue())
            self.assertNotIn(secret[:8], out.getvalue() + err.getvalue())

    def _plan_files(self, tmp, extra=""):
        secret = "TEST_ONLY_MINIMAX_SECRET_123456789"
        key_file, prompt_file = Path(tmp) / "minimax.env", Path(tmp) / "prompt.txt"
        key_file.write_text("MINIMAX_API_KEY=" + secret + "\n" + extra); key_file.chmod(0o600)
        prompt_file.write_text("hello")
        return secret, key_file, prompt_file

    def _run_worker(self, key_file, prompt_file, **patch):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file)]), \
             mock.patch.object(minimax_worker.urllib.request, "urlopen", **patch) as post, \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = minimax_worker.main()
        return code, out.getvalue(), err.getvalue(), post

    def test_minimax_plan_mode_uses_anthropic_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret, key_file, prompt_file = self._plan_files(tmp)
            body = json.dumps({"type": "message", "stop_reason": "end_turn", "content": [
                {"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "订阅回复 " + secret}]}).encode()
            code, out, err, post = self._run_worker(key_file, prompt_file, return_value=io.BytesIO(body))
            self.assertEqual(code, 0)
            self.assertIn("订阅回复", out)
            self.assertNotIn(secret[:8], out + err)
            req = post.call_args.args[0]
            self.assertTrue(req.full_url.endswith("/anthropic/v1/messages"))
            sent = json.loads(req.data)
            self.assertEqual((sent["model"], sent["max_tokens"]), ("MiniMax-M3", 8192))

    def test_minimax_plan_mode_retries_reasoning_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret, key_file, prompt_file = self._plan_files(tmp)
            empty = json.dumps({"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": "x"}]}).encode()
            good = json.dumps({"stop_reason": "end_turn", "content": [{"type": "text", "text": "最终答案"}]}).encode()
            code, out, err, post = self._run_worker(key_file, prompt_file, side_effect=[io.BytesIO(empty), io.BytesIO(good)])
            self.assertEqual((code, out.strip()), (0, "最终答案"))
            second = json.loads(post.call_args_list[1].args[0].data)
            self.assertEqual((second["max_tokens"], second["system"]), (16384, minimax_worker.RETRY_HINT))

    def test_minimax_plan_mode_falls_back_on_rejected_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret, key_file, prompt_file = self._plan_files(tmp)
            bad = urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(b'{"error":{"message":"unknown model"}}'))
            good = json.dumps({"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}).encode()
            code, out, err, post = self._run_worker(key_file, prompt_file, side_effect=[bad, io.BytesIO(good)])
            bad.close()
            self.assertEqual((code, out.strip()), (0, "ok"))
            self.assertEqual(json.loads(post.call_args_list[1].args[0].data)["model"], "MiniMax-M3.1-Flash")

    def test_minimax_plan_mode_1008_and_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret, key_file, prompt_file = self._plan_files(tmp, "MINIMAX_MODEL=MiniMax-M3\n")
            body = json.dumps({"base_resp": {"status_code": 1008}}).encode()
            code, out, err, _ = self._run_worker(key_file, prompt_file, return_value=io.BytesIO(body))
            self.assertEqual(code, 12); self.assertIn("1008", err)
            denied = urllib.error.HTTPError("u", 401, secret, {}, None)
            code, out, err, _ = self._run_worker(key_file, prompt_file, side_effect=denied)
            denied.close()
            self.assertEqual(code, 10); self.assertNotIn(secret[:12], out + err)

    def test_minimax_plan_mode_sends_image_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret, key_file, prompt_file = self._plan_files(tmp)
            att = Path(tmp) / "attachments"; att.mkdir()
            img = att / ("a" * 32 + ".jpg"); img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9")
            body = json.dumps({"stop_reason": "end_turn", "content": [{"type": "text", "text": "看到图了"}]}).encode()
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file), str(img)]), \
                 mock.patch.object(minimax_worker.urllib.request, "urlopen", return_value=io.BytesIO(body)) as post, \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = minimax_worker.main()
            self.assertEqual((code, out.getvalue().strip()), (0, "看到图了"))
            content = json.loads(post.call_args.args[0].data)["messages"][0]["content"]
            self.assertEqual((content[0]["type"], content[0]["source"]["media_type"], content[-1]["text"]), ("image", "image/jpeg", "hello"))
            bad = Path(tmp) / "elsewhere.jpg"; bad.write_bytes(img.read_bytes())
            with mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file), str(bad)]), \
                 mock.patch.object(minimax_worker.urllib.request, "urlopen") as never, \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(minimax_worker.main(), 12)
            never.assert_not_called()

    def test_gemini_image_argv_exposes_only_attachment_dir(self):
        adapter = Adapter("gemini", ["/Users/demo/.local/bin/agy"])
        img = Path("/tmp/runs/t/attachments/" + "b" * 32 + ".png")
        args = adapter.argv("TEST", Path("/tmp/runs/t"), [img])
        self.assertEqual(args[args.index("--add-dir") + 1], str(img.parent))
        self.assertIn(str(img), args[args.index("--print") + 1])
        self.assertNotIn("--add-dir", adapter.argv("TEST", Path("/tmp/runs/t")))
        mm = MiniMaxAdapter(Path("/tmp/k.env"))
        self.assertEqual(mm.argv("TEST", Path(tempfile.mkdtemp()), [img])[-1], str(img))

    def test_launchd_keepalive_loopback_and_logging(self):
        text = (ROOT / "launchd" / "agent-team-hub.plist.template").read_text()
        for k, v in {"__LABEL__": "com.agent-team-hub", "__ROOT__": "/x", "__PY__": "/x/.venv/bin/python",
                     "__PORT__": "8787", "__PATH__": "/usr/bin:/bin"}.items(): text = text.replace(k, v)
        data = plistlib.loads(text.encode())
        self.assertTrue(data["KeepAlive"])
        self.assertTrue(data["RunAtLoad"])
        self.assertEqual(data["ProgramArguments"][-3:], ["127.0.0.1", "--port", "8787"])
        code = (ROOT / "hub.py").read_text()
        self.assertIn("RotatingFileHandler", code)
        self.assertIn("maxBytes=2_000_000", code)

    def test_log_rotation_bounds_file_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hub.log"
            handler = RotatingFileHandler(path, maxBytes=1024, backupCount=3)
            try:
                for _ in range(50):
                    handler.emit(logging.LogRecord("hub", logging.INFO, __file__, 1, "x" * 100, (), None))
            finally:
                handler.close()
            files = list(Path(tmp).glob("hub.log*"))
            self.assertLessEqual(len(files), 4)
            self.assertTrue(all(p.stat().st_size <= 1024 for p in files))

    def test_login_and_trust_phrasing(self):
        for sample in ("请先登录", "Do you trust the files in this folder?", "Untrusted workspace"):
            self.assertIsNotNone(LOGIN_RE.search(sample), sample)

if __name__ == "__main__": unittest.main()
