import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import git_ops
import minimax_worker
from adapters import Adapter, Result, parse_cli_jsonl
from hub import Handler, Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class FakeSSEResponse:
    def __init__(self, lines: list[str]):
        self._buf = io.BytesIO("".join(lines).encode("utf-8"))
        self.headers = {"Content-Type": "text/event-stream; charset=utf-8"}

    def readline(self, limit=-1):
        return self._buf.readline(limit)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class V12FeaturesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.dev_root = self.root / "Vscode"
        self.dev_root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_claude_and_codex_jsonl_stream_parser_and_resume_argv(self):
        claude_lines = "\n".join([
            json.dumps({"type": "system", "subtype": "init", "session_id": "sess-abc-123"}),
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}}}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/repo/hub.py"}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}}),
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "正在写代码"}}}),
            json.dumps({"type": "result", "session_id": "sess-abc-123", "result": "修复已完成并通过测试",
                        "usage": {"input_tokens": 1200, "cache_read_input_tokens": 300, "output_tokens": 450}, "total_cost_usd": 0.0185}),
        ]).encode("utf-8") + b"\n"

        parsed = parse_cli_jsonl("claude", claude_lines)
        self.assertTrue(parsed["parsed"])
        self.assertEqual(parsed["session_id"], "sess-abc-123")
        self.assertEqual(parsed["text"], "修复已完成并通过测试")
        self.assertEqual(parsed["tools"], ["Read hub.py", "Bash pytest -q"])
        self.assertEqual(parsed["usage"], {"input_tokens": 1500, "output_tokens": 450, "cost_usd": 0.0185})

        codex_lines = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "thr-xyz-789"}),
            json.dumps({"type": "item.started", "item": {"id": "1", "type": "command_execution", "command": "python3 -m unittest"}}),
            json.dumps({"type": "item.completed", "item": {"id": "2", "type": "file_change", "changes": [{"path": "src/app.py"}]}}),
            json.dumps({"type": "item.completed", "item": {"id": "3", "type": "agent_message", "text": "Codex 已更新 app.py"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 800, "output_tokens": 220}}),
        ]).encode("utf-8") + b"\n"

        cp = parse_cli_jsonl("codex", codex_lines)
        self.assertTrue(cp["parsed"])
        self.assertEqual(cp["session_id"], "thr-xyz-789")
        self.assertEqual(cp["text"], "Codex 已更新 app.py")
        self.assertIn("Bash python3 -m unittest", cp["tools"])
        self.assertIn("Edit app.py", cp["tools"])
        self.assertEqual(cp["usage"], {"input_tokens": 800, "output_tokens": 220})

        # Verify _stream_cli_argv builds valid stream + resume args
        ca = Adapter("claude", ["/usr/local/bin/claude"])
        base = ca.argv("继续改", self.root, project_dir=self.dev_root)
        s_args, ok = ca._stream_cli_argv(base, self.dev_root, session_id="sess-abc-123")
        self.assertTrue(ok)
        self.assertNotIn("--no-session-persistence", s_args)
        self.assertIn("--resume", s_args)
        self.assertEqual(s_args[s_args.index("--resume") + 1], "sess-abc-123")
        self.assertIn("stream-json", s_args)

        xa = Adapter("codex", ["/opt/homebrew/bin/codex", "exec"])
        xbase = xa.argv("继续改", self.root, project_dir=self.dev_root)
        xs_args, xok = xa._stream_cli_argv(xbase, self.dev_root, session_id="thr-xyz-789")
        self.assertTrue(xok)
        self.assertEqual(xs_args[:3], ["/opt/homebrew/bin/codex", "exec", "resume"])
        self.assertIn("--json", xs_args)
        self.assertEqual(xs_args[-2:], ["thr-xyz-789", "继续改"])

    def test_expired_cli_session_automatically_falls_back_to_fresh(self):
        # Create a fake executable named 'claude' that fails when --resume is present and succeeds otherwise
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        fake_claude = bin_dir / "claude"
        fake_claude.write_text(
            f"#!{sys.executable}\nimport json, sys\n"
            "if '--resume' in sys.argv:\n"
            "    sys.stderr.write('Session expired\\n'); sys.exit(1)\n"
            "print(json.dumps({'type': 'result', 'session_id': 'fresh-sess-999', 'result': '回退新会话成功', "
            "'usage': {'input_tokens': 100, 'output_tokens': 50}}))\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o755)

        proj = self.dev_root / "p1"
        proj.mkdir()
        a = Adapter("claude", [str(fake_claude)], timeout=10)
        events = []
        res = a.run("修一下", self.root / "runs", project_dir=proj, stream_callback=lambda *x: events.append(x), session_id="dead-session")
        self.assertEqual(res.status, "done")
        self.assertEqual(res.output, "回退新会话成功")
        self.assertEqual(res.session_id, "fresh-sess-999")
        self.assertEqual(res.usage, {"input_tokens": 100, "output_tokens": 50})

    def test_minimax_sse_streaming_and_redaction(self):
        secret = "TEST_ONLY_MINIMAX_STREAM_KEY_999999"
        key_file = self.root / "minimax.env"
        key_file.write_text(f"MINIMAX_API_KEY={secret}\nMINIMAX_MODEL=MiniMax-M3\n", encoding="utf-8")
        key_file.chmod(0o600)
        prompt_file = self.root / "prompt.txt"
        prompt_file.write_text("你好", encoding="utf-8")
        stream_file = self.root / "mm.stream.json"

        sse_lines = [
            'data: {"type":"message_start","message":{"usage":{"input_tokens":320}}}\n\n',
            'data: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"思考中"}}\n\n',
            'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"MiniMax 流式正文 "}}\n\n',
            f'data: {{"type":"content_block_delta","delta":{{"type":"text_delta","text":"密钥 {secret}"}}}}\n\n',
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":88}}\n\n',
            'data: [DONE]\n\n',
        ]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HUB_STREAM_FILE": str(stream_file)}), \
             mock.patch.object(sys, "argv", ["minimax_worker.py", str(key_file), str(prompt_file)]), \
             mock.patch.object(minimax_worker.urllib.request, "urlopen", return_value=FakeSSEResponse(sse_lines)), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = minimax_worker.main()
        self.assertEqual(code, 0)
        self.assertIn("MiniMax 流式正文 密钥 [redacted]", out.getvalue())
        self.assertNotIn(secret[:8], out.getvalue())
        sf_data = json.loads(stream_file.read_text(encoding="utf-8"))
        self.assertEqual(sf_data["usage"], {"input_tokens": 320, "output_tokens": 88})
        self.assertNotIn(secret[:8], sf_data["text"])

    def test_leader_parallel_dag_subtasks(self):
        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=10) for n in ("claude", "codex", "minimax")}
        hub = Hub(self.root / "hub_dag", ads, start_scheduler=False)
        for n in ads:
            hub.db.execute("UPDATE agents SET status='available' WHERE name=?", (n,))
        try:
            plan_json = '```json\n{"subtasks":[' \
                        '{"title":"后端接口设计","agent":"codex","instructions":"写接口","acceptance":"有接口","depends_on":[]},' \
                        '{"title":"产品文案撰写","agent":"minimax","instructions":"写文案","acceptance":"有文案","depends_on":[]},' \
                        '{"title":"总结合并审校","agent":"claude","instructions":"汇总前两步","acceptance":"完整","depends_on":[1,2]}' \
                        ']}\n```'

            def claude_run(prompt, workdir, **kw):
                if "拆分计划" in prompt:
                    return Result("done", plan_json, "", 0.1, usage={"input_tokens": 200, "output_tokens": 100})
                if "现在验收子任务" in prompt:
                    return Result("done", "验收：通过\n已核对产出完整。", "", 0.1, usage={"input_tokens": 150, "output_tokens": 40})
                if "写最终验收报告" in prompt:
                    return Result("done", "## 交付物\n全部完成", "", 0.1, usage={"input_tokens": 300, "output_tokens": 120})
                return Result("done", "汇总交付内容", "", 0.1, tools=["Read spec.md"])

            ads["claude"].run = claude_run
            ads["codex"].run = lambda p, w, **kw: Result("done", "Codex 接口定义完成", "", 0.2, usage={"input_tokens": 400, "output_tokens": 200})
            ads["minimax"].run = lambda p, w, **kw: Result("done", "MiniMax 产品文案完成", "", 0.2, usage={"input_tokens": 250, "output_tokens": 180})

            tid = hub.create_task("并行测试", "同时做接口和文案再汇总", ["codex", "minimax"], "leader", leader="claude")
            # Step 0: Leader outputs DAG plan
            plan_mid = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()[0]
            hub._execute(plan_mid)

            # Immediately BOTH subtask 0 (codex) AND subtask 1 (minimax) must be queued in parallel, while subtask 2 (claude) waits!
            queued_works = hub.db.execute(
                "SELECT to_agent, sub_index FROM messages WHERE task_id=? AND kind='work' AND status='queued' ORDER BY sub_index",
                (tid,),
            ).fetchall()
            self.assertEqual([(r["to_agent"], r["sub_index"]) for r in queued_works], [("codex", 0), ("minimax", 1)])

            # Run all remaining steps until done
            for _ in range(12):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid,)).fetchone()
                if not nxt:
                    break
                hub._execute(nxt[0])

            snap = hub.snapshot(tid)
            self.assertEqual(snap["tasks"][0]["status"], "done")
            plan_after = json.loads(snap["tasks"][0]["plan"])["subtasks"]
            self.assertTrue(all(s["status"] == "passed" for s in plan_after))

            # Verify agent telemetry stats & Markdown export
            claude_stat = next(a["stats"] for a in snap["agents"] if a["name"] == "claude")
            self.assertGreaterEqual(claude_stat["calls"], 5)
            self.assertEqual(claude_stat["pass_rate"], 100)
            self.assertGreater(claude_stat["tokens"], 0)

            Handler.hub = hub
            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            import threading
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/api/tasks/{tid}/export", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    md = resp.read().decode("utf-8")
                self.assertIn("# 并行测试", md)
                self.assertIn("工具轨迹", md)
                self.assertIn("Token 用量", md)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            hub.close()

    def test_github_issue_and_pr_import_parsing_and_formatting(self):
        proj = self.dev_root / "orca"
        proj.mkdir()
        git_ops.run_git(proj, "init", "-q")
        git_ops.run_git(proj, "remote", "add", "origin", "https://github.com/stablyai/orca.git")

        self.assertEqual(git_ops.parse_github_ref("https://github.com/stablyai/orca/issues/42"), ("stablyai", "orca", "issue", 42))
        self.assertEqual(git_ops.parse_github_ref("https://github.com/pingdotgg/t3code/pull/99"), ("pingdotgg", "t3code", "pr", 99))
        self.assertEqual(git_ops.parse_github_ref("stablyai/orca#15"), ("stablyai", "orca", "auto", 15))
        self.assertEqual(git_ops.parse_github_ref("#7", str(proj)), ("stablyai", "orca", "auto", 7))

        fake_issue = json.dumps({
            "number": 42,
            "title": "Fix race condition on reconnect",
            "body": "Steps to reproduce:\n1. Sleep laptop\n2. Wake up",
            "url": "https://github.com/stablyai/orca/issues/42",
            "state": "OPEN",
            "labels": [{"name": "bug"}],
            "comments": [{"author": {"login": "alice"}, "body": "Happens on macOS 15"}],
        })
        fake_cp = subprocess.CompletedProcess(args=["gh"], returncode=0, stdout=fake_issue, stderr="")
        with mock.patch("git_ops.shutil.which", return_value="/usr/local/bin/gh"), \
             mock.patch("git_ops.subprocess.run", return_value=fake_cp):
            res = git_ops.import_github_ref("stablyai/orca#42", self.dev_root)
        self.assertEqual(res["kind"], "issue")
        self.assertEqual(res["title"], "[orca #42] Fix race condition on reconnect")
        self.assertIn("@alice：Happens on macOS 15", res["goal"])
        self.assertEqual(res["suggested_project_dir"], str(proj))


if __name__ == "__main__":
    unittest.main()
