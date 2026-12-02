"""Build a native portable directory bundle (--onedir) using PyInstaller.

Produces ONLY:
  - macOS arm64: agent-team-hub-<ver>-macos-arm64-portable.tar.gz + .sha256
  - Linux x64:   agent-team-hub-<ver>-linux-x64-portable.tar.gz + .sha256
  - Windows x64: agent-team-hub-<ver>-windows-x64-portable.zip + .sha256

No DMG, installer, AppImage, auto-updater, or release publishing.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

HIDDEN_IMPORTS = [
    "hub",
    "desktop_launcher",
    "adapters",
    "providers",
    "settings",
    "git_ops",
    "extras",
    "claude_read_guard",
    "minimax_worker",
    "openai_worker",
]


def read_version() -> str:
    pyproj = REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproj.read_text(encoding="utf-8"))
    return str((data.get("project") or {}).get("version") or "0.0.0")


def platform_tag() -> tuple[str, str]:
    """Return (os_arch_tag, archive_ext) for the current native platform."""
    mach = platform.machine().lower()
    if sys.platform == "darwin":
        arch = "arm64" if mach in ("arm64", "aarch64") else "x64"
        return f"macos-{arch}", "tar.gz"
    if sys.platform.startswith("win"):
        arch = "arm64" if mach in ("arm64", "aarch64") else "x64"
        return f"windows-{arch}", "zip"
    arch = "arm64" if mach in ("arm64", "aarch64") else "x64"
    return f"linux-{arch}", "tar.gz"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_pyinstaller_cmd(out_dir: Path, work_dir: Path) -> list[str]:
    sep = os.pathsep
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onedir",
        "--noconfirm",
        "--clean",
        "--name",
        "agent-team-hub",
        "--distpath",
        str(out_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(work_dir),
        "--add-data",
        f"{REPO_ROOT / 'static'}{sep}static",
        "--add-data",
        f"{REPO_ROOT / 'config'}{sep}config",
        "--add-data",
        f"{REPO_ROOT / 'tests' / 'fake_agent.py'}{sep}tests",
    ]
    for mod in HIDDEN_IMPORTS:
        cmd += ["--hidden-import", mod]
    cmd.append(str(REPO_ROOT / "desktop_launcher.py"))
    return cmd


def package_archive(bundle_dir: Path, archive_path: Path, ext: str) -> None:
    if archive_path.exists():
        archive_path.unlink()
    if ext == "zip":
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(bundle_dir.rglob("*")):
                arcname = Path(bundle_dir.name) / item.relative_to(bundle_dir)
                zf.write(item, arcname.as_posix())
    else:
        with tarfile.open(archive_path, "w:gz") as tf:
            tf.add(bundle_dir, arcname=bundle_dir.name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build native portable PyInstaller --onedir bundle")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "dist", help="Directory for output archive & sha256")
    parser.add_argument("--work-dir", type=Path, default=REPO_ROOT / "build" / "pyinstaller", help="Scratch build directory")
    args = parser.parse_args(argv)

    out_dir = args.out_dir.resolve()
    work_dir = args.work_dir.resolve()
    stage_dist = work_dir / "stage_dist"
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    if stage_dist.exists():
        shutil.rmtree(stage_dist)

    cmd = build_pyinstaller_cmd(stage_dist, work_dir)
    print(f"[build_portable] Running: {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(REPO_ROOT), check=True)

    bundle_dir = stage_dist / "agent-team-hub"
    if not bundle_dir.is_dir():
        raise RuntimeError(f"Expected PyInstaller --onedir output at {bundle_dir}")

    version = read_version()
    plat, ext = platform_tag()
    archive_name = f"agent-team-hub-{version}-{plat}-portable.{ext}"
    archive_path = out_dir / archive_name
    package_archive(bundle_dir, archive_path, ext)

    digest = sha256_file(archive_path)
    sha_path = out_dir / f"{archive_name}.sha256"
    sha_path.write_text(f"{digest}  {archive_name}\n", encoding="utf-8")
    print(f"[build_portable] Built {archive_path} ({archive_path.stat().st_size} bytes)", flush=True)
    print(f"[build_portable] SHA-256: {digest} -> {sha_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
