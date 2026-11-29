import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import CLAUDE_DEV_DENY, Adapter, Result
import hub as hubmod
from hub import BOUNDARY, DEV_TIMEOUT, Hub, validate_project_dir

FAKE = str(Path(__file__).with_name("fake_agent.py"))
ROOT = Path(__file__).resolve().parents[1]


class ProjectDirValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve() / "Vscode"
        self.base.mkdir()
        self.hubdir = self.base / "agent-team-hub"
        self.hubdir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def v(self, value, create=True):
        return validate_project_dir(value, self.base, (self.hubdir,), create=create)

    def test_empty_means_non_dev(self):
        for value in (None, "", "   "):
            self.assertEqual(self.v(value), "")

    def test_valid_path_is_resolved_and_created(self):
        target = self.base / "proj" / "sub"
        self.assertEqual(self.v(str(target)), str(target))
        self.assertTrue(target.is_dir())

    def test_no_create(self):
        target = self.base / "later"
        self.assertEqual(self.v(str(target), create=False), str(target))
        self.assertFalse(target.exists())

    def test_rejections(self):
        bad = ["relative/path", str(self.base), str(self.base.parent / "other"), "/etc",
               str(self.base / ".." / "escape"), str(self.hubdir), str(self.hubdir / "runs"), 123, "/x\x00y"]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.v(value)

    def test_symlink_escape_rejected(self):
        outside = Path(self.tmp.name).resolve() / "outside"
        outside.mkdir()
        (self.base / "link").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.v(str(self.base / "link"))

    def test_file_rejected(self):
        (self.base / "file.txt").write_text("x")
        with self.assertRaises(ValueError):
            self.v(str(self.base / "file.txt"))

    def test_production_defaults_reject_hub_root(self):
        with self.assertRaises(ValueError):
            validate_project_dir(str(ROOT), create=False)
        with self.assertRaises(ValueError):
            validate_project_dir("/Users/demo/Documents/x", create=False)


class DevArgvTests(unittest.TestCase):
    def test_claude_dev_vs_normal(self):
        a = Adapter("claude", ["claude"])
        normal = a.argv("TEST", ROOT)
        self.assertEqual(normal[normal.index("--tools") + 1], "")
        self.assertNotIn("--allowedTools", normal)
        self.assertNotIn("--add-dir", normal)
        proj = Path("/Users/demo/Desktop/Vscode/demo")
        dev = a.argv("TEST", ROOT, project_dir=proj)
        self.assertEqual(dev[dev.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(dev[dev.index("--allowedTools") + 1], "Read,Edit,Write,Glob,Grep,Bash")
        self.assertEqual(dev[dev.index("--tools") + 1], "Read,Edit,Write,Glob,Grep,Bash")
        self.assertEqual(dev[dev.index("--add-dir") + 1], str(proj))
        i = dev.index("--disallowedTools")
        self.assertEqual(tuple(dev[i + 1:i + 1 + len(CLAUDE_DEV_DENY)]), CLAUDE_DEV_DENY)
        self.assertTrue(dev[i + 1 + len(CLAUDE_DEV_DENY)].startswith("--"))
        self.assertIn("Read(~/.config/**)", dev)
        self.assertIn("Bash(*.env*)", dev)
        self.assertIn("--disable-slash-commands", dev)
        self.assertIn("--no-session-persistence", dev)
        self.assertIn("TEST", dev[dev.index("-p") + 1])

    def test_codex_dev_vs_normal(self):
        a = Adapter("codex", ["codex", "exec"])
        run_dir = ROOT / "runs" / ("0" * 32)
        normal = a.argv("TEST", run_dir)
        self.assertEqual(normal[normal.index("-C") + 1], str(run_dir))
        self.assertNotIn("sandbox_workspace_write.network_access=true", normal)
        proj = Path("/Users/demo/Desktop/Vscode/demo")
        dev = a.argv("TEST", run_dir, project_dir=proj)
        self.assertEqual(dev[dev.index("-C") + 1], str(proj))
        self.assertEqual(dev[dev.index("--sandbox") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=true", dev)
        self.assertEqual(dev[-1], "TEST")

    def test_gemini_dev_vs_normal(self):
        a = Adapter("gemini", ["/Users/demo/.local/bin/agy"])
        normal = a.argv("TEST", ROOT)
        self.assertNotIn("--mode", normal)
        proj = Path("/Users/demo/Desktop/Vscode/demo")
        dev = a.argv("TEST", ROOT, project_dir=proj)
        self.assertEqual(dev[dev.index("--mode") + 1], "accept-edits")
        self.assertIn("--sandbox", dev)
        self.assertEqual(dev[dev.index("--add-dir") + 1], str(proj))
        self.assertNotIn("--dangerously-skip-permissions", dev)

    def test_run_uses_project_dir_as_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj, runs = Path(tmp) / "proj", Path(tmp) / "runs"
            seen = {}
            a = Adapter("claude", [sys.executable, FAKE], timeout=5)
            a.argv = lambda prompt, workdir, images=None, project_dir=None: (
                seen.update(project_dir=project_dir) or [sys.executable, "-c", "import os;print(os.getcwd())"])
            result = a.run("x", runs, project_dir=proj)
            self.assertEqual(result.status, "done")
            self.assertEqual(Path(result.output.strip()).resolve(), proj.resolve())
            self.assertEqual(seen["project_dir"], proj)
            result = a.run("x", runs)
            self.assertEqual(Path(result.output.strip()).resolve(), runs.resolve())

    def test_minimax_ignores_project_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Adapter("minimax", [sys.executable, "-c", "import os;print(os.getcwd())"], timeout=5)
            a.argv = lambda prompt, workdir, images=None, project_dir=None: [sys.executable, "-c", "import os;print(os.getcwd())"]
            result = a.run("x", Path(tmp) / "runs", project_dir=Path(tmp) / "proj")
            self.assertEqual(Path(result.output.strip()).resolve(), (Path(tmp) / "runs").resolve())
            self.assertFalse((Path(tmp) / "proj").exists())


class DevHubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve() / "Vscode"
        self.base.mkdir()
        self.adapter = Adapter("claude", [sys.executable, FAKE], timeout=600)
        self.hub = Hub(Path(self.tmp.name) / "hub", {"claude": self.adapter}, start_scheduler=False)
        self.hub.dev_root = self.base
        self.calls = []
        def run(prompt, workdir, **kwargs):
            self.calls.append((prompt, kwargs))
            return Result("done", "ok", "", 0.01)
        self.adapter.run = run

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def _run_first(self, tid):
        mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=?", (tid,)).fetchone()[0]
        self.hub._execute(mid)

    def test_dev_task_git_snapshots_each_step(self):
        proj = self.base / "gitproj"
        def run(prompt, workdir, **kwargs):
            (kwargs["project_dir"] / "out.txt").write_text("made by agent")
            return Result("done", "ok", "", 0.01)
        self.adapter.run = run
        tid = self.hub.create_task("做个网页", "build", ["claude"], "pipeline", project_dir=str(proj))
        task = self.hub.snapshot(tid)["tasks"][0]
        self.assertIn("已自动初始化", task["git_note"])
        self._run_first(tid)
        log = hubmod._git(proj, "log", "--format=%s").stdout.splitlines()
        self.assertTrue(log[0].startswith("[hub] 做个网页 · 第 1 步 claude 之后"), log)
        self.assertEqual(log[-1], "[hub] 初始快照")
        self.assertEqual(hubmod._git(proj, "status", "--porcelain").stdout.strip(), "")

    def test_dev_task_prompt_timeout_and_cwd(self):
        proj = self.base / "proj"
        tid = self.hub.create_task("dev", "build", ["claude"], "pipeline", project_dir=str(proj))
        self.assertTrue(proj.is_dir())
        self.assertEqual(self.hub.snapshot(tid)["tasks"][0]["project_dir"], str(proj))
        self._run_first(tid)
        prompt, kwargs = self.calls[0]
        self.assertEqual(kwargs["timeout"], DEV_TIMEOUT)
        self.assertEqual(kwargs["project_dir"], proj)
        self.assertIn("开发模式", prompt)
        self.assertIn(str(proj), prompt)
        self.assertNotIn("do not read files or call tools", prompt)
        thread = (self.hub.root / "runs" / tid / "thread.md").read_text()
        self.assertIn(f"Project dir (dev mode): {proj}", thread)

    def test_non_dev_task_unchanged(self):
        tid = self.hub.create_task("plain", "write", ["claude"], "pipeline")
        self.assertEqual(self.hub.snapshot(tid)["tasks"][0]["project_dir"], "")
        self._run_first(tid)
        prompt, kwargs = self.calls[0]
        self.assertNotIn("timeout", kwargs)
        self.assertNotIn("project_dir", kwargs)
        self.assertTrue(prompt.startswith(BOUNDARY))

    def test_invalid_dirs_and_discuss_rejected(self):
        for bad in ("rel", "/etc", str(self.hub.root), str(self.base)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.hub.create_task("dev", "build", ["claude"], "pipeline", project_dir=bad)
        with self.assertRaises(ValueError):
            self.hub.create_task("chat", "x", ["claude"], "discuss", rounds=1, project_dir=str(self.base / "p"))
        self.assertEqual(self.hub.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_inbox_project_dir(self):
        proj = self.base / "inboxproj"
        (self.hub.root / "inbox" / "t.json").write_text(json.dumps(
            {"type": "task", "title": "t", "goal": "g", "agents": ["claude"], "project_dir": str(proj)}))
        self.hub._process_inbox()
        row = self.hub.db.execute("SELECT project_dir FROM tasks").fetchone()
        self.assertEqual(row[0], str(proj))
        (self.hub.root / "inbox" / "bad.json").write_text(json.dumps(
            {"type": "task", "title": "t", "goal": "g", "agents": ["claude"], "project_dir": "/etc"}))
        self.hub._process_inbox()
        self.assertEqual(len(list((self.hub.root / "inbox" / "rejected").glob("*bad.json"))), 1)


class MigrationTests(unittest.TestCase):
    def test_existing_db_gains_project_dir_without_data_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = sqlite3.connect(Path(tmp) / "hub.sqlite3")
            db.executescript("""
            CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, agents TEXT NOT NULL,
              mode TEXT NOT NULL, initiator TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT);
            INSERT INTO tasks VALUES('old','标题','目标','["claude"]','pipeline','web','waiting_user','2026-01-01T00:00:00+00:00',NULL,NULL);
            """)
            db.commit(); db.close()
            h = Hub(Path(tmp), {"claude": Adapter("claude", [sys.executable, FAKE])}, start_scheduler=False)
            try:
                row = h.db.execute("SELECT * FROM tasks WHERE id='old'").fetchone()
                self.assertEqual((row["title"], row["status"], row["project_dir"]), ("标题", "waiting_user", ""))
            finally:
                h.close()
            h = Hub(Path(tmp), {"claude": Adapter("claude", [sys.executable, FAKE])}, start_scheduler=False)  # idempotent
            h.close()


if __name__ == "__main__":
    unittest.main()


class GitSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, p):
        return hubmod._git(p, "log", "--format=%s").stdout.splitlines()

    def test_new_dir_initialized_and_snapshotted(self):
        p = self.base / "proj"; p.mkdir(); (p / "a.txt").write_text("1")
        note = hubmod.ensure_project_repo(p)
        self.assertIn("已自动初始化", note)
        self.assertTrue((p / ".gitignore").exists())
        self.assertEqual(self.log(p), ["[hub] 初始快照"])
        (p / "a.txt").write_text("2")
        self.assertTrue(hubmod.git_snapshot(p, "[hub] step"))
        self.assertFalse(hubmod.git_snapshot(p, "[hub] nothing"))   # clean tree: no empty commits
        self.assertEqual(self.log(p)[0], "[hub] step")
        self.assertIn("平台管理", hubmod.ensure_project_repo(p))

    def test_user_repo_left_alone(self):
        p = self.base / "mine"; p.mkdir()
        hubmod._git(p, "init", "-q"); (p / "x").write_text("x")
        note = hubmod.ensure_project_repo(p)
        self.assertIn("你自己的 git 仓库", note)
        self.assertFalse(hubmod.git_snapshot(p, "[hub] should not commit"))
        self.assertEqual(self.log(p), [])
        sub = p / "child"; sub.mkdir()
        self.assertIn("你自己的 git 仓库", hubmod.ensure_project_repo(sub))
        self.assertFalse((sub / ".git").exists())

    def test_missing_git_is_reported_not_raised(self):
        p = self.base / "nogit"; p.mkdir()
        orig = hubmod.subprocess.run
        def boom(*a, **k): raise FileNotFoundError("git")
        hubmod.subprocess.run = boom
        try:
            self.assertIn("git 不可用", hubmod.ensure_project_repo(p))
            self.assertFalse(hubmod.git_snapshot(p, "x"))
        finally:
            hubmod.subprocess.run = orig


class DirPickerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve() / "Vscode"
        (self.base / "b-proj" / ".git").mkdir(parents=True)
        (self.base / "a-proj").mkdir()
        (self.base / ".hidden").mkdir()
        (self.base / "file.txt").write_text("x")
        self.hub = Hub(Path(self.tmp.name) / "hubroot", {"claude": Adapter("claude", [sys.executable, FAKE])}, start_scheduler=False)
        self.hub.dev_root = self.base

    def tearDown(self):
        self.hub.close(); self.tmp.cleanup()

    def test_lists_only_visible_dirs(self):
        x = self.hub.list_dirs("")
        self.assertEqual(x["path"], str(self.base))
        self.assertIsNone(x["parent"])
        self.assertEqual([(d["name"], d["git"]) for d in x["dirs"]], [("a-proj", False), ("b-proj", True)])
        sub = self.hub.list_dirs(str(self.base / "a-proj"))
        self.assertEqual(sub["parent"], str(self.base))

    def test_outside_rejected(self):
        for bad in ("/etc", str(self.base.parent), str(self.base / "file.txt"), str(self.base / "missing")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.hub.list_dirs(bad)


class ToollessDeliverableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve() / "Vscode"; self.base.mkdir()
        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=5) for n in ("claude", "minimax")}
        self.hub = Hub(Path(self.tmp.name) / "hub", ads, start_scheduler=False)
        self.hub.dev_root = self.base
        for n in ads: self.hub.db.execute("UPDATE agents SET status='available' WHERE name=?", (n,))
        self.prompts = []
        plan = '```json\n{"subtasks":[{"title":"测试与成本","agent":"minimax","instructions":"写 测试方案与成本模型.md","acceptance":"含用例"}]}\n```'
        outs = [plan, "# 测试方案与成本模型\n用例 1…", "验收：通过\n看了文件", "## 报告"]
        def run(prompt, workdir, **kw):
            self.prompts.append(prompt); return Result("done", outs.pop(0), "", 0.01)
        for a in ads.values(): a.run = run

    def tearDown(self):
        self.hub.close(); self.tmp.cleanup()

    def test_minimax_gets_docs_and_reply_is_saved_as_file(self):
        proj = self.base / "game"; proj.mkdir(); (proj / "平台规范.md").write_text("审核要求：XYZ-123")
        tid = self.hub.create_task("t", "g", ["minimax"], "leader", leader="claude", project_dir=str(proj))
        for _ in range(4):
            mid = self.hub.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid,)).fetchone()[0]
            self.hub._execute(mid)
        work = self.prompts[1]
        self.assertIn("没有任何工具", work); self.assertIn("XYZ-123", work); self.assertIn("测试方案与成本模型.md", work)
        saved = proj / "测试方案与成本模型.md"
        self.assertEqual(saved.read_text(encoding="utf-8"), "# 测试方案与成本模型\n用例 1…")
        self.assertIn("平台已把它的回复原样保存为", self.prompts[2])
        self.assertEqual(self.hub.db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "done")


class DevFilesTests(unittest.TestCase):
    def test_task_files_copied_into_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve() / "Vscode"; base.mkdir()
            hub = Hub(Path(tmp) / "hub", {"claude": Adapter("claude", [sys.executable, FAKE])}, start_scheduler=False)
            hub.dev_root = base
            try:
                tid = "d" * 32
                f = hub.upload(tid, "需求说明".encode(), "", "需求.md")
                hub.create_task("t", "g", ["claude"], "pipeline", task_id=tid, attachments=[f], project_dir=str(base / "p"))
                self.assertEqual((base / "p" / "资料" / "需求.md").read_text(encoding="utf-8"), "需求说明")
                task = hub.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
                self.assertIn("资料/需求.md", hub._files_ctx(task))
            finally: hub.close()
