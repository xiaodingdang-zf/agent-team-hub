"""Git worktree sandboxes, step diffs, rollback, merge, PR, and deterministic verify gates (stdlib only)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

GIT_MARK = "agent-team-hub"
MAX_DIFF_CHARS = 200_000
MAX_VERIFY_CHARS = 6_000
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
BRANCH_SAFE = re.compile(r"[^a-zA-Z0-9._-]+")
HYDRATE_SYMLINK_DIRS = ("node_modules", ".venv", "venv", "vendor", ".pnpm-store")
ENV_TEMPLATE_NAMES = {".env.example", ".env.sample", ".env.template", ".env.dist"}
INHERIT_SKIP_DIRS = {
    ".git", *HYDRATE_SYMLINK_DIRS, "__pycache__", ".pytest_cache",
    ".mypy_cache", ".next", "dist", "build", ".tox", ".nox",
}
MAX_INHERIT_FILES = 32
MAX_INHERIT_FILE_BYTES = 1024 * 1024
INHERITED_MANIFEST = "hub-inherited-files.json"
PROTECTED_MANIFEST = "hub-protected-files.json"


def is_local_env_file(name: str) -> bool:
    """True for local .env* files (excluding committed example/template files)."""
    low = str(name or "").lower()
    if low in ENV_TEMPLATE_NAMES:
        return False
    return low == ".env" or low.startswith(".env.") or low == ".envrc" or low.startswith(".env_")


def _gitdir_of(path: Path | str) -> Path | None:
    p = Path(path)
    dot_git = p / ".git"
    try:
        if dot_git.is_symlink():
            return None
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if raw.startswith("gitdir:"):
                gd = Path(raw.split(":", 1)[1].strip())
                return (gd if gd.is_absolute() else (p / gd)).resolve()
    except OSError:
        return None
    return None


def load_inherited_manifest(workspace_dir: Path | str) -> set[str]:
    """Return relative POSIX paths explicitly inherited into a worktree (stored in private gitdir)."""
    if not workspace_dir:
        return set()
    gd = _gitdir_of(workspace_dir)
    if not gd:
        return set()
    mf = gd / INHERITED_MANIFEST
    try:
        if not mf.is_file() or mf.is_symlink():
            return set()
        data = json.loads(mf.read_text(encoding="utf-8"))
        return {str(x) for x in data if isinstance(x, str) and x} if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def _has_symlink_component(root: Path, parts: tuple[str, ...], check_leaf: bool = True) -> bool:
    cur = root
    limit = len(parts) if check_leaf else max(0, len(parts) - 1)
    for idx in range(limit):
        cur = cur / parts[idx]
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def normalize_rel_file_path(raw: str) -> str:
    """Validate syntax of a concrete relative path inside project_dir (reject globs, traversal,絕對路径)."""
    if not isinstance(raw, str):
        raise ValueError("继承文件路径必须是字符串")
    s = raw.strip()
    if not s or len(s) > 400:
        raise ValueError("继承文件路径不能为空或过长")
    if "\x00" in s or any(ord(c) < 32 for c in s):
        raise ValueError("继承文件路径包含非法控制字符")
    if "\\" in s or s.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", s):
        raise ValueError(f"只允许填写项目内的相对路径，禁止绝对路径或反斜杠：{s}")
    if any(ch in s for ch in ("*", "?", "[", "]")):
        raise ValueError(f"请指定具体文件相对路径，不支持通配符：{s}")
    parts = PurePosixPath(s).parts
    if not parts or "//" in s:
        raise ValueError(f"无效的相对路径：{s}")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError(f"禁止越界相对路径：{s}")
        if part == ".git":
            raise ValueError(f"禁止选择 .git 目录内文件：{s}")
    if parts[0] in HYDRATE_SYMLINK_DIRS:
        raise ValueError(f"依赖目录 {parts[0]} 已支持自动软链，无需按文件复制：{s}")
    return "/".join(parts)


def validate_inherit_files(raw_paths, proj: Path | str | None = None) -> list[str]:
    """Validate user-selected relative file paths; when proj is given, strictly verify regular in-bounds files."""
    if raw_paths is None:
        return []
    if not isinstance(raw_paths, list):
        raise ValueError("inherit_files 必须是相对路径数组")
    if len(raw_paths) > MAX_INHERIT_FILES:
        raise ValueError(f"单次任务最多显式选择 {MAX_INHERIT_FILES} 个继承文件")
    proj_root: Path | None = None
    if proj is not None:
        proj_root = Path(proj).resolve()
        if not proj_root.is_dir():
            raise ValueError("项目目录不存在，无法校验继承文件路径")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_paths:
        rel_str = normalize_rel_file_path(item)
        if rel_str in seen:
            continue
        seen.add(rel_str)
        if proj_root is not None:
            parts = tuple(rel_str.split("/"))
            if _has_symlink_component(proj_root, parts, check_leaf=True):
                raise ValueError(f"禁止继承符号链接路径：{rel_str}")
            src = proj_root.joinpath(*parts)
            try:
                st = src.lstat()
            except OSError as exc:
                raise ValueError(f"继承文件不存在：{rel_str}") from exc
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"继承路径不是普通文件：{rel_str}")
            try:
                resolved = src.resolve(strict=True)
            except OSError as exc:
                raise ValueError(f"继承文件无法解析：{rel_str}") from exc
            if resolved == proj_root or not resolved.is_relative_to(proj_root):
                raise ValueError(f"禁止继承项目目录以外的文件：{rel_str}")
            if st.st_size > MAX_INHERIT_FILE_BYTES:
                raise ValueError(f"继承文件超过 1 MB 上限：{rel_str}")
        out.append(rel_str)
    return out


def _safe_worktreeinclude_matches(proj: Path) -> list[str]:
    """Return relative POSIX paths matched by .worktreeinclude (for candidate UI & git exclude ONLY, never auto-copied)."""
    inc_file = proj / ".worktreeinclude"
    if not inc_file.is_file() or inc_file.is_symlink():
        return []
    try:
        raw_inc = inc_file.read_text(encoding="utf-8", errors="replace")[:16384]
    except OSError:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for line in raw_inc.splitlines():
        pat = line.strip()
        if not pat or pat.startswith(("#", "!", "/")) or ".." in pat or "\\" in pat or "\x00" in pat:
            continue
        try:
            matches = sorted(proj.glob(pat), key=lambda p: p.as_posix())[:40]
        except (OSError, ValueError):
            continue
        for m in matches:
            try:
                if m.is_symlink():
                    continue
                st = m.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_INHERIT_FILE_BYTES:
                    continue
                res_m = m.resolve(strict=True)
                if res_m == proj or not res_m.is_relative_to(proj):
                    continue
                rel = res_m.relative_to(proj)
                if any(part in INHERIT_SKIP_DIRS for part in rel.parts):
                    continue
                if _has_symlink_component(proj, rel.parts, check_leaf=True):
                    continue
                rel_str = rel.as_posix()
                if rel_str == ".worktreeinclude" or rel_str in seen:
                    continue
                seen.add(rel_str)
                found.append(rel_str)
            except OSError:
                continue
    return found


def untracked_sensitive_paths(proj: Path | str) -> set[str]:
    """Return untracked local .env* and .worktreeinclude-matched relative paths in proj."""
    if not proj:
        return set()
    root = Path(proj)
    if not root.is_dir():
        return set()
    root = root.resolve()
    candidates: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).resolve().relative_to(root)
        if len(rel_dir.parts) > 3:
            dirnames[:] = []
            continue
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d not in INHERIT_SKIP_DIRS and not (Path(dirpath) / d).is_symlink()
        ]
        for fn in sorted(filenames):
            if not is_local_env_file(fn):
                continue
            fp = Path(dirpath) / fn
            try:
                if fp.is_symlink() or not stat.S_ISREG(fp.lstat().st_mode):
                    continue
                candidates.add(fp.resolve(strict=True).relative_to(root).as_posix())
            except OSError:
                continue
    for rel_s in _safe_worktreeinclude_matches(root):
        candidates.add(rel_s)
    if not candidates:
        return set()
    tracked: set[str] = set()
    if _gitdir_of(root) is not None:
        ls = run_git(root, "ls-files", timeout=10)
        if ls.returncode == 0:
            tracked = {ln.strip() for ln in ls.stdout.splitlines() if ln.strip()}
    return candidates - tracked


def exclude_sensitive_untracked(proj: Path | str) -> None:
    """Prevent Hub auto-snapshots from committing untracked .env* or .worktreeinclude files."""
    if not proj:
        return
    p = Path(proj)
    if not p.is_dir() or _gitdir_of(p) is None:
        return
    rels = sorted(untracked_sensitive_paths(p))
    if rels:
        _ensure_local_git_excludes(p.resolve(), rels)


def discover_local_worktree_candidates(proj: Path | str) -> dict:
    """Discover candidate local relative paths for explicit Worktree selection (NEVER reads or returns file contents)."""
    p = Path(proj)
    if not p.exists():
        return {"project_dir": str(p), "dependency_dirs": [], "has_worktreeinclude": False, "candidates": []}
    root = p.resolve()
    if not root.is_dir():
        return {"project_dir": str(root), "dependency_dirs": [], "has_worktreeinclude": False, "candidates": []}

    dep_dirs: list[str] = []
    for d in HYDRATE_SYMLINK_DIRS:
        sd = root / d
        try:
            if sd.is_dir() and not sd.is_symlink() and sd.resolve().is_relative_to(root):
                dep_dirs.append(d)
        except OSError:
            continue

    tracked: set[str] = set()
    if _gitdir_of(root) is not None:
        ls = run_git(root, "ls-files", timeout=10)
        if ls.returncode == 0:
            tracked = {ln.strip() for ln in ls.stdout.splitlines() if ln.strip()}

    candidates: list[dict] = []
    seen: set[str] = set()

    def add_cand(rel_s: str, source: str) -> None:
        if rel_s in seen or rel_s in tracked or len(candidates) >= 40:
            return
        seen.add(rel_s)
        candidates.append({"path": rel_s, "source": source})

    # 1. Local .env* files (up to depth 3)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).resolve().relative_to(root)
        if len(rel_dir.parts) > 3:
            dirnames[:] = []
            continue
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d not in INHERIT_SKIP_DIRS and not (Path(dirpath) / d).is_symlink()
        ]
        for fn in sorted(filenames):
            if not is_local_env_file(fn):
                continue
            fp = Path(dirpath) / fn
            try:
                if fp.is_symlink():
                    continue
                st = fp.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_INHERIT_FILE_BYTES:
                    continue
                rel = fp.resolve(strict=True).relative_to(root)
                if _has_symlink_component(root, rel.parts, check_leaf=True):
                    continue
                add_cand(rel.as_posix(), "env")
            except OSError:
                continue

    # 2. .worktreeinclude candidate paths (listed for explicit opt-in only, never auto-copied)
    for rel_s in _safe_worktreeinclude_matches(root):
        add_cand(rel_s, "worktreeinclude")

    # 3. Other small gitignored local config files if repo already uses git
    if _gitdir_of(root) is not None and len(candidates) < 40:
        ign = run_git(root, "ls-files", "--others", "--ignored", "--exclude-standard", timeout=10)
        if ign.returncode == 0:
            for raw_ln in ign.stdout.splitlines():
                rel_cand = raw_ln.strip()
                if not rel_cand or rel_cand.endswith("/") or rel_cand.endswith((".pyc", ".pyo", ".log", ".DS_Store")):
                    continue
                try:
                    norm = normalize_rel_file_path(rel_cand)
                except ValueError:
                    continue
                parts = tuple(norm.split("/"))
                if any(part in INHERIT_SKIP_DIRS or part == ".DS_Store" for part in parts):
                    continue
                if _has_symlink_component(root, parts, check_leaf=True):
                    continue
                fp = root.joinpath(*parts)
                try:
                    st = fp.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_INHERIT_FILE_BYTES:
                        continue
                except OSError:
                    continue
                add_cand(norm, "ignored")
                if len(candidates) >= 40:
                    break

    inc_f = root / ".worktreeinclude"
    has_inc = bool(inc_f.is_file() and not inc_f.is_symlink())
    return {
        "project_dir": str(root),
        "dependency_dirs": dep_dirs,
        "has_worktreeinclude": has_inc,
        "candidates": candidates,
    }


def _common_dir(repo: Path | str) -> Path:
    p = Path(repo)
    gd = _gitdir_of(p)
    if gd is not None:
        cfile = gd / "commondir"
        try:
            if cfile.is_file() and not cfile.is_symlink():
                rel_c = cfile.read_text(encoding="utf-8", errors="replace").strip()
                if rel_c:
                    cp = Path(rel_c)
                    return (cp if cp.is_absolute() else (gd / cp)).resolve()
            elif not cfile.exists():
                return gd
        except OSError:
            pass
    cd = run_git(p, "rev-parse", "--git-common-dir", timeout=10)
    if cd.returncode != 0 or not cd.stdout.strip():
        raise ValueError("无法定位 Git 公共目录，已中止本地文件继承")
    raw = Path(cd.stdout.strip())
    return (raw if raw.is_absolute() else (p / raw)).resolve()


def _write_excludes_strict(repo: Path | str, rel_paths: list[str]) -> None:
    """Append anchored entries to $GIT_COMMON_DIR/info/exclude; raises OSError/ValueError on any failure."""
    if not rel_paths:
        return
    excl_file = _common_dir(repo) / "info" / "exclude"
    excl_file.parent.mkdir(parents=True, exist_ok=True)
    existing = excl_file.read_text(encoding="utf-8", errors="replace") if excl_file.is_file() else ""
    existing_lines = {ln.strip() for ln in existing.splitlines()}
    additions = ["/" + r.lstrip("/") for r in rel_paths if "/" + r.lstrip("/") not in existing_lines]
    if additions:
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        excl_file.write_text(existing + prefix + "\n".join(additions) + "\n", encoding="utf-8")


def _read_manifest_strict(mf: Path) -> list[str]:
    if not mf.exists() and not mf.is_symlink():
        return []
    if mf.is_symlink() or not mf.is_file():
        raise ValueError(f"受保护文件清单异常：{mf.name}")
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"受保护文件清单无法读取：{mf.name}") from exc
    if not isinstance(data, list) or not all(isinstance(x, str) and x for x in data):
        raise ValueError(f"受保护文件清单格式错误：{mf.name}")
    return data


def _write_manifest_file(mf: Path, rel_paths: list[str]) -> None:
    merged = sorted(set(_read_manifest_strict(mf)) | set(rel_paths))
    mf.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
    if os.name != "nt":
        os.chmod(mf, 0o600)
    if not set(rel_paths) <= set(_read_manifest_strict(mf)):
        raise ValueError(f"受保护文件清单写入校验失败：{mf.name}")


def _write_protected_manifest(repo: Path | str, rel_paths: list[str]) -> None:
    _write_manifest_file(_common_dir(repo) / PROTECTED_MANIFEST, rel_paths)


def _write_inherited_manifest(wt_gitdir: Path, rel_paths: list[str]) -> None:
    _write_manifest_file(Path(wt_gitdir) / INHERITED_MANIFEST, rel_paths)


def _is_ignored(repo: Path | str, rel: str) -> bool:
    return run_git(repo, "check-ignore", "-q", "--", rel, timeout=10).returncode == 0


def _is_tracked(repo: Path | str, rel: str) -> bool:
    return run_git(repo, "ls-files", "--error-unmatch", "--", rel, timeout=10).returncode == 0


def protect_local_paths(repo_dir: Path | str, rel_paths: list[str] | None) -> None:
    """Fail-closed: make selected paths ignored by Git BEFORE any snapshot can stage them, then verify."""
    rels = [r for r in (rel_paths or []) if r]
    if not rels:
        return
    repo = Path(repo_dir).resolve()
    for rel in rels:
        if _is_tracked(repo, rel):
            raise ValueError(f"所选文件已被 Git 跟踪，无法作为本地私有文件保护，已中止：{rel}")
    try:
        _write_excludes_strict(repo, rels)
        _write_protected_manifest(repo, rels)
    except OSError as exc:
        raise ValueError(f"写入 Git 排除规则或受保护清单失败，已中止：{exc.strerror or type(exc).__name__}") from exc
    bad = [r for r in rels if not _is_ignored(repo, r)]
    if bad:
        raise ValueError(f"所选文件未能被 Git 排除规则保护，已中止：{', '.join(bad[:5])}")


def verify_protection(repo_dir: Path | str) -> list[str]:
    """Return problems with protected/inherited paths in repo_dir; empty list means every protection holds."""
    repo = Path(repo_dir)
    if not repo.is_dir():
        return []
    gd = _gitdir_of(repo)
    if gd is None:
        return []
    problems: list[str] = []
    paths: set[str] = set()
    try:
        paths.update(_read_manifest_strict(_common_dir(repo) / PROTECTED_MANIFEST))
        paths.update(_read_manifest_strict(gd / INHERITED_MANIFEST))
    except ValueError as exc:
        return [str(exc)]
    for rel in sorted(paths):
        if _is_tracked(repo, rel):
            problems.append(f"{rel}（已被 Git 跟踪）")
        elif (repo / rel).exists() and not _is_ignored(repo, rel):
            problems.append(f"{rel}（未被排除）")
    return problems


def assert_protected(repo_dir: Path | str, action: str) -> None:
    problems = verify_protection(repo_dir)
    if problems:
        raise ValueError(f"本地继承文件的 Git 保护校验失败，已禁止{action}：{'；'.join(problems[:5])}")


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


def hydrate_worktree(proj: Path, wt_dir: Path, inherit_files: list[str] | None = None) -> list[str]:
    """Inherit untracked dependency symlinks (node_modules/.venv) and ONLY user-selected local files.

    New worktrees NEVER auto-copy .env* or .worktreeinclude-matched files by default.
    Every requested path in inherit_files is re-validated against proj and wt_dir before copying.
    """
    proj = Path(proj).resolve()
    wt_dir = Path(wt_dir).resolve()
    validated_files = validate_inherit_files(inherit_files, proj)

    hydrated: list[str] = []
    excluded: list[str] = []
    copied_files: list[str] = []

    # 1. Zero-copy symlink of heavy dependency directories (preserved)
    for d in HYDRATE_SYMLINK_DIRS:
        src = proj / d
        dst = wt_dir / d
        if dst.exists() or dst.is_symlink() or src.is_symlink() or not src.is_dir():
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

    # 2. Copy ONLY explicitly selected, strictly validated relative file paths (mode 0600, Git-excluded).
    #    Exclude rules are written BEFORE copying; any failure aborts (fail closed).
    if validated_files:
        try:
            _write_excludes_strict(wt_dir, validated_files)
        except OSError as exc:
            raise ValueError(f"写入 Git 排除规则失败，已中止：{exc.strerror or type(exc).__name__}") from exc
    for rel_str in validated_files:
        parts = tuple(rel_str.split("/"))
        if _has_symlink_component(proj, parts, check_leaf=True):
            raise ValueError(f"禁止继承符号链接路径：{rel_str}")
        if _has_symlink_component(wt_dir, parts, check_leaf=True):
            raise ValueError(f"目标隔离工作区存在异常符号链接：{rel_str}")
        src = proj.joinpath(*parts)
        st = src.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"继承路径不是普通文件：{rel_str}")
        resolved_src = src.resolve(strict=True)
        if resolved_src == proj or not resolved_src.is_relative_to(proj):
            raise ValueError(f"禁止继承越界路径：{rel_str}")
        dst = wt_dir.joinpath(*parts)
        if dst.is_symlink():
            raise ValueError(f"目标路径是符号链接：{rel_str}")
        if dst.exists():
            # Already checked out as a tracked file in the worktree; do not overwrite tracked baseline.
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        resolved_parent = dst.parent.resolve(strict=True)
        if resolved_parent != wt_dir and not resolved_parent.is_relative_to(wt_dir):
            raise ValueError(f"目标父目录越界：{rel_str}")
        shutil.copyfile(resolved_src, dst, follow_symlinks=False)
        if os.name != "nt":
            os.chmod(dst, 0o600)
        hydrated.append(rel_str)
        excluded.append(rel_str)
        copied_files.append(rel_str)

    _ensure_local_git_excludes(wt_dir, [x for x in excluded if x in HYDRATE_SYMLINK_DIRS])
    if copied_files:
        wt_gd = _gitdir_of(wt_dir)
        if wt_gd is None:
            raise ValueError("无法定位隔离工作区的私有 Git 目录，已中止本地文件继承")
        try:
            _write_inherited_manifest(wt_gd, copied_files)
        except OSError as exc:
            raise ValueError(f"写入私有继承清单失败，已中止：{exc.strerror or type(exc).__name__}") from exc
        bad = [r for r in copied_files if _is_tracked(wt_dir, r) or not _is_ignored(wt_dir, r)]
        if bad:
            raise ValueError(f"复制后的文件未被 Git 排除规则保护，已中止：{', '.join(bad[:5])}")
        problems = verify_protection(wt_dir)
        if problems:
            raise ValueError(f"本地继承文件保护校验失败，已中止：{'；'.join(problems[:5])}")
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


def create_worktree(
    project_dir: Path | str,
    hub_root: Path | str,
    task_id: str,
    suffix: str = "",
    inherit_files: list[str] | None = None,
) -> dict:
    """Create an isolated git worktree under <hub_root>/worktrees/ without touching the user's main working tree.

    If project_dir is not yet a git repo, caller should call ensure_project_repo(project_dir) first.
    If project_dir is an existing git repo with 0 commits (unborn HEAD), creates an orphan worktree branch cleanly.
    """
    proj = Path(project_dir).resolve()
    validated_inherit = validate_inherit_files(inherit_files, proj)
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
        exclude_sensitive_untracked(proj)
        r = run_git(proj, "worktree", "add", "-q", "--orphan", "-b", branch, str(wt_dir), timeout=60)
        base_commit = ""
        if r.returncode == 0:
            # Copy only non-ignored, non-sensitive starter files from an unborn repo into the orphan worktree.
            sensitive_untracked = untracked_sensitive_paths(proj)
            ls_starter = run_git(proj, "ls-files", "--cached", "--others", "--exclude-standard", timeout=30)
            for rel_raw in ls_starter.stdout.splitlines():
                rel_s = rel_raw.strip()
                if not rel_s or rel_s in sensitive_untracked:
                    continue
                parts = tuple(rel_s.split("/"))
                if parts[0] in INHERIT_SKIP_DIRS or is_local_env_file(parts[-1]):
                    continue
                if _has_symlink_component(proj, parts, check_leaf=True):
                    continue
                src_item = proj.joinpath(*parts)
                try:
                    if not stat.S_ISREG(src_item.lstat().st_mode):
                        continue
                    dst_item = wt_dir.joinpath(*parts)
                    dst_item.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_item, dst_item)
                except OSError:
                    continue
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

    try:
        hydrated = hydrate_worktree(proj, wt_dir, inherit_files=validated_inherit)
    except Exception:
        cleanup_worktree(proj, wt_dir)
        run_git(proj, "branch", "-D", branch, timeout=15)
        raise

    dep_set = set(HYDRATE_SYMLINK_DIRS)
    hydrated_deps = [x for x in hydrated if x in dep_set]
    inherited = [x for x in hydrated if x not in dep_set]
    parts_note: list[str] = []
    if hydrated_deps:
        parts_note.append(f"已自动软链依赖：{', '.join(hydrated_deps)}")
    if inherited:
        parts_note.append(f"已按选择复制本地文件：{', '.join(inherited[:5])}" + (" 等" if len(inherited) > 5 else ""))
    else:
        parts_note.append("默认未复制 .env* 与本地私有文件")
    hyd_txt = "；" + "；".join(parts_note)
    note = f"Git 隔离沙盒已开启（分支 {branch}{hyd_txt}）：AI 在独立工作区修改并自动存快照，不影响你主目录的当前文件，完成后可审阅 Diff 并一键合并"
    return {
        "worktree_dir": str(wt_dir),
        "branch": branch,
        "base_commit": base_commit,
        "target_branch": info["branch"],
        "hydrated": hydrated,
        "hydrated_deps": hydrated_deps,
        "inherited_files": inherited,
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


def _strip_blocked_diff_sections(raw_diff: str, blocked: set[str]) -> str:
    if not raw_diff:
        return ""
    kept: list[str] = []
    skip = False
    for line in raw_diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            m = re.match(r"^diff --git a/(.+?) b/(.+?)\s*$", line)
            rel_p = m.group(2) if m else ""
            skip = bool(rel_p and (rel_p in blocked or is_local_env_file(Path(rel_p).name)))
        if not skip:
            kept.append(line)
    return "".join(kept)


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
    # Never mutate info/exclude during read-only inspection so broken protection stays detectable and fails closed.
    inherited_hidden = set(load_inherited_manifest(active))
    try:
        inherited_hidden.update(_read_manifest_strict(_common_dir(active) / PROTECTED_MANIFEST))
    except ValueError:
        pass
    untracked = run_git(active, "ls-files", "--others", "--exclude-standard", timeout=15).stdout.splitlines()
    files = [
        f for f in parse_numstat(numstat, namestat)
        if f["path"] not in inherited_hidden and not is_local_env_file(Path(f["path"]).name)
    ]
    seen_paths = {f["path"] for f in files}
    extra_diffs = []
    for rel in untracked[:40]:
        if rel in seen_paths or rel in inherited_hidden or is_local_env_file(Path(rel).name):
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

    full_diff = _strip_blocked_diff_sections(raw_diff, inherited_hidden) + ("\n" + "".join(extra_diffs) if extra_diffs else "")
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
    assert_protected(wt, "合并")
    assert_protected(proj, "合并")

    # Commit any uncommitted edits in the worktree first so nothing is left behind.
    inh_wt = load_inherited_manifest(wt)
    if inh_wt:
        _ensure_local_git_excludes(wt, sorted(inh_wt))
    exclude_sensitive_untracked(wt)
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
    assert_protected(wt, "提交 PR")
    gh = shutil.which("gh") or ("/opt/homebrew/bin/gh" if Path("/opt/homebrew/bin/gh").exists() else None)
    if not gh:
        raise ValueError("未找到 gh 命令，请先安装 GitHub CLI（brew install gh）")
    inh_wt = load_inherited_manifest(wt)
    if inh_wt:
        _ensure_local_git_excludes(wt, sorted(inh_wt))
    exclude_sensitive_untracked(wt)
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
    prot_problems = verify_protection(p)
    idx_probe = run_git(p, "rev-parse", "--git-path", "index", timeout=10) if not prot_problems else None
    if idx_probe is not None and idx_probe.returncode == 0 and idx_probe.stdout.strip():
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
    hidden = set(load_inherited_manifest(p))
    try:
        if _gitdir_of(p) is not None:
            hidden.update(_read_manifest_strict(_common_dir(p) / PROTECTED_MANIFEST))
    except ValueError:
        pass
    for root_dir, dirs, files in os.walk(p):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not (Path(root_dir) / d).is_symlink())
        for fn in sorted(files):
            fp = Path(root_dir) / fn
            if fp.is_symlink():
                continue
            rel = fp.relative_to(p).as_posix()
            if rel in hidden or is_local_env_file(fn):
                continue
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
    win_job = None
    is_win = os.name == "nt"
    try:
        if is_win:
            comspec = os.environ.get("COMSPEC") or "cmd.exe"
            shell_cmd = f'"{comspec}" /d /s /c "{cmd}"'
            popen_kw = {
                "cwd": str(cwd),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | 0x00000004,
                "env": env,
            }
        else:
            shell_cmd = ["/bin/sh", "-c", cmd]
            popen_kw = {
                "cwd": str(cwd),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "start_new_session": True,
                "env": env,
            }
        p = subprocess.Popen(shell_cmd, **popen_kw)
        if is_win:
            import adapters as adapters_mod
            win_job = adapters_mod.WindowsProcessJob.create_for_pid(p.pid)
            if not adapters_mod.resume_process_threads(p.pid):
                job_ok = win_job.terminate_and_close() if win_job is not None else False
                win_job = None
                if not job_ok:
                    try:
                        p.kill()
                    except OSError:
                        pass
                try:
                    p.wait(timeout=2)
                except Exception:
                    pass
                if p.stdout:
                    try:
                        p.stdout.close()
                    except OSError:
                        pass
                return {
                    "ran": True,
                    "passed": False,
                    "exit_code": -1,
                    "duration": round(time.monotonic() - start, 2),
                    "command": cmd,
                    "output": "Resume suspended process failed",
                    "tree_sha": worktree_fingerprint(cwd),
                }
        out, _ = p.communicate(timeout=timeout)
        if win_job is not None:
            win_job.terminate_and_close()
            win_job = None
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
            if is_win:
                job_ok = win_job.terminate_and_close() if win_job is not None else False
                win_job = None
                if not job_ok:
                    try:
                        res = subprocess.run(
                            ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            timeout=5,
                        )
                        if res.returncode != 0:
                            p.kill()
                    except (OSError, subprocess.SubprocessError):
                        try:
                            p.kill()
                        except OSError:
                            pass
            else:
                try:
                    os.killpg(p.pid, 9)
                except OSError:
                    try:
                        p.kill()
                    except OSError:
                        pass
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            if p.stdout is not None:
                try:
                    p.stdout.close()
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
        if win_job is not None:
            win_job.terminate_and_close()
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
