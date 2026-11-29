import json
import os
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
import extras
from adapters import Adapter, Result
from hub import Handler, Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class V13FeaturesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.cfg = self.root / "cfg"
        self.dev_root = self.root / "Vscode"
        self.dev_root.mkdir()
        self.env = mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(self.cfg)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_mid_run_steer_interrupts_live_process_and_redirects(self):
        slow_agent = self.root / "slow_steer_agent.py"
        slow_agent.write_text(
            "import pathlib, sys, time\n"
            "prompt = sys.argv[-1]\n"
            "if '【中途纠偏指令' in prompt:\n"
            "    print('已按纠偏指令完成：改用标准库 sqlite3')\n"
            "    sys.exit(0)\n"
            "pathlib.Path('dirty_unwanted.txt').write_text('partial bad edit', encoding='utf-8')\n"
            "sys.stdout.write('正在安装重型依赖...\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(20)\n",
            encoding="utf-8",
        )
        proj = self.dev_root / "steer-app"
        proj.mkdir()
        (proj / "main.py").write_text("print('init')\n", encoding="utf-8")

        ads = {"codex": Adapter("codex", [sys.executable, str(slow_agent)], timeout=30)}
        hub = Hub(self.root / "hub_steer", ads, start_scheduler=True)
        hub.dev_root = self.dev_root
        hub.db.execute("UPDATE agents SET status='available' WHERE name='codex'")
        try:
            tid = hub.create_task("开发存储层", "实现持久化模块", ["codex"], "pipeline", project_dir=str(proj), use_worktree=False)
            orig_mid = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                row = hub.db.execute("SELECT id, status, pid FROM messages WHERE task_id=?", (tid,)).fetchone()
                if row and row["status"] == "running" and row["pid"] and (proj / "dirty_unwanted.txt").exists():
                    orig_mid = row["id"]
                    break
                time.sleep(0.05)
            self.assertIsNotNone(orig_mid, "Agent should be actively running with dirty file created")

            res = hub.steer_message(orig_mid, "不要引入 ORM，直接用 Python 标准库 sqlite3", reset_files=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["did_reset"])
            self.assertFalse((proj / "dirty_unwanted.txt").exists(), "Uncommitted dirty file should be rolled back")

            # Wait for replacement message to finish
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                t_row = hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
                if t_row and t_row["status"] in ("done", "failed"):
                    break
                time.sleep(0.05)

            t_row = hub.db.execute("SELECT status, notes FROM tasks WHERE id=?", (tid,)).fetchone()
            self.assertEqual(t_row["status"], "done")
            self.assertIn("标准库 sqlite3", t_row["notes"])
            old_m = hub.db.execute("SELECT status FROM messages WHERE id=?", (orig_mid,)).fetchone()
            self.assertEqual(old_m["status"], "cancelled")
            new_m = hub.db.execute("SELECT status, output FROM messages WHERE id=?", (res["new_mid"],)).fetchone()
            self.assertEqual(new_m["status"], "done")
            self.assertIn("已按纠偏指令完成：改用标准库 sqlite3", new_m["output"])
        finally:
            hub.close()

    def test_group_chat_direct_mention_and_consensus_pin_in_brief(self):
        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=10) for n in ("claude", "codex", "gemini")}
        hub = Hub(self.root / "hub_chat", ads, start_scheduler=False)
        for n in ads:
            hub.db.execute("UPDATE agents SET status='available' WHERE name=?", (n,))
        seen_brief_prompts: list[str] = []
        try:
            ads["claude"].run = lambda p, w, **kw: (
                seen_brief_prompts.append(p) or Result("done", "# 缓存改造任务\n## 目标\n落地本地 LRU 缓存", "", 0.1)
                if "你是任务书撰写员" in p
                else Result("done", "Claude 第一轮观点", "", 0.1)
            )
            ads["codex"].run = lambda p, w, **kw: Result(
                "done",
                "Codex 单独追问结论：采用双层 TTL + 主动失效" if "单独 @点名追问" in p else "Codex 第一轮观点",
                "",
                0.1,
            )
            ads["gemini"].run = lambda p, w, **kw: Result("done", "Antigravity 回答完成", "", 0.1)

            tid = hub.create_task("讨论缓存架构", "怎么设计缓存最稳？", ["claude", "codex", "gemini"], "discuss", rounds=1)
            for _ in range(3):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid,)).fetchone()
                self.assertIsNotNone(nxt)
                hub._execute(nxt[0])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "waiting_user")

            # Mid-sentence Chinese @mention (even without trailing space!) ONLY queues codex, then returns to waiting_user!
            hub.discuss_reply(tid, "前面大家的分析我同意，@codex请单独细化一下缓存失效策略")
            queued = hub.db.execute("SELECT id, to_agent, kind FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchall()
            self.assertEqual(len(queued), 1)
            self.assertEqual((queued[0]["to_agent"], queued[0]["kind"]), ("codex", "direct"))
            codex_mid = queued[0]["id"]
            hub._execute(codex_mid)

            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "waiting_user")
            self.assertEqual(hub.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()[0], 0)

            # Multi-@mention in one reply (@claude and @Antigravity) queues both in order while skipping codex; email addresses are ignored!
            hub.discuss_reply(tid, "如有问题联系 ops@codex.com；另外 @Antigravity 和 @claude 你们俩再补充一句监控指标")
            q_multi = hub.db.execute("SELECT id, to_agent, kind FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid", (tid,)).fetchall()
            self.assertEqual([(r["to_agent"], r["kind"]) for r in q_multi], [("gemini", "direct"), ("claude", "direct")])
            for r in q_multi:
                hub._execute(r["id"])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "waiting_user")

            # Pin codex's direct conclusion and verify task_brief receives it as top-priority consensus
            pin_res = hub.toggle_pin(codex_mid)
            self.assertTrue(pin_res["pinned"])
            brief = hub.task_brief(tid)
            self.assertEqual(brief["title"], "缓存改造任务")
            self.assertTrue(seen_brief_prompts)
            self.assertIn("重点标定的共识结论", seen_brief_prompts[-1])
            self.assertIn("双层 TTL + 主动失效", seen_brief_prompts[-1])
        finally:
            hub.close()

    def test_personas_project_memory_schedules_and_deliverable_preview_http(self):
        ads = {"claude": Adapter("claude", [sys.executable, FAKE], timeout=10),
               "codex": Adapter("codex", [sys.executable, FAKE], timeout=10)}
        hub = Hub(self.root / "hub_http", ads, start_scheduler=False)
        hub.dev_root = self.dev_root
        for n in ads:
            hub.db.execute("UPDATE agents SET status='available' WHERE name=?", (n,))
        captured_prompts: list[str] = []
        ads["claude"].run = lambda p, w, **kw: (captured_prompts.append(p) or Result("done", "执行完毕", "", 0.1))

        class LocalHandler(Handler):
            pass

        LocalHandler.hub = hub
        LocalHandler.remote_token = None
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def req(path: str, body: dict | None = None):
            url = f"http://127.0.0.1:{port}{path}"
            if body is None:
                r = urllib.request.Request(url, headers={"Host": f"127.0.0.1:{port}"})
            else:
                r = urllib.request.Request(
                    url,
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
                    method="POST",
                )
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")
                exc.close()
                raise RuntimeError(f"HTTP {exc.code} on {path}: {detail}") from None

        try:
            proj = self.dev_root / "demo-deliverables"
            proj.mkdir()
            (proj / "README.md").write_text("# 初始说明\n", encoding="utf-8")

            # 1. Save Persona + Project Memory via HTTP
            st = req("/api/settings", {"personas": {"claude": "严苛的首席安全架构师"}})
            self.assertEqual(st["personas"]["claude"], "严苛的首席安全架构师")
            self.assertGreaterEqual(len(st["persona_presets"]), 4)

            mem_res = req("/api/memory", {"project_dir": str(proj), "content": "禁止使用 eval()；所有 SQL 必须参数化。"})
            self.assertTrue(mem_res["ok"])
            self.assertEqual(req(f"/api/memory?project_dir={urllib.parse.quote(str(proj))}")["content"], "禁止使用 eval()；所有 SQL 必须参数化。")
            self.assertEqual([p.name for p in proj.iterdir()], ["README.md"], "Project memory must not pollute project folder")

            # 2. Run a dev task and verify both Persona & Project Memory are injected into prompt
            tid = req("/api/tasks", {
                "title": "生成交付物",
                "goal": "产出报告和原型",
                "agents": ["claude"],
                "mode": "pipeline",
                "project_dir": str(proj),
            })["id"]
            # Simulate AI creating deliverables in workspace before finishing
            (proj / "报告.md").write_text("# 审计报告\n\n- 风险 0", encoding="utf-8")
            (proj / "数据.csv").write_text("模块,耗时ms\nauth,12\ndb,8\n", encoding="utf-8")
            (proj / "原型.html").write_text("<!doctype html><html><body><h1>Demo</h1></body></html>", encoding="utf-8")
            (proj / "图.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 24)

            mid = hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()[0]
            hub._execute(mid)
            self.assertTrue(captured_prompts)
            self.assertIn("【你的专属岗位角色设定】严苛的首席安全架构师", captured_prompts[-1])
            self.assertIn("禁止使用 eval()；所有 SQL 必须参数化。", captured_prompts[-1])

            # 3. Deliverable Explorer & Preview endpoints + traversal protection
            flist = req(f"/api/tasks/{tid}/files")
            self.assertTrue(flist["enabled"])
            by_path = {f["path"]: f for f in flist["files"]}
            self.assertTrue(by_path["报告.md"]["changed"])
            self.assertEqual(by_path["数据.csv"]["kind"], "csv")
            self.assertEqual(by_path["原型.html"]["kind"], "html")
            self.assertEqual(by_path["图.png"]["kind"], "image")
            # Changed files sort ahead of unchanged README.md
            paths_order = [f["path"] for f in flist["files"]]
            self.assertLess(paths_order.index("报告.md"), paths_order.index("README.md"))

            csv_prev = req(f"/api/tasks/{tid}/file?path={urllib.parse.quote('数据.csv')}")
            self.assertEqual(csv_prev["rows"], [["模块", "耗时ms"], ["auth", "12"], ["db", "8"]])
            html_prev = req(f"/api/tasks/{tid}/file?path={urllib.parse.quote('原型.html')}")
            self.assertIn("<h1>Demo</h1>", html_prev["content"])

            with self.assertRaises(RuntimeError) as ctx:
                req(f"/api/tasks/{tid}/file?path={urllib.parse.quote('../../hub.py')}")
            self.assertIn("HTTP 400", str(ctx.exception))

            # 4. Scheduled Automations CRUD + due execution
            self.assertGreater(extras.compute_next_run("daily:09:30", 1700000000.0), 1700000000.0)
            self.assertGreater(extras.compute_next_run("weekly:1,3,5:10:00", 1700000000.0), 1700000000.0)
            self.assertEqual(extras.compute_next_run("interval:30", 1000.0), 1000.0 + 1800.0)
            with self.assertRaises(ValueError):
                extras.validate_schedule_spec("interval:2")

            sched = req("/api/schedules", {
                "title": "每日代码安全巡检",
                "goal": "扫描新增隐患",
                "mode": "pipeline",
                "agents": ["claude"],
                "project_dir": str(proj),
                "spec": "daily:08:30",
            })
            sid = sched["id"]
            self.assertEqual(sched["spec_label"], "每天 08:30")

            # Force schedule due and verify _check_schedules spawns a task and advances next_run_at
            past_ts = time.time() - 5
            hub.db.execute("UPDATE schedules SET next_run_at=? WHERE id=?", (past_ts, sid))
            hub._check_schedules()
            s_after = hub.db.execute("SELECT next_run_at, last_task_id FROM schedules WHERE id=?", (sid,)).fetchone()
            self.assertGreater(s_after["next_run_at"], time.time())
            self.assertTrue(s_after["last_task_id"])
            spawned = hub.db.execute("SELECT initiator, title FROM tasks WHERE id=?", (s_after["last_task_id"],)).fetchone()
            self.assertEqual(spawned["initiator"], "定时自动")
            self.assertIn("每日代码安全巡检", spawned["title"])

            tog = req(f"/api/schedules/{sid}/toggle", {})
            self.assertFalse(tog["enabled"])
            req(f"/api/schedules/{sid}/delete", {})
            self.assertEqual(len(req("/api/schedules")["schedules"]), 0)

            # 5. Full-text search across message outputs, Memory Distillation, and Task/Chat Archiving
            ads["claude"].run = lambda p, w, **kw: Result("done", "- 规范：所有数据库查询必须使用参数化占位符\n- 禁止 eval()", "", 0.05)
            dist = req(f"/api/tasks/{tid}/distill_memory", {})
            self.assertTrue(dist["ok"])
            self.assertIn("参数化占位符", dist["content"])

            srch = req(f"/api/search?q={urllib.parse.quote('执行完毕')}")
            self.assertIn(tid, srch["matches"])

            arch = req(f"/api/tasks/{tid}/archive", {})
            self.assertTrue(arch["archived"])
            t_snap = next(x for x in req("/api/state")["tasks"] if x["id"] == tid)
            self.assertEqual(t_snap["archived"], 1)
            unarch = req(f"/api/tasks/{tid}/archive", {})
            self.assertFalse(unarch["archived"])

            # Running task cannot be archived prematurely
            tid_run = req("/api/tasks", {"title": "进行中任务", "goal": "测试归档拦截", "agents": ["codex"], "mode": "pipeline"})["id"]
            with self.assertRaises(RuntimeError) as r_err:
                req(f"/api/tasks/{tid_run}/archive", {})
            self.assertIn("HTTP 400", str(r_err.exception))
        finally:
            server.shutdown()
            server.server_close()
            hub.close()

    def test_verify_gate_auto_self_heal_before_finishing(self):
        proj = self.dev_root / "autofix_app"
        proj.mkdir()
        (proj / "math_util.py").write_text("def mul(a, b):\n    return 0\n", encoding="utf-8")

        ads = {"codex": Adapter("codex", [sys.executable, FAKE], timeout=20)}
        attempts = [0]

        def codex_run(prompt, workdir, **kw):
            attempts[0] += 1
            pdir = kw["project_dir"]
            if attempts[0] == 1:
                # 1st attempt: buggy implementation -> verify_cmd fails
                (pdir / "math_util.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
                return Result("done", "已完成初版 mul", "", 0.05)
            # 2nd attempt (triggered automatically by 自动门禁!): sees traceback and fixes bug
            self.assertIn("【自动门禁未通过 · 第 1/2 次自动自愈修复】", prompt)
            self.assertIn("AssertionError", prompt)
            (pdir / "math_util.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
            return Result("done", "已根据门禁报错修复为乘法", "", 0.05)

        ads["codex"].run = codex_run
        hub = Hub(self.root / "hub_autofix", ads, start_scheduler=False)
        hub.dev_root = self.dev_root
        hub.db.execute("UPDATE agents SET status='available' WHERE name='codex'")
        try:
            vcmd = f"{sys.executable} -c \"import math_util; assert math_util.mul(3, 4) == 12\""
            tid = hub.create_task("实现乘法", "让 mul 返回乘积", ["codex"], "pipeline", project_dir=str(proj), verify_cmd=vcmd)
            m1 = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()[0]
            hub._execute(m1)

            # Task must still be queued with an automatic self-heal step from '自动门禁'!
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "queued")
            m2_row = hub.db.execute("SELECT id, from_agent FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()
            self.assertIsNotNone(m2_row)
            self.assertEqual(m2_row["from_agent"], "自动门禁")

            hub._execute(m2_row["id"])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "done")
            self.assertEqual(attempts[0], 2)
        finally:
            hub.close()

    def test_configurable_agent_count_limits_for_discuss_and_tasks(self):
        names = [f"ai_{i}" for i in range(1, 11)]
        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=5) for n in names}
        for a in ads.values():
            a.run = lambda p, w, **kw: Result("done", "OK", "", 0.01)
        hub = Hub(self.root / "hub_limits", ads, start_scheduler=False)
        for n in names:
            hub.db.execute("UPDATE agents SET status='available' WHERE name=?", (n,))
        try:
            # Default discuss limit is 6 -> 7 agents rejected until user raises limit in settings
            with self.assertRaises(ValueError):
                hub.create_task("七人会", "讨论", names[:7], "discuss", rounds=1)

            view = hub.update_settings({"max_discuss_agents": 10, "max_task_agents": 12, "max_rework": 5})
            self.assertEqual((view["max_discuss_agents"], view["max_task_agents"], view["max_rework"]), (10, 12, 5))
            self.assertEqual(hub.snapshot()["limits"], {"max_discuss_agents": 10, "max_task_agents": 12, "max_rework": 5})

            # Now 7-agent group chat and 10-agent pipeline both succeed and run all 10 steps cleanly!
            chat_id = hub.create_task("七人圆桌", "讨论架构", names[:7], "discuss", rounds=1)
            self.assertIsNotNone(chat_id)

            pipe_id = hub.create_task("十人流水线", "依次处理", names[:10], "pipeline")
            for _ in range(10):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (pipe_id,)).fetchone()
                self.assertIsNotNone(nxt)
                hub._execute(nxt[0])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (pipe_id,)).fetchone()[0], "done")
        finally:
            hub.close()

    def test_leader_reject_rework_never_loops_back_to_leader_and_supports_reassign(self):
        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=5) for n in ("codex", "minimax", "claude")}
        hub = Hub(self.root / "hub_rework_fix", ads, start_scheduler=False)
        for n in ads:
            hub.db.execute("UPDATE agents SET status='available' WHERE name=?", (n,))
        try:
            plan_json = '```json\n{"subtasks":[{"title":"编写40题样稿","agent":"minimax","instructions":"写40题","acceptance":"每维10题"}]}\n```'
            # Leader outputs markdown divider + blank lines before '## 验收结果：打回' on line 8 -> must STILL auto-dispatch worker!
            reject_with_preamble = "---\n\n### 核查摘要\n已打开文件核查：\n- 题号齐全\n- 但维度分布不对\n\n## 验收结果：打回\n请改为每维 10 题。"
            steps = [
                plan_json,
                "v1 初稿", reject_with_preamble,
                "v2 二稿", "验收：打回\n还是 8/9/11/12",
                "v3 三稿", "验收：打回\n仍未改题表",
                "Claude 接手改好的 v4 终稿", "验收：通过\n四维各10题核对无误", "## 报告\n全部完成",
            ]
            idx = [0]
            seen_workers = []

            def scripted(agent_name):
                def _run(prompt, workdir, **kw):
                    seen_workers.append((agent_name, prompt))
                    out = steps[idx[0]]
                    idx[0] += 1
                    return Result("done", out, "", 0.01)
                return _run

            for n in ads:
                ads[n].run = scripted(n)

            tid = hub.create_task("测试样稿", "做样稿", ["minimax", "claude"], "leader", leader="codex")
            # Drain 7 steps: plan -> work1 -> review1(打回 with 7-line preamble: auto-reworks!) -> work2 -> review2(打回: auto-reworks!) -> work3 -> review3(打回: hits cap=2)
            for _ in range(7):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()
                self.assertIsNotNone(nxt)
                hub._execute(nxt[0])

            t = hub.db.execute("SELECT status, pending_kind FROM tasks WHERE id=?", (tid,)).fetchone()
            self.assertEqual((t["status"], t["pending_kind"]), ("waiting_user", "review"))

            # Empty-content 'redo' on a 打回 escalation MUST dispatch Worker (minimax), NOT Leader (codex)!
            hub.step_action(tid, "redo", "")
            q_work = hub.db.execute("SELECT to_agent, kind, prompt FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()
            self.assertEqual((q_work["to_agent"], q_work["kind"]), ("minimax", "work"))
            self.assertIn("仍未改题表", q_work["prompt"])

            # Cancel that queued step and test 1-click 'reassign' to claude on a 打回 escalation!
            hub.db.execute("DELETE FROM messages WHERE task_id=? AND status='queued'", (tid,))
            last_rev = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND kind='review' ORDER BY rowid DESC LIMIT 1", (tid,)).fetchone()[0]
            hub.db.execute("UPDATE tasks SET status='waiting_user', pending_mid=?, pending_kind='review' WHERE id=?", (last_rev, tid))

            hub.step_action(tid, "reassign", "claude")
            q_claude = hub.db.execute("SELECT to_agent, kind, prompt FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()
            self.assertEqual((q_claude["to_agent"], q_claude["kind"]), ("claude", "work"))
            self.assertIn("仍未改题表", q_claude["prompt"])

            # Drain remaining steps (claude work -> codex review 通过 -> codex report)
            for _ in range(3):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()
                self.assertIsNotNone(nxt)
                hub._execute(nxt[0])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "done")

            # Long deliverable (>16,000 chars) in task detail snapshot must NOT be truncated at 16,000 chars
            long_doc = "# 完整交付方案开头\n\n" + ("核心题目与解析内容行。\n" * 2200) + "\n## 结尾验收总结"
            self.assertGreater(len(long_doc), 24000)
            rep_id = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND kind='report'", (tid,)).fetchone()[0]
            hub.db.execute("UPDATE messages SET output=? WHERE id=?", (long_doc, rep_id))
            snap_msgs = hub.snapshot(tid)["messages"]
            rep_msg = [m for m in snap_msgs if m["id"] == rep_id][0]
            self.assertEqual(rep_msg["output"], long_doc)
            self.assertTrue(rep_msg["output"].startswith("# 完整交付方案开头"))
            self.assertTrue(rep_msg["output"].endswith("## 结尾验收总结"))
        finally:
            hub.close()


if __name__ == "__main__":
    unittest.main()
