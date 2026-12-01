from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import git_ops
import hub as hub_mod
from adapters import Adapter, Result
from hub import Hub

FAKE = str(Path(__file__).resolve().parent / "fake_agent.py")
CRED_A = "sk-fake-guard-private-55101"
CRED_B = "sk-fake-guard-nested-55102"
ALL_CREDS = (CRED_A, CRED_B)


def git(cwd, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


class WorktreeCredentialGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ath_guard_")
        self.root = Path(self.tmp.name)
        self.dev_root = self.root / "projects"
        self.dev_root.mkdir()
        self.env = mock.patch.dict(os.environ, {"AGENT_HUB_CONFIG": str(self.root / "cfg")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    # ------------------------------------------------------------------ helpers
    def _hub(self, name="hub") -> Hub:
        ads = {n: Adapter(n, [sys.executable, FAKE], timeout=15) for n in ("claude", "codex")}
        h = Hub(self.root / name, ads, start_scheduler=False)
        h.dev_root = self.dev_root

        def edit(prompt, workdir, **kw):
            if "裁判" in prompt:
                return Result("done", "推荐方案：codex\n| 参赛者 | 正确性 | 需求覆盖 | 测试结果 | 回归风险 |\n|---|---|---|---|---|\n", "", 0.01)
            Path(kw["project_dir"], "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            return Result("done", "edited app.py", "", 0.01)

        for n in ads:
            h.adapters[n].run = edit
        return h

    def _drain(self, h: Hub, tid: str):
        for _ in range(20):
            row = h.db.execute("SELECT id FROM messages WHERE task_id=? AND status='queued' ORDER BY rowid LIMIT 1", (tid,)).fetchone()
            if not row:
                return
            h._execute(row[0])

    def _fresh_project(self, name: str) -> Path:
        p = self.dev_root / name
        (p / "data" / "keys").mkdir(parents=True)
        (p / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (p / "private.local.json").write_text(json.dumps({"token": CRED_A}), encoding="utf-8")
        (p / "data" / "keys" / "service-account.cfg").write_text(f"secret={CRED_B}\n", encoding="utf-8")
        return p

    def _assert_never_committed(
        self,
        repo: Path,
        rels=("private.local.json", "data/keys/service-account.cfg"),
        creds=ALL_CREDS,
        check_status: bool = True,
    ):
        log = git(repo, "log", "-p", "--all")
        blob = log.stdout + log.stderr
        for c in creds:
            self.assertNotIn(c, blob, f"fake credential in git history of {repo}")
        names = git(repo, "log", "--all", "--name-only", "--format=").stdout
        index = git(repo, "ls-files", "--cached").stdout
        staged = git(repo, "diff", "--cached", "--name-only").stdout
        for rel in rels:
            self.assertNotIn(rel, names.splitlines(), f"{rel} appeared in a commit of {repo}")
            self.assertNotIn(rel, index.splitlines(), f"{rel} is in the index of {repo}")
            self.assertNotIn(rel, staged.splitlines(), f"{rel} is staged in {repo}")
        if not check_status:
            return
        status = git(repo, "status", "--porcelain").stdout
        for rel in rels:
            self.assertNotIn(rel, status, f"{rel} shows as untracked/unignored in {repo}")

    def _assert_no_task_and_no_worktree(self, h: Hub, proj: Path):
        self.assertEqual(h.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        wt_root = h.root / "worktrees"
        self.assertFalse(wt_root.exists() and any(wt_root.iterdir()), "orphan worktree left behind")
        if (proj / ".git").exists():
            wl = git(proj, "worktree", "list", "--porcelain").stdout
            self.assertEqual(wl.count("worktree "), 1, wl)
            self.assertNotIn("hub/", git(proj, "branch", "--list").stdout)

    # ------------------------------------------------------------------ ① first snapshot protection
    def test_1_fresh_non_git_project_arbitrary_names_never_committed(self):
        h = self._hub()
        try:
            proj = self._fresh_project("fresh_app")
            sel = ["private.local.json", "data/keys/service-account.cfg"]
            tid = h.create_task("fresh", "edit app", ["codex"], "pipeline", project_dir=str(proj), use_worktree=True, inherit_files=sel)
            self._drain(h, tid)
            t = h.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            self.assertEqual(t["status"], "done")
            wt = Path(t["worktree_dir"])
            for rel in sel:
                self.assertTrue((wt / rel).is_file())
                self.assertEqual((wt / rel).stat().st_mode & 0o777, 0o600)
                self.assertTrue((proj / rel).is_file(), "original working-tree file must stay")
            self.assertGreaterEqual(int(git(proj, "rev-list", "--all", "--count").stdout.strip()), 1)
            self._assert_never_committed(proj)
            self._assert_never_committed(wt)
            h.task_git_action(tid, {"action": "merge"})
            self._assert_never_committed(proj)
            self.assertEqual((proj / "app.py").read_text("utf-8"), "VALUE = 2\n")

            # Also verify an unborn external Git repo (`git init` with 0 commits)
            unborn = self._fresh_project("unborn_app")
            git(unborn, "init", "-q")
            git(unborn, "config", "user.email", "t@e.x")
            git(unborn, "config", "user.name", "T")
            tid_u = h.create_task("unborn", "edit app", ["codex"], "pipeline", project_dir=str(unborn), use_worktree=True, inherit_files=sel)
            self._drain(h, tid_u)
            wt_u = Path(h.db.execute("SELECT worktree_dir FROM tasks WHERE id=?", (tid_u,)).fetchone()[0])
            self._assert_never_committed(unborn)
            self._assert_never_committed(wt_u)
        finally:
            h.close()

    def test_2_existing_managed_repo_selected_file_protected_for_all_later_snapshots(self):
        h = self._hub()
        try:
            proj = self.dev_root / "managed_app"
            proj.mkdir()
            (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            t0 = h.create_task("init", "edit", ["codex"], "pipeline", project_dir=str(proj))
            self._drain(h, t0)
            self.assertTrue((Path(git(proj, "rev-parse", "--absolute-git-dir").stdout.strip()) / hub_mod.GIT_MARK).exists())
            (proj / "data" / "keys").mkdir(parents=True)
            (proj / "private.local.json").write_text(json.dumps({"token": CRED_A}), encoding="utf-8")
            (proj / "data" / "keys" / "service-account.cfg").write_text(f"secret={CRED_B}\n", encoding="utf-8")
            sel = ["private.local.json", "data/keys/service-account.cfg"]
            tid = h.create_task("sel", "edit", ["claude", "codex"], "arena", leader="claude", project_dir=str(proj), inherit_files=sel)
            self._drain(h, tid)
            # a later task in the same project without selection must not commit the files either
            t2 = h.create_task("later", "edit", ["codex"], "pipeline", project_dir=str(proj))
            self._drain(h, t2)
            self._assert_never_committed(proj)
            slots = json.loads(h.db.execute("SELECT arena_meta FROM tasks WHERE id=?", (tid,)).fetchone()[0])["slots"]
            for slot in slots.values():
                self.assertTrue((Path(slot["worktree_dir"]) / "private.local.json").is_file())
                self._assert_never_committed(Path(slot["worktree_dir"]))
        finally:
            h.close()

    def test_3_tracked_selected_file_is_rejected(self):
        h = self._hub()
        try:
            proj = self._fresh_project("tracked_app")
            for args in (("init", "-q"), ("config", "user.email", "t@e.x"), ("config", "user.name", "T"), ("add", "app.py", "private.local.json"), ("commit", "-q", "-m", "user commit")):
                git(proj, *args)
            with self.assertRaises(ValueError) as ctx:
                h.create_task("tracked", "edit", ["codex"], "pipeline", project_dir=str(proj), use_worktree=True, inherit_files=["private.local.json"])
            self.assertIn("已被 Git 跟踪", str(ctx.exception))
            self._assert_no_task_and_no_worktree(h, proj)
        finally:
            h.close()

    # ------------------------------------------------------------------ ② fail closed
    def test_4_exclude_write_failure_aborts_before_any_commit(self):
        for label, prepare in (("fresh", None), ("managed", "managed")):
            with self.subTest(label):
                h = self._hub(f"hub_ex_{label}")
                try:
                    proj = self._fresh_project(f"ex_{label}")
                    head_before = ""
                    if prepare:
                        (proj / "private.local.json").unlink()
                        (proj / "data" / "keys" / "service-account.cfg").unlink()
                        t0 = h.create_task("init", "edit", ["codex"], "pipeline", project_dir=str(proj))
                        self._drain(h, t0)
                        h.db.execute("DELETE FROM messages")
                        h.db.execute("DELETE FROM tasks")
                        (proj / "private.local.json").write_text(json.dumps({"token": CRED_A}), encoding="utf-8")
                        (proj / "data" / "keys" / "service-account.cfg").write_text(f"secret={CRED_B}\n", encoding="utf-8")
                        head_before = git(proj, "rev-parse", "HEAD").stdout.strip()
                    with mock.patch.object(git_ops, "_write_excludes_strict", side_effect=OSError(28, "No space left on device")):
                        with self.assertRaises(ValueError) as ctx:
                            h.create_task("x", "edit", ["codex"], "pipeline", project_dir=str(proj), use_worktree=True,
                                          inherit_files=["private.local.json", "data/keys/service-account.cfg"])
                    self.assertIn("已中止", str(ctx.exception))
                    self._assert_no_task_and_no_worktree(h, proj)
                    if prepare:
                        self.assertEqual(git(proj, "rev-parse", "HEAD").stdout.strip(), head_before, "no new snapshot commit")
                    else:
                        self.assertNotEqual(git(proj, "rev-parse", "--verify", "HEAD").returncode, 0, "fresh repo must have no commit")
                    if (proj / ".git").exists():
                        self._assert_never_committed(proj, check_status=False)
                finally:
                    h.close()

    def test_5_private_manifest_write_failure_cleans_new_worktrees(self):
        for mode in ("pipeline", "arena"):
            with self.subTest(mode):
                h = self._hub(f"hub_mf_{mode}")
                try:
                    proj = self._fresh_project(f"mf_{mode}")
                    real = git_ops._write_inherited_manifest
                    calls = {"n": 0}

                    def flaky(gd, rels):
                        calls["n"] += 1
                        if mode == "pipeline" or calls["n"] >= 2:
                            raise OSError(13, "Permission denied")
                        return real(gd, rels)

                    kwargs = {"leader": "claude"} if mode == "arena" else {"use_worktree": True}
                    agents = ["claude", "codex"] if mode == "arena" else ["codex"]
                    sel = ["private.local.json", "data/keys/service-account.cfg"]
                    with mock.patch.object(git_ops, "_write_inherited_manifest", side_effect=flaky):
                        with self.assertRaises(ValueError) as ctx:
                            h.create_task("mf", "edit", agents, mode, project_dir=str(proj), inherit_files=sel, **kwargs)
                    self.assertIn("私有继承清单", str(ctx.exception))
                    self._assert_no_task_and_no_worktree(h, proj)
                    self._assert_never_committed(proj, rels=sel)
                finally:
                    h.close()

    def test_6_post_copy_verification_failure_aborts(self):
        h = self._hub()
        try:
            proj = self._fresh_project("verify_app")
            real_ignored = git_ops._is_ignored

            def lying(repo, rel):
                if ".agent-team-hub" in str(repo) or "worktrees" in str(repo):
                    return False
                return real_ignored(repo, rel)

            sel = ["private.local.json", "data/keys/service-account.cfg"]
            with mock.patch.object(git_ops, "_is_ignored", side_effect=lying):
                with self.assertRaises(ValueError) as ctx:
                    h.create_task("v", "edit", ["codex"], "pipeline", project_dir=str(proj), use_worktree=True, inherit_files=sel)
            self.assertIn("未被 Git 排除规则保护", str(ctx.exception))
            self._assert_no_task_and_no_worktree(h, proj)
            self._assert_never_committed(proj, rels=sel)
        finally:
            h.close()

    def test_7_broken_protection_at_runtime_blocks_snapshot_merge_and_pr(self):
        h = self._hub()
        try:
            proj = self._fresh_project("runtime_app")
            sel = ["private.local.json", "data/keys/service-account.cfg"]
            tid = h.create_task("rt", "edit", ["codex"], "pipeline", project_dir=str(proj), use_worktree=True, inherit_files=sel)
            self._drain(h, tid)
            wt = Path(h.db.execute("SELECT worktree_dir FROM tasks WHERE id=?", (tid,)).fetchone()[0])
            excl = git_ops._common_dir(proj) / "info" / "exclude"
            excl.write_text("\n".join(ln for ln in excl.read_text("utf-8").splitlines() if "private.local.json" not in ln) + "\n", encoding="utf-8")
            head_wt = git(wt, "rev-parse", "HEAD").stdout.strip()
            head_proj = git(proj, "rev-parse", "HEAD").stdout.strip()
            # Read-only Diff inspection and verify fingerprint must NOT silently repair broken exclude or leak creds
            gi = h.task_git(tid)
            for c in ALL_CREDS:
                self.assertNotIn(c, json.dumps(gi, ensure_ascii=False))
            git_ops.worktree_fingerprint(wt)
            self.assertFalse(hub_mod.git_snapshot(wt, "should be refused"))
            self.assertFalse(hub_mod.git_snapshot(proj, "should be refused"))
            self.assertEqual(git(wt, "rev-parse", "HEAD").stdout.strip(), head_wt)
            self.assertEqual(git(proj, "rev-parse", "HEAD").stdout.strip(), head_proj)
            with self.assertRaises(ValueError) as m_ctx:
                h.task_git_action(tid, {"action": "merge"})
            self.assertIn("已禁止合并", str(m_ctx.exception))
            with self.assertRaises(ValueError) as p_ctx:
                git_ops.create_pull_request(wt, "hub/x", "t")
            self.assertIn("已禁止提交 PR", str(p_ctx.exception))
            self._assert_never_committed(proj, rels=sel, check_status=False)
            for repo in (proj, wt):
                for c in ALL_CREDS:
                    self.assertNotIn(c, git(repo, "log", "-p", "--all").stdout)
                for r in sel:
                    self.assertNotIn(r, git(repo, "ls-files", "--cached").stdout)
                    self.assertTrue((repo / r).is_file())
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main()
