import http.client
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

    def test_auto_complexity_triage_serial_parallel_dag_arena_and_failover(self):
        ads = {
            "claude": Adapter("claude", ["/bin/echo", "ok"]),
            "codex": Adapter("codex", ["/bin/echo", "ok"]),
            "minimax": Adapter("minimax", ["/bin/echo", "ok"]),
        }
        for ad in ads.values():
            ad.check = lambda: ("available", "ready")
        hub = Hub(self.root / "hub_auto", ads)
        hub.dev_root = self.dev_root
        hub.thread.join if False else None
        hub.stop_event.set()
        if hub.thread:
            hub.thread.join(timeout=2)
            hub.thread = None
        hub.stop_event.clear()
        try:
            # Case 1: Zero-config empty agents=[] -> Router failovers from claude to codex -> L1 single
            def fail_claude(prompt, workdir, **kw):
                return Result("failed", "", "rate limited", 0.01)

            codex_calls = []

            def run_codex_l1(prompt, workdir, **kw):
                codex_calls.append(prompt)
                if "首席调度架构师" in prompt:
                    return Result(
                        "done",
                        '问题简单明确，直接由 minimax 单步回答即可。\n```json\n{"level":"L1","strategy":"single","reason":"单一文案需求，单兵直出最快","leader":"codex","agents":["minimax"]}\n```',
                        "",
                        0.01,
                    )
                return Result("done", "codex fallback", "", 0.01)

            ads["claude"].run = fail_claude
            ads["codex"].run = run_codex_l1
            ads["minimax"].run = lambda p, w, **kw: Result("done", "L1 单兵最终交付正文", "", 0.01)

            tid1 = hub.create_task("写一句标语", "帮产品写一句简洁有力的 Slogan", [], "auto")
            # Step 1: claude triage fails -> auto-failover queues codex triage!
            m_t1 = hub.db.execute("SELECT id, to_agent, kind FROM messages WHERE task_id=? AND status='queued'", (tid1,)).fetchone()
            self.assertEqual((m_t1["to_agent"], m_t1["kind"]), ("claude", "triage"))
            hub._execute(m_t1["id"])
            m_t2 = hub.db.execute("SELECT id, to_agent, kind FROM messages WHERE task_id=? AND status='queued'", (tid1,)).fetchone()
            self.assertIsNotNone(m_t2, "Must automatically failover triage to next available agent (codex)")
            self.assertEqual((m_t2["to_agent"], m_t2["kind"]), ("codex", "triage"))
            hub._execute(m_t2["id"])

            # Verify morphed to pipeline with single agent ['minimax']
            t1 = hub.db.execute("SELECT mode, agents, auto_meta FROM tasks WHERE id=?", (tid1,)).fetchone()
            self.assertEqual(t1["mode"], "pipeline")
            self.assertEqual(json.loads(t1["agents"]), ["minimax"])
            am1 = json.loads(t1["auto_meta"])
            self.assertEqual((am1["level"], am1["strategy"], am1["routed"]), ("L1", "single", True))
            m_w1 = hub.db.execute("SELECT id, to_agent FROM messages WHERE task_id=? AND status='queued'", (tid1,)).fetchone()
            self.assertEqual(m_w1["to_agent"], "minimax")
            hub._execute(m_w1["id"])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid1,)).fetchone()[0], "done")

            # Case 2: L3 Parallel + Serial DAG in ONE pass (inline subtasks with depends_on: [] + [1, 2])
            def run_claude_dag(prompt, workdir, **kw):
                if "首席调度架构师" in prompt:
                    plan_json = {
                        "level": "L3",
                        "strategy": "dag",
                        "reason": "前两项无依赖可并行推进，第 3 项汇总集成",
                        "leader": "claude",
                        "agents": ["claude"],  # Intentionally omit codex/minimax here to verify subtask agent auto-merge!
                        "subtasks": [
                            {"title": "后端接口", "agent": "codex", "instructions": "实现 API", "acceptance": "有接口实现", "depends_on": []},
                            {"title": "宣传文案", "agent": "minimax", "instructions": "写发布说明", "acceptance": "有完整文案", "depends_on": []},
                            {"title": "联调总检", "agent": "codex", "instructions": "核对接口与文案一致", "acceptance": "核对完成", "depends_on": [1, 2]},
                        ],
                    }
                    return Result("done", "评估为 L3 串并联架构。\n```json\n" + json.dumps(plan_json, ensure_ascii=False) + "\n```", "", 0.01)
                if "现在验收子任务" in prompt:
                    return Result("done", "验收：通过\n已核对无误。", "", 0.01)
                return Result("done", "## 交付物\n全部通过。", "", 0.01)

            ads["claude"].run = run_claude_dag
            ads["codex"].run = lambda p, w, **kw: Result("done", "codex 已完成代码与联调交付", "", 0.01)
            ads["minimax"].run = lambda p, w, **kw: Result("done", "minimax 已完成发布说明文案", "", 0.01)

            tid3 = hub.create_task("全栈功能与文档", "同时做接口和文案，最后联调", [], "auto")
            m_tri3 = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid3,)).fetchone()[0]
            hub._execute(m_tri3)

            t3 = hub.db.execute("SELECT mode, agents, auto_meta FROM tasks WHERE id=?", (tid3,)).fetchone()
            self.assertEqual(t3["mode"], "leader")
            self.assertEqual(set(json.loads(t3["agents"])), {"claude", "codex", "minimax"})
            # Subtask 1 (codex) and Subtask 2 (minimax) must BOTH be queued in parallel right away, while Subtask 3 waits!
            parallel_q = hub.db.execute("SELECT to_agent, sub_index FROM messages WHERE task_id=? AND status='queued' ORDER BY sub_index", (tid3,)).fetchall()
            self.assertEqual([(r["to_agent"], r["sub_index"]) for r in parallel_q], [("codex", 0), ("minimax", 1)])

            # Drain rest of L3 DAG task to completion
            for _ in range(12):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid3,)).fetchone()
                if not nxt:
                    break
                hub._execute(nxt[0])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid3,)).fetchone()[0], "done")

            # Case 3: L4 Multi-Worktree Arena PK dynamically provisioned from mode="auto" + use_worktree=True
            proj4 = self.dev_root / "auto-arena-proj"
            proj4.mkdir()
            (proj4 / "app.py").write_text("VALUE = 0\n", encoding="utf-8")

            def run_claude_arena(prompt, workdir, **kw):
                if "首席调度架构师" in prompt:
                    return Result(
                        "done",
                        '属于高风险核心算法选型，启用双路隔离 PK。\n```json\n{"level":"L4","strategy":"arena","reason":"多方案独立沙盒并行验证选优","leader":"claude","agents":["claude","codex"]}\n```',
                        "",
                        0.01,
                    )
                if "你是本场【同题竞技场】的裁判" in prompt:
                    return Result("done", "推荐方案：codex\n\n| 选手 | 结论 |\n|---|---|\n| codex | 最优 |", "", 0.01)
                pdir = kw.get("project_dir")
                if pdir:
                    (Path(pdir) / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
                return Result("done", "claude 方案完成", "", 0.01)

            def run_codex_arena(prompt, workdir, **kw):
                pdir = kw.get("project_dir")
                if pdir:
                    (Path(pdir) / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
                return Result("done", "codex 方案完成", "", 0.01)

            ads["claude"].run = run_claude_arena
            ads["codex"].run = run_codex_arena

            tid4 = hub.create_task("算法比稿", "给出最优实现", ["claude", "codex"], "auto", project_dir=str(proj4), use_worktree=True)
            # Triage step must NOT touch proj4 and must dynamically create 2 isolated worktrees
            hub._execute(hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid4,)).fetchone()[0])
            t4 = hub.db.execute("SELECT mode, arena_meta, auto_meta FROM tasks WHERE id=?", (tid4,)).fetchone()
            self.assertEqual(t4["mode"], "arena")
            slots = json.loads(t4["arena_meta"])["slots"]
            self.assertTrue(Path(slots["claude"]["worktree_dir"]).is_dir())
            self.assertTrue(Path(slots["codex"]["worktree_dir"]).is_dir())
            self.assertNotEqual(slots["claude"]["worktree_dir"], slots["codex"]["worktree_dir"])

            # Run both arena contenders + judge, then adopt recommended winner (codex) and verify Squash merge into proj4!
            for _ in range(5):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid4,)).fetchone()
                if not nxt:
                    break
                hub._execute(nxt[0])
            self.assertEqual(hub.db.execute("SELECT status, pending_kind FROM tasks WHERE id=?", (tid4,)).fetchone()[:], ("waiting_user", "arena"))
            hub.step_action(tid4, "recommend", "")
            self.assertEqual(hub.db.execute("SELECT status, merge_status FROM tasks WHERE id=?", (tid4,)).fetchone()[:], ("done", "merged"))
            self.assertEqual((proj4 / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")

            # Case 4: L2 Serial Pipeline (claude -> minimax) + Malformed JSON fallback resilience
            ads["claude"].run = lambda p, w, **kw: (
                Result("done", '走两步串行。\n```json\n{"level":"L2","strategy":"pipeline","reason":"先架构设计再润色总结","agents":["claude","minimax"]}\n```', "", 0.01)
                if "首席调度架构师" in p
                else Result("done", "第一步核心架构要点：WAL + Worktree", "", 0.01)
            )
            seen_step2 = []
            ads["minimax"].run = lambda p, w, **kw: (seen_step2.append(p) or Result("done", "第二步润色终稿", "", 0.01))
            tid2 = hub.create_task("方案与润色", "设计方案并润色", [], "auto")
            for _ in range(4):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid2,)).fetchone()
                if not nxt:
                    break
                hub._execute(nxt[0])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid2,)).fetchone()[0], "done")
            self.assertTrue(seen_step2 and "WAL + Worktree" in seen_step2[0], "Step 2 must receive Step 1 output in L2 pipeline")

            # Malformed non-JSON triage output must deterministically fall back without crashing
            ads["claude"].run = lambda p, w, **kw: Result("done", "我觉得这题很简单，不用输出 JSON 也能直接做。", "", 0.01)
            tid_fb = hub.create_task("容错测试", "简短目标", ["claude"], "auto")
            for _ in range(3):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid_fb,)).fetchone()
                if not nxt:
                    break
                hub._execute(nxt[0])
            self.assertEqual(hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid_fb,)).fetchone()[0], "done")
        finally:
            hub.close()

    def test_subscription_submodel_discovery_and_per_task_overrides(self):
        import adapters as adapters_mod
        import settings as settings_mod
        from adapters import CliAdapter

        # 1. Codex local cache discovery + config.toml native_default (without touching auth)
        fake_codex_home = self.root / "fake_codex"
        fake_codex_home.mkdir()
        (fake_codex_home / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
        (fake_codex_home / "models_cache.json").write_text(
            json.dumps({
                "models": [
                    {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "visibility": "list"},
                    {"slug": "gpt-6.2-astra", "display_name": "GPT-6.2-Astra", "visibility": "list"},
                    {"slug": "secret-internal", "display_name": "Hidden", "visibility": "hide"},
                ]
            }),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(fake_codex_home)}):
            codex_ad = Adapter("codex", ["/usr/local/bin/codex", "exec"])
            info = adapters_mod.discover_agent_models("codex", codex_ad)
            self.assertEqual(info["native_default"], "gpt-6.2-sol")
            ids = [m["id"] for m in info["models"]]
            self.assertEqual(ids, ["gpt-6.2-sol", "gpt-6.2-astra"])

            # Verify CLI argv & resume argv model flag injection for codex, claude, gemini, and custom CLIs
            c_argv = codex_ad.argv("hello", self.root, model="gpt-6.2-astra")
            self.assertIn("-m", c_argv)
            self.assertEqual(c_argv[c_argv.index("-m") + 1], "gpt-6.2-astra")
            res_argv, _ = codex_ad._stream_cli_argv(c_argv, self.root, session_id="sess-1", model="gpt-6.2-astra")
            self.assertIn("-m", res_argv)
            self.assertEqual(res_argv[res_argv.index("-m") + 1], "gpt-6.2-astra")

        claude_ad = Adapter("claude", ["/usr/local/bin/claude"])
        cl_argv = claude_ad.dev_argv("fix bug", self.root, model="opus")
        self.assertEqual(cl_argv[1:3], ["--model", "opus"])

        gem_ad = Adapter("gemini", ["/usr/local/bin/agy"])
        gm_argv = gem_ad.argv("hi", self.root, model="gemini-4-neon-high")
        self.assertEqual(gm_argv[1:3], ["--model", "gemini-4-neon-high"])

        # Third-party CLI {model} placeholder: populated when set, cleanly stripped when empty!
        qwen_cli = CliAdapter("qwen-code", "qwen --model {model} -p {prompt}")
        self.assertEqual(qwen_cli.argv("你好", self.root, model="qwen3-coder-plus"), ["qwen", "--model", "qwen3-coder-plus", "-p", "你好"])
        self.assertEqual(qwen_cli.argv("你好", self.root, model=""), ["qwen", "-p", "你好"])

        # Third-party CLI without {model} auto-injects -m / --model when overridden
        oc_cli = CliAdapter("opencode", "opencode run {prompt}")
        self.assertEqual(oc_cli.argv("hi", self.root, model="anthropic/claude-sonnet-4"), ["opencode", "run", "-m", "anthropic/claude-sonnet-4", "hi"])

        # Flag injection must be rejected
        with self.assertRaises(ValueError):
            settings_mod.validate_model_map({"codex": "--evil-flag"})

        # 2. Fake agy models CLI discovery + Hub end-to-end per-task model_overrides & model_used recording
        fake_agy = self.root / "agy"
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if sys.argv[1:] == ['models']:\n"
            "    print('Fetching available models...')\n"
            "    print('gemini-4-neon-high\\tGemini 4 Neon (High)')\n"
            "    print('claude-opus-5-5-high\\tClaude Opus 5.5 (High)')\n"
            "elif sys.argv[1:] == ['--version']:\n"
            "    print('agy 2.0')\n"
            "else:\n"
            "    print('MODEL_ARGS=' + ' '.join(sys.argv[1:4]))\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)

        echo_codex = self.root / "codex"
        echo_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('codex 1.0'); sys.exit(0)\n"
            "m = sys.argv[sys.argv.index('-m') + 1] if '-m' in sys.argv else 'default'\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'id': '1', 'type': 'agent_message', 'text': 'RAN_WITH=' + m}}))\n",
            encoding="utf-8",
        )
        echo_codex.chmod(0o755)

        hub = Hub(self.root / "hub_models", {
            "codex": Adapter("codex", [str(echo_codex), "exec"]),
            "gemini": Adapter("gemini", [str(fake_agy)]),
        })
        hub.stop_event.set()
        if hub.thread:
            hub.thread.join(timeout=2)
            hub.thread = None
        hub.stop_event.clear()
        try:
            disc = hub.discover_agent_models("gemini")
            self.assertEqual([m["id"] for m in disc["models"][:2]], ["gemini-4-neon-high", "claude-opus-5-5-high"])

            # Save global default for codex = gpt-6.2-sol, then override per-task with gpt-6.2-astra!
            hub.update_settings({"default_models": {"codex": "gpt-6.2-sol"}})
            self.assertEqual(hub.snapshot()["agents"][0]["default_model"], "gpt-6.2-sol")

            tid_def = hub.create_task("默认模型测试", "测试默认", ["codex"], "pipeline")
            hub._execute(hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid_def,)).fetchone()[0])
            m_def = hub.snapshot(tid_def)["messages"][0]
            self.assertEqual(m_def["model_used"], "gpt-6.2-sol")
            self.assertIn("RAN_WITH=gpt-6.2-sol", m_def["output"])

            tid_ov = hub.create_task(
                "任务级覆盖测试",
                "测试切到 astra 和 neon",
                ["codex", "gemini"],
                "pipeline",
                model_overrides={"codex": "gpt-6.2-astra", "gemini": "gemini-4-neon-high"},
            )
            for _ in range(2):
                nxt = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid_ov,)).fetchone()
                self.assertIsNotNone(nxt)
                hub._execute(nxt[0])
            msgs_ov = hub.snapshot(tid_ov)["messages"]
            self.assertEqual([m["model_used"] for m in msgs_ov], ["gpt-6.2-astra", "gemini-4-neon-high"])
            self.assertIn("RAN_WITH=gpt-6.2-astra", msgs_ov[0]["output"])
            self.assertIn("--model gemini-4-neon-high", msgs_ov[1]["output"])

            # Newly used custom model name is remembered in saved_models for future dropdowns
            self.assertIn("gpt-6.2-astra", hub.settings_view()["saved_models"].get("codex", []))
        finally:
            hub.close()

    def test_launchpad_continue_upgrades_spec_task_into_worktree_coding_and_merge(self):
        proj = self.dev_root / "launch_app"
        proj.mkdir()
        (proj / "README.md").write_text("# Launch App\n", encoding="utf-8")

        ads = {
            "minimax": Adapter("minimax", [sys.executable, FAKE], timeout=20),
            "claude": Adapter("claude", [sys.executable, FAKE], timeout=20),
            "codex": Adapter("codex", [sys.executable, FAKE], timeout=20),
        }
        hub = Hub(self.root / "hub_launch", ads, start_scheduler=False)
        hub.dev_root = self.dev_root
        hub.stop_event.set()
        if hub.thread:
            hub.thread.join(timeout=2)
            hub.thread = None
        hub.stop_event.clear()

        ads["minimax"].run = lambda p, w, **kw: Result(
            "done",
            "# 登录模块技术规格书\n\n- 实现 `app.py` 中的 `login()` 返回 `200`",
            "",
            0.05,
        )

        def claude_run(prompt, workdir, **kw):
            if "现在验收子任务" in prompt:
                return Result("done", "验收：通过\n门禁与代码核对均通过。", "", 0.05)
            if "请立即拆分出**落地实装阶段**的子任务计划" in prompt:
                self.assertIn("docs/上游交付/", prompt)
                plan_json = json.dumps({
                    "subtasks": [{
                        "title": "按上游规格实现 app.py",
                        "agent": "codex",
                        "instructions": "读取 docs/上游交付/ 下的规格书，编写 app.py 实现 login() 返回 200",
                        "acceptance": "app.py 存在且门禁通过",
                    }]
                }, ensure_ascii=False)
                return Result("done", f"开始实装阶段。\n```json\n{plan_json}\n```", "", 0.05)
            return Result("done", "## 交付物\n- app.py\n## 已验证\n- 单测门禁通过", "", 0.05)

        def codex_run(prompt, workdir, **kw):
            pdir = kw["project_dir"]
            # Upstream spec was materialized inside the isolated worktree!
            up_docs = list((pdir / "docs" / "上游交付").glob("*.md"))
            self.assertGreaterEqual(len(up_docs), 2)
            (pdir / "app.py").write_text("def login():\n    return 200\n", encoding="utf-8")
            return Result("done", "已根据上游交付规格完成 app.py 编写。", "", 0.05)

        ads["claude"].run = claude_run
        ads["codex"].run = codex_run

        try:
            # Phase 1: Pure text non-dev task using toolless minimax only
            tid = hub.create_task("设计登录规格", "输出登录模块规格书", ["minimax"], "pipeline")
            m0 = hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()[0]
            hub._execute(m0)
            self.assertEqual(hub.snapshot(tid)["tasks"][0]["status"], "done")

            # Launch Phase 2 in-place: attach project_dir + Git Worktree + verify_cmd + auto-start
            res = hub.launch_execution(tid, {
                "action": "continue",
                "project_dir": str(proj),
                "use_worktree": True,
                "confirm_steps": False,
                "verify_cmd": f"{sys.executable} -c 'import app; assert app.login() == 200'",
                "instructions": "请按规格书完成代码落地并通过门禁",
            })
            self.assertTrue(res["ok"])
            self.assertTrue(res["worktree_dir"])
            self.assertTrue(any("01-步骤1-minimax.md" in d for d in res["docs"]))
            # Main project_dir remains clean while work happens in worktree
            self.assertFalse((proj / "app.py").exists())

            t_mid = hub.snapshot(tid)["tasks"][0]
            self.assertEqual(t_mid["mode"], "leader")
            self.assertEqual(t_mid["leader"], "claude")
            self.assertIn("codex", json.loads(t_mid["agents"]))

            for _ in range(8):
                q = hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid,)).fetchone()
                if not q:
                    break
                hub._execute(q[0])

            t_done = hub.snapshot(tid)["tasks"][0]
            self.assertEqual(t_done["status"], "done")
            # Squash merge from Launchpad lands both upstream docs and new code into main project_dir!
            m_res = hub.task_git_action(tid, {"action": "merge"})
            self.assertTrue(m_res["ok"])
            self.assertEqual(hub.snapshot(tid)["tasks"][0]["merge_status"], "merged")
            self.assertTrue((proj / "app.py").is_file())
            self.assertTrue((proj / "docs" / "上游交付").is_dir())

            # Action "new_task": package deliverables into a second target folder & spawn linked task
            proj2 = self.dev_root / "launch_app_v2"
            res_new = hub.launch_execution(tid, {
                "action": "new_task",
                "project_dir": str(proj2),
                "task_mode": "leader",
                "use_worktree": True,
                "confirm_steps": True,
                "instructions": "在独立新任务中落地 v2",
            })
            self.assertEqual(res_new["action"], "new_task")
            new_tid = res_new["task_id"]
            self.assertNotEqual(new_tid, tid)
            new_t = hub.snapshot(new_tid)["tasks"][0]
            self.assertTrue(Path(new_t["worktree_dir"], "docs", "上游交付").is_dir())
        finally:
            hub.close()

    def test_worktree_hydration_design_mode_site_and_remote_companion(self):
        proj = self.dev_root / "web_hydrated"
        (proj / "node_modules" / "demo_pkg").mkdir(parents=True)
        (proj / "node_modules" / "demo_pkg" / "index.js").write_text("export default 42;\n", encoding="utf-8")
        (proj / ".venv" / "bin").mkdir(parents=True)
        (proj / ".venv" / "bin" / "activate").write_text("# venv\n", encoding="utf-8")
        (proj / "config").mkdir(parents=True)
        (proj / "config" / "dev.local.json").write_text('{"port": 3000}\n', encoding="utf-8")
        (proj / ".worktreeinclude").write_text("config/*.local.json\n", encoding="utf-8")
        (proj / ".env").write_text("APP_MODE=test_only\n", encoding="utf-8")
        (proj / ".env.example").write_text("APP_MODE=example\n", encoding="utf-8")
        (proj / "ui").mkdir(parents=True)
        (proj / "ui" / "style.css").write_text(".btn { color: green; }\n", encoding="utf-8")
        (proj / "ui" / "index.html").write_text(
            '<!doctype html><html><head><link rel="stylesheet" href="style.css"></head>'
            '<body><button class="btn">Submit</button></body></html>',
            encoding="utf-8",
        )

        # Ensure initial git commit does NOT include gitignored-style local artifacts
        (proj / ".gitignore").write_text("node_modules/\n.venv/\n.env\nconfig/*.local.json\n", encoding="utf-8")

        ads = {"codex": Adapter("codex", [sys.executable, FAKE], timeout=20)}
        hub = Hub(self.root / "hub_evo3", ads, start_scheduler=False)
        hub.dev_root = self.dev_root
        hub.stop_event.set()
        if hub.thread:
            hub.thread.join(timeout=2)
            hub.thread = None
        hub.stop_event.clear()

        ads["codex"].run = lambda p, w, **kw: Result("done", "UI 原型已就绪", "", 0.05)

        class TestHandler(Handler):
            pass

        TestHandler.hub = hub
        TestHandler.remote_token = None
        server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def local_req(path, body=None, raw=False):
            url = f"http://127.0.0.1:{port}{path}"
            headers = {"Host": f"127.0.0.1:{port}"}
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            r = urllib.request.Request(url, data=data, headers=headers, method="POST" if body is not None else "GET")
            with urllib.request.urlopen(r, timeout=5) as resp:
                b = resp.read()
                return (b, resp.headers.get("Content-Type", "")) if raw else json.loads(b.decode("utf-8"))

        try:
            # 1. Opt-in Worktree Hydration: deps symlinked by default, .env* & .worktreeinclude NOT copied unless selected
            cand_resp = local_req(f"/api/worktree-files?project_dir={urllib.parse.quote(str(proj))}")
            cand_paths = {c["path"] for c in cand_resp["candidates"]}
            self.assertIn(".env", cand_paths)
            self.assertIn("config/dev.local.json", cand_paths)
            self.assertNotIn("test_only", json.dumps(cand_resp))

            tid_default = local_req("/api/tasks", {
                "title": "默认不复制本地敏感配置",
                "goal": "检查默认仅软链依赖目录",
                "agents": ["codex"],
                "mode": "pipeline",
                "project_dir": str(proj),
                "use_worktree": True,
            })["id"]
            wt_default = Path(hub.snapshot(tid_default)["tasks"][0]["worktree_dir"])
            self.assertTrue((wt_default / "node_modules").is_symlink())
            self.assertTrue((wt_default / ".venv").is_symlink())
            self.assertFalse((wt_default / ".env").exists())
            self.assertFalse((wt_default / "config" / "dev.local.json").exists())

            tid = local_req("/api/tasks", {
                "title": "验证沙盒环境继承与视觉预览",
                "goal": "检查显式选择 .env 与 config/dev.local.json",
                "agents": ["codex"],
                "mode": "pipeline",
                "project_dir": str(proj),
                "use_worktree": True,
                "inherit_files": [".env", "config/dev.local.json"],
            })["id"]
            t_row = next(x for x in hub.snapshot(tid)["tasks"] if x["id"] == tid)
            wt_dir = Path(t_row["worktree_dir"])
            self.assertTrue((wt_dir / "node_modules").is_symlink())
            self.assertTrue((wt_dir / ".venv").is_symlink())
            self.assertTrue((wt_dir / ".env").is_file())
            self.assertEqual((wt_dir / ".env").stat().st_mode & 0o777, 0o600)
            self.assertTrue((wt_dir / "config" / "dev.local.json").is_file())
            self.assertEqual((wt_dir / "config" / "dev.local.json").stat().st_mode & 0o777, 0o600)
            self.assertIn("已按选择复制本地文件", t_row["git_note"])

            mid = hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()[0]
            hub._execute(mid)
            gi = local_req(f"/api/tasks/{tid}/git")
            committed_paths = {f["path"] for f in gi["files"]}
            self.assertNotIn(".env", committed_paths)
            self.assertNotIn("config/dev.local.json", committed_paths)
            self.assertNotIn("node_modules", committed_paths)

            flist = {f["path"] for f in local_req(f"/api/tasks/{tid}/files")["files"]}
            self.assertIn(".env.example", flist)
            self.assertNotIn(".env", flist)
            self.assertNotIn("config/dev.local.json", flist)
            for blocked_p in (".env", "config/dev.local.json"):
                with self.assertRaises(urllib.error.HTTPError) as env_err:
                    local_req(f"/api/tasks/{tid}/file?path={urllib.parse.quote(blocked_p)}")
                self.assertEqual(env_err.exception.code, 400)
                env_err.exception.close()

            # 2. Design Mode Multi-File Site Serving + Inspector Script Injection
            html_bytes, ctype = local_req(f"/api/tasks/{tid}/site/ui/index.html?inspect=1", raw=True)
            self.assertIn("text/html", ctype)
            html_str = html_bytes.decode("utf-8")
            self.assertIn('data-hub-inspector="1"', html_str)
            self.assertIn("hub-element-picked", html_str)

            css_bytes, css_type = local_req(f"/api/tasks/{tid}/site/ui/style.css", raw=True)
            self.assertIn("text/css", css_type)
            self.assertIn(".btn", css_bytes.decode("utf-8"))

            with self.assertRaises(urllib.error.HTTPError) as trav_err:
                local_req(f"/api/tasks/{tid}/site/../../hub.py", raw=True)
            self.assertEqual(trav_err.exception.code, 400)
            trav_err.exception.close()

            # 3. Remote Companion Listener + QR SVG + One-Time Pairing + Remote Settings Lockout
            with mock.patch.dict(os.environ, {"HUB_REMOTE_LOOPBACK": "1"}):
                rem = local_req("/api/remote", {"enabled": True, "port": 0})
            self.assertTrue(rem["enabled"])
            self.assertGreater(rem["port"], 0)
            self.assertTrue(rem["qr_svg"].startswith("<svg"))
            rport = rem["port"]
            pair_ticket = urllib.parse.parse_qs(urllib.parse.urlparse(rem["selected_url"]).query)["pair"][0]

            # Unauthenticated request on remote port is rejected with 403 (even if ?pair= is appended!)
            for bad_url in (f"http://127.0.0.1:{rport}/api/state", f"http://127.0.0.1:{rport}/api/state?pair={pair_ticket}"):
                with self.assertRaises(urllib.error.HTTPError) as unauth_err:
                    urllib.request.urlopen(bad_url, timeout=5)
                self.assertEqual(unauth_err.exception.code, 403)
                unauth_err.exception.close()

            # Redeem one-time ticket via POST /api/remote/pair
            pair_conn = http.client.HTTPConnection("127.0.0.1", rport, timeout=5)
            pair_conn.request(
                "POST",
                "/api/remote/pair",
                body=json.dumps({"ticket": pair_ticket}).encode("utf-8"),
                headers={
                    "Host": f"127.0.0.1:{rport}",
                    "Origin": f"http://127.0.0.1:{rport}",
                    "Content-Type": "application/json",
                    "X-ATH-Requested-With": "web",
                },
            )
            pair_resp = pair_conn.getresponse()
            self.assertEqual(pair_resp.status, 200)
            sess_cookie = (pair_resp.getheader("Set-Cookie") or "").split(";", 1)[0]
            pair_resp.read()
            pair_conn.close()
            self.assertTrue(sess_cookie.startswith("ath_session="))

            # Authenticated remote request can read state, but CANNOT read /api/remote or alter /api/settings!
            auth_req = urllib.request.Request(
                f"http://127.0.0.1:{rport}/api/state",
                headers={"Cookie": sess_cookie},
            )
            with urllib.request.urlopen(auth_req, timeout=5) as resp:
                st_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st_data["remote_active"])

            for locked_path, payload in (("/api/remote", None), ("/api/settings", {"owner_name": "hacker"})):
                req_locked = urllib.request.Request(
                    f"http://127.0.0.1:{rport}{locked_path}",
                    data=json.dumps(payload).encode("utf-8") if payload else None,
                    headers={
                        "Cookie": sess_cookie,
                        **({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{rport}", "X-ATH-Requested-With": "web"} if payload else {}),
                    },
                    method="POST" if payload else "GET",
                )
                with self.assertRaises(urllib.error.HTTPError) as lock_err:
                    urllib.request.urlopen(req_locked, timeout=5)
                self.assertEqual(lock_err.exception.code, 403)
                lock_err.exception.close()

            # Revoking/rotating sessions immediately revokes the previous session cookie
            with mock.patch.dict(os.environ, {"HUB_REMOTE_LOOPBACK": "1"}):
                local_req("/api/remote", {"enabled": True, "port": rport, "rotate_token": True})
            with self.assertRaises(urllib.error.HTTPError) as rot_err:
                urllib.request.urlopen(auth_req, timeout=5)
            self.assertEqual(rot_err.exception.code, 403)
            rot_err.exception.close()

            # Turn off remote companion
            off = local_req("/api/remote", {"enabled": False, "port": rport})
            self.assertFalse(off["enabled"])
        finally:
            server.shutdown()
            server.server_close()
            hub.close()

    def test_public_catalog_sync_minimax_list_models_and_anthropic_fallback(self):
        import http.server
        import subprocess
        import adapters as adapters_mod
        import providers as providers_mod

        # 1. Pure parser: sorts newest first, filters deprecated when active exist, drops invalid IDs
        sample_catalog = {
            "minimax-cn-coding-plan": {
                "models": {
                    "MiniMax-M2": {"id": "MiniMax-M2", "name": "MiniMax-M2", "release_date": "2025-10-01", "status": "deprecated"},
                    "MiniMax-M4": {"id": "MiniMax-M4", "name": "MiniMax-M4", "release_date": "2026-11-20"},
                    "MiniMax-M5-Test": {"id": "MiniMax-M5-Test", "name": "MiniMax-M5-Test", "release_date": "2026-12-01"},
                    "bad model": {"id": "bad model", "name": "bad"},
                }
            },
            "zhipuai-coding-plan": {
                "models": {
                    "glm-6-test": {"id": "glm-6-test", "name": "GLM-6 Test", "release_date": "2026-12-02"},
                }
            },
        }
        parsed = providers_mod.parse_models_dev_catalog(sample_catalog)
        self.assertEqual([m["id"] for m in parsed["minimax-cn-coding-plan"]], ["MiniMax-M5-Test", "MiniMax-M4"])
        self.assertEqual([m["id"] for m in parsed["zhipuai-coding-plan"]], ["glm-6-test"])

        # 2. Local loopback HTTP server for catalog + MiniMax /models + Anthropic->OpenAI /models fallback
        req_counts = {"catalog": 0, "anthropic_models": 0, "openai_models": 0}
        secret_key = "sk-test-minimax-secret-987654321"

        class _MockModelHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/catalog.json":
                    req_counts["catalog"] += 1
                    body = json.dumps(sample_catalog).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/anthropic/v1/models":
                    req_counts["anthropic_models"] += 1
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.path == "/v1/models":
                    req_counts["openai_models"] += 1
                    if self.headers.get("Authorization") != f"Bearer {secret_key}":
                        self.send_response(401)
                        self.end_headers()
                        return
                    body = json.dumps({"data": [{"id": "MiniMax-M5-Live"}, {"id": "MiniMax-M4"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockModelHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        old_mem = dict(providers_mod._CATALOG_MEMORY)
        old_ts = providers_mod._CATALOG_FETCHED_AT
        old_path = providers_mod._CATALOG_CACHE_PATH
        try:
            cache_file = self.root / "model_catalog_cache.json"
            providers_mod._CATALOG_MEMORY.clear()
            providers_mod._CATALOG_FETCHED_AT = 0.0
            providers_mod._CATALOG_CACHE_PATH = None

            cat = providers_mod.refresh_public_catalog(cache_file, force=False, url=f"http://127.0.0.1:{port}/catalog.json")
            self.assertIn("minimax-cn-coding-plan", cat)
            self.assertTrue(cache_file.is_file())
            self.assertEqual(req_counts["catalog"], 1)

            # Second call within TTL hits cache without another HTTP request
            providers_mod.refresh_public_catalog(cache_file, force=False, url=f"http://127.0.0.1:{port}/catalog.json")
            self.assertEqual(req_counts["catalog"], 1)

            mm_models = [m["id"] for m in providers_mod.catalog_models_for("minimax")]
            self.assertEqual(mm_models[:2], ["MiniMax-M5-Test", "MiniMax-M4"])
            glm_models = [m["id"] for m in providers_mod.catalog_models_for("glm-plan", {"provider": "glm-plan"})]
            self.assertEqual(glm_models, ["glm-6-test"])

            # 3. minimax_worker --list-models falls back from /anthropic/v1/models (404) to /v1/models (200)
            mm_env = self.root / "minimax.env"
            mm_env.write_text(
                f"MINIMAX_API_KEY={secret_key}\nMINIMAX_BASE_URL=http://127.0.0.1:{port}/anthropic\n",
                encoding="utf-8",
            )
            if os.name != "nt":
                os.chmod(mm_env, 0o600)
            mm_worker = Path(__file__).resolve().parents[1] / "minimax_worker.py"
            res_mm = subprocess.run(
                [sys.executable, str(mm_worker), "--list-models", str(mm_env)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res_mm.returncode, 0, res_mm.stderr)
            self.assertIn("MiniMax-M5-Live", res_mm.stdout)
            self.assertNotIn(secret_key, res_mm.stdout + res_mm.stderr)

            # 4. openai_worker --list-models --protocol anthropic falls back to sibling /v1/models
            oa_worker = Path(__file__).resolve().parents[1] / "openai_worker.py"
            res_oa = subprocess.run(
                [sys.executable, str(oa_worker), "--list-models", "--protocol", "anthropic", "--auth", "bearer", "-", f"http://127.0.0.1:{port}/anthropic"],
                input=secret_key + "\n",
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res_oa.returncode, 0, res_oa.stderr)
            self.assertIn("MiniMax-M5-Live", res_oa.stdout)
            self.assertNotIn(secret_key, res_oa.stdout + res_oa.stderr)

            # 5. discover_agent_models("minimax") merges live + catalog + curated without duplicates
            disc = adapters_mod.discover_agent_models("minimax", None)
            disc_ids = [m["id"] for m in disc["models"]]
            self.assertIn("MiniMax-M5-Test", disc_ids)
            self.assertIn("MiniMax-M4", disc_ids)
            self.assertEqual(len(disc_ids), len(set(disc_ids)))
        finally:
            srv.shutdown()
            srv.server_close()
            providers_mod._CATALOG_MEMORY.clear()
            providers_mod._CATALOG_MEMORY.update(old_mem)
            providers_mod._CATALOG_FETCHED_AT = old_ts
            providers_mod._CATALOG_CACHE_PATH = old_path


if __name__ == "__main__":
    unittest.main()
