"""Phase 1 delivery correctness regression suite (offline, stdlib only)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from adapters import Adapter, Result
from hub import Handler, Hub

FAKE = str(Path(__file__).resolve().parent / "fake_agent.py")


class Phase1CorrectnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dev_root = self.root / "projects"
        self.dev_root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _make_hub(self, name: str, agent_names=("claude", "codex")) -> Hub:
        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=15) for n in agent_names}
        hub = Hub(self.root / name, ads, start_scheduler=False)
        hub.dev_root = self.dev_root
        return hub

    @staticmethod
    def _drain(hub: Hub, tid: str, max_steps: int = 15):
        for _ in range(max_steps):
            row = hub.db.execute(
                "SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1",
                (tid,),
            ).fetchone()
            if not row:
                break
            hub._execute(row[0])

    @staticmethod
    def _task(hub: Hub, tid: str) -> dict:
        snap = hub.snapshot(tid)
        return next(t for t in snap["tasks"] if t["id"] == tid)

    # 1. 修复后通过
    def test_1_autofix_heals_and_passes_allows_clean_merge(self):
        proj = self.dev_root / "heal_ok"
        proj.mkdir()
        (proj / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        hub = self._make_hub("h1", ("codex",))
        calls = [0]

        def run_codex(prompt, workdir, **kw):
            calls[0] += 1
            pdir = kw["project_dir"]
            if calls[0] == 1:
                (pdir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
                return Result("done", "初版完成", "", 0.02)
            (pdir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            return Result("done", "已修复 add 逻辑", "", 0.02)

        hub.adapters["codex"].run = run_codex
        try:
            tid = hub.create_task(
                "修复后通过",
                "实现 add(2, 3) == 5",
                ["codex"],
                "pipeline",
                project_dir=str(proj),
                use_worktree=True,
                verify_cmd=f"{sys.executable} -c 'import calc; assert calc.add(2, 3) == 5'",
            )
            self._drain(hub, tid)
            snap = hub.snapshot(tid)
            t = self._task(hub, tid)
            self.assertEqual(t["status"], "done")
            self.assertEqual(calls[0], 2)
            last_vr = json.loads(snap["messages"][-1]["verify_result"])
            self.assertTrue(last_vr["passed"])
            self.assertEqual(last_vr["attempt"], 2)
            gi = hub.task_git(tid)
            self.assertTrue(gi["can_merge"])
            self.assertFalse(gi["can_force_merge"])
            merged = hub.task_git_action(tid, {"action": "merge"})
            self.assertEqual(merged["merge_status"], "merged")
        finally:
            hub.close()

    # 2. 修复次数耗尽仍失败（覆盖 Pipeline + Leader + 重试验收 + 继续修复 + 合并拦截）
    def test_2_autofix_exhausted_blocks_pipeline_and_leader_and_merge(self):
        proj = self.dev_root / "exhaust_pipe"
        proj.mkdir()
        (proj / "svc.py").write_text("VAL = 0\n", encoding="utf-8")
        hub = self._make_hub("h2", ("claude", "codex"))

        def broken_codex(prompt, workdir, **kw):
            (kw["project_dir"] / "svc.py").write_text("VAL = -1\n", encoding="utf-8")
            return Result("done", "自称已完成", "", 0.02)

        hub.adapters["codex"].run = broken_codex
        try:
            # 2a. Pipeline mode: codex -> claude MUST stop at codex step after 3 attempts (initial + 2 autofix)
            tid_p = hub.create_task(
                "流水线门禁阻断",
                "VAL 必须等于 42",
                ["codex", "claude"],
                "pipeline",
                project_dir=str(proj),
                use_worktree=True,
                verify_cmd=f"{sys.executable} -c 'import svc, sys; sys.exit(0 if svc.VAL == 42 else 7)'",
            )
            self._drain(hub, tid_p)
            snap_p = hub.snapshot(tid_p)
            tp = self._task(hub, tid_p)
            self.assertEqual(tp["status"], "waiting_user")
            self.assertEqual(tp["pending_kind"], "verify_failed")
            # Second pipeline agent (claude) must NOT have been invoked!
            self.assertFalse(any(m["to_agent"] == "claude" for m in snap_p["messages"]))

            pend_m = next(m for m in snap_p["messages"] if m["id"] == tp["pending_mid"])
            vr = json.loads(pend_m["verify_result"])
            self.assertFalse(vr["passed"])
            self.assertEqual(vr["exit_code"], 7)
            self.assertEqual(vr["attempt"], 3)
            self.assertTrue(vr["autofix_exhausted"])

            # Approving as normal pass MUST be rejected; clean 1-click merge MUST be blocked!
            with self.assertRaises(ValueError):
                hub.step_action(tid_p, "approve", "")
            self.assertFalse(hub.task_git(tid_p)["can_merge"])
            with self.assertRaises(ValueError):
                hub.task_git_action(tid_p, {"action": "merge"})

            # Reverify while still broken keeps task in verify_failed with attempt=4
            rv1 = hub.step_action(tid_p, "reverify", "")
            self.assertFalse(rv1["passed"])
            self.assertEqual(rv1["verify"]["attempt"], 4)
            self.assertEqual(self._task(hub, tid_p)["pending_kind"], "verify_failed")

            # Continue fixing (redo) with fixed codex + claude finishes cleanly
            hub.adapters["codex"].run = lambda p, w, **kw: (
                (kw["project_dir"] / "svc.py").write_text("VAL = 42\n", encoding="utf-8"),
                Result("done", "已改为 42", "", 0.02),
            )[1]
            hub.adapters["claude"].run = lambda p, w, **kw: Result("done", "复核完毕", "", 0.02)
            hub.step_action(tid_p, "redo", "把 VAL 改成 42")
            self._drain(hub, tid_p)
            self.assertEqual(self._task(hub, tid_p)["status"], "done")

            # 2b. Leader mode: subtask MUST pause at verify_failed before Leader review!
            proj_l = self.dev_root / "exhaust_leader"
            proj_l.mkdir()
            (proj_l / "mod.py").write_text("OK = False\n", encoding="utf-8")
            hub.adapters["claude"].run = lambda p, w, **kw: Result(
                "done",
                '拆解计划\n```json\n{"subtasks":[{"title":"实现 mod.py","agent":"codex","instructions":"改 OK=True","acceptance":"门禁通过"}]}\n```',
                "",
                0.02,
            )
            hub.adapters["codex"].run = lambda p, w, **kw: (
                (kw["project_dir"] / "mod.py").write_text("OK = False\n", encoding="utf-8"),
                Result("done", "做完了", "", 0.02),
            )[1]
            tid_l = hub.create_task(
                "Leader门禁阻断",
                "实现 mod.OK == True",
                ["claude", "codex"],
                "leader",
                leader="claude",
                confirm_steps=False,
                project_dir=str(proj_l),
                use_worktree=True,
                verify_cmd=f"{sys.executable} -c 'import mod; assert mod.OK is True'",
            )
            self._drain(hub, tid_l)
            tl = self._task(hub, tid_l)
            self.assertEqual(tl["status"], "waiting_user")
            self.assertEqual(tl["pending_kind"], "verify_failed")
            plan = json.loads(tl["plan"])["subtasks"]
            self.assertEqual(plan[0]["status"], "verify_failed")
        finally:
            hub.close()

    # 3. 未配置门禁
    def test_3_no_verify_cmd_configured_runs_unblocked(self):
        proj = self.dev_root / "no_gate"
        proj.mkdir()
        (proj / "note.md").write_text("# init\n", encoding="utf-8")
        hub = self._make_hub("h3", ("codex",))
        hub.adapters["codex"].run = lambda p, w, **kw: (
            (kw["project_dir"] / "note.md").write_text("# updated\n", encoding="utf-8"),
            Result("done", "更新完毕", "", 0.02),
        )[1]
        try:
            tid = hub.create_task("无门禁正常交付", "更新文档", ["codex"], "pipeline", project_dir=str(proj), use_worktree=True)
            self._drain(hub, tid)
            t = self._task(hub, tid)
            self.assertEqual(t["status"], "done")
            gi = hub.task_git(tid)
            self.assertFalse(gi["verify_gate"]["configured"])
            self.assertTrue(gi["can_merge"])
        finally:
            hub.close()

    # 4. 所有 PK 方案门禁失败 + 裁判收到有界真实 Diff 与截断提示 + 暂无合格方案
    def test_4_arena_all_contenders_fail_gate_shows_no_qualified_and_blocks_merge(self):
        proj = self.dev_root / "arena_all_fail"
        proj.mkdir()
        (proj / "engine.py").write_text("def run():\n    return 0\n", encoding="utf-8")
        hub = self._make_hub("h4", ("claude", "codex"))
        judge_prompts: list[str] = []

        def run_contender(name):
            def _fn(prompt, workdir, **kw):
                if "你是本场【同题竞技场】的裁判" in prompt:
                    judge_prompts.append(prompt)
                    # Even if a buggy judge tries to recommend claude, platform must enforce 暂无合格方案!
                    return Result("done", "推荐方案：claude\n| 参赛者 | 正确性 | 需求覆盖 | 测试结果 | 回归风险 |\n|---|---|---|---|---|\n| claude | 差 | 一半 | 失败 | 高 |", "", 0.02)
                pdir = kw["project_dir"]
                # Write a large file so Diff truncation marker is exercised
                big_lines = "\n".join(f"LINE_{i} = '{name}_{'x' * 80}'" for i in range(140))
                (pdir / "engine.py").write_text(f"def run():\n    return -1\n{big_lines}\n", encoding="utf-8")
                return Result("done", f"{name} 声称全部测试通过！", "", 0.02)
            return _fn

        hub.adapters["claude"].run = run_contender("claude")
        hub.adapters["codex"].run = run_contender("codex")
        try:
            tid = hub.create_task(
                "竞技场全员门禁失败",
                "实现 engine.run() == 1",
                ["claude", "codex"],
                "arena",
                leader="claude",
                project_dir=str(proj),
                verify_cmd=f"{sys.executable} -c 'import engine, sys; sys.exit(0 if engine.run() == 1 else 3)'",
            )
            self._drain(hub, tid, max_steps=20)
            self.assertTrue(judge_prompts)
            jp = judge_prompts[-1]
            # Judge prompt MUST contain real Unified Diff, explicit truncation notice, and fixed 4 dimensions
            self.assertIn("```diff", jp)
            self.assertIn("Git Diff已截断", jp)
            self.assertIn("| 参赛者 | 正确性 | 需求覆盖 | 测试结果 | 回归风险 |", jp)
            self.assertIn("推荐方案：暂无合格方案", jp)

            t = self._task(hub, tid)
            self.assertEqual(t["status"], "waiting_user")
            meta = json.loads(t["arena_meta"])
            self.assertTrue(meta["no_qualified"])
            self.assertEqual(meta["recommended"], "")
            self.assertEqual(meta["slots"]["claude"]["status"], "verify_failed")
            self.assertEqual(meta["slots"]["codex"]["status"], "verify_failed")

            # Normal recommend or normal answer adoption MUST fail!
            with self.assertRaises(ValueError):
                hub.step_action(tid, "recommend", "")
            with self.assertRaises(ValueError):
                hub.step_action(tid, "answer", "codex")
            # Force pass without reason MUST fail!
            with self.assertRaises(ValueError):
                hub.step_action(tid, "force_pass", "", target_agent="codex")

            # Force pass WITH explicit reason succeeds, marks merged_unverified, and records AI vs User difference
            hub.step_action(tid, "force_pass", "仅取骨架代码后续手工补修", target_agent="codex")
            t_after = self._task(hub, tid)
            self.assertEqual(t_after["status"], "done")
            self.assertEqual(t_after["merge_status"], "merged_unverified")
            meta_after = json.loads(t_after["arena_meta"])
            self.assertEqual(meta_after["ai_recommended"], "暂无合格方案")
            self.assertEqual(meta_after["winner"], "codex")
            self.assertTrue(meta_after["user_overrode_ai"])
            self.assertEqual(meta_after["manual_override"]["exit_code"], 3)
        finally:
            hub.close()

    # 5. 裁判输出格式异常 & 用户选择不同于 AI 推荐时的审计记录
    def test_5_arena_malformed_judge_output_and_ai_vs_user_choice_tracking(self):
        proj = self.dev_root / "arena_judge_fmt"
        proj.mkdir()
        (proj / "ok.py").write_text("X = 1\n", encoding="utf-8")
        hub = self._make_hub("h5", ("claude", "codex"))

        def worker_or_bad_judge(name):
            def _fn(prompt, workdir, **kw):
                if "你是本场【同题竞技场】的裁判" in prompt:
                    # Malformed: no 推荐方案 line at all!
                    return Result("done", "两位写得都不错，各有千秋，请自行决定。", "", 0.02)
                (kw["project_dir"] / "ok.py").write_text(f"X = '{name}'\n", encoding="utf-8")
                return Result("done", f"{name} 完成", "", 0.02)
            return _fn

        hub.adapters["claude"].run = worker_or_bad_judge("claude")
        hub.adapters["codex"].run = worker_or_bad_judge("codex")
        try:
            tid = hub.create_task("裁判格式异常测试", "修改 ok.py", ["claude", "codex"], "arena", leader="claude", project_dir=str(proj))
            self._drain(hub, tid)
            t = self._task(hub, tid)
            meta = json.loads(t["arena_meta"])
            # Must NOT fabricate contenders[0] when judge format was broken!
            self.assertEqual(meta["recommended"], "")
            self.assertTrue(meta["judge_parse_error"])
            with self.assertRaises(ValueError):
                hub.step_action(tid, "recommend", "")

            hub.step_action(tid, "answer", "codex")
            meta_done = json.loads(self._task(hub, tid)["arena_meta"])
            self.assertEqual(meta_done["winner"], "codex")
            self.assertEqual(meta_done["ai_recommended"], "裁判格式未识别")
            self.assertTrue(meta_done["user_overrode_ai"])

            # Sub-case 5b: Judge validly recommends claude, user picks codex -> user_overrode_ai = True
            proj2 = self.dev_root / "arena_diff_choice"
            proj2.mkdir()
            (proj2 / "ok.py").write_text("X = 0\n", encoding="utf-8")
            hub.adapters["claude"].run = lambda p, w, **kw: (
                Result("done", "推荐方案：claude\n对比表略", "", 0.02)
                if "你是本场【同题竞技场】的裁判" in p
                else ((kw["project_dir"] / "ok.py").write_text("X = 1\n", encoding="utf-8"), Result("done", "claude ok", "", 0.02))[1]
            )
            tid2 = hub.create_task("采纳不同于AI推荐", "修改 ok.py", ["claude", "codex"], "arena", leader="claude", project_dir=str(proj2))
            self._drain(hub, tid2)
            self.assertEqual(json.loads(self._task(hub, tid2)["arena_meta"])["recommended"], "claude")
            hub.step_action(tid2, "answer", "codex")
            m2 = json.loads(self._task(hub, tid2)["arena_meta"])
            self.assertEqual(m2["ai_recommended"], "claude")
            self.assertEqual(m2["winner"], "codex")
            self.assertTrue(m2["user_overrode_ai"])
        finally:
            hub.close()

    # 6. 用户人工放行（保留退出码/尝试次数/放行原因，报告禁伪造通过，且拦截无警告直接合并）
    def test_6_manual_force_pass_requires_reason_records_audit_and_blocks_clean_merge(self):
        proj = self.dev_root / "manual_override_proj"
        proj.mkdir()
        (proj / "db.py").write_text("CONN = False\n", encoding="utf-8")
        hub = self._make_hub("h6", ("claude", "codex"))
        review_prompts: list[str] = []

        def claude_leader(prompt, workdir, **kw):
            if "现在做第一步：拆分计划" in prompt:
                return Result(
                    "done",
                    '```json\n{"subtasks":[{"title":"编写连接层","agent":"codex","instructions":"写 db.py","acceptance":"结构正确"}]}\n```',
                    "",
                    0.02,
                )
            if "现在验收子任务" in prompt:
                review_prompts.append(prompt)
                return Result("done", "验收：通过\n代码静态结构已核对（注：门禁由人工放行）。", "", 0.02)
            return Result("done", "## 交付物\n- db.py\n## 未验证 / 风险\n- 门禁未通过，由人工放行", "", 0.02)

        hub.adapters["claude"].run = claude_leader
        hub.adapters["codex"].run = lambda p, w, **kw: (
            (kw["project_dir"] / "db.py").write_text("CONN = 'needs_live_pg'\n", encoding="utf-8"),
            Result("done", "已完成连接层代码", "", 0.02),
        )[1]
        try:
            tid = hub.create_task(
                "人工放行审计闭环",
                "编写 db.py",
                ["claude", "codex"],
                "leader",
                leader="claude",
                confirm_steps=False,
                project_dir=str(proj),
                use_worktree=True,
                verify_cmd=f"{sys.executable} -c 'import sys; print(\"PG offline\"); sys.exit(9)'",
            )
            self._drain(hub, tid)
            t_wait = self._task(hub, tid)
            self.assertEqual(t_wait["pending_kind"], "verify_failed")

            # Empty reason MUST be rejected
            with self.assertRaises(ValueError):
                hub.step_action(tid, "force_pass", "   ")

            # Explicit reason records override and resumes Leader review with warning
            hub.step_action(tid, "force_pass", "本地未启动 PostgreSQL 实例，仅放行静态代码")
            self._drain(hub, tid)
            self.assertTrue(review_prompts)
            self.assertIn("已由用户带警告人工放行", review_prompts[-1])
            self.assertIn("不得写成测试通过", review_prompts[-1])

            t_done = self._task(hub, tid)
            self.assertEqual(t_done["status"], "done")
            plan_done = json.loads(t_done["plan"])["subtasks"]
            self.assertTrue(plan_done[0]["verify_overridden"])

            # Even though task status is done, clean 1-click merge MUST STILL BE BLOCKED!
            gi = hub.task_git(tid)
            self.assertFalse(gi["can_merge"])
            self.assertTrue(gi["can_force_merge"])
            self.assertTrue(gi["verify_gate"]["failed"])
            self.assertTrue(gi["verify_gate"]["overridden"])
            with self.assertRaises(ValueError):
                hub.task_git_action(tid, {"action": "merge"})

            # Force merge records merged_unverified
            fm = hub.task_git_action(tid, {"action": "merge", "force": True, "reason": "确认离线合并"})
            self.assertEqual(fm["merge_status"], "merged_unverified")
            self.assertEqual(self._task(hub, tid)["merge_status"], "merged_unverified")
        finally:
            hub.close()

    # 7. HTTP/UI 冒烟测试（验证前端页面服务及 HTTP 门禁拦截状态码）
    def test_7_http_smoke_ui_and_gate_endpoints(self):
        proj = self.dev_root / "http_smoke_proj"
        proj.mkdir()
        (proj / "app.py").write_text("READY = False\n", encoding="utf-8")
        hub = self._make_hub("h7", ("codex",))
        hub.adapters["codex"].run = lambda p, w, **kw: (
            (kw["project_dir"] / "app.py").write_text("READY = False\n", encoding="utf-8"),
            Result("done", "已提交", "", 0.02),
        )[1]
        H = type("SmokeHandler", (Handler,), {"hub": hub, "log_message": lambda *a: None})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            with urllib.request.urlopen(f"{base}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("verifyFailedPanel", html)
                self.assertIn("暂无合格方案", html)
            tid = hub.create_task(
                "HTTP门禁冒烟",
                "验证接口拦截",
                ["codex"],
                "pipeline",
                project_dir=str(proj),
                use_worktree=True,
                verify_cmd=f"{sys.executable} -c 'import sys; sys.exit(5)'",
            )
            self._drain(hub, tid)
            # Unforced merge over HTTP MUST return 400
            req_merge = urllib.request.Request(
                f"{base}/api/tasks/{tid}/git",
                data=json.dumps({"action": "merge"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_merge)
            try:
                self.assertEqual(ctx.exception.code, 400)
            finally:
                ctx.exception.close()
            # Force pass over HTTP WITH reason returns 200
            req_fp = urllib.request.Request(
                f"{base}/api/tasks/{tid}/step",
                data=json.dumps({"action": "force_pass", "content": "冒烟测试人工放行"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_fp) as r_fp:
                self.assertEqual(r_fp.status, 200)
                self.assertEqual(self._task(hub, tid)["status"], "done")
        finally:
            srv.shutdown()
            srv.server_close()
            hub.close()

    # 8. 问题 1 回归（普通任务）：Worktree 通过验收后手工改坏或回滚，旧通过记录立即过期失效；重新验收后恢复正常合并
    def test_8_stale_verify_invalidated_on_worktree_edit_or_rollback_and_reverify_recovers(self):
        proj = self.dev_root / "stale_pipe"
        proj.mkdir()
        (proj / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        hub = self._make_hub("h8", ("codex",))
        hub.adapters["codex"].run = lambda p, w, **kw: (
            (kw["project_dir"] / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8"),
            Result("done", "已完成加法实现", "", 0.02),
        )[1]
        try:
            tid = hub.create_task(
                "验收过期拦截测试",
                "实现 add(2, 3) == 5",
                ["codex"],
                "pipeline",
                project_dir=str(proj),
                use_worktree=True,
                verify_cmd=f"{sys.executable} -c 'import calc, sys; sys.exit(0 if calc.add(2, 3) == 5 else 4)'",
            )
            self._drain(hub, tid)
            t = self._task(hub, tid)
            self.assertEqual(t["status"], "done")
            wt_dir = Path(t["worktree_dir"])

            # Baseline: untouched verified worktree is eligible for clean merge
            gi_ok = hub.task_git(tid)
            self.assertTrue(gi_ok["verify_gate"]["passed"])
            self.assertFalse(gi_ok["verify_gate"]["stale"])
            self.assertTrue(gi_ok["can_merge"])
            self.assertTrue(gi_ok["can_reverify"])

            # Repro 1a: Manually break calc.py inside worktree AFTER verify_cmd passed
            (wt_dir / "calc.py").write_text("def add(a, b):\n    return -999\n", encoding="utf-8")
            gi_stale = hub.task_git(tid)
            self.assertFalse(gi_stale["verify_gate"]["passed"])
            self.assertTrue(gi_stale["verify_gate"]["failed"])
            self.assertTrue(gi_stale["verify_gate"]["stale"])
            self.assertIn("需要重新验收", gi_stale["verify_gate"]["stale_reason"])
            self.assertFalse(gi_stale["can_merge"])
            self.assertTrue(gi_stale["can_reverify"])
            self.assertTrue(gi_stale["can_force_merge"])
            # Task detail snapshot also exposes live stale status for Launchpad UI
            self.assertTrue(self._task(hub, tid)["verify_gate"]["stale"])

            # Normal merge MUST be blocked!
            with self.assertRaises(ValueError) as ctx_m:
                hub.task_git_action(tid, {"action": "merge"})
            self.assertIn("重新", str(ctx_m.exception))

            # Reverify while still broken records real failure (exit 4) and still blocks merge
            rv_fail = hub.task_git_action(tid, {"action": "reverify"})
            self.assertFalse(rv_fail["passed"])
            self.assertEqual(rv_fail["verify"]["exit_code"], 4)
            self.assertFalse(rv_fail["verify_gate"]["stale"])
            self.assertFalse(hub.task_git(tid)["can_merge"])

            # Fix file in worktree and reverify -> passes again!
            (wt_dir / "calc.py").write_text("def add(a, b):\n    return a + b  # fixed\n", encoding="utf-8")
            rv_ok = hub.task_git_action(tid, {"action": "reverify"})
            self.assertTrue(rv_ok["passed"])
            self.assertTrue(rv_ok["verify_gate"]["passed"])
            self.assertFalse(rv_ok["verify_gate"]["stale"])
            self.assertTrue(hub.task_git(tid)["can_merge"])

            # Repro 1b: Git rollback to base_commit also invalidates previous passed verify_result!
            hub.task_git_action(tid, {"action": "rollback", "commit": gi_ok["base_commit"]})
            gi_rb = hub.task_git(tid)
            self.assertTrue(gi_rb["verify_gate"]["stale"])
            self.assertFalse(gi_rb["verify_gate"]["passed"])
            self.assertFalse(gi_rb["can_merge"])
            with self.assertRaises(ValueError):
                hub.task_git_action(tid, {"action": "merge"})

            # Restore valid implementation, reverify green, and perform normal clean merge
            (wt_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            self.assertTrue(hub.task_git_action(tid, {"action": "reverify"})["passed"])
            merged = hub.task_git_action(tid, {"action": "merge"})
            self.assertEqual(merged["merge_status"], "merged")
            self.assertIn("return a + b", (proj / "calc.py").read_text(encoding="utf-8"))
        finally:
            hub.close()

    # 9. 问题 1 回归（竞技场）：选手通过门禁后 Worktree 被篡改，拦截推荐/指定采纳与 Git 合并，重验通过后可正常采纳
    def test_9_arena_stale_verify_blocks_adoption_and_merge_until_reverified(self):
        proj = self.dev_root / "stale_arena"
        proj.mkdir()
        (proj / "val.py").write_text("V = 0\n", encoding="utf-8")
        hub = self._make_hub("h9", ("claude", "codex"))

        def contender_fn(name):
            def _run(prompt, workdir, **kw):
                if "你是本场【同题竞技场】的裁判" in prompt:
                    return Result("done", "推荐方案：claude\n| 参赛者 | 正确性 | 需求覆盖 | 测试结果 | 回归风险 |\n|---|---|---|---|---|\n| claude | 优 | 完整 | 通过 | 低 |", "", 0.02)
                (kw["project_dir"] / "val.py").write_text("V = 10\n", encoding="utf-8")
                return Result("done", f"{name} 完成 V=10", "", 0.02)
            return _run

        hub.adapters["claude"].run = contender_fn("claude")
        hub.adapters["codex"].run = contender_fn("codex")
        try:
            tid = hub.create_task(
                "竞技场验收过期拦截",
                "实现 val.V == 10",
                ["claude", "codex"],
                "arena",
                leader="claude",
                project_dir=str(proj),
                verify_cmd=f"{sys.executable} -c 'import val, sys; sys.exit(0 if val.V == 10 else 6)'",
            )
            self._drain(hub, tid)
            t = self._task(hub, tid)
            meta = json.loads(t["arena_meta"])
            self.assertEqual(meta["recommended"], "claude")
            claude_wt = Path(meta["slots"]["claude"]["worktree_dir"])

            # Break claude's worktree AFTER Judge recommended claude
            (claude_wt / "val.py").write_text("V = -1\n", encoding="utf-8")
            gi_c = hub.task_git(tid, "claude")
            self.assertTrue(gi_c["verify_gate"]["stale"])
            self.assertFalse(gi_c["verify_gate"]["passed"])
            self.assertFalse(gi_c["can_merge"])

            # Recommend adoption, explicit answer adoption, and unforced git merge MUST all fail!
            with self.assertRaises(ValueError) as e1:
                hub.step_action(tid, "recommend", "")
            self.assertIn("过期", str(e1.exception))
            with self.assertRaises(ValueError) as e2:
                hub.step_action(tid, "answer", "claude")
            self.assertIn("过期", str(e2.exception))
            with self.assertRaises(ValueError):
                hub.task_git_action(tid, {"action": "merge", "agent": "claude"})
            self.assertEqual(self._task(hub, tid)["status"], "waiting_user")

            # Reverify claude while broken marks claude unqualified
            rv_bad = hub.step_action(tid, "reverify", target_agent="claude")
            self.assertNotIn("claude", rv_bad["qualified"])
            self.assertIn("codex", rv_bad["qualified"])

            # Fix claude's worktree, reverify claude -> passes -> normal adoption succeeds cleanly!
            (claude_wt / "val.py").write_text("V = 10\n", encoding="utf-8")
            rv_good = hub.step_action(tid, "reverify", target_agent="claude")
            self.assertIn("claude", rv_good["qualified"])
            hub.step_action(tid, "answer", "claude")
            t_done = self._task(hub, tid)
            self.assertEqual(t_done["status"], "done")
            self.assertEqual(t_done["merge_status"], "merged")
            self.assertEqual((proj / "val.py").read_text(encoding="utf-8"), "V = 10\n")
        finally:
            hub.close()

    # 10. 问题 2 回归：严禁普通采纳或人工放行执行失败/取消/运行中的竞技场选手，同时保留正常完成选手的采纳
    def test_10_arena_rejects_adopting_or_force_passing_failed_cancelled_or_running_contender(self):
        proj = self.dev_root / "arena_exec_fail"
        proj.mkdir()
        (proj / "feature.py").write_text("OK = 0\n", encoding="utf-8")
        hub = self._make_hub("h10", ("claude", "codex"))

        # 10a. No verify_cmd configured: claude crashes (failed), codex succeeds (done)
        def claude_fail_worker_but_judge_ok(prompt, workdir, **kw):
            if "你是本场【同题竞技场】的裁判" in prompt:
                # Even if Judge erroneously tries to recommend failed claude, platform must ignore & block!
                return Result("done", "推荐方案：claude\n对比表略", "", 0.02)
            # Partial dirty write before crashing!
            (kw["project_dir"] / "feature.py").write_text("OK = 'partial_crash'\n", encoding="utf-8")
            return Result("failed", "", "Process crashed with SIGABRT", 0.02)

        hub.adapters["claude"].run = claude_fail_worker_but_judge_ok
        hub.adapters["codex"].run = lambda p, w, **kw: (
            (kw["project_dir"] / "feature.py").write_text("OK = 1\n", encoding="utf-8"),
            Result("done", "codex 已完成交付", "", 0.02),
        )[1]
        try:
            tid = hub.create_task(
                "无门禁失败选手拦截",
                "将 feature.OK 改为 1",
                ["claude", "codex"],
                "arena",
                leader="claude",
                project_dir=str(proj),
            )
            self._drain(hub, tid)
            t = self._task(hub, tid)
            self.assertEqual(t["status"], "waiting_user")
            meta = json.loads(t["arena_meta"])
            self.assertEqual(meta["slots"]["claude"]["status"], "failed")
            self.assertEqual(meta["slots"]["codex"]["status"], "done")
            self.assertEqual(meta["recommended"], "")

            # Direct step_action("answer", "claude") MUST be rejected!
            with self.assertRaises(ValueError) as ctx_ans:
                hub.step_action(tid, "answer", "claude")
            self.assertIn("未完成执行", str(ctx_ans.exception))

            # Direct force_pass on failed claude MUST also be rejected!
            with self.assertRaises(ValueError) as ctx_fp:
                hub.step_action(tid, "force_pass", "试图把执行失败当门禁失败放行", target_agent="claude")
            self.assertIn("未完成执行", str(ctx_fp.exception))

            # Direct git merge (even with force=True) on failed claude MUST also be rejected!
            gi_claude = hub.task_git(tid, "claude")
            self.assertFalse(gi_claude["can_merge"])
            self.assertFalse(gi_claude["can_force_merge"])
            with self.assertRaises(ValueError):
                hub.task_git_action(tid, {"action": "merge", "agent": "claude", "force": True, "reason": "强行合并崩溃代码"})

            # Task must remain waiting_user with untouched main project_dir
            self.assertEqual(self._task(hub, tid)["status"], "waiting_user")
            self.assertEqual((proj / "feature.py").read_text(encoding="utf-8"), "OK = 0\n")

            # Normal adoption of codex (who genuinely completed status='done') succeeds cleanly!
            hub.step_action(tid, "answer", "codex")
            t_ok = self._task(hub, tid)
            self.assertEqual(t_ok["status"], "done")
            self.assertEqual(t_ok["merge_status"], "merged")
            self.assertEqual(json.loads(t_ok["arena_meta"])["winner"], "codex")
            self.assertEqual((proj / "feature.py").read_text(encoding="utf-8"), "OK = 1\n")

            # 10b. With verify_cmd configured: claude failed execution (or cancelled/running), codex finished execution but failed gate
            proj2 = self.dev_root / "arena_exec_vs_gate"
            proj2.mkdir()
            (proj2 / "mod.py").write_text("X = 0\n", encoding="utf-8")
            tid2 = hub.create_task(
                "区分执行未完成与门禁未过",
                "修改 mod.X == 99",
                ["claude", "codex"],
                "arena",
                leader="claude",
                project_dir=str(proj2),
                verify_cmd=f"{sys.executable} -c 'import mod, sys; sys.exit(0 if mod.X == 99 else 2)'",
            )
            self._drain(hub, tid2, max_steps=20)
            # Failed claude CANNOT be force_passed even when verify_cmd is configured!
            with self.assertRaises(ValueError) as ctx_fp2:
                hub.step_action(tid2, "force_pass", "试图放行未跑完的选手", target_agent="claude")
            self.assertIn("未完成执行", str(ctx_fp2.exception))

            # Simulate cancelled / running message status and verify backend still blocks adoption & force_pass
            for bad_st in ("cancelled", "running"):
                hub.db.execute(
                    "UPDATE messages SET status=? WHERE task_id=? AND kind='arena_work' AND to_agent='claude'",
                    (bad_st, tid2),
                )
                with self.assertRaises(ValueError):
                    hub.step_action(tid2, "answer", "claude")
                with self.assertRaises(ValueError):
                    hub.step_action(tid2, "force_pass", "放行取消或运行中选手", target_agent="claude")

            # Meanwhile codex DID finish execution (status='done') and only failed verify_cmd -> force_pass with reason is allowed and marks merged_unverified
            hub.step_action(tid2, "force_pass", "codex 已完成代码交付，仅因门禁断言待补而人工放行", target_agent="codex")
            t2_done = self._task(hub, tid2)
            self.assertEqual(t2_done["status"], "done")
            self.assertEqual(t2_done["merge_status"], "merged_unverified")
            self.assertEqual(json.loads(t2_done["arena_meta"])["winner"], "codex")
        finally:
            hub.close()

    # 11. UI 状态文案回归：覆盖「未配置、通过、过期、人工放行」（含合并前/后 & 中英文），严禁未配门禁误报“验收通过/合格交付”
    def test_11_ui_status_copy_never_claims_verified_when_gate_unconfigured_across_all_4_states(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        hub = self._make_hub("h11", ("codex",))
        hub.adapters["codex"].run = lambda p, w, **kw: (
            (kw["project_dir"] / "mod.py").write_text("VAL = 1\n", encoding="utf-8"),
            Result("done", "已完成修改", "", 0.02),
        )[1]
        try:
            def mk_proj(name: str) -> Path:
                p = self.dev_root / name
                p.mkdir()
                (p / "mod.py").write_text("VAL = 0\n", encoding="utf-8")
                return p

            # 1) 未配置门禁（合并前 & 合并后）
            tid_unconf = hub.create_task("无门禁Worktree", "改 VAL=1", ["codex"], "pipeline", project_dir=str(mk_proj("p_unconf")), use_worktree=True, verify_cmd="")
            self._drain(hub, tid_unconf)
            snap_unconf_pre = hub.snapshot(tid_unconf)
            git_unconf_pre = hub.task_git(tid_unconf)
            self.assertFalse(git_unconf_pre["verify_gate"]["configured"])
            hub.task_git_action(tid_unconf, {"action": "merge"})
            snap_unconf_post = hub.snapshot(tid_unconf)
            git_unconf_post = hub.task_git(tid_unconf)
            self.assertFalse(git_unconf_post["verify_gate"]["configured"])

            # 2) 配置门禁且通过（合并前 & 合并后）
            ok_cmd = f"{sys.executable} -c 'import mod; assert mod.VAL == 1'"
            tid_pass = hub.create_task("门禁通过Worktree", "改 VAL=1", ["codex"], "pipeline", project_dir=str(mk_proj("p_pass")), use_worktree=True, verify_cmd=ok_cmd)
            self._drain(hub, tid_pass)
            snap_pass_pre = hub.snapshot(tid_pass)
            git_pass_pre = hub.task_git(tid_pass)
            self.assertTrue(git_pass_pre["verify_gate"]["passed"])
            hub.task_git_action(tid_pass, {"action": "merge"})
            snap_pass_post = hub.snapshot(tid_pass)
            git_pass_post = hub.task_git(tid_pass)
            self.assertTrue(git_pass_post["verify_gate"]["passed"])

            # 3) 验收已过期（通过后手工改动工作区文件）
            tid_stale = hub.create_task("门禁过期Worktree", "改 VAL=1", ["codex"], "pipeline", project_dir=str(mk_proj("p_stale")), use_worktree=True, verify_cmd=ok_cmd)
            self._drain(hub, tid_stale)
            wt_stale = Path(self._task(hub, tid_stale)["worktree_dir"])
            (wt_stale / "mod.py").write_text("VAL = 999\n", encoding="utf-8")
            snap_stale = hub.snapshot(tid_stale)
            git_stale = hub.task_git(tid_stale)
            self.assertTrue(git_stale["verify_gate"]["stale"])

            # 4) 人工放行（未合并 & 强行合并后）
            fail_cmd = f"{sys.executable} -c 'import sys; sys.exit(7)'"
            tid_ov = hub.create_task("人工放行Worktree", "改 VAL=1", ["codex"], "pipeline", project_dir=str(mk_proj("p_ov")), use_worktree=True, verify_cmd=fail_cmd)
            self._drain(hub, tid_ov)
            hub.step_action(tid_ov, "force_pass", "离线环境人工放行")
            snap_ov_pre = hub.snapshot(tid_ov)
            git_ov_pre = hub.task_git(tid_ov)
            hub.task_git_action(tid_ov, {"action": "merge", "force": True, "reason": "确认离线强行合并"})
            snap_ov_post = hub.snapshot(tid_ov)
            git_ov_post = hub.task_git(tid_ov)

            cases = {
                "unconf_pre": {"task": next(t for t in snap_unconf_pre["tasks"] if t["id"] == tid_unconf), "messages": snap_unconf_pre["messages"], "git": git_unconf_pre},
                "unconf_post": {"task": next(t for t in snap_unconf_post["tasks"] if t["id"] == tid_unconf), "messages": snap_unconf_post["messages"], "git": git_unconf_post},
                "pass_pre": {"task": next(t for t in snap_pass_pre["tasks"] if t["id"] == tid_pass), "messages": snap_pass_pre["messages"], "git": git_pass_pre},
                "pass_post": {"task": next(t for t in snap_pass_post["tasks"] if t["id"] == tid_pass), "messages": snap_pass_post["messages"], "git": git_pass_post},
                "stale": {"task": next(t for t in snap_stale["tasks"] if t["id"] == tid_stale), "messages": snap_stale["messages"], "git": git_stale},
                "ov_pre": {"task": next(t for t in snap_ov_pre["tasks"] if t["id"] == tid_ov), "messages": snap_ov_pre["messages"], "git": git_ov_pre},
                "ov_post": {"task": next(t for t in snap_ov_post["tasks"] if t["id"] == tid_ov), "messages": snap_ov_post["messages"], "git": git_ov_post},
            }

            html_path = Path(__file__).resolve().parents[1] / "static" / "index.html"
            html_src = html_path.read_text(encoding="utf-8")
            script_src = re.findall(r"<script>(.*)</script>", html_src, re.S)[-1]

            # Extract the real production UI functions from static/index.html and run them in Node across zh & en
            harness = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const src = fs.readFileSync(process.argv[3], 'utf8');
function sliceFn(name) {
  const start = src.indexOf('function ' + name + '(');
  const asyncStart = src.indexOf('async function ' + name + '(');
  const pos = asyncStart >= 0 && (start < 0 || asyncStart < start) ? asyncStart : start;
  if (pos < 0) throw new Error('Missing fn ' + name);
  let depth = 0, i = src.indexOf('{', pos), inStr = '', esc = false;
  for (; i < src.length; i++) {
    const ch = src[i];
    if (inStr) { if (esc) esc = false; else if (ch === '\\') esc = true; else if (ch === inStr) inStr = ''; continue; }
    if (ch === "'" || ch === '"' || ch === '`') { inStr = ch; continue; }
    if (ch === '{') depth++;
    else if (ch === '}') { depth--; if (depth === 0) return src.slice(pos, i + 1); }
  }
  throw new Error('Unclosed fn ' + name);
}
function mkEl(tag='div', text='', cls='') {
  return {
    tag, textContent: String(text || ''), className: cls || '', hidden: false, disabled: false, value: '',
    style: {}, dataset: {}, children: [],
    setAttribute() {}, addEventListener() {}, scrollIntoView() {}, focus() {},
    append(...xs) { for (const x of xs) if (x != null) this.children.push(typeof x === 'string' ? mkEl('#text', x) : x); },
    replaceChildren(...xs) { this.children = []; this.append(...xs); },
    querySelectorAll() { return []; },
    fullText() { return [this.textContent, ...this.children.map(c => c.fullText ? c.fullText() : String(c.textContent || ''))].filter(Boolean).join(' '); }
  };
}
const els = {};
const $ = id => (els[id] || (els[id] = mkEl('div')));
const document = { createElement: t => mkEl(t), createTextNode: t => mkEl('#text', t) };
const node = (tag, text, cls) => mkEl(tag, text, cls);
const badge = st => mkEl('span', st, 'status-pill');
const dn = x => x;
const esc = s => String(s || '');
const arenaOf = t => JSON.parse(t.arena_meta || '{}');
const planOf = t => (JSON.parse(t.plan || '{}').subtasks || []);
const renderDiffView = () => {};
const openFilesDialog = () => {};
const openGitReview = () => {};
const openDirPicker = () => {};
const api = async () => ({});
const refresh = async () => {};
let curLang = 'zh', launchpadEl = null, stepPanelEl = null, detailVersion = '', gitTaskId = 'tid', gitAgent = '', lastGitData = null, currentGitMock = null;
const fetch = async () => ({ ok: true, json: async () => currentGitMock });
const mountInheritPicker = () => ({ getSelected: () => [], setSelected() {}, reset() {}, sync() {}, render() {}, notify() {} });

eval([
  sliceFn('isGitGateVerifiedPass'),
  sliceFn('isTaskGateVerifiedPass'),
  sliceFn('taskHasUnpassedGate'),
  sliceFn('renderTaskStatusBanner'),
  sliceFn('launchpadPanel'),
  sliceFn('loadGitReview'),
].join('\n'));

function detailMergePillText(t) {
  const vPass = isTaskGateVerifiedPass(t);
  if (t.merge_status === 'merged') return vPass ? (curLang === 'en' ? '✓ Verified & Merged' : '✓ 合格交付已合并') : (curLang === 'en' ? '✓ Merged (No Auto-Check)' : '✓ 已合并（未配置自动验收）');
  if (t.merge_status === 'merged_unverified') return curLang === 'en' ? '⚠️ Merged (Manual Override)' : '⚠️ 已人工放行合并（未验证）';
  return '';
}

(async () => {
  const out = {};
  for (const [k, item] of Object.entries(payload)) {
    out[k] = {};
    for (const lang of ['zh', 'en']) {
      curLang = lang; launchpadEl = null; currentGitMock = item.git;
      for (const key of Object.keys(els)) delete els[key];
      renderTaskStatusBanner(item.task, { messages: item.messages });
      const lp = launchpadPanel(item.task, { messages: item.messages });
      await loadGitReview();
      out[k][lang] = {
        bannerClass: $('taskStatusBanner').className,
        bannerText: $('taskStatusBanner').fullText(),
        mergePill: detailMergePillText(item.task),
        lpText: lp.fullText(),
        gitBarText: $('gitSummaryBar').fullText(),
        gitNoteText: $('gitActionNote').fullText(),
        gitMergeBtn: $('gitMergeBtn').hidden ? '' : $('gitMergeBtn').textContent,
        gitForceBtn: $('gitForceMergeBtn').hidden ? '' : $('gitForceMergeBtn').textContent,
      };
    }
  }
  console.log(JSON.stringify(out));
})();
"""
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                data_f = td_p / "cases.json"
                src_f = td_p / "script.js"
                run_f = td_p / "harness.js"
                data_f.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
                src_f.write_text(script_src, encoding="utf-8")
                run_f.write_text(harness, encoding="utf-8")
                proc = subprocess.run([node_bin, str(run_f), str(data_f), str(src_f)], capture_output=True, text=True, check=True, timeout=20)
                rendered = json.loads(proc.stdout)

            # Forbidden false-positive verified strings whenever gate is NOT configured+passed+fresh
            forbidden_zh = ("验收通过", "门禁通过", "合格交付", "合格已合并")
            forbidden_en = ("Verified", "Auto-check passed", "Merged Cleanly")

            for key in ("unconf_pre", "unconf_post", "stale", "ov_pre", "ov_post"):
                zh_all = " | ".join(rendered[key]["zh"].values())
                en_all = " | ".join(rendered[key]["en"].values())
                for bad in forbidden_zh:
                    self.assertNotIn(bad, zh_all, f"{key} zh falsely claimed '{bad}': {zh_all}")
                for bad in forbidden_en:
                    self.assertNotIn(bad, en_all, f"{key} en falsely claimed '{bad}': {en_all}")

            # 1) Unconfigured gate assertions (zh + en, pre-merge & post-merge)
            self.assertIn("tone-neutral", rendered["unconf_pre"]["zh"]["bannerClass"])
            self.assertIn("待审阅合并（未配置自动验收）", rendered["unconf_pre"]["zh"]["bannerText"])
            self.assertIn("未配置自动验收", rendered["unconf_pre"]["zh"]["gitBarText"])
            self.assertIn("未配置自动验收", rendered["unconf_pre"]["zh"]["gitMergeBtn"])
            self.assertIn("Ready to Review & Merge", rendered["unconf_pre"]["en"]["bannerText"])
            self.assertIn("No Auto-Check Configured", rendered["unconf_pre"]["en"]["gitBarText"])
            self.assertIn("Merge (No Auto-Check)", rendered["unconf_pre"]["en"]["gitMergeBtn"])

            self.assertIn("已合并（未配置自动验收）", rendered["unconf_post"]["zh"]["bannerText"])
            self.assertEqual(rendered["unconf_post"]["zh"]["mergePill"], "✓ 已合并（未配置自动验收）")
            self.assertIn("已合并（未配置自动验收）", rendered["unconf_post"]["zh"]["gitBarText"])
            self.assertIn("Merged (No Auto-Check)", rendered["unconf_post"]["en"]["bannerText"])
            self.assertEqual(rendered["unconf_post"]["en"]["mergePill"], "✓ Merged (No Auto-Check)")
            self.assertIn("Merged (No Auto-Check)", rendered["unconf_post"]["en"]["gitBarText"])

            # 2) Configured & passed gate assertions (zh + en, pre-merge & post-merge)
            self.assertIn("tone-pass", rendered["pass_pre"]["zh"]["bannerClass"])
            self.assertIn("验收通过 · 合格待交付", rendered["pass_pre"]["zh"]["bannerText"])
            self.assertIn("门禁通过", rendered["pass_pre"]["zh"]["gitBarText"])
            self.assertIn("Verified · Ready to Merge", rendered["pass_pre"]["en"]["bannerText"])
            self.assertIn("Auto-check passed", rendered["pass_pre"]["en"]["gitBarText"])

            self.assertIn("合格交付 · 已合并", rendered["pass_post"]["zh"]["bannerText"])
            self.assertEqual(rendered["pass_post"]["zh"]["mergePill"], "✓ 合格交付已合并")
            self.assertIn("合格已合并", rendered["pass_post"]["zh"]["gitBarText"])
            self.assertIn("Verified · Merged", rendered["pass_post"]["en"]["bannerText"])
            self.assertEqual(rendered["pass_post"]["en"]["mergePill"], "✓ Verified & Merged")
            self.assertIn("Verified & Merged", rendered["pass_post"]["en"]["gitBarText"])

            # 3) Stale gate assertions
            self.assertIn("tone-stale", rendered["stale"]["zh"]["bannerClass"])
            self.assertIn("验收已过期", rendered["stale"]["zh"]["bannerText"])
            self.assertIn("Verification Stale", rendered["stale"]["en"]["bannerText"])

            # 4) Manual override assertions
            self.assertIn("tone-override", rendered["ov_pre"]["zh"]["bannerClass"])
            self.assertIn("人工放行 · 门禁未过", rendered["ov_pre"]["zh"]["bannerText"])
            self.assertIn("Manual Override (Unverified)", rendered["ov_pre"]["en"]["bannerText"])
            self.assertIn("人工放行合并（未验证）", rendered["ov_post"]["zh"]["bannerText"])
            self.assertIn("Merged (Manual Override · Unverified)", rendered["ov_post"]["en"]["bannerText"])
        finally:
            hub.close()

    def test_12_arena_no_qualified_without_verify_cmd_bilingual_rendering(self):
        """Regression: Arena with verify_cmd='' and arena_meta.no_qualified=true must NEVER claim
        gate failure, unavailable reverify, or manual override, and arenaPanel must NOT assert
        'all AI failed execution' solely from no_qualified (zh & en)."""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        hub = self._make_hub("h12", ("claude", "codex", "gemini"))
        try:
            def mk_proj(name: str) -> Path:
                p = self.dev_root / name
                p.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=p, check=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=p, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=p, check=True)
                (p / "mod.py").write_text("VAL = 0\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=p, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=p, check=True)
                return p

            def writer_ok(tag: str, fname: str = "sol.py"):
                def fn(prompt, workdir, **kwargs):
                    if "裁判" in prompt:
                        return Result(
                            "done",
                            "推荐方案：暂无合格方案\n"
                            "| 参赛者 | 正确性 | 需求覆盖 | 测试结果 | 回归风险 |\n"
                            "|---|---|---|---|---|\n"
                            "| claude | 偏离需求 | 不完整 | 未配置 | 中 |\n"
                            "| codex | 偏离需求 | 不完整 | 未配置 | 中 |\n",
                            "",
                            0.02,
                        )
                    target_dir = kwargs.get("project_dir") or workdir
                    Path(target_dir, fname).write_text(f"# {tag}\n", encoding="utf-8")
                    return Result("done", f"{tag} completed", "", 0.02)
                return fn

            # 1) Real Hub end-to-end: verify_cmd='' + both contenders done + Judge says 暂无合格方案
            hub.adapters["claude"].run = writer_ok("A")
            hub.adapters["codex"].run = writer_ok("B")
            hub.adapters["gemini"].run = writer_ok("J")
            t_done_nq = hub.create_task(
                "Ungated Arena Judge NQ",
                "Solve problem",
                ["claude", "codex"],
                "arena",
                leader="gemini",
                project_dir=str(mk_proj("p_arena_done_nq")),
                verify_cmd="",
            )
            self._drain(hub, t_done_nq, max_steps=20)
            s1 = hub.snapshot(t_done_nq)
            t1 = next(x for x in s1["tasks"] if x["id"] == t_done_nq)
            self.assertEqual(t1["status"], "waiting_user")
            self.assertEqual(t1["pending_kind"], "arena")
            self.assertTrue(json.loads(t1["arena_meta"])["no_qualified"])

            # 2) Real Hub end-to-end: verify_cmd='' + 1 contender done, 1 contender failed + Judge says 暂无合格方案
            hub.adapters["claude"].run = writer_ok("A")
            hub.adapters["codex"].run = lambda prompt, workdir, **kw: Result("failed", "", "cli crash", 0.02)
            t_partial_id = hub.create_task(
                "Ungated Arena Partial NQ",
                "Solve problem",
                ["claude", "codex"],
                "arena",
                leader="gemini",
                project_dir=str(mk_proj("p_arena_partial_nq")),
                verify_cmd="",
            )
            self._drain(hub, t_partial_id, max_steps=20)
            s2 = hub.snapshot(t_partial_id)
            t2 = next(x for x in s2["tasks"] if x["id"] == t_partial_id)
            self.assertEqual(t2["pending_kind"], "arena")
            self.assertTrue(json.loads(t2["arena_meta"])["no_qualified"])

            # 3) Ungated Arena where all contenders have unfinished/failed execution state
            t3 = dict(t2)
            t3["id"] = "ungated_all_failed"
            m3 = json.loads(t3["arena_meta"])
            for c in m3["contenders"]:
                m3["slots"][c]["status"] = "failed"
            t3["arena_meta"] = json.dumps(m3, ensure_ascii=False)
            t3["arena_exec_ok"] = {"claude": False, "codex": False}

            # 4) Minimal/bare arena_meta={contenders:[...], slots:{}, no_qualified:true} without slot status
            t4 = dict(t1)
            t4["id"] = "ungated_bare_nq"
            t4["arena_meta"] = json.dumps({"contenders": ["claude", "codex"], "judge": "gemini", "slots": {}, "no_qualified": True})
            t4.pop("arena_exec_ok", None)

            # 5) Gated Arena control case: verify_cmd='false' -> all failed gate -> retains gate/reverify/override copy
            hub.adapters["codex"].run = writer_ok("B")
            t_gated_id = hub.create_task(
                "Gated Arena Failed Gate",
                "Solve problem",
                ["claude", "codex"],
                "arena",
                leader="gemini",
                project_dir=str(mk_proj("p_arena_gated_fail")),
                verify_cmd=f"{sys.executable} -c 'import sys; sys.exit(2)'",
            )
            self._drain(hub, t_gated_id, max_steps=20)
            s5 = hub.snapshot(t_gated_id)
            t5 = next(x for x in s5["tasks"] if x["id"] == t_gated_id)
            self.assertEqual(t5["pending_kind"], "arena")
            self.assertTrue(json.loads(t5["arena_meta"])["no_qualified"])

            cases = {
                "ungated_done_nq": {"task": t1, "messages": s1["messages"]},
                "ungated_partial_nq": {"task": t2, "messages": s2["messages"]},
                "ungated_all_failed": {"task": t3, "messages": s2["messages"]},
                "ungated_bare_nq": {"task": t4, "messages": s1["messages"]},
                "gated_failed": {"task": t5, "messages": s5["messages"]},
            }

            html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text("utf-8")
            script_src = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)[0]

            harness = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const src = fs.readFileSync(process.argv[3], 'utf8');

function sliceFn(name) {
  const idx = src.indexOf('function ' + name + '(');
  if (idx < 0) throw new Error('Missing fn ' + name);
  let depth = 0, started = false, i = idx;
  for (; i < src.length; i++) {
    const ch = src[i];
    if (ch === '{') { depth++; started = true; }
    else if (ch === '}') { depth--; if (started && depth === 0) return src.slice(idx, i + 1); }
  }
  throw new Error('Unclosed fn ' + name);
}

class FakeEl {
  constructor(tag = 'div', text = '', cls = '') {
    this.tag = tag;
    this.textContent = text || '';
    this.className = cls || '';
    this.hidden = false;
    this.disabled = false;
    this.placeholder = '';
    this.dataset = {};
    this.style = {};
    this.children = [];
  }
  append(...kids) {
    for (const k of kids) {
      if (k == null) continue;
      this.children.push(typeof k === 'string' ? new FakeEl('#text', k) : k);
    }
  }
  replaceChildren(...kids) { this.children = []; this.append(...kids); }
  querySelectorAll(tag) {
    const out = [];
    const walk = el => {
      for (const c of el.children || []) {
        if (c.tag === tag) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  fullText() {
    if (this.hidden) return '';
    return [this.textContent, ...this.children.map(c => c.fullText())].filter(Boolean).join(' ');
  }
}

const els = {};
const $ = id => (els[id] || (els[id] = new FakeEl('div')));
const node = (tag, text = '', cls = '') => new FakeEl(tag, text, cls);
const dn = x => x || '';
const avatarEl = (n, cls) => new FakeEl('span', '', cls);
const badge = s => new FakeEl('span', s, 'badge');
const arenaOf = t => { try { return JSON.parse(t.arena_meta || '{}') || {}; } catch (_) { return {}; } };
const openGitReview = () => {};
const openFilesDialog = () => {};
const api = async () => ({});
const refresh = async () => {};
let curLang = 'zh', stepPanelEl = null, detailVersion = '';
const ARENA_UNFINISHED_STATES = ['failed','cancelled','timeout','needs_login','running','queued'];

eval([
  sliceFn('isGitGateVerifiedPass'),
  sliceFn('isTaskGateVerifiedPass'),
  sliceFn('taskHasUnpassedGate'),
  sliceFn('taskStateLabel'),
  sliceFn('arenaStateSummary'),
  sliceFn('arenaPanel'),
  sliceFn('arenaDecisionPanel'),
  sliceFn('renderTaskStatusBanner'),
].join('\n'));

const out = {};
for (const [k, item] of Object.entries(payload)) {
  out[k] = {};
  for (const lang of ['zh', 'en']) {
    curLang = lang;
    stepPanelEl = null;
    for (const key of Object.keys(els)) delete els[key];
    renderTaskStatusBanner(item.task, { messages: item.messages });
    const ap = arenaPanel(item.task);
    const dp = arenaDecisionPanel(item.task, { messages: item.messages });
    out[k][lang] = {
      stateLabel: taskStateLabel(item.task),
      bannerText: $('taskStatusBanner').fullText(),
      arenaPanelText: ap.fullText(),
      decisionText: dp.fullText(),
      decisionButtons: dp.querySelectorAll('button').map(b => b.textContent),
      placeholders: dp.querySelectorAll('textarea').map(a => a.placeholder),
    };
  }
}
console.log(JSON.stringify(out));
"""
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                data_f, src_f, run_f = td_p / "cases.json", td_p / "script.js", td_p / "harness.js"
                data_f.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
                src_f.write_text(script_src, encoding="utf-8")
                run_f.write_text(harness, encoding="utf-8")
                proc = subprocess.run([node_bin, str(run_f), str(data_f), str(src_f)], capture_output=True, text=True, check=True, timeout=20)
                rendered = json.loads(proc.stdout)

            bad_gate_zh = ("未过门禁", "未通过自动验收", "未通过验收门禁", "重新运行验收", "重试验收", "人工放行", "合格方案")
            bad_gate_en = ("failed the gate", "failed auto-verification", "Failed Verification Gate", "Re-run check", "re-run check", "Re-run Verification", "override with reason", "Manual Override", "No Qualified")

            for key in ("ungated_done_nq", "ungated_partial_nq", "ungated_all_failed", "ungated_bare_nq"):
                r_zh = rendered[key]["zh"]
                r_en = rendered[key]["en"]
                zh_blob = " | ".join([r_zh["stateLabel"], r_zh["bannerText"], r_zh["arenaPanelText"], r_zh["decisionText"], *r_zh["decisionButtons"], *r_zh["placeholders"]])
                en_blob = " | ".join([r_en["stateLabel"], r_en["bannerText"], r_en["arenaPanelText"], r_en["decisionText"], *r_en["decisionButtons"], *r_en["placeholders"]])
                for bad in bad_gate_zh:
                    self.assertNotIn(bad, zh_blob, f"{key} zh falsely rendered gate/reverify/override copy '{bad}': {zh_blob}")
                for bad in bad_gate_en:
                    self.assertNotIn(bad, en_blob, f"{key} en falsely rendered gate/reverify/override copy '{bad}': {en_blob}")
                # Must state 暂无可采纳方案 / No Adoptable Solution in banner, arenaPanel, and decisionPanel
                self.assertIn("暂无可采纳方案", r_zh["bannerText"])
                self.assertIn("暂无可采纳方案", r_zh["arenaPanelText"])
                self.assertIn("暂无可采纳方案", r_zh["decisionText"])
                self.assertIn("No Adoptable Solution", r_en["bannerText"])
                self.assertIn("No adoptable solution", r_en["arenaPanelText"])
                self.assertIn("No Adoptable Solution", r_en["decisionText"])

            # arenaPanel must NEVER claim "all AI failed execution" when contenders finished or status is unknown
            for key in ("ungated_done_nq", "ungated_partial_nq", "ungated_bare_nq"):
                self.assertNotIn("均未完成执行", rendered[key]["zh"]["arenaPanelText"])
                self.assertNotIn("no contender completed execution", rendered[key]["en"]["arenaPanelText"])

            # Action guidance & buttons match actual contender states
            self.assertIn("人工检查", rendered["ungated_done_nq"]["zh"]["decisionText"])
            self.assertIn("manually", rendered["ungated_done_nq"]["en"]["decisionText"])
            self.assertTrue(any("人工检查后采纳 claude" in b for b in rendered["ungated_done_nq"]["zh"]["decisionButtons"]))
            self.assertTrue(any("Adopt claude After Manual Check" in b for b in rendered["ungated_done_nq"]["en"]["decisionButtons"]))

            self.assertTrue(any("重新执行" in b and "codex" in b for b in rendered["ungated_partial_nq"]["zh"]["decisionButtons"]))
            self.assertTrue(any("Re-run codex" in b for b in rendered["ungated_partial_nq"]["en"]["decisionButtons"]))
            self.assertTrue(any("人工检查后采纳 claude" in b for b in rendered["ungated_partial_nq"]["zh"]["decisionButtons"]))

            self.assertIn("均未完成执行", rendered["ungated_all_failed"]["zh"]["arenaPanelText"])
            self.assertTrue(all("采纳" not in b for b in rendered["ungated_all_failed"]["zh"]["decisionButtons"]))
            self.assertEqual(len(rendered["ungated_all_failed"]["zh"]["decisionButtons"]), 2)

            # Gated control case retains gate failure + reverify + manual override
            self.assertIn("暂无合格方案", rendered["gated_failed"]["zh"]["bannerText"])
            self.assertIn("No Qualified", rendered["gated_failed"]["en"]["bannerText"])
            self.assertTrue(any("重新运行验收门禁" in b for b in rendered["gated_failed"]["zh"]["decisionButtons"]))
            self.assertTrue(any("人工放行采纳" in b for b in rendered["gated_failed"]["zh"]["decisionButtons"]))
            self.assertTrue(any("Re-run Verification Gate" in b for b in rendered["gated_failed"]["en"]["decisionButtons"]))
            self.assertTrue(any("Manual Override" in b for b in rendered["gated_failed"]["en"]["decisionButtons"]))
        finally:
            hub.close()


if __name__ == "__main__":
    unittest.main()
