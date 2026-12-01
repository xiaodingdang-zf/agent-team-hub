from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import git_ops
from adapters import Adapter, Result
from hub import Handler, Hub

FAKE = str(Path(__file__).resolve().parent / "fake_agent.py")

CRED_ENV = "sk-fake-cred-env-alpha-91001"
CRED_ENV_LOCAL = "sk-fake-cred-env-local-91002"
CRED_WT_INC = "sk-fake-cred-wtinclude-91003"
CRED_OUTSIDE = "sk-fake-cred-outside-91004"
ALL_FAKE_CREDS = (CRED_ENV, CRED_ENV_LOCAL, CRED_WT_INC, CRED_OUTSIDE)


class WorktreeInheritanceSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ath_wt_inh_")
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "cfg"
        self.dev_root = self.root / "projects"
        self.dev_root.mkdir(parents=True)
        self.outside_dir = self.root / "outside_secrets"
        self.outside_dir.mkdir(parents=True)
        (self.outside_dir / "outside.env").write_text(f"OUTSIDE={CRED_OUTSIDE}\n", encoding="utf-8")
        self.env_patch = mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(self.cfg)})
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def _make_hub(self, name: str = "hub") -> Hub:
        ads = {
            "claude": Adapter("claude", [sys.executable, FAKE], timeout=15),
            "codex": Adapter("codex", [sys.executable, FAKE], timeout=15),
            "minimax": Adapter("minimax", [sys.executable, FAKE], timeout=15),
        }
        h = Hub(self.root / name, ads, start_scheduler=False)
        h.dev_root = self.dev_root
        return h

    def _seed_project(self, name: str, init_git: bool = True) -> Path:
        p = self.dev_root / name
        (p / "node_modules" / "pkg").mkdir(parents=True)
        (p / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (p / ".venv" / "bin").mkdir(parents=True)
        (p / ".venv" / "bin" / "activate").write_text("# venv\n", encoding="utf-8")
        (p / "config").mkdir(parents=True)
        (p / "config" / "secrets.local.json").write_text(
            json.dumps({"api_token": CRED_WT_INC}) + "\n",
            encoding="utf-8",
        )
        (p / ".worktreeinclude").write_text("config/*.local.json\n.env*\n", encoding="utf-8")
        (p / ".env").write_text(f"SECRET_A={CRED_ENV}\n", encoding="utf-8")
        (p / ".env.local").write_text(f"SECRET_B={CRED_ENV_LOCAL}\n", encoding="utf-8")
        (p / ".env.example").write_text("SECRET_A=placeholder\n", encoding="utf-8")
        (p / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        if init_git:
            (p / ".gitignore").write_text("node_modules/\n.venv/\n.env\n.env.*\n!.env.example\nconfig/*.local.json\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=p, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=p, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=p, check=True)
            subprocess.run(["git", "add", "."], cwd=p, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=p, check=True)
        return p

    def _drain(self, hub: Hub, task_id: str, limit: int = 20):
        for _ in range(limit):
            row = hub.db.execute(
                "SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1",
                (task_id,),
            ).fetchone()
            if not row:
                break
            hub._execute(row[0])

    def _assert_no_creds_in_text(self, blob: str, context: str):
        for cred in ALL_FAKE_CREDS:
            self.assertNotIn(cred, blob, f"Fake credential leaked in {context}!")

    def _start_http(self, hub: Hub):
        cls = type("InhTestHandler", (Handler,), {"hub": hub, "remote_token": None, "log_message": lambda *a: None})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), cls)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_port

        def req(path: str, body=None, raw: bool = False):
            url = f"http://127.0.0.1:{port}{path}"
            headers = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"}
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            r = urllib.request.Request(url, data=data, headers=headers, method="POST" if body is not None else "GET")
            with urllib.request.urlopen(r, timeout=8) as resp:
                b = resp.read()
                return b.decode("utf-8") if raw else json.loads(b.decode("utf-8"))

        return srv, req

    def test_1_default_never_copies_env_or_worktreeinclude_across_modes_and_uninitialized_repo(self):
        hub = self._make_hub("h_default")
        hub.adapters["codex"].run = lambda p, w, **kw: (
            Path(kw["project_dir"], "app.py").write_text("VALUE = 2\n", encoding="utf-8"),
            Result("done", "Updated app.py cleanly.", "", 0.02),
        )[1]
        hub.adapters["claude"].run = lambda p, w, **kw: (
            Result("done", "推荐方案：codex\n| 参赛者 | 正确性 | 需求覆盖 | 测试结果 | 回归风险 |\n|---|---|---|---|---|\n| claude | 好 | 全 | 无 | 低 |\n| codex | 优 | 全 | 无 | 低 |\n", "", 0.02)
            if "裁判" in p
            else (
                Path(kw["project_dir"], "app.py").write_text("VALUE = 3\n", encoding="utf-8"),
                Result("done", "Claude updated app.py.", "", 0.02),
            )[1]
        )
        srv, req = self._start_http(hub)
        try:
            # Case A: Brand-new uninitialized folder (no .git, no .gitignore yet!) + .worktreeinclude + .env*
            proj_fresh = self._seed_project("fresh_uninit", init_git=False)
            cand_data = req(f"/api/worktree-files?project_dir={urllib.parse.quote(str(proj_fresh))}")
            self._assert_no_creds_in_text(json.dumps(cand_data, ensure_ascii=False), "GET /api/worktree-files")
            self.assertEqual(set(cand_data["dependency_dirs"]), {"node_modules", ".venv"})
            cand_paths = {c["path"] for c in cand_data["candidates"]}
            self.assertIn(".env", cand_paths)
            self.assertIn(".env.local", cand_paths)
            self.assertIn("config/secrets.local.json", cand_paths)

            tid_pipe = req("/api/tasks", {
                "title": "Uninit default worktree",
                "goal": "Update VALUE",
                "agents": ["codex"],
                "mode": "pipeline",
                "project_dir": str(proj_fresh),
                "use_worktree": True,
            })["id"]
            self._drain(hub, tid_pipe)
            t_pipe = next(x for x in req(f"/api/tasks/{tid_pipe}")["tasks"] if x["id"] == tid_pipe)
            wt_pipe = Path(t_pipe["worktree_dir"])

            # Dependencies ARE symlinked; tracked/starter safe files exist; .env* & .worktreeinclude are NOT copied!
            self.assertTrue((wt_pipe / "node_modules").is_symlink())
            self.assertTrue((wt_pipe / ".venv").is_symlink())
            self.assertTrue((wt_pipe / ".env.example").is_file())
            self.assertFalse((wt_pipe / ".env").exists())
            self.assertFalse((wt_pipe / ".env.local").exists())
            self.assertFalse((wt_pipe / "config" / "secrets.local.json").exists())

            # Fake credentials must NOT enter Git history of proj_fresh or wt_pipe, Diff, Export, or APIs
            for repo_p in (proj_fresh, wt_pipe):
                git_log_p = subprocess.run(["git", "log", "-p", "--all"], cwd=repo_p, capture_output=True, text=True, check=True).stdout
                self._assert_no_creds_in_text(git_log_p, f"git log -p in {repo_p.name}")

            self._assert_no_creds_in_text(json.dumps(req("/api/state"), ensure_ascii=False), "/api/state")
            self._assert_no_creds_in_text(json.dumps(req(f"/api/tasks/{tid_pipe}"), ensure_ascii=False), "/api/tasks/<id>")
            self._assert_no_creds_in_text(json.dumps(req(f"/api/tasks/{tid_pipe}/git"), ensure_ascii=False), "/api/tasks/<id>/git")
            self._assert_no_creds_in_text(json.dumps(req(f"/api/tasks/{tid_pipe}/files"), ensure_ascii=False), "/api/tasks/<id>/files")
            self._assert_no_creds_in_text(req(f"/api/tasks/{tid_pipe}/export", raw=True), "/api/tasks/<id>/export")
            self._assert_no_creds_in_text((hub.root / "runs" / tid_pipe / "thread.md").read_text("utf-8"), "runs/thread.md")

            # Case B: Arena mode on existing git repo — neither contender worktree receives .env* or .worktreeinclude
            proj_git = self._seed_project("arena_git", init_git=True)
            tid_arena = req("/api/tasks", {
                "title": "Arena default worktree",
                "goal": "Update app.py",
                "agents": ["claude", "codex"],
                "leader": "claude",
                "mode": "arena",
                "project_dir": str(proj_git),
            })["id"]
            self._drain(hub, tid_arena)
            t_arena = next(x for x in req(f"/api/tasks/{tid_arena}")["tasks"] if x["id"] == tid_arena)
            slots = json.loads(t_arena["arena_meta"])["slots"]
            for c_name, slot in slots.items():
                c_wt = Path(slot["worktree_dir"])
                self.assertTrue((c_wt / "node_modules").is_symlink(), c_name)
                self.assertFalse((c_wt / ".env").exists(), c_name)
                self.assertFalse((c_wt / ".env.local").exists(), c_name)
                self.assertFalse((c_wt / "config" / "secrets.local.json").exists(), c_name)

            # Case C: Auto mode with use_worktree=True — triage dynamically creates worktree without copying .env*
            hub.adapters["claude"].run = lambda p, w, **kw: Result(
                "done",
                '```json\n{"level":"L1","strategy":"single","agents":["codex"],"reason":"simple"}\n```',
                "",
                0.02,
            )
            tid_auto = req("/api/tasks", {
                "title": "Auto default worktree",
                "goal": "Update app.py",
                "agents": ["claude", "codex"],
                "mode": "auto",
                "project_dir": str(proj_git),
                "use_worktree": True,
            })["id"]
            self._drain(hub, tid_auto)
            wt_auto = Path(next(x for x in req(f"/api/tasks/{tid_auto}")["tasks"] if x["id"] == tid_auto)["worktree_dir"])
            self.assertTrue((wt_auto / "node_modules").is_symlink())
            self.assertFalse((wt_auto / ".env").exists())
            self.assertFalse((wt_auto / "config" / "secrets.local.json").exists())
        finally:
            srv.shutdown()
            srv.server_close()
            hub.close()

    def test_2_explicit_selection_copies_only_chosen_file_and_blocks_all_leak_channels(self):
        hub = self._make_hub("h_explicit")
        proj = self._seed_project("explicit_proj", init_git=True)
        # Also place an untracked markdown file in .worktreeinclude to verify toolless _project_docs won't leak it
        (proj / "secret_notes.md").write_text(f"Note: {CRED_WT_INC}\n", encoding="utf-8")
        (proj / ".worktreeinclude").write_text("config/*.local.json\nsecret_notes.md\n", encoding="utf-8")
        (proj / ".gitignore").write_text(
            "node_modules/\n.venv/\n.env\n.env.*\n!.env.example\nconfig/*.local.json\nsecret_notes.md\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".worktreeinclude", ".gitignore"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "update ignore"], cwd=proj, check=True)

        def check_and_edit(prompt, workdir, **kw):
            w = Path(kw["project_dir"])
            # Explicitly selected file MUST exist; unselected .env and .env.local MUST NOT exist!
            assert (w / "config" / "secrets.local.json").is_file(), "selected file missing"
            assert not (w / ".env").exists(), "unselected .env was copied!"
            assert not (w / ".env.local").exists(), "unselected .env.local was copied!"
            assert not (w / "secret_notes.md").exists(), "unselected .worktreeinclude md was copied!"
            (w / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            return Result("done", "Implemented feature without printing credentials.", "", 0.02)

        hub.adapters["codex"].run = check_and_edit
        hub.adapters["minimax"].run = lambda prompt, workdir, **kw: (
            self._assert_no_creds_in_text(prompt, "toolless agent prompt"),
            Result("done", "# Summary\nAll clean.\n", "", 0.02),
        )[1]
        hub.adapters["claude"].run = lambda prompt, workdir, **kw: Result(
            "done",
            '```json\n{"subtasks":[{"title":"Code","agent":"codex","instructions":"edit","acceptance":"ok"},{"title":"Doc","agent":"minimax","instructions":"doc","acceptance":"ok"}]}\n```'
            if "拆分" in prompt or "JSON" in prompt
            else "验收结论：通过\n完成了要求。",
            "",
            0.02,
        )

        srv, req = self._start_http(hub)
        try:
            tid = req("/api/tasks", {
                "title": "Explicit single file inheritance",
                "goal": "Update app.py and write summary doc",
                "agents": ["claude", "codex", "minimax"],
                "leader": "claude",
                "mode": "leader",
                "project_dir": str(proj),
                "use_worktree": True,
                "inherit_files": ["config/secrets.local.json"],
            })["id"]
            self._drain(hub, tid, limit=25)

            snap = req(f"/api/tasks/{tid}")
            t_row = next(x for x in snap["tasks"] if x["id"] == tid)
            self.assertEqual(t_row["status"], "done")
            self.assertEqual(json.loads(t_row["inherit_files"]), ["config/secrets.local.json"])
            wt_dir = Path(t_row["worktree_dir"])
            self.assertEqual((wt_dir / "config" / "secrets.local.json").stat().st_mode & 0o777, 0o600)
            self.assertFalse((wt_dir / ".env").exists())
            self.assertFalse((wt_dir / ".env.local").exists())

            # Inspect Git / Diff before merge, then merge into main project, then inspect again
            git_pre = req(f"/api/tasks/{tid}/git")
            self._assert_no_creds_in_text(json.dumps(git_pre, ensure_ascii=False), "GET /git pre-merge")
            self.assertNotIn("config/secrets.local.json", {f["path"] for f in git_pre["files"]})

            merge_res = req(f"/api/tasks/{tid}/git", {"action": "merge"})
            self.assertTrue(merge_res["ok"])

            for repo_p in (proj, wt_dir):
                git_log_p = subprocess.run(["git", "log", "-p", "--all"], cwd=repo_p, capture_output=True, text=True, check=True).stdout
                self._assert_no_creds_in_text(git_log_p, f"git log -p after merge ({repo_p.name})")

            # Deliverables list & file/site preview MUST block inherited config/secrets.local.json
            files_resp = req(f"/api/tasks/{tid}/files")
            listed = {f["path"] for f in files_resp["files"]}
            self.assertNotIn("config/secrets.local.json", listed)
            self.assertNotIn(".env", listed)
            for bad_url in (
                f"/api/tasks/{tid}/file?path=config/secrets.local.json",
                f"/api/tasks/{tid}/file?path=config/secrets.local.json&raw=1",
                f"/api/tasks/{tid}/file?path=config/secrets.local.json&download=1",
                f"/api/tasks/{tid}/site/config/secrets.local.json",
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    req(bad_url, raw=True)
                self.assertEqual(ctx.exception.code, 400, bad_url)
                ctx.exception.close()

            # State, Task detail, Candidate scan, Markdown export & thread.md MUST contain zero credential content
            self._assert_no_creds_in_text(json.dumps(req("/api/state"), ensure_ascii=False), "/api/state")
            self._assert_no_creds_in_text(json.dumps(req(f"/api/tasks/{tid}"), ensure_ascii=False), "/api/tasks/<id>")
            self._assert_no_creds_in_text(req(f"/api/tasks/{tid}/export", raw=True), "/api/tasks/<id>/export")
            self._assert_no_creds_in_text((hub.root / "runs" / tid / "thread.md").read_text("utf-8"), "runs/thread.md")
        finally:
            srv.shutdown()
            srv.server_close()
            hub.close()

    def test_3_rejects_symlinks_out_of_bounds_wildcards_and_toctou_symlink_swap(self):
        hub = self._make_hub("h_illegal")
        proj = self._seed_project("illegal_proj", init_git=True)
        # Create symlinks: leaf -> outside, leaf -> inside .env, and dir symlink -> outside_dir
        os.symlink(self.outside_dir / "outside.env", proj / "link_outside.env")
        os.symlink(proj / ".env", proj / "link_inside.env")
        os.symlink(self.outside_dir, proj / "linked_dir")

        srv, req = self._start_http(hub)
        try:
            # Candidate discovery must ignore symlinks completely
            cands = {c["path"] for c in req(f"/api/worktree-files?project_dir={urllib.parse.quote(str(proj))}")["candidates"]}
            self.assertNotIn("link_outside.env", cands)
            self.assertNotIn("link_inside.env", cands)
            self.assertFalse(any(p.startswith("linked_dir") for p in cands))

            illegal_inputs = [
                ["../outside_secrets/outside.env"],
                ["config/../../outside_secrets/outside.env"],
                ["/etc/hosts"],
                ["~/.env"],
                ["config\\secrets.local.json"],
                ["config/*.local.json"],
                [".git/config"],
                ["node_modules/pkg/index.js"],
                ["does_not_exist.json"],
                ["link_outside.env"],
                ["link_inside.env"],
                ["linked_dir/outside.env"],
                ".env",  # non-list
            ]
            for bad in illegal_inputs:
                with self.assertRaises(urllib.error.HTTPError, msg=f"Should reject {bad!r}") as ctx:
                    req("/api/tasks", {
                        "title": "Illegal path test",
                        "goal": "Should fail",
                        "agents": ["codex"],
                        "mode": "pipeline",
                        "project_dir": str(proj),
                        "use_worktree": True,
                        "inherit_files": bad,
                    })
                self.assertEqual(ctx.exception.code, 400)
                err_body = ctx.exception.read().decode("utf-8")
                ctx.exception.close()
                self._assert_no_creds_in_text(err_body, f"error response for {bad!r}")

            # Ensure no tasks or orphan worktrees were created by rejected requests
            self.assertEqual(len(req("/api/state")["tasks"]), 0)

            # Direct hydrate_worktree re-validation check (e.g. file swapped into symlink right before hydration)
            swap_file = proj / "config" / "swap.local.json"
            swap_file.write_text('{"ok": 1}\n', encoding="utf-8")
            valid_list = git_ops.validate_inherit_files(["config/swap.local.json"], proj)
            self.assertEqual(valid_list, ["config/swap.local.json"])
            swap_file.unlink()
            os.symlink(self.outside_dir / "outside.env", swap_file)
            wt_tmp = self.root / "manual_wt"
            wt_tmp.mkdir()
            with self.assertRaises(ValueError):
                git_ops.hydrate_worktree(proj, wt_tmp, inherit_files=valid_list)
            self.assertFalse((wt_tmp / "config" / "swap.local.json").exists())
        finally:
            srv.shutdown()
            srv.server_close()
            hub.close()

    def test_4_legacy_tasks_and_existing_worktrees_are_not_deleted_or_migrated(self):
        hub_dir = self.root / "legacy_hub"
        hub_dir.mkdir(parents=True)
        proj = self._seed_project("legacy_proj", init_git=True)

        # Create a legacy worktree with a pre-existing .env file (as created by older versions)
        legacy_wt = git_ops.create_worktree(proj, hub_dir, "a" * 32)
        wt_path = Path(legacy_wt["worktree_dir"])
        (wt_path / ".env").write_text("LEGACY_EXISTING_FILE=keep_as_is\n", encoding="utf-8")
        os.chmod(wt_path / ".env", 0o600)

        # Build an older SQLite database WITHOUT inherit_files column on tasks or schedules
        db_path = hub_dir / "hub.sqlite3"
        con = sqlite3.connect(db_path)
        con.executescript("""
        CREATE TABLE tasks (
          id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, agents TEXT NOT NULL,
          mode TEXT NOT NULL, initiator TEXT NOT NULL, status TEXT NOT NULL,
          created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
          project_dir TEXT NOT NULL DEFAULT '', worktree_dir TEXT NOT NULL DEFAULT '',
          worktree_branch TEXT NOT NULL DEFAULT '', base_commit TEXT NOT NULL DEFAULT '');
        CREATE TABLE schedules (
          id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, agents TEXT NOT NULL,
          mode TEXT NOT NULL, leader TEXT NOT NULL DEFAULT '', project_dir TEXT NOT NULL DEFAULT '',
          use_worktree INTEGER NOT NULL DEFAULT 0, verify_cmd TEXT NOT NULL DEFAULT '',
          spec TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, next_run_at REAL NOT NULL DEFAULT 0,
          last_run_at TEXT NOT NULL DEFAULT '', last_task_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
        """)
        legacy_tid = "a" * 32
        con.execute(
            "INSERT INTO tasks(id,title,goal,agents,mode,initiator,status,created_at,project_dir,worktree_dir,worktree_branch,base_commit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (legacy_tid, "Legacy Task", "Keep intact", '["codex"]', "pipeline", "local", "done", "2026-11-01T00:00:00+00:00", str(proj), str(wt_path), legacy_wt["branch"], legacy_wt["base_commit"]),
        )
        con.commit()
        con.close()

        hub = self._make_hub("legacy_hub")
        try:
            # Existing worktree & its pre-existing .env file are NOT deleted or silently migrated
            self.assertTrue(wt_path.is_dir())
            self.assertTrue((wt_path / ".env").is_file())
            self.assertEqual((wt_path / ".env").read_text("utf-8"), "LEGACY_EXISTING_FILE=keep_as_is\n")

            snap = hub.snapshot(legacy_tid)
            t_row = next(x for x in snap["tasks"] if x["id"] == legacy_tid)
            self.assertEqual(t_row["inherit_files"], "[]")

            # Git review, files list, and export all continue working cleanly on legacy task
            gi = hub.task_git(legacy_tid)
            self.assertTrue(gi["enabled"])
            flist = {f["path"] for f in hub.task_files(legacy_tid)["files"]}
            self.assertNotIn(".env", flist)
            _, md = hub.export_markdown(legacy_tid)
            self.assertNotIn("keep_as_is", md.decode("utf-8"))
        finally:
            hub.close()

    def test_5_frontend_inherit_picker_bilingual_default_unchecked_and_paths_only(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text("utf-8")
        script_src = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)[0]

        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');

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
    this.type = '';
    this.value = '';
    this.checked = false;
    this.dataset = {};
    this.children = [];
    this.onclick = null;
    this.onchange = null;
    this.onkeydown = null;
  }
  append(...kids) {
    for (const k of kids) if (k != null) this.children.push(typeof k === 'string' ? new FakeEl('#text', k) : k);
  }
  replaceChildren(...kids) { this.children = []; this.append(...kids); }
  findAll(pred, acc = []) {
    if (pred(this)) acc.push(this);
    for (const c of this.children) c.findAll(pred, acc);
    return acc;
  }
  fullText() { return [this.textContent, ...this.children.map(c => c.fullText())].filter(Boolean).join(' '); }
}

const document = { createElement: tag => new FakeEl(tag) };
const node = (tag, text = '', cls = '') => new FakeEl(tag, text, cls);
let curLang = 'zh', curDir = '/proj/a';
const fetch = async () => ({
  ok: true,
  json: async () => ({
    project_dir: curDir,
    dependency_dirs: ['node_modules', '.venv'],
    has_worktreeinclude: true,
    candidates: [
      { path: '.env', source: 'env' },
      { path: 'config/secrets.local.json', source: 'worktreeinclude' },
    ],
  }),
});

eval([sliceFn('validateClientRelPath'), sliceFn('mountInheritPicker')].join('\n'));

(async () => {
  const box = new FakeEl('div');
  const picker = mountInheritPicker(box, () => curDir);
  picker.setSelected([], curDir);
  await new Promise(r => setTimeout(r, 20));

  const chksZh = box.findAll(e => e.tag === 'input' && e.type === 'checkbox');
  const defaultSelected = picker.getSelected();
  const zhText = box.fullText();

  // Check one candidate, verify getSelected(), then switch curDir and sync(true) -> must reset to empty!
  chksZh[1].checked = true;
  chksZh[1].onchange();
  const afterTick = picker.getSelected();

  curLang = 'en';
  picker.render();
  const enSelectedText = box.fullText();

  curDir = '/proj/b';
  picker.sync(true);
  await new Promise(r => setTimeout(r, 150));
  const afterDirSwitch = picker.getSelected();
  const enDefaultText = box.fullText();

  console.log(JSON.stringify({
    chkCount: chksZh.length,
    defaultSelected,
    afterTick,
    afterDirSwitch,
    zhText,
    enSelectedText,
    enDefaultText,
    badTraversal: validateClientRelPath('../secret'),
    badGlob: validateClientRelPath('config/*.json'),
    goodRel: validateClientRelPath('config/local.json'),
  }));
})();
"""
        with tempfile.TemporaryDirectory() as td:
            src_f, run_f = Path(td) / "s.js", Path(td) / "h.js"
            src_f.write_text(script_src, encoding="utf-8")
            run_f.write_text(harness, encoding="utf-8")
            proc = subprocess.run([node_bin, str(run_f), str(src_f)], capture_output=True, text=True, check=True, timeout=15)
            out = json.loads(proc.stdout)

        self.assertEqual(out["chkCount"], 2)
        self.assertEqual(out["defaultSelected"], [])
        self.assertEqual(out["afterTick"], ["config/secrets.local.json"])
        self.assertEqual(out["afterDirSwitch"], [])
        self.assertIn("默认不复制 .env*", out["zhText"])
        self.assertIn("不等于 AI 子进程的文件系统权限隔离", out["zhText"])
        self.assertIn("(1 selected)", out["enSelectedText"])
        self.assertIn("None Copied by Default", out["enDefaultText"])
        self.assertIn("NOT OS filesystem permissions", out["enDefaultText"])
        self.assertFalse(out["badTraversal"]["ok"])
        self.assertFalse(out["badGlob"]["ok"])
        self.assertTrue(out["goodRel"]["ok"])


if __name__ == "__main__":
    unittest.main()
