"""Git worktree sandboxes, step diffs, rollback, merge, PR, and deterministic verify gates (stdlib only)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

GIT_MARK = "agent-team-hub"
MAX_DIFF_CHARS = 200_000
MAX_VERIFY_CHARS = 6_000
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
BRANCH_SAFE = re.compile(r"[^a-zA-Z0-9._-]+")
HYDRATE_SYMLINK_DIRS = ("node_modules", ".venv", "venv", "vendor", ".pnpm-store")
ENV_TEMPLATE_NAMES = {".env.example", ".env.sample", ".env.template", ".env.dist"}


def _ensure_local_git_excludes(wt_dir: Path, rel_paths: list[str]) -> None:
    """Ensure hydrated symlinks/env files are ignored by Git even if the repo lacks a .gitignore entry."""
    if not rel_paths:
        return
    need: list[str] = []
    for rel in rel_paths:
        chk = run_git(wt_dir, "check-ignore", "-q", rel, timeout=5)
        if chk.returncode != 0:
            need.append("/" + rel.lstrip("/"))
    if not need:
        return
    cd = run_git(wt_dir, "rev-parse", "--git-common-dir", timeout=10)
    if cd.returncode != 0 or not cd.stdout.strip():
        return
    common_dir = (wt_dir / cd.stdout.strip()).resolve()
    excl_file = common_dir / "info" / "exclude"
    try:
        excl_file.parent.mkdir(parents=True, exist_ok=True)
        existing = excl_file.read_text(encoding="utf-8", errors="replace") if excl_file.is_file() else ""
        existing_lines = {ln.strip() for ln in existing.splitlines()}
        additions = [entry for entry in need if entry not in existing_lines]
        if additions:
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            excl_file.write_text(existing + prefix + "\n".join(additions) + "\n", encoding="utf-8")
    except OSError:
        pass


def hydrate_worktree(proj: Path, wt_dir: Path) -> list[str]:
    """Inherit untracked dependencies (node_modules/.venv symlinks), .env*, and .worktreeinclude into wt_dir."""
    proj = proj.resolve()
    wt_dir = wt_dir.resolve()
    hydrated: list[str] = []
    excluded: list[str] = []

    # 1. Zero-copy symlink of heavy dependency directories
    for d in HYDRATE_SYMLINK_DIRS:
        src = proj / d
        dst = wt_dir / d
        if dst.exists() or dst.is_symlink() or not src.is_dir():
            continue
        try:
            resolved = src.resolve()
            if not resolved.is_relative_to(proj) or not resolved.is_dir():
                continue
            os.symlink(resolved, dst)
            hydrated.append(d)
            excluded.append(d)
        except OSError:
            continue

    # 2. Safe copy of top-level local .env* files (mode 0600, never symlinked outside proj, never committed)
    try:
        entries = sorted(proj.iterdir(), key=lambda p: p.name)
    except OSError:
        entries = []
    for src in entries:
        name = src.name
        if not (name == ".env" or name.startswith(".env.")):
            continue
        if name.lower() in ENV_TEMPLATE_NAMES:
            continue
        dst = wt_dir / name
        if dst.exists() or dst.is_symlink() or src.is_symlink():
            continue
        try:
            resolved = src.resolve()
            if not resolved.is_relative_to(proj) or not resolved.is_file() or resolved.stat().st_size > 256 * 1024:
                continue
            shutil.copy2(resolved, dst)
            os.chmod(dst, 0o600)
            hydrated.append(name)
            excluded.append(name)
        except OSError:
            continue

    # 3. Optional .worktreeinclude glob support (compatible with T3 Code / Cursor conventions)
    inc_file = proj / ".worktreeinclude"
    if inc_file.is_file() and not inc_file.is_symlink():
        try:
            raw_inc = inc_file.read_text(encoding="utf-8", errors="replace")[:16384]
        except OSError:
            raw_inc = ""
        for line in raw_inc.splitlines():
            pat = line.strip()
            if not pat or pat.startswith("#") or pat.startswith("!") or ".." in pat or pat.startswith("/"):
                continue
            try:
                matches = list(proj.glob(pat))[:40]
            except (OSError, ValueError):
                continue
            for m in matches:
                if m.is_symlink() or not m.is_file():
                    continue
                try:
                    res_m = m.resolve()
                    if not res_m.is_relative_to(proj) or res_m.stat().st_size > 1024 * 1024:
                        continue
                    rel = res_m.relative_to(proj)
                    if ".git" in rel.parts:
                        continue
                    dst_m = wt_dir / rel
                    if dst_m.exists() or dst_m.is_symlink():
                        continue
                    dst_m.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(res_m, dst_m)
                    if dst_m.name == ".env" or dst_m.name.startswith(".env."):
                        os.chmod(dst_m, 0o600)
                    rel_str = rel.as_posix()
                    hydrated.append(rel_str)
                    excluded.append(rel_str)
                except OSError:
                    continue

    _ensure_local_git_excludes(wt_dir, excluded)
    return hydrated


def run_git(cwd: Path | str, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", "-c", "user.name=Agent Team Hub", "-c", "user.email=agent-team-hub@localhost",
         "-c", "commit.gpgsign=false", "-c", "core.quotepath=false", "-C", str(cwd), *args],
         stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env,
    )


def repo_info(path: Path | str) -> dict:
    """Inspect whether path is inside a git repo and whether Hub manages its gitdir."""
    p = Path(path)
    try:
        top = run_git(p, "rev-parse", "--show-toplevel", timeout=15)
        if top.returncode != 0:
            return {"is_git": False, "managed": False, "top": "", "branch": "", "head": ""}
        gitdir = Path(run_git(p, "rev-parse", "--absolute-git-dir", timeout=15).stdout.strip() or ".")
        branch = run_git(p, " symbolic-ref"[1:], "--short", "HEAD", timeout=10)
        branch_name = branch.stdout.strip() if branch.returncode == 0 else "HEAD"
        head = run_git(p, "rev-parse", "--verify", "HEAD", timeout=10)
        head_sha = head.stdout.strip() if head.returncode == 0 else ""
        return {
            "is_git": True,
            "managed": (gitdir / GIT_MARK).exists(),
            "top": top.stdout.strip(),
            "gitdir": str(gitdir),
            "branch": branch_name,
            "head": head_sha,
        }
    except (OSError, subprocess.SubprocessError):
        return {"is_git": False, "managed": False, "top": "", "branch": "", "head": ""}


def create_worktree(project_dir: Path | str, hub_root: Path | str, task_id: str, suffix: str = "") -> dict:
    """Create an isolated git worktree under <hub_root>/worktrees/ without touching the user's main working tree.

    If project_dir is not yet a git repo, caller should call ensure_project_repo(project_dir) first.
    If project_dir is an existing git repo with 0 commits (unborn HEAD), creates an orphan worktree branch cleanly.
    """
    proj = Path(project_dir).resolve()
    wt_root = Path(hub_root).resolve() / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    slug = f"{task_id[:10]}-{BRANCH_SAFE.sub('-', suffix).strip('-')}" if suffix else task_id[:12]
    wt_dir = wt_root / slug
    branch = f"hub/{slug}"

    info = repo_info(proj)
    if not info["is_git"]:
        raise ValueError("项目目录还不是 git 仓库，无法创建隔离工作区")

    if wt_dir.exists():
        run_git(proj, "worktree", "remove", "--force", str(wt_dir), timeout=30)
        shutil.rmtree(wt_dir, ignore_errors=True)
    run_git(proj, "branch", "-D", branch, timeout=15)

    if info["head"]:
        r = run_git(proj, "worktree", "add", "-q", "-b", branch, str(wt_dir), info["head"], timeout=60)
        base_commit = info["head"]
    else:
        r = run_git(proj, "worktree", "add", "-q", "--orphan", "-b", branch, str(wt_dir), timeout=60)
        base_commit = ""
        if r.returncode == 0:
            # Copy untracked starter files from an unborn repo into the orphan worktree so agents see them
            # (heavy dependency dirs and live .env* are handled safely right below by hydrate_worktree).
            for item in proj.iterdir():
                iname = item.name
                if iname == ".git" or iname in HYDRATE_SYMLINK_DIRS or item.is_symlink():
                    continue
                if (iname == ".env" or iname.startswith(".env.")) and iname.lower() not in ENV_TEMPLATE_NAMES:
                    continue
                dst = wt_dir / iname
                if item.is_dir():
                    shutil.copytree(item, dst, symlinks=False, dirs_exist_ok=True)
                elif item.is_file():
                    shutil.copy2(item, dst)
            run_git(wt_dir, "add", "-A", timeout=60)
            c = run_git(wt_dir, "commit", "-q", "--allow-empty", "-m", "[hub] 隔离工作区基线快照", timeout=60)
            if c.returncode == 0:
                base_commit = run_git(wt_dir, "rev-parse", "HEAD", timeout=10).stdout.strip()

    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()[-200:] or "未知原因"
        raise ValueError(f"创建 Git 隔离工作区失败：{err}")

    # Mark ONLY the linked worktree's private gitdir (.git/worktrees/<slug>) so snapshots work inside the worktree
    # while leaving the user's main repository gitdir completely untouched.
    wt_gitdir = run_git(wt_dir, "rev-parse", "--absolute-git-dir", timeout=15)
    if wt_gitdir.returncode == 0 and wt_gitdir.stdout.strip():
        (Path(wt_gitdir.stdout.strip()) / GIT_MARK).write_text("worktree managed by Agent Team Hub\n", encoding="utf-8")

    hydrated = hydrate_worktree(proj, wt_dir)
    hyd_txt = f"；已自动继承环境：{', '.join(hydrated[:6])}" + (" 等" if len(hydrated) > 6 else "") if hydrated else ""
    note = f"Git 隔离沙盒已开启（分支 {branch}{hyd_txt}）：AI 在独立工作区修改并自动存快照，不影响你主目录的当前文件，完成后可审阅 Diff 并一键合并"
    return {
        "worktree_dir": str(wt_dir),
        "branch": branch,
        "base_commit": base_commit,
        "target_branch": info["branch"],
        "hydrated": hydrated,
        "note": note,
    }


def parse_numstat(numstat_out: str, status_out: str) -> list[dict]:
    statuses: dict[str, str] = {}
    for line in status_out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            code = parts[0][:1]
            path = parts[-1]
            statuses[path] = code
    files = []
    for line in numstat_out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        add_s, del_s, path = parts
        additions = int(add_s) if add_s.isdigit() else 0
        deletions = int(del_s) if del_s.isdigit() else 0
        files.append({
            "path": path,
            "status": statuses.get(path, "M"),
            "additions": additions,
            "deletions": deletions,
        })
    return files


def inspect_git(project_dir: str, worktree_dir: str = "", base_commit: str = "",
                worktree_branch: str = "", merge_status: str = "") -> dict:
    """Return commit timeline, changed file stats, and unified diff for a dev-mode task."""
    active_path = worktree_dir or project_dir
    if not active_path or not Path(active_path).is_dir():
        return {"enabled": False, "reason": "未开启开发模式或工作目录不存在"}

    active = Path(active_path)
    info = repo_info(active)
    if not info["is_git"]:
        return {"enabled": False, "reason": "目录不是 Git 仓库"}

    proj_info = repo_info(project_dir) if project_dir and Path(project_dir).is_dir() else info
    mode = "worktree" if worktree_dir else ("managed" if info["managed"] else "external")

    base = base_commit.strip() if base_commit and SHA_RE.fullmatch(base_commit.strip()) else ""
    if base and run_git(active, "cat-file", "-e", f"{base}^{{commit}}", timeout=10).returncode != 0:
        base = ""
    if not base:
        root_rev = run_git(active, "rev-list", "--max-parents=0", "HEAD", timeout=15)
        if root_rev.returncode == 0 and root_rev.stdout.strip():
            base = root_rev.stdout.strip().splitlines()[-1]

    log_range = f"{base}..HEAD" if base and info["head"] and base != info["head"] else ("HEAD" if info["head"] else "")
    commits = []
    if info["head"]:
        fmt = "%H%x09%h%x09%cI%x09%s"
        args = ["log", "-n", "30", f"--format={fmt}"] + ([log_range] if ".." in log_range else ["HEAD"])
        lg = run_git(active, *args, timeout=15)
        for line in lg.stdout.splitlines():
            parts = line.split("\t", 3)
            if len(parts) == 4:
                commits.append({"hash": parts[0], "short": parts[1], "time": parts[2], "subject": parts[3]})

    # Diff vs base commit (includes working-tree uncommitted edits too!).
    if base:
        numstat = run_git(active, "diff", "--numstat", base, timeout=30).stdout
        namestat = run_git(active, "diff", "--name-status", base, timeout=30).stdout
        raw_diff = run_git(active, "diff", "--no-color", "--unified=3", base, timeout=30).stdout
    elif info["head"]:
        numstat = run_git(active, "diff", "--numstat", "HEAD", timeout=30).stdout
        namestat = run_git(active, "diff", "--name-status", "HEAD", timeout=30).stdout
        raw_diff = run_git(active, "diff", "--no-color", "--unified=3", "HEAD", timeout=30).stdout
    else:
        numstat = namestat = raw_diff = ""

    # Also surface brand-new untracked files if working tree hasn't snapshotted them yet.
    untracked = run_git(active, "ls-files", "--others", "--exclude-standard", timeout=15).stdout.splitlines()
    files = parse_numstat(numstat, namestat)
    seen_paths = {f["path"] for f in files}
    extra_diffs = []
    for rel in untracked[:40]:
        if rel in seen_paths:
            continue
        fp = active / rel
        if not fp.is_file() or fp.is_symlink() or fp.stat().st_size > 256 * 1024:
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.splitlines()
        files.append({"path": rel, "status": "A", "additions": len(lines), "deletions": 0})
        body = "\n".join("+" + l for l in lines[:400])
        extra_diffs.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{min(len(lines), 400)} @@\n{body}\n")

    full_diff = raw_diff + ("\n" + "".join(extra_diffs) if extra_diffs else "")
    truncated = len(full_diff) > MAX_DIFF_CHARS
    if truncated:
        full_diff = full_diff[:MAX_DIFF_CHARS] + "\n\n... [Diff 超过 200 KB，后续内容已截断] ...\n"

    return {
        "enabled": True,
        "mode": mode,
        "can_rollback": mode in ("worktree", "managed"),
        "can_merge": mode == "worktree" and merge_status != "merged" and bool(files or commits),
        "can_pr": mode == "worktree" and bool(files or commits),
        "work_dir": str(active),
        "project_dir": str(project_dir),
        "branch": worktree_branch or info["branch"],
        "target_branch": proj_info["branch"],
        "base_commit": base,
        "head_commit": info["head"],
        "merge_status": merge_status,
        "commits": commits,
        "files": files,
        "total_additions": sum(f["additions"] for f in files),
        "total_deletions": sum(f["deletions"] for f in files),
        "diff": full_diff,
        "truncated": truncated,
    }


def rollback_to(active_dir: Path | str, commit_sha: str) -> str:
    """Reset a hub-managed repo or worktree to a chosen commit SHA."""
    sha = str(commit_sha or "").strip()
    if not SHA_RE.fullmatch(sha):
        raise ValueError("无效的快照哈希")
    active = Path(active_dir)
    info = repo_info(active)
    if not info["is_git"] or not info["managed"]:
        raise ValueError("只有平台管理的仓库或隔离工作区才能一键回滚")
    if run_git(active, "cat-file", "-e", f"{sha}^{{commit}}", timeout=10).returncode != 0:
        raise ValueError("找不到该快照提交")
    r = run_git(active, "reset", "--hard", sha, timeout=30)
    if r.returncode != 0:
        raise ValueError("回滚失败：" + (r.stderr.strip()[-160:] or "未知原因"))
    run_git(active, "clean", "-fd", timeout=30)
    return run_git(active, "rev-parse", "--short", "HEAD", timeout=10).stdout.strip() or sha[:8]


def merge_worktree_into_project(project_dir: Path | str, worktree_dir: Path | str,
                                branch: str, title: str) -> dict:
    """Squash-merge or fast-merge an isolated worktree branch back into the user's project_dir safely."""
    proj, wt = Path(project_dir).resolve(), Path(worktree_dir).resolve()
    if not proj.is_dir() or not wt.is_dir():
        raise ValueError("项目目录或隔离工作区不存在")
    wt_info = repo_info(wt)
    if not wt_info["is_git"] or not wt_info["managed"]:
        raise ValueError("隔离工作区状态异常")

    # Commit any uncommitted edits in the worktree first so nothing is left behind.
    run_git(wt, "add", "-A", timeout=60)
    run_git(wt, "commit", "-q", "-m", f"[hub] 合并前自动归档：{title[:60]}", timeout=60)
    wt_head = run_git(wt, "rev-parse", "HEAD", timeout=10).stdout.strip()

    # Refuse to overwrite dirty tracked/untracked conflicting files in user's main checkout.
    dirty = run_git(proj, "status", "--porcelain", timeout=15).stdout.strip()
    if dirty:
        raise ValueError("你的主项目目录当前有未提交的本地改动，为防覆盖，请先在主目录 git commit 或 git stash 后再点一键合并")

    merge_res = run_git(proj, "merge", "--squash", branch or wt_head, timeout=60)
    if merge_res.returncode != 0:
        run_git(proj, "reset", "--merge", timeout=15)
        err = (merge_res.stderr or merge_res.stdout or "").strip()[-200:]
        raise ValueError(f"合并存在冲突，已安全中止（主目录未受影响）：{err}")

    staged = run_git(proj, " status"[1:], "--porcelain", timeout=15).stdout.strip()
    if not staged:
        return {"merged": True, "commit": repo_info(proj)["head"][:8], "note": "没有新增文件差异，无需产生新提交"}

    commit_msg = f"feat(hub): {title.strip()[:72]}"
    c = run_git(proj, "commit", "-q", "-m", commit_msg, timeout=60)
    if c.returncode != 0:
        raise ValueError("合并提交失败：" + (c.stderr.strip()[-160:] or "未知原因"))
    new_sha = run_git(proj, "rev-parse", "--short", "HEAD", timeout=10).stdout.strip()
    return {"merged": True, "commit": new_sha, "note": f"已合并到主目录分支 {repo_info(proj)['branch']}（提交 {new_sha}）"}


def create_pull_request(worktree_dir: Path | str, branch: str, title: str, body: str = "") -> dict:
    """Push the worktree branch to origin and open a GitHub PR via gh CLI."""
    wt = Path(worktree_dir).resolve()
    gh = shutil.which("gh") or ("/opt/homebrew/bin/gh" if Path("/opt/homebrew/bin/gh").exists() else None)
    if not gh:
        raise ValueError("未找到 gh 命令，请先安装 GitHub CLI（brew install gh）")
    run_git(wt, "add", "-A", timeout=60)
    run_git(wt, "commit", "-q", "-m", f"[hub] PR 提交归档：{title[:60]}", timeout=60)
    push = run_git(wt, "push", "-u", "origin", branch, timeout=90)
    if push.returncode != 0:
        err = (push.stderr or push.stdout or "").strip()[-200:] or "未知原因"
        raise ValueError(f"推送分支 {branch} 到远程失败：{err}")
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
    pr = subprocess.run(
        [gh, "pr", "create", "--head", branch, "--title", title[:120],
         "--body", body or f"Created via Agent Team Hub from isolated worktree branch `{branch}`."],
        cwd=str(wt), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, env=env,
    )
    if pr.returncode != 0:
        err = (pr.stderr or pr.stdout or "").strip()[-200:] or "未知原因"
        raise ValueError(f"分支已推送，但创建 PR 失败：{err}")
    url = pr.stdout.strip().splitlines()[-1].strip()
    return {"url": url, "branch": branch}


def cleanup_worktree(project_dir: Path | str, worktree_dir: Path | str):
    """Best-effort removal of an isolated worktree directory."""
    if not worktree_dir:
        return
    wt = Path(worktree_dir)
    try:
        if project_dir and Path(project_dir).is_dir():
            run_git(project_dir, "worktree", "remove", "--force", str(wt), timeout=30)
    except Exception:
        logging.warning("git worktree remove failed for %s", wt)
    shutil.rmtree(wt, ignore_errors=True)


def worktree_fingerprint(cwd: Path | str) -> str:
    """Compute a deterministic content fingerprint of cwd's working tree (tracked + untracked non-ignored files)."""
    p = Path(cwd)
    if not p.is_dir():
        return ""
    idx_probe = run_git(p, "rev-parse", "--git-path", "index", timeout=10)
    if idx_probe.returncode == 0 and idx_probe.stdout.strip():
        real_idx = Path(idx_probe.stdout.strip())
        if not real_idx.is_absolute():
            real_idx = (p / real_idx).resolve()
        try:
            with tempfile.TemporaryDirectory(prefix="hub_idx_") as td:
                tmp_idx = Path(td) / "index"
                if real_idx.is_file():
                    shutil.copy2(real_idx, tmp_idx)
                env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_INDEX_FILE": str(tmp_idx)}
                add_r = subprocess.run(
                    ["git", "add", "-A"],
                    cwd=str(p), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, env=env,
                )
                if add_r.returncode == 0:
                    wt_r = subprocess.run(
                        ["git", "write-tree"],
                        cwd=str(p), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, env=env,
                    )
                    if wt_r.returncode == 0 and wt_r.stdout.strip():
                        return "git-tree:" + wt_r.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    h = hashlib.sha256()
    skip_dirs = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache"}
    for root_dir, dirs, files in os.walk(p):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not (Path(root_dir) / d).is_symlink())
        for fn in sorted(files):
            fp = Path(root_dir) / fn
            if fp.is_symlink():
                continue
            rel = fp.relative_to(p).as_posix()
            try:
                data = fp.read_bytes()
            except OSError:
                continue
            h.update(f"{rel}:{len(data)}\0".encode("utf-8"))
            h.update(hashlib.sha256(data).digest())
    return "fs-sha256:" + h.hexdigest()


def run_verify_command(command: str, cwd: Path | str, timeout: int = 120) -> dict:
    """Run a user-configured deterministic verification shell command (e.g. pytest, npm test) safely."""
    cmd = str(command or "").strip()
    if not cmd:
        return {"ran": False}
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_TOKEN", "_SECRET"))}
    env["CI"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    start = time.monotonic()
    p = None
    try:
        p = subprocess.Popen(
            ["/bin/sh", "-c", cmd],
            cwd=str(cwd), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", start_new_session=True, env=env,
        )
        out, _ = p.communicate(timeout=timeout)
        duration = round(time.monotonic() - start, 2)
        tail = out[-MAX_VERIFY_CHARS:] if len(out) > MAX_VERIFY_CHARS else out
        return {
            "ran": True,
            "passed": p.returncode == 0,
            "exit_code": p.returncode,
            "duration": duration,
            "command": cmd,
            "output": tail.strip(),
            "tree_sha": worktree_fingerprint(cwd),
        }
    except subprocess.TimeoutExpired:
        if p is not None:
            try:
                os.killpg(p.pid, 9)
            except OSError:
                pass
        return {
            "ran": True,
            "passed": False,
            "exit_code": -1,
            "duration": round(time.monotonic() - start, 2),
            "command": cmd,
            "output": f"验收命令执行超时（超过 {timeout}s）",
            "tree_sha": worktree_fingerprint(cwd),
        }
    except OSError as exc:
        return {
            "ran": True,
            "passed": False,
            "exit_code": -2,
            "duration": round(time.monotonic() - start, 2),
            "command": cmd,
            "output": f"验收命令启动失败：{type(exc).__name__}",
            "tree_sha": worktree_fingerprint(cwd),
        }


GH_URL_RE = re.compile(r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(issues|pull)/(\d+)(?:[/?#].*)?$")
GH_SHORT_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)$")
GH_NUM_RE = re.compile(r"^#?(\d+)$")
GH_REMOTE_RE = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$")


def parse_github_ref(ref: str, project_dir: str = "") -> tuple[str, str, str, int]:
    """Parse a GitHub issue/PR URL or owner/repo#123 (or #123 with project_dir) -> (owner, repo, kind, number)."""
    s = str(ref or "").strip()
    m = GH_URL_RE.match(s)
    if m:
        owner, repo, raw_kind, num = m.groups()
        return owner, repo, ("pr" if raw_kind == "pull" else "issue"), int(num)
    m = GH_SHORT_RE.match(s)
    if m:
        owner, repo, num = m.groups()
        return owner, repo, "auto", int(num)
    m = GH_NUM_RE.match(s)
    if m and project_dir and Path(project_dir).is_dir():
        rem = run_git(project_dir, "remote", "get-url", "origin", timeout=10)
        rm = GH_REMOTE_RE.search(rem.stdout.strip()) if rem.returncode == 0 else None
        if rm:
            return rm.group(1), rm.group(2), "auto", int(m.group(1))
    raise ValueError("请输入 GitHub Issue/PR 链接（如 https://github.com/owner/repo/issues/12）或 owner/repo#12")


def import_github_ref(ref: str, dev_root: Path | str, project_dir: str = "") -> dict:
    """Fetch a GitHub Issue or PR via gh CLI and format it into a ready-to-run task brief."""
    owner, repo, kind, number = parse_github_ref(ref, project_dir)
    gh = shutil.which("gh") or ("/opt/homebrew/bin/gh" if Path("/opt/homebrew/bin/gh").exists() else None)
    if not gh:
        raise ValueError("未找到 gh 命令，请先安装并登录 GitHub CLI")
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
    repo_slug = f"{owner}/{repo}"

    def call_gh(sub: str, fields: str):
        return subprocess.run(
            [gh, sub, "view", str(number), "-R", repo_slug, "--json", fields],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25, env=env,
        )

    data = None
    actual_kind = kind
    if kind in ("issue", "auto"):
        r = call_gh("issue", "number,title,body,url,state,labels,comments")
        if r.returncode == 0:
            data = json.loads(r.stdout)
            actual_kind = "issue"
        elif kind == "issue":
            raise ValueError("读取 GitHub Issue 失败：" + (r.stderr.strip()[-160:] or "检查仓库权限或编号"))
    if data is None:
        r = call_gh("pr", "number,title,body,url,state,headRefName,baseRefName,files,comments,reviews")
        if r.returncode != 0:
            raise ValueError("读取 GitHub Issue/PR 失败：" + (r.stderr.strip()[-160:] or "检查链接或 gh 登录状态"))
        data = json.loads(r.stdout)
        actual_kind = "pr"

    tag = "PR" if actual_kind == "pr" else "Issue"
    title = f"[{repo} #{number}] {str(data.get('title') or '').strip()}"[:180]
    lines = [
        f"来源 GitHub {tag}：{data.get('url') or f'https://github.com/{repo_slug}/issues/{number}'}",
        f"状态：{data.get('state') or 'OPEN'}",
    ]
    if actual_kind == "pr":
        lines.append(f"分支：{data.get('headRefName', '?')} → {data.get('baseRefName', 'main')}")
        files = [f.get("path") for f in (data.get("files") or [])[:20] if isinstance(f, dict) and f.get("path")]
        if files:
            lines.append("涉及文件：" + ", ".join(files))
    else:
        labels = [lb.get("name") for lb in (data.get("labels") or []) if isinstance(lb, dict) and lb.get("name")]
        if labels:
            lines.append("标签：" + ", ".join(labels))

    body = str(data.get("body") or "").strip()
    if body:
        lines += ["", f"## {tag} 描述", body[:8000]]

    comments = []
    for c in (data.get("comments") or [])[-5:]:
        if isinstance(c, dict) and str(c.get("body") or "").strip():
            author = ((c.get("author") or {}).get("login")) or "comment"
            comments.append(f"- @{author}：{str(c['body']).strip()[:800]}")
    for rv in (data.get("reviews") or [])[-5:]:
        if isinstance(rv, dict) and str(rv.get("body") or "").strip():
            author = ((rv.get("author") or {}).get("login")) or "reviewer"
            comments.append(f"- @{author} ({rv.get('state', 'REVIEW')})：{str(rv['body']).strip()[:800]}")
    if comments:
        lines += ["", "## 最近讨论 / Review 反馈", *comments]

    lines += [
        "",
        "## 执行要求",
        "- 先定位相关代码与根因，完成干净最小化的修复或实现，并补齐/运行对应单元测试确认无回归。" if actual_kind == "issue"
        else "- 逐条核对 PR 变更与上述 Review 反馈，修复存在的问题并运行测试验证。",
    ]

    suggested_dir = ""
    if dev_root and Path(dev_root).is_dir():
        cand = (Path(dev_root) / repo).resolve()
        if cand.is_dir() and cand != Path(__file__).resolve().parent:
            suggested_dir = str(cand)

    return {
        "kind": actual_kind,
        "repo": repo_slug,
        "number": number,
        "title": title,
        "goal": "\n".join(lines)[:19000],
        "url": data.get("url") or "",
        "suggested_project_dir": suggested_dir,
    }
