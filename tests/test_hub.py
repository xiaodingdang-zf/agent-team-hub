import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import Adapter, Result
from hub import BOUNDARY, Hub

FAKE = str(Path(__file__).with_name("fake_agent.py"))


def wait_terminal(hub, task_id, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        state = hub.snapshot(task_id)
        task = next(t for t in state["tasks"] if t["id"] == task_id)
        if task["status"] in ("done", "failed", "cancelled", "hop_limit"):
            return task, state["messages"]
        time.sleep(0.05)
    raise AssertionError("Task stuck without terminal state")


def wait_file(path, timeout=2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.exists():
            return path
        time.sleep(0.01)
    raise AssertionError(f"Artifact not written: {path}")


def wait_status(hub, task_id, wanted, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        state = hub.snapshot(task_id)
        task = next(t for t in state["tasks"] if t["id"] == task_id)
        if task["status"] == wanted: return task, state["messages"]
        if task["status"] in ("failed", "done", "hop_limit") and task["status"] != wanted:
            raise AssertionError(f"Unexpected status {task['status']}")
        time.sleep(.05)
    raise AssertionError(f"Task did not reach {wanted}")


class InboxPartialWriteTests(unittest.TestCase):
    """Scheduler disabled so _process_inbox runs only from the test thread."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        adapters = {n: Adapter(n, [sys.executable, FAKE], timeout=4) for n in ("fake_a", "fake_b")}
        self.hub = Hub(Path(self.tmp.name), adapters, start_scheduler=False)

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def test_partially_written_inbox_file_is_retried_not_rejected(self):
        root = Path(self.tmp.name) / "inbox"
        inbox = root / "partial.json"
        inbox.write_text('{"type": "task", "title": "par')
        self.hub._process_inbox()
        self.assertTrue(inbox.exists())
        self.assertFalse(list((root / "rejected").glob("*partial.json")))
        inbox.write_text(json.dumps({"type": "task", "title": "partial", "goal": "MODE=ok", "agents": ["fake_a"]}))
        self.hub._process_inbox()
        self.assertFalse(inbox.exists())
        self.assertTrue(list((root / "processed").glob("*partial.json")))

    def test_stale_invalid_inbox_file_is_still_rejected(self):
        root = Path(self.tmp.name) / "inbox"
        inbox = root / "broken.json"
        inbox.write_text("{not json")
        old = time.time() - 60
        os.utime(inbox, (old, old))
        self.hub._process_inbox()
        self.assertFalse(inbox.exists())
        self.assertTrue(list((root / "rejected").glob("*broken.json")))

class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        adapters = {n: Adapter(n, [sys.executable, FAKE], timeout=4) for n in ("fake_a", "fake_b")}
        adapters["manual"] = Adapter("manual", None)
        self.hub = Hub(Path(self.tmp.name), adapters)

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def task(self, mode, agents=None, style="pipeline"):
        return self.hub.create_task(mode, "MODE=" + mode, agents or ["fake_a"], style)

    def test_wal_and_normal_pipeline(self):
        self.assertEqual(self.hub.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        task, msgs = wait_terminal(self.hub, self.task("ok", ["fake_a", "fake_b"]))
        self.assertEqual(task["status"], "done")
        self.assertEqual([m["status"] for m in msgs], ["done", "done"])
        wait_file(Path(self.tmp.name) / "runs" / task["id"] / "thread.md")

    def test_pipeline_preserves_original_goal_at_each_step(self):
        self.hub.adapters["fake_c"] = Adapter("fake_c", [sys.executable, FAKE], timeout=1)
        with self.hub.lock:
            self.hub.db.execute("INSERT INTO agents(name,status,detail,checked_at) VALUES('fake_c','available','test',NULL)")
        goal = "MODE=ok; original target marker"
        tid = self.hub.create_task("three", goal, ["fake_a", "fake_b", "fake_c"], "pipeline")
        task, msgs = wait_terminal(self.hub, tid)
        self.assertEqual(task["status"], "done")
        self.assertEqual(len(msgs), 3)
        for step, msg in enumerate(msgs[1:], 2):
            self.assertIn(goal, msg["prompt"])
            self.assertIn(f"step {step}/3", msg["prompt"])
            self.assertIn("Previous agent response:", msg["prompt"])
            self.assertIn("OK", msg["prompt"])
            self.assertNotIn(".txt", msg["prompt"])
        self.assertNotIn("AGENTS.md", BOUNDARY)
        self.assertIn("Simplified Chinese", BOUNDARY)

    def test_task_title_reaches_pipeline_and_relay(self):
        for mode in ("pipeline", "relay"):
            tid = self.hub.create_task("TITLE_MARKER", "MODE=ok", ["fake_a", "fake_b"], mode)
            task, messages = wait_terminal(self.hub, tid)
            self.assertIn("Title: TITLE_MARKER", messages[0]["prompt"])
            self.assertIn("Goal: MODE=ok", messages[0]["prompt"])
            if mode == "pipeline": self.assertIn("Title: TITLE_MARKER", messages[1]["prompt"])
        tid = self.hub.create_task("TITLE_MARKER", "MODE=loop", ["fake_a", "fake_b"], "relay")
        _, messages = wait_terminal(self.hub, tid)
        self.assertIn("Title: TITLE_MARKER", messages[1]["prompt"])
        self.assertIn("Goal: MODE=loop", messages[1]["prompt"])

    def test_pipeline_response_truncation_keeps_head_and_tail(self):
        self.hub.close()
        self.hub = Hub(Path(self.tmp.name), {n: Adapter(n, [sys.executable, FAKE], timeout=1) for n in ("fake_a", "fake_b")}, start_scheduler=False)
        tid = self.hub.create_task("long", "MODE=ok", ["fake_a", "fake_b"], "pipeline")
        with self.hub.lock:
            task = self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            message = self.hub.db.execute("SELECT * FROM messages WHERE task_id=?", (tid,)).fetchone()
            output = "HEAD" + "x" * 9000 + "TAIL"
            self.hub._advance(task, message, output)
            prompt = self.hub.db.execute("SELECT prompt FROM messages WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (tid,)).fetchone()[0]
        self.assertIn("HEAD", prompt)
        self.assertIn("TAIL", prompt)
        self.assertIn("中间省略", prompt)
        self.assertNotIn(".txt", prompt)
        self.assertLess(len(prompt), 8500)

    def test_crash_no_retry(self):
        task, msgs = wait_terminal(self.hub, self.task("crash"))
        self.assertEqual((task["status"], msgs[0]["status"], msgs[0]["attempts"]), ("failed", "failed", 1))

    def test_empty_success_is_failed_without_retry(self):
        task, msgs = wait_terminal(self.hub, self.task("empty"))
        self.assertEqual((task["status"], msgs[0]["status"], msgs[0]["attempts"]), ("failed", "failed", 1))
        self.assertIn("empty output", msgs[0]["stderr_tail"])
        self.assertIn("fixture diagnostic", msgs[0]["stderr_tail"])

    def test_timeout_kills_group(self):
        self.hub.adapters["fake_a"].timeout = 0.8
        task, msgs = wait_terminal(self.hub, self.task("child"))
        self.assertEqual(msgs[0]["status"], "timeout")
        pid = int((Path(self.tmp.name) / "runs" / task["id"] / "child.pid").read_text())
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        # A killed child may briefly remain as a zombie; it cannot continue executing.
        if alive:
            import subprocess
            stat = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
            self.assertTrue(stat.startswith("Z"), stat)

    def test_killpg_permission_error_still_returns_timeout(self):
        adapter = Adapter("fake_a", [sys.executable, FAKE], timeout=0.2)
        with mock.patch("adapters.os.killpg", side_effect=PermissionError(1, "Operation not permitted")):
            result = adapter.run("MODE=child", Path(self.tmp.name) / "permission-timeout")
        self.assertEqual(result.status, "timeout")
        pid = int((Path(self.tmp.name) / "permission-timeout" / "child.pid").read_text())
        import subprocess
        stat = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
        self.assertTrue(not stat or stat.startswith("Z"), stat)

    def test_success_does_not_leave_descendant_running(self):
        task, msgs = wait_terminal(self.hub, self.task("spawn_exit"))
        self.assertEqual(msgs[0]["status"], "done")
        pid = int((Path(self.tmp.name) / "runs" / task["id"] / "child.pid").read_text())
        import subprocess
        stat = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
        self.assertTrue(not stat or stat.startswith("Z"), stat)

    def test_login_and_trust_pause(self):
        task, msgs = wait_terminal(self.hub, self.task("login"))
        self.assertEqual(msgs[0]["status"], "needs_login")
        self.assertEqual(msgs[0]["attempts"], 1)
        self.assertEqual(next(a for a in self.hub.snapshot()["agents"] if a["name"] == "fake_a")["status"], "needs_login")
        self.hub.adapters["fake_a"].auth_check = lambda: ("available", "manual recheck")
        status, detail = self.hub.adapters["fake_a"].auth_check()
        with self.hub.lock:
            self.hub.db.execute("UPDATE agents SET status=?,detail=? WHERE name='fake_a'", (status, detail))
        task, msgs = wait_terminal(self.hub, self.task("trust"))
        self.assertEqual(msgs[0]["status"], "needs_login")

    def test_success_with_login_words_stays_done(self):
        task, msgs = wait_terminal(self.hub, self.task("login_words_success"))
        self.assertEqual((task["status"], msgs[0]["status"]), ("done", "done"))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if next(a for a in self.hub.snapshot()["agents"] if a["name"] == "fake_a")["status"] != "busy":
                break
            time.sleep(0.05)
        self.assertEqual(next(a for a in self.hub.snapshot()["agents"] if a["name"] == "fake_a")["status"], "available")

    def test_result_is_committed_after_stop_requested(self):
        def finish_after_stop(*args, **kwargs):
            self.hub.stop_event.set()
            return Result("done", "completed before stop", "", 0.01)
        self.hub.adapters["fake_a"].run = finish_after_stop
        tid = self.task("ok")
        task, msgs = wait_terminal(self.hub, tid)
        self.assertEqual((task["status"], msgs[0]["status"]), ("done", "done"))
        self.assertIn("completed before stop", wait_file(Path(self.tmp.name) / "runs" / tid / "thread.md").read_text())

    def test_secret_absent_from_thread_and_artifact(self):
        secret = "TEST_ONLY_MINIMAX_SECRET_123456789"
        with mock.patch.dict(os.environ, {"MINIMAX_API_KEY": secret}):
            tid = self.task("envcheck")
            task, msgs = wait_terminal(self.hub, tid)
        self.assertEqual(task["status"], "done")
        self.assertEqual(msgs[0]["output"].strip(), "CLEAN")
        for path in (Path(msgs[0]["artifact_path"]), Path(self.tmp.name) / "runs" / tid / "thread.md"):
            self.assertNotIn(secret, wait_file(path).read_text())

    def test_stdin_closed_and_huge_output_bounded(self):
        task, msgs = wait_terminal(self.hub, self.task("stdin"))
        self.assertIn("EOF", msgs[0]["output"])
        task, msgs = wait_terminal(self.hub, self.task("huge"))
        self.assertEqual(task["status"], "failed")
        self.assertLess(len(msgs[0]["output"]), 4 * 1024 * 1024 + 100)
        self.assertIn("truncated", msgs[0]["output"])
        self.assertIn("Output exceeded", msgs[0]["stderr_tail"])

    def test_network_only_retries_twice(self):
        task, msgs = wait_terminal(self.hub, self.task("network"))
        self.assertEqual(task["status"], "done")
        self.assertEqual(msgs[0]["attempts"], 3)

    def test_provider_rejection_disables_agent(self):
        task, msgs = wait_terminal(self.hub, self.task("ineligible"))
        self.assertEqual((task["status"], msgs[0]["attempts"]), ("failed", 1))
        self.assertEqual(next(a for a in self.hub.snapshot()["agents"] if a["name"] == "fake_a")["status"], "unavailable")

    def test_per_agent_single_slot(self):
        start = time.monotonic()
        a, b = self.task("short_sleep"), self.task("short_sleep")
        wait_terminal(self.hub, a)
        wait_terminal(self.hub, b)
        self.assertGreaterEqual(time.monotonic() - start, .7)

    def test_health_checks_do_not_call_model(self):
        calls = []
        self.hub.adapters["fake_a"].run = lambda *args, **kwargs: calls.append(1)
        time.sleep(.7)
        self.assertFalse(calls)
        self.assertTrue(self.hub.snapshot()["heartbeat"])

    def test_eight_hop_loop_limit(self):
        task, msgs = wait_terminal(self.hub, self.task("loop", ["fake_a", "fake_b"], "relay"))
        self.assertEqual(task["status"], "hop_limit")
        self.assertEqual(len(msgs), 8)
        self.assertEqual(max(m["hop"] for m in msgs), 8)

    def test_manual_agent_rejected(self):
        with self.assertRaises(ValueError): self.task("ok", ["manual"])

    def test_inbox_and_cancel(self):
        inbox = Path(self.tmp.name) / "inbox" / "new.json"
        staging = inbox.with_suffix(".writing")
        staging.write_text(json.dumps({"type": "task", "title": "inbox", "goal": "MODE=ok", "agents": ["fake_a"]}))
        staging.replace(inbox)
        end = time.monotonic() + 15
        while time.monotonic() < end and not list((Path(self.tmp.name) / "inbox" / "processed").glob("*")): time.sleep(.05)
        self.assertTrue(list((Path(self.tmp.name) / "inbox" / "processed").glob("*")))
        tid = self.task("sleep")
        time.sleep(.1)
        self.hub.cancel(tid)
        task, _ = wait_terminal(self.hub, tid)
        self.assertEqual(task["status"], "cancelled")

    def test_inbox_append_during_run_is_not_lost(self):
        tid = self.task("short_sleep", ["fake_a", "fake_b"], "relay")
        end = time.monotonic() + 3
        while time.monotonic() < end:
            if self.hub.snapshot(tid)["messages"][0]["status"] == "running": break
            time.sleep(.01)
        self.hub.add_message(tid, "fake_b", "MODE=ok")
        task, msgs = wait_terminal(self.hub, tid)
        self.assertEqual(task["status"], "done")
        self.assertEqual([m["status"] for m in msgs], ["done", "done"])

    def test_discuss_waits_for_user_and_repeats_rounds(self):
        tid = self.hub.create_task("chat", "MODE=ok; discuss topic", ["fake_a", "fake_b"], "discuss", rounds=2)
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        self.assertEqual([(m["round"], m["speaker"], m["status"]) for m in msgs],
                         [(1, "fake_a", "done"), (1, "fake_b", "done"), (2, "fake_a", "done"), (2, "fake_b", "done")])
        self.assertTrue(all(m["visible_transcript_hash"] for m in msgs))
        self.hub.discuss_reply(tid, "继续：第一条补充")
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        self.assertEqual(task["round"], 3)
        self.assertIn("继续：第一条补充", msgs[-2]["prompt"])
        self.hub.discuss_reply(tid, "继续：第二条补充")
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        self.assertEqual(task["round"], 4)
        self.assertEqual(len([m for m in msgs if m["speaker"] != "多多哥"]), 8)
        self.hub.end_discussion(tid)
        self.assertEqual(next(t for t in self.hub.snapshot(tid)["tasks"] if t["id"] == tid)["status"], "done")
        self.assertIn("第二条补充", wait_file(Path(self.tmp.name) / "runs" / tid / "thread.md").read_text())

    def test_waiting_user_survives_restart_and_continues(self):
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=1)
        wait_status(self.hub, tid, "waiting_user")
        self.hub.close()
        self.hub = Hub(Path(self.tmp.name), {"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=1)})
        self.assertEqual(next(t for t in self.hub.snapshot(tid)["tasks"] if t["id"] == tid)["status"], "waiting_user")
        self.hub.discuss_reply(tid, "restart reply")
        task, messages = wait_status(self.hub, tid, "waiting_user")
        self.assertEqual(task["round"], 2)
        self.assertIn("restart reply", messages[-1]["prompt"])

    def test_unsupported_image_prompt_and_recent_only(self):
        self.hub.close()
        self.hub = Hub(Path(self.tmp.name), {"fake_a": Adapter("fake_a", [sys.executable, FAKE], timeout=1)}, start_scheduler=False)
        first = "1" * 32
        image = b"\x89PNG\r\n\x1a\n" + b"\0" * 4 + b"IHDR" + b"\0" * 8
        a = self.hub.upload(first, image, "image/png")
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=1, task_id=first, attachments=[a])
        b = self.hub.upload(tid, image, "image/png")
        self.hub.discuss_reply(tid, "newest", [b])
        self.assertEqual([p.name for p in self.hub.recent_images(tid, 1)], [a, b])
        self.assertEqual(self.hub.recent_images(tid, 2), [])
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND speaker='fake_a'", (tid,)).fetchone()[0]
        self.hub._execute(mid)
        prompt = self.hub.db.execute("SELECT prompt FROM messages WHERE id=?", (mid,)).fetchone()[0]
        self.assertIn("你看不到", prompt)
        self.assertIn("[图片 1 张]", prompt)
        thread = (Path(self.tmp.name) / "runs" / tid / "thread.md").read_text()
        self.assertIn(a, thread)
        self.assertIn(b, thread)

    def test_discuss_network_error_retries_once_then_fails(self):
        self.hub.close()
        adapter = Adapter("codex", [sys.executable, FAKE], timeout=600)
        self.hub = Hub(Path(self.tmp.name), {"codex": adapter}, start_scheduler=False)
        adapter.run = lambda prompt, workdir, **kw: Result("timeout", "", "ERROR: Reconnecting... 5/5\nIO error: tls handshake eof", 240)
        tid = "7" * 32
        self.hub.create_task("chat", "MODE=ok", ["codex"], "discuss", rounds=2, task_id=tid)
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND speaker='codex'", (tid,)).fetchone()[0]
        self.hub.db.execute("UPDATE messages SET attempts=1 WHERE id=?", (mid,))
        self.hub._execute(mid)
        row = self.hub.db.execute("SELECT status,stderr_tail FROM messages WHERE id=?", (mid,)).fetchone()
        self.assertEqual(row["status"], "queued")
        self.assertIn("自动重试", row["stderr_tail"])
        self.hub.db.execute("UPDATE messages SET attempts=2 WHERE id=?", (mid,))
        self.hub._execute(mid)
        self.assertEqual(self.hub.db.execute("SELECT status FROM messages WHERE id=?", (mid,)).fetchone()[0], "timeout")

    def test_discuss_plain_timeout_is_not_retried(self):
        self.hub.close()
        adapter = Adapter("codex", [sys.executable, FAKE], timeout=600)
        self.hub = Hub(Path(self.tmp.name), {"codex": adapter}, start_scheduler=False)
        adapter.run = lambda prompt, workdir, **kw: Result("timeout", "", "thinking...", 240)
        tid = "8" * 32
        self.hub.create_task("chat", "MODE=ok", ["codex"], "discuss", rounds=2, task_id=tid)
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND speaker='codex'", (tid,)).fetchone()[0]
        self.hub.db.execute("UPDATE messages SET attempts=1 WHERE id=?", (mid,))
        self.hub._execute(mid)
        self.assertEqual(self.hub.db.execute("SELECT status FROM messages WHERE id=?", (mid,)).fetchone()[0], "timeout")

    def test_rejoin_removed_agent(self):
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a", "fake_b"], "discuss", rounds=2)
        self.hub.db.execute("UPDATE tasks SET removed_agents=?,status='waiting_user' WHERE id=?", ('["fake_b"]', tid))
        self.hub.rejoin_agent(tid, "fake_b")
        self.assertEqual(self.hub.db.execute("SELECT removed_agents FROM tasks WHERE id=?", (tid,)).fetchone()[0], "[]")
        self.assertTrue(self.hub.db.execute("SELECT 1 FROM messages WHERE task_id=? AND speaker='系统' AND output LIKE '%拉回%'", (tid,)).fetchone())
        with self.assertRaises(ValueError): self.hub.rejoin_agent(tid, "fake_b")

    def test_discuss_images_only_in_posted_round_and_240_second_timeout(self):
        self.hub.close()
        adapter = Adapter("claude", [sys.executable, FAKE], timeout=600)
        self.hub = Hub(Path(self.tmp.name), {"claude": adapter}, start_scheduler=False)
        tid = "2" * 32
        image = b"\x89PNG\r\n\x1a\n" + b"\0" * 4 + b"IHDR" + b"\0" * 8
        name = self.hub.upload(tid, image, "image/png")
        calls = []
        def run(prompt, workdir, **kwargs):
            calls.append((prompt, kwargs))
            return Result("done", "图片意见", "", 0.01)
        adapter.run = run
        self.hub.create_task("chat", "MODE=ok", ["claude"], "discuss", rounds=1, task_id=tid, attachments=[name])
        first = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND speaker='claude'", (tid,)).fetchone()[0]
        self.hub._execute(first)
        self.hub.discuss_reply(tid, "下一轮不再贴图")
        second = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND speaker='claude' ORDER BY rowid DESC LIMIT 1", (tid,)).fetchone()[0]
        self.hub._execute(second)
        self.assertEqual(calls[0][1]["timeout"], 240)
        self.assertEqual([p.name for p in calls[0][1]["images"]], [name])
        self.assertNotIn("images", calls[1][1])
        self.assertIn("[图片 1 张，已在第 1 轮看过]", calls[1][0])
        self.assertIn("默认不超过 400 字", calls[1][0])

    def test_discuss_interjection_visible_to_next_agent(self):
        tid = self.hub.create_task("chat", "MODE=short_sleep", ["fake_a", "fake_b"], "discuss", rounds=1)
        end = time.monotonic() + 3
        while time.monotonic() < end:
            if self.hub.snapshot(tid)["messages"][0]["status"] == "running": break
            time.sleep(.01)
        self.hub.discuss_reply(tid, "插话：只谈本地样本")
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        second = next(m for m in msgs if m["speaker"] == "fake_b")
        self.assertIn("插话：只谈本地样本", second["prompt"])
        self.assertEqual([m["speaker"] for m in msgs], ["fake_a", "多多哥", "fake_b"])

    def test_discuss_empty_failure_removes_only_that_agent(self):
        tid = self.hub.create_task("chat", "MODE=chat_one_fail", ["fake_a", "fake_b"], "discuss", rounds=2)
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        self.assertEqual([m["speaker"] for m in msgs], ["fake_a", "fake_b", "fake_a", "系统", "fake_b"])
        self.assertEqual([m["status"] for m in msgs], ["failed", "done", "failed", "done", "done"])
        self.assertEqual(json.loads(task["removed_agents"]), ["fake_a"])
        self.assertIn("fake_a 已移出本场", msgs[3]["output"])
        self.hub.discuss_reply(tid, "继续")
        _, msgs = wait_status(self.hub, tid, "waiting_user")
        self.assertEqual(msgs[-1]["speaker"], "fake_b")

    def test_discuss_unexpected_exception_skips_to_next_agent(self):
        self.hub.adapters["fake_a"].run = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("fixture"))
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a", "fake_b"], "discuss", rounds=1)
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        self.assertEqual([m["status"] for m in msgs], ["failed", "done"])
        self.assertEqual(task["status"], "waiting_user")

    def test_discuss_all_removed_ends_without_blocking_other_tasks(self):
        tid = self.hub.create_task("chat", "MODE=chat_one_fail", ["fake_a"], "discuss", rounds=2)
        task, msgs = wait_terminal(self.hub, tid)
        self.assertEqual(task["status"], "done")
        self.assertEqual([m["status"] for m in msgs], ["failed", "failed", "done"])
        self.assertIn("已移出本场", msgs[-1]["output"])

    def test_failed_discussion_resumes_existing_user_reply_once(self):
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=1)
        wait_status(self.hub, tid, "waiting_user")
        with self.hub.lock:
            self.hub.db.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
        # A reply made during the failed turn, after the last successful answer.
        self.hub.discuss_reply(tid, "故障期间的回复")
        with self.hub.lock:
            self.hub.db.execute("UPDATE tasks SET status='failed' WHERE id=?", (tid,))
        before = self.hub.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND speaker='多多哥'", (tid,)).fetchone()[0]
        self.hub.resume_discussion(tid)
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        after = self.hub.db.execute("SELECT count(*) FROM messages WHERE task_id=? AND speaker='多多哥'", (tid,)).fetchone()[0]
        self.assertEqual(before, after)
        self.assertIn("故障期间的回复", msgs[-1]["prompt"])
        with self.assertRaises(ValueError): self.hub.resume_discussion(tid)

    def test_failed_discussion_new_reply_resumes_but_done_does_not(self):
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=1)
        wait_status(self.hub, tid, "waiting_user")
        with self.hub.lock: self.hub.db.execute("UPDATE tasks SET status='failed' WHERE id=?", (tid,))
        self.hub.discuss_reply(tid, "新回复")
        task, msgs = wait_status(self.hub, tid, "waiting_user")
        self.assertIn("新回复", msgs[-1]["prompt"])
        self.hub.end_discussion(tid)
        with self.assertRaises(ValueError): self.hub.discuss_reply(tid, "已结束不可恢复")

    def test_discuss_transcript_truncation_and_hard_cap(self):
        self.hub.close()
        self.hub = Hub(Path(self.tmp.name), {n: Adapter(n, [sys.executable, FAKE], timeout=1) for n in ("fake_a", "fake_b")}, start_scheduler=False)
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=1)
        for i in range(10): self.hub.discuss_reply(tid, f"note-{i}:" + "字" * 700)
        with self.hub.lock:
            task = self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            msg = self.hub.db.execute("SELECT * FROM messages WHERE task_id=? AND speaker='fake_a'", (tid,)).fetchone()
            prompt, _ = self.hub._discuss_prompt(task, msg)
        self.assertIn("note-0", prompt)
        self.assertIn("note-9", prompt)
        self.assertIn("中间省略", prompt)
        self.assertNotIn("note-2", prompt)
        self.assertLess(len(prompt), 6500)

    def _summary_hub(self, result):
        self.hub.close()
        adapters = {n: Adapter(n, [sys.executable, FAKE], timeout=1) for n in ("fake_a", "minimax")}
        self.hub = Hub(Path(self.tmp.name), adapters, start_scheduler=False)
        self.summary_calls = []
        def run(prompt, workdir, **kw):
            self.summary_calls.append(prompt)
            return result
        adapters["minimax"].run = run
        self.hub.db.execute("UPDATE agents SET status='available'")
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=1)
        for i in range(10): self.hub.discuss_reply(tid, f"note-{i}:" + "字" * 700)
        return tid

    def _prompt(self, tid):
        with self.hub.lock:
            task = self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            msg = self.hub.db.execute("SELECT * FROM messages WHERE task_id=? AND speaker='fake_a'", (tid,)).fetchone()
            return self.hub._discuss_prompt(task, msg)[0], msg["id"]

    def test_rolling_summary_replaces_omitted_middle(self):
        tid = self._summary_hub(Result("done", "SUMMARY-TEXT", "", 0.01))
        _, mid = self._prompt(tid)
        self.assertTrue(self.hub._refresh_summary(tid, mid))
        self.assertEqual(len(self.summary_calls), 1)
        self.assertIn("note-0", self.summary_calls[0])
        self.assertIn("note-3", self.summary_calls[0])
        self.assertNotIn("note-4", self.summary_calls[0])
        prompt, _ = self._prompt(tid)
        self.assertIn("前情摘要", prompt)
        self.assertIn("SUMMARY-TEXT", prompt)
        self.assertIn("note-9", prompt)
        self.assertIn("note-4", prompt)
        self.assertNotIn("note-1", prompt)
        self.assertNotIn("中间省略", prompt)
        self.assertLess(len(prompt), 9500)
        # fewer than a batch of new old-entries: no second summarizer call
        self.hub._refresh_summary(tid, mid)
        self.assertEqual(len(self.summary_calls), 1)
        for i in range(10, 14): self.hub.discuss_reply(tid, f"note-{i}:" + "字" * 700)
        self.hub._refresh_summary(tid, mid)
        self.assertEqual(len(self.summary_calls), 2)
        self.assertIn("SUMMARY-TEXT", self.summary_calls[1])
        self.assertIn("note-7", self.summary_calls[1])
        self.assertNotIn("note-3:", self.summary_calls[1])

    def test_summary_failure_falls_back_to_omission(self):
        tid = self._summary_hub(Result("failed", "", "EOF", 0.01))
        _, mid = self._prompt(tid)
        self.assertFalse(self.hub._refresh_summary(tid, mid))
        prompt, _ = self._prompt(tid)
        self.assertIn("中间省略", prompt)
        self.hub.db.execute("UPDATE tasks SET status='waiting_user' WHERE id=?", (tid,))
        self.hub.db.execute("UPDATE messages SET status='cancelled' WHERE task_id=? AND status='queued'", (tid,))
        with self.assertRaises(ValueError): self.hub.continue_discussion(tid)
        self.assertEqual(self.hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "waiting_user")

    def test_continue_discussion_seeds_new_chat_with_summary(self):
        tid = self._summary_hub(Result("done", "FULL-SUMMARY", "", 0.01))
        with self.assertRaises(ValueError): self.hub.continue_discussion(tid)  # still queued
        self.hub.db.execute("UPDATE tasks SET status='hop_limit' WHERE id=?", (tid,))
        self.hub.db.execute("UPDATE messages SET status='cancelled' WHERE task_id=? AND status='queued'", (tid,))
        new = self.hub.continue_discussion(tid)
        self.assertIn("note-9", "".join(self.summary_calls))
        task = self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (new,)).fetchone()
        self.assertTrue(task["title"].startswith("续·"))
        self.assertTrue(task["goal"].startswith("MODE=ok"))
        self.assertIn("【上一场讨论摘要】\nFULL-SUMMARY", task["goal"])
        self.assertEqual(json.loads(task["agents"]), ["fake_a"])
        self.assertEqual(task["status"], "queued")
        self.assertTrue(self.hub.db.execute("SELECT 1 FROM messages WHERE task_id=? AND speaker='系统' AND output LIKE '%FULL-SUMMARY%'", (tid,)).fetchone())
        # continuing the continuation does not nest summaries
        self.hub.db.execute("UPDATE tasks SET status='waiting_user' WHERE id=?", (new,))
        self.hub.db.execute("UPDATE messages SET status='done',output='reply',event_at=? WHERE task_id=? AND status='queued'", (time.time(), new))
        third = self.hub.db.execute("SELECT goal,title FROM tasks WHERE id=?", (self.hub.continue_discussion(new),)).fetchone()
        self.assertEqual(third["goal"].count("【上一场讨论摘要】"), 1)
        self.assertFalse(third["title"].startswith("续·续·"))

    def test_reply_reopens_discussion_stopped_at_old_cap(self):
        tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=1)
        self.hub.db.execute("UPDATE messages SET status='done',output='x' WHERE task_id=?", (tid,))
        self.hub.db.execute("UPDATE tasks SET status='hop_limit',finished_at='x' WHERE id=?", (tid,))
        self.hub.discuss_reply(tid, "接着聊")
        task = self.hub.db.execute("SELECT status,round FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertEqual((task["status"], task["round"]), ("queued", 2))
        with mock.patch("hub.MAX_DISCUSS_MESSAGES", 2):
            self.hub.db.execute("UPDATE tasks SET status='hop_limit' WHERE id=?", (tid,))
            with self.assertRaises(ValueError): self.hub.discuss_reply(tid, "超上限")

    def _scripted(self, outputs):
        """Pipeline hub where each agent returns scripted outputs in order; records prompts."""
        self.hub.close()
        adapters = {n: Adapter(n, [sys.executable, FAKE], timeout=1) for n in ("fake_a", "fake_b")}
        self.hub = Hub(Path(self.tmp.name), adapters, start_scheduler=False)
        self.prompts = []
        queue = list(outputs)
        def run(prompt, workdir, **kw):
            self.prompts.append(prompt)
            return Result("done", queue.pop(0), "", 0.01)
        for a in adapters.values(): a.run = run
        return adapters

    def _run_next(self, tid):
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid,)).fetchone()[0]
        self.hub._execute(mid)
        return self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    def test_confirm_steps_pause_redo_approve_edit(self):
        self._scripted(["A-v1", "A-v2", "B-v1"])
        tid = self.hub.create_task("t", "写一条脚本", ["fake_a", "fake_b"], "pipeline", confirm_steps=True)
        task = self._run_next(tid)
        self.assertEqual((task["status"], task["pending_kind"]), ("waiting_user", "review"))
        self.assertIn("需要确认", self.prompts[0])
        with self.assertRaises(ValueError): self.hub.step_action(tid, "redo", "")
        self.hub.step_action(tid, "redo", "太长了，压到 100 字")
        task = self._run_next(tid)
        self.assertIn("A-v1", self.prompts[1])
        self.assertIn("太长了，压到 100 字", self.prompts[1])
        self.assertEqual(self.prompts[1].count("【上一版产出】"), 1)
        self.assertEqual(task["status"], "waiting_user")
        self.hub.step_action(tid, "approve")
        task = self._run_next(tid)
        self.assertIn("A-v2", self.prompts[2])
        self.assertNotIn("A-v1", self.prompts[2])
        self.assertIn("写一条脚本", self.prompts[2])
        self.assertIn("压到 100 字", self.prompts[2])   # earlier guidance carried to later steps
        self.assertEqual(task["status"], "waiting_user")
        self.hub.step_action(tid, "edit", "B-final-by-user")
        task = self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertEqual(task["status"], "done")
        self.assertTrue(self.hub.db.execute("SELECT 1 FROM messages WHERE task_id=? AND output='B-final-by-user'", (tid,)).fetchone())
        with self.assertRaises(ValueError): self.hub.step_action(tid, "approve")

    def test_question_pauses_even_without_confirm(self):
        self._scripted(["**需要确认：** 竖屏还是横屏？", "A-done", "B-done"])
        tid = self.hub.create_task("t", "做分镜", ["fake_a", "fake_b"], "pipeline")
        task = self._run_next(tid)
        self.assertEqual((task["status"], task["pending_kind"]), ("waiting_user", "question"))
        with self.assertRaises(ValueError): self.hub.step_action(tid, "approve")
        self.hub.step_action(tid, "answer", "竖屏")
        self._run_next(tid)
        self.assertIn("竖屏还是横屏", self.prompts[1])
        task = self._run_next(tid)   # no confirm: flows on to B and finishes
        self.assertIn("A-done", self.prompts[2])
        self.assertEqual(task["status"], "done")

    def test_recommend_answer_and_ask_rules(self):
        self._scripted(["需要确认：A 竖屏 B 横屏【推荐 A】", "A-done\n假设：用 30 秒", "B-done"])
        tid = self.hub.create_task("t", "做分镜", ["fake_a", "fake_b"], "pipeline")
        task = self._run_next(tid)
        self.assertIn("【推荐】", self.prompts[0])
        self.assertIn("假设：", self.prompts[0])
        self.assertEqual(task["pending_kind"], "question")
        self.hub.step_action(tid, "recommend")
        self._run_next(tid)
        self.assertIn("按你标的【推荐】选项来", self.prompts[1])
        notes = json.loads(self.hub.db.execute("SELECT notes FROM tasks WHERE id=?", (tid,)).fetchone()[0])
        self.assertIn("按推荐来", notes[0])
        task = self._run_next(tid)
        self.assertEqual(task["status"], "done")

    def test_recommend_rejected_for_review_step(self):
        self._scripted(["A-v1"])
        tid = self.hub.create_task("t", "g", ["fake_a"], "pipeline", confirm_steps=True)
        self._run_next(tid)
        with self.assertRaises(ValueError): self.hub.step_action(tid, "recommend")

    def test_task_brief_from_discussion(self):
        self._scripted(["# 幼儿英语动画项目\n## 目标\n做 3 条样片\n## 已确定的决定\n- 竖屏"])
        tid = self.hub.create_task("chat", "讨论幼儿英语动画", ["fake_a", "fake_b"], "discuss", rounds=1)
        self.hub.db.execute("UPDATE messages SET status='done',output='我建议竖屏，先做 3 条' WHERE task_id=? AND status='queued'", (tid,))
        with mock.patch("hub.BRIEF_ORDER", ("fake_a",)):
            brief = self.hub.task_brief(tid)
        self.assertEqual(brief["title"], "幼儿英语动画项目")
        self.assertTrue(brief["goal"].startswith("## 目标"))
        self.assertIn("任务书由 fake_a", brief["goal"])
        self.assertEqual(brief["agents"], ["fake_a", "fake_b"])
        self.assertIn("我建议竖屏", self.prompts[0])
        self.assertIn("讨论幼儿英语动画", self.prompts[0])
        status = self.hub.db.execute("SELECT status,summary FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertEqual(status["summary"] or "", "")   # brief must not mutate the discussion
        new = self.hub.create_task(brief["title"], brief["goal"], ["fake_a"], "pipeline")
        self.assertTrue(new)

    def test_task_brief_rejects_non_discussion(self):
        self._scripted([])
        tid = self.hub.create_task("t", "g", ["fake_a"], "pipeline")
        with self.assertRaises(ValueError): self.hub.task_brief(tid)

    def test_manual_retry_resets_attempts(self):
        self._scripted(["A-done"])
        tid = self.hub.create_task("t", "g", ["fake_a"], "pipeline")
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()[0]
        self.hub.db.execute("UPDATE messages SET status='failed',attempts=3 WHERE id=?", (mid,))
        self.hub.db.execute("UPDATE tasks SET status='failed' WHERE id=?", (tid,))
        self.hub.retry(mid)
        m = self.hub.db.execute("SELECT status,attempts FROM messages WHERE id=?", (mid,)).fetchone()
        self.assertEqual((m["status"], m["attempts"]), ("queued", 0))
        task = self._run_next(tid)
        self.assertEqual(task["status"], "done")

    # ---------------- Leader mode
    PLAN2 = '思路：先写后审。\n```json\n{"subtasks":[{"title":"写方案","agent":"fake_b","instructions":"写 方案.md","acceptance":"有三节"},{"title":"出清单","agent":"fake_a","instructions":"列清单","acceptance":"10 条"}]}\n```'
    PLAN1 = '```json\n{"subtasks":[{"title":"写方案","agent":"fake_b","instructions":"写 方案.md","acceptance":"有三节"}]}\n```'

    def _drain(self, tid, n):
        task = None
        for _ in range(n): task = self._run_next(tid)
        return task

    def _kinds(self, tid):
        return [(r["kind"], r["to_agent"], r["sub_index"]) for r in self.hub.db.execute("SELECT kind,to_agent,sub_index FROM messages WHERE task_id=? ORDER BY rowid", (tid,))]

    def test_leader_happy_path(self):
        self._scripted([self.PLAN2, "B交付：方案.md 三节", "验收：通过\n看了方案.md", "A交付：清单10条", "验收：通过\n数了10条", "## 交付物\n方案.md"])
        tid = self.hub.create_task("t", "做一个方案", ["fake_b"], "leader", leader="fake_a")
        task = self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertEqual((task["leader"], json.loads(task["agents"])), ("fake_a", ["fake_b", "fake_a"]))
        task = self._drain(tid, 6)
        self.assertEqual(task["status"], "done")
        self.assertEqual(self._kinds(tid), [("plan", "fake_a", -1), ("work", "fake_b", 0), ("review", "fake_a", 0), ("work", "fake_a", 1), ("review", "fake_a", 1), ("report", "fake_a", -1)])
        self.assertIn("拆分计划", self.prompts[0]); self.assertIn("fake_b", self.prompts[0])
        self.assertNotIn("需要确认：」开头", self.prompts[0])         # Leader prompts don't carry the worker ask-rules
        self.assertIn("合格标准", self.prompts[1]); self.assertIn("有三节", self.prompts[1])
        self.assertIn("B交付", self.prompts[2]); self.assertIn("验收：通过", self.prompts[2])
        self.assertIn("B交付", self.prompts[3])                       # earlier deliverables flow to later workers
        self.assertIn("已通过", self.prompts[5])
        plan = json.loads(task["plan"])["subtasks"]
        self.assertEqual([x["status"] for x in plan], ["passed", "passed"])

    def test_leader_rework_then_escalates_then_user_approves(self):
        self._scripted([self.PLAN1, "v1", "验收：打回\n缺第三节", "v2", "验收：打回\n还缺", "v3", "验收：打回\n仍缺", "## 报告"])
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        task = self._drain(tid, 7)
        self.assertEqual((task["status"], task["pending_kind"]), ("waiting_user", "review"))
        self.assertIn("缺第三节", self.prompts[3]); self.assertIn("【上一版产出】", self.prompts[3]); self.assertIn("v1", self.prompts[3])
        self.assertEqual(json.loads(task["plan"])["subtasks"][0]["status"], "escalated")
        self.hub.step_action(tid, "approve")
        task = self._run_next(tid)
        self.assertEqual(task["status"], "done")
        self.assertEqual(self._kinds(tid)[-1][0], "report")

    def test_leader_answers_worker_question(self):
        self._scripted([self.PLAN1, "需要确认：A 还是 B？", "回答：选 A，因为任务书写了", "按 A 交付", "验收：通过\n核对", "## 报告"])
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        task = self._drain(tid, 6)
        self.assertEqual(task["status"], "done")
        self.assertIn("A 还是 B", self.prompts[2])
        self.assertIn("选 A，因为任务书写了", self.prompts[3]); self.assertIn("A 还是 B", self.prompts[3])

    def test_leader_escalates_question_and_user_says_recommended(self):
        self._scripted([self.PLAN1, "需要确认：花不花钱？", "需要多多哥确认：A 花 B 不花【推荐 B】", "按 B 交付", "验收：通过", "## 报告"])
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        task = self._drain(tid, 3)
        self.assertEqual((task["status"], task["pending_kind"]), ("waiting_user", "question"))
        self.hub.step_action(tid, "recommend")
        self._run_next(tid)
        self.assertIn("按你标的【推荐】选项来", self.prompts[3]); self.assertIn("A 花 B 不花", self.prompts[3])
        self.assertEqual(self._drain(tid, 2)["status"], "done")

    def test_leader_plan_confirm_bad_plan_and_redo(self):
        self._scripted(["我觉得应该这样做……（没有 json）", self.PLAN2, self.PLAN1, "交付", "验收：通过", "## 报告"])
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a", confirm_steps=True)
        task = self._drain(tid, 2)
        self.assertIn("无法解析", self.prompts[1])
        self.assertEqual((task["status"], task["pending_kind"]), ("waiting_user", "plan"))
        with self.assertRaises(ValueError): self.hub.step_action(tid, "answer", "x")
        self.hub.step_action(tid, "redo", "合并成一个子任务")
        task = self._run_next(tid)
        self.assertIn("合并成一个子任务", self.prompts[2])
        self.assertEqual(task["pending_kind"], "plan")
        self.assertEqual(len(json.loads(task["plan"])["subtasks"]), 1)
        self.hub.step_action(tid, "approve")
        self.assertEqual(self._drain(tid, 3)["status"], "done")

    def test_leader_bad_verdict_format_escalates_and_user_answer_goes_back_to_leader(self):
        self._scripted([self.PLAN1, "交付", "看起来还行吧", "验收：通过\n按多多哥说的", "## 报告"])
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        task = self._drain(tid, 3)
        self.assertEqual(task["pending_kind"], "review")
        self.hub.step_action(tid, "answer", "可以接受")
        self._run_next(tid)
        self.assertIn("可以接受", self.prompts[3]); self.assertIn("交付", self.prompts[3])
        self.assertEqual(self._run_next(tid)["status"], "done")

    def test_leader_unknown_agent_falls_back_to_leader_and_user_edit(self):
        plan = '```json\n{"subtasks":[{"title":"x","agent":"nobody","instructions":"i","acceptance":"a"}]}\n```'
        self._scripted([plan, "需要确认：?", "需要多多哥确认：选啥", "## 报告"])
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        task = self._run_next(tid)
        self.assertEqual(json.loads(task["plan"])["subtasks"][0]["agent"], "fake_a")
        task = self._drain(tid, 2)
        self.assertEqual(task["pending_kind"], "question")
        self.hub.step_action(tid, "edit", "我自己写的交付")
        self.assertEqual(self._run_next(tid)["status"], "done")

    def test_leader_failed_step_pauses_then_reassign_and_retry(self):
        adapters = self._scripted([self.PLAN1, "交付", "验收：通过", "## 报告"])
        fail_once = {"n": 0}
        orig = adapters["fake_b"].run
        def flaky(prompt, workdir, **kw):
            if "负责子任务 1" in prompt and fail_once["n"] < 1:
                fail_once["n"] += 1; return Result("failed", "", "MiniMax returned reasoning only", 0.01)
            return orig(prompt, workdir, **kw)
        adapters["fake_b"].run = flaky
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        task = self._drain(tid, 2)
        self.assertEqual((task["status"], task["pending_kind"]), ("waiting_user", "failed"))
        self.assertEqual(json.loads(task["plan"])["subtasks"][0]["status"], "failed")
        with self.assertRaises(ValueError): self.hub.step_action(tid, "answer", "fake_b")     # same agent
        with self.assertRaises(ValueError): self.hub.step_action(tid, "answer", "nobody")
        with self.assertRaises(ValueError): self.hub.step_action(tid, "redo", "x")
        self.hub.step_action(tid, "answer", "fake_a")                                        # reassign
        task = self._run_next(tid)
        self.assertEqual(self._kinds(tid)[-2], ("work", "fake_a", 0))
        self.assertEqual(json.loads(task["plan"])["subtasks"][0]["agent"], "fake_a")
        self.assertEqual(self._drain(tid, 2)["status"], "done")

    def test_leader_failed_step_retry_same_agent(self):
        adapters = self._scripted([self.PLAN1, "交付", "验收：通过", "## 报告"])
        orig, n = adapters["fake_b"].run, {"n": 0}
        def flaky(prompt, workdir, **kw):
            if "负责子任务 1" in prompt and n["n"] < 1:
                n["n"] += 1; return Result("failed", "", "boom", 0.01)
            return orig(prompt, workdir, **kw)
        adapters["fake_b"].run = flaky
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        self._drain(tid, 2)
        self.hub.step_action(tid, "approve")
        self.assertEqual(self._drain(tid, 3)["status"], "done")

    # ---------------- files + talking to a task
    @staticmethod
    def _docx(text):
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z: z.writestr("word/document.xml", f"<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
        return buf.getvalue()

    @staticmethod
    def _xlsx():
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("xl/sharedStrings.xml", "<sst><si><t>渠道</t></si><si><t>抖音</t></si></sst>")
            z.writestr("xl/worksheets/sheet1.xml", '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>2000</v></c></row><row r="2"><c r="A2" t="s"><v>1</v></c></row></sheetData></worksheet>')
        return buf.getvalue()

    def test_upload_documents_validation_and_text(self):
        self._scripted([])
        tid = "a" * 32
        t = self.hub.upload(tid, "预算 2000 元".encode(), "", "预算.md")
        d = self.hub.upload(tid, self._docx("灰盒方案正文"), "", "方案.docx")
        x = self.hub.upload(tid, self._xlsx(), "", "成本.xlsx")
        pdf = self.hub.upload(tid, b"%PDF-1.4 fake", "", "规范.pdf")
        for bad, name in [(b"\x00\x01binary", "x.md"), (b"MZ...", "a.exe"), (b"not a zip", "a.docx"), (b"hello", "no-extension")]:
            with self.assertRaises(ValueError): self.hub.upload(tid, bad, "", name)
        text = self.hub.files_text(tid, [t, d, x, pdf])
        self.assertIn("附件：预算.md", text); self.assertIn("预算 2000 元", text)
        self.assertIn("灰盒方案正文", text); self.assertIn("渠道\t2000", text); self.assertIn("抖音", text)
        self.assertIn("规范.pdf", text)
        self.assertEqual(self.hub.display_name(Path(self.tmp.name) / "runs" / tid / "attachments" / d), "方案.docx")

    def test_task_files_reach_every_step(self):
        self._scripted(["A-out", "B-out"])
        tid = "b" * 32
        f = self.hub.upload(tid, "核心指标：D1 留存 35%".encode(), "", "指标.txt")
        self.hub.create_task("t", "g", ["fake_a", "fake_b"], "pipeline", task_id=tid, attachments=[f])
        self._drain(tid, 2)
        for prompt in self.prompts: self.assertIn("D1 留存 35%", prompt)

    def test_discussion_documents_reach_agents(self):
        self._scripted(["ok"])
        tid = "c" * 32
        f = self.hub.upload(tid, "竞品名单：A、B、C".encode(), "", "竞品.md")
        self.hub.create_task("chat", "看看竞品", ["fake_a"], "discuss", rounds=1, task_id=tid, attachments=[f])
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued'", (tid,)).fetchone()[0]
        self.hub._execute(mid)
        self.assertIn("竞品名单：A、B、C", self.prompts[0])

    def test_say_while_running_becomes_a_note(self):
        self._scripted(["A-out", "B-out"])
        tid = self.hub.create_task("t", "g", ["fake_a", "fake_b"], "pipeline")
        self._run_next(tid)
        self.assertEqual(self.hub.say(tid, "第二步只要 3 条")["mode"], "note")
        self._run_next(tid)
        self.assertIn("第二步只要 3 条", self.prompts[1])
        self.assertTrue(self.hub.db.execute("SELECT 1 FROM messages WHERE task_id=? AND kind='note'", (tid,)).fetchone())

    def test_say_after_leader_done_chat_then_next_phase(self):
        self._scripted([self.PLAN1, "交付", "验收：通过", "## 报告 v1",
                        "现在的方案可以，建议下一步做灰盒：A 直接做【推荐】B 再调研",          # reply only
                        "安排：先做灰盒\n```json\n{\"subtasks\":[{\"title\":\"做灰盒\",\"agent\":\"fake_b\",\"instructions\":\"写代码\",\"acceptance\":\"能跑\"}]}\n```",
                        "安排 v2\n```json\n{\"subtasks\":[{\"title\":\"做灰盒 v2\",\"agent\":\"fake_b\",\"instructions\":\"写代码\",\"acceptance\":\"能跑\"}]}\n```",
                        "灰盒交付", "验收：通过", "## 报告 v2"])
        tid = self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a")
        self.assertEqual(self._drain(tid, 4)["status"], "done")
        self.assertEqual(self.hub.say(tid, "这个方案靠谱吗？")["mode"], "leader_chat")
        task = self._run_next(tid)
        self.assertIn("这个方案靠谱吗", self.prompts[4]); self.assertIn("报告 v1", self.prompts[4])
        self.assertEqual(task["status"], "done")                           # a plain reply leaves the task finished
        self.hub.say(tid, "好，按推荐做灰盒")
        task = self._run_next(tid)
        self.assertEqual((task["status"], task["pending_kind"]), ("waiting_user", "plan"))
        self.assertEqual(len(json.loads(task["plan"])["subtasks"]), 2); self.assertEqual(task["plan_index"], 1)
        self.hub.step_action(tid, "redo", "名字加 v2")
        task = self.hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertEqual(len(json.loads(task["plan"])["subtasks"]), 1)          # proposed tail dropped while re-planning
        task = self._run_next(tid)
        self.assertIn("名字加 v2", self.prompts[6])
        self.assertEqual(json.loads(task["plan"])["subtasks"][1]["title"], "做灰盒 v2")
        self.hub.step_action(tid, "approve")
        task = self._drain(tid, 3)
        self.assertEqual(task["status"], "done")
        self.assertEqual([s["status"] for s in json.loads(task["plan"])["subtasks"]], ["passed", "passed"])
        self.assertIn("做灰盒 v2", self.prompts[-1])                         # final report covers both phases

    def test_say_rejects_discussions_and_cancelled(self):
        self._scripted([])
        chat = self.hub.create_task("chat", "x", ["fake_a"], "discuss", rounds=1)
        with self.assertRaises(ValueError): self.hub.say(chat, "hi")
        tid = self.hub.create_task("t", "g", ["fake_a"], "pipeline")
        with self.assertRaises(ValueError): self.hub.say(tid, "")
        self.hub.cancel(tid)
        with self.assertRaises(ValueError): self.hub.say(tid, "hi")

    def test_leader_validation_and_source_chat(self):
        self._scripted([])
        with self.assertRaises(ValueError): self.hub.create_task("t", "g", ["fake_b"], "leader")
        with self.assertRaises(ValueError): self.hub.create_task("t", "g", ["fake_b"], "pipeline", leader="fake_a")
        chat = self.hub.create_task("chat", "聊聊", ["fake_a"], "discuss", rounds=1)
        tid = self.hub.create_task("转来的任务", "任务书", ["fake_b"], "leader", leader="fake_a", source_chat=chat)
        self.assertEqual(self.hub.db.execute("SELECT source_chat FROM tasks WHERE id=?", (tid,)).fetchone()[0], chat)
        note = self.hub.db.execute("SELECT output FROM messages WHERE task_id=? AND speaker='系统'", (chat,)).fetchone()[0]
        self.assertIn("转为任务「转来的任务」", note); self.assertIn("fake_a 担任 Leader", note)
        with self.assertRaises(ValueError): self.hub.create_task("t", "g", ["fake_b"], "leader", leader="fake_a", source_chat="f" * 32)

    def test_no_confirm_runs_straight_through(self):
        self._scripted(["A-out", "B-out"])
        tid = self.hub.create_task("t", "g", ["fake_a", "fake_b"], "pipeline")
        self._run_next(tid)
        task = self._run_next(tid)
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["confirm_steps"], 0)

    def test_discuss_agent_message_hard_cap(self):
        with mock.patch("hub.MAX_DISCUSS_MESSAGES", 3):
            tid = self.hub.create_task("chat", "MODE=ok", ["fake_a"], "discuss", rounds=3)
            task, msgs = wait_terminal(self.hub, tid)
        self.assertEqual(task["status"], "hop_limit")
        self.assertEqual(len(msgs), 3)
        self.assertEqual([m["round"] for m in msgs], [1, 2, 3])


if __name__ == "__main__": unittest.main()
