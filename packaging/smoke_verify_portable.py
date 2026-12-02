"""Smoke-verify an extracted portable directory bundle (.tar.gz or .zip).

Verifies all Stage 2C criteria (exits non-zero on ANY failure):
1. Extracts archive to an isolated temp directory and locates the frozen executable.
2. Runs frozen worker dispatch directly (--run-worker fake-agent & claude-read-guard).
3. Launches `<exe> --port 0 --fake-agents --no-browser` with isolated user data/config dirs.
4. Verifies GET /api/state (200 + instance_meta) and GET / (serves bundled static/index.html).
5. Executes an end-to-end task via HTTP POST /api/tasks proving frozen worker execution completes.
6. Verifies hub.sqlite3 and logs/hub.log are written ONLY to user data dir (0 writes in bundle dir).
7. Verifies 2nd instance reuse (same URL, exit 0) and --no-reuse rejection (non-zero exit).
8. Cleanly stops instance 1 and verifies its loopback port stops listening.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path


def extract_archive(archive: Path, dest: Path) -> Path:
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(dest)
    elif name.endswith(".tar.gz") or name.endswith(".tgz"):
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(dest)
    else:
        raise ValueError(f"Unsupported archive format: {archive}")
    bundle_dir = dest / "agent-team-hub"
    if not bundle_dir.is_dir():
        raise RuntimeError(f"Expected extracted directory {bundle_dir}")
    return bundle_dir


def find_executable(bundle_dir: Path) -> Path:
    exe_name = "agent-team-hub.exe" if os.name == "nt" else "agent-team-hub"
    exe = bundle_dir / exe_name
    if not exe.is_file():
        raise RuntimeError(f"Frozen executable not found: {exe}")
    return exe


def http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {body}") from exc


def stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            if os.name == "nt":
                ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
                if ctrl_break is not None:
                    proc.send_signal(ctrl_break)
                else:
                    proc.terminate()
            else:
                proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            else:
                proc.kill()
            proc.wait(timeout=5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke-verify a portable Agent Team Hub archive")
    parser.add_argument("archive", type=Path, help="Path to portable .tar.gz or .zip archive")
    args = parser.parse_args(argv)

    archive = args.archive.resolve()
    if not archive.is_file():
        print(f"[smoke] Archive not found: {archive}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="ath_portable_smoke_") as tmp_str:
        tmp = Path(tmp_str)
        extract_root = tmp / "extracted"
        extract_root.mkdir()
        bundle_dir = extract_archive(archive, extract_root)
        exe = find_executable(bundle_dir)
        before_bundle_files = sorted(str(p.relative_to(bundle_dir)) for p in bundle_dir.rglob("*"))

        # 1. Direct frozen worker dispatch checks
        p_ok = subprocess.run([str(exe), "--run-worker", "fake-agent", "MODE=ok"], capture_output=True, text=True, timeout=15)
        assert p_ok.returncode == 0 and p_ok.stdout.strip() == "OK", f"fake-agent ok failed: rc={p_ok.returncode} out={p_ok.stdout!r} err={p_ok.stderr!r}"

        p_err = subprocess.run([str(exe), "--run-worker", "fake-agent", "MODE=crash"], capture_output=True, text=True, timeout=15)
        assert p_err.returncode == 1, f"fake-agent crash expected rc=1, got {p_err.returncode}"

        img_dir = tmp / "guard_imgs"
        img_dir.mkdir()
        good_img = img_dir / ("b" * 32 + ".png")
        good_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        p_guard = subprocess.run(
            [str(exe), "--run-worker", "claude-read-guard", str(img_dir)],
            input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(good_img)}}),
            capture_output=True, text=True, timeout=15,
        )
        assert p_guard.returncode == 0, f"claude-read-guard failed: rc={p_guard.returncode} err={p_guard.stderr!r}"
        print("[smoke] Direct frozen worker dispatch checks PASSED", flush=True)

        # 2. Launch portable desktop binary with isolated user data & config dirs
        user_data = tmp / "user_data"
        user_cfg = tmp / "user_cfg"
        env = {
            **os.environ,
            "AGENT_HUB_DATA_DIR": str(user_data),
            "AGENT_HUB_CONFIG": str(user_cfg),
            "HUB_TEST_MODE": "1",
        }
        popen_kw: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "env": env,
        }
        if os.name == "nt":
            popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

        proc = subprocess.Popen([str(exe), "--port", "0", "--fake-agents", "--no-browser"], **popen_kw)
        url = ""
        port = 0
        try:
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out_rest, err_rest = proc.communicate(timeout=3)
                    raise RuntimeError(f"Portable binary exited early rc={proc.returncode}: out={out_rest}\nerr={err_rest}")
                line = proc.stdout.readline() if proc.stdout else ""
                m = re.search(r"(http://127\.0\.0\.1:(\d+)/)", line)
                if m:
                    url = m.group(1)
                    port = int(m.group(2))
                    break
                time.sleep(0.05)
            assert url and port > 0, "Did not observe Ready URL from portable binary"
            print(f"[smoke] Portable binary ready at {url}", flush=True)

            # 3. Verify /api/state and bundled static/index.html
            sc_st, st_body = http_json(f"{url}api/state")
            assert sc_st == 200, f"/api/state returned {sc_st}"
            meta = st_body.get("instance_meta") or {}
            assert meta.get("service") == "agent-team-hub", f"Bad instance_meta: {meta}"
            assert Path(meta["data_dir"]).resolve() == user_data.resolve(), f"Wrong data_dir: {meta}"
            with urllib.request.urlopen(url, timeout=5) as r_idx:
                idx_html = r_idx.read().decode("utf-8", errors="replace")
                assert r_idx.status == 200 and "Agent Team Hub" in idx_html

            # 4. Execute an end-to-end task through the frozen Hub -> frozen fake-agent worker
            sc_mk, mk_body = http_json(
                f"{url}api/tasks",
                method="POST",
                payload={"title": "Smoke Task", "goal": "MODE=ok", "agents": ["fake_a"], "mode": "pipeline"},
            )
            assert sc_mk == 200 and mk_body.get("id"), f"Task creation failed: {sc_mk} {mk_body}"
            tid = mk_body["id"]
            t_deadline = time.monotonic() + 20.0
            task_done = False
            while time.monotonic() < t_deadline:
                _, cur = http_json(f"{url}api/state?task={tid}")
                t_rows = [t for t in cur.get("tasks", []) if t["id"] == tid]
                if t_rows and t_rows[0]["status"] == "done":
                    task_done = True
                    break
                if t_rows and t_rows[0]["status"] in ("failed", "timeout", "cancelled"):
                    raise RuntimeError(f"Smoke task ended in {t_rows[0]['status']}: {cur.get('messages')}")
                time.sleep(0.2)
            assert task_done, "Smoke task did not reach status=done in time"
            print("[smoke] Frozen Hub -> frozen worker task execution PASSED", flush=True)

            # 5. Verify data written ONLY to user_data, ZERO writes inside extracted bundle_dir
            assert (user_data / "hub.sqlite3").is_file(), "hub.sqlite3 missing in user_data"
            assert (user_data / "logs" / "hub.log").is_file(), "logs/hub.log missing in user_data"
            after_bundle_files = sorted(str(p.relative_to(bundle_dir)) for p in bundle_dir.rglob("*"))
            assert before_bundle_files == after_bundle_files, f"Bundle directory was mutated: {set(after_bundle_files) ^ set(before_bundle_files)}"
            print("[smoke] Read-only bundle isolation PASSED", flush=True)

            # 6. Verify 2nd instance --no-reuse rejection AND default reuse
            p_rej = subprocess.run(
                [str(exe), "--port", "0", "--fake-agents", "--no-browser", "--no-reuse"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            assert p_rej.returncode != 0, f"Expected --no-reuse to fail, got rc=0 stdout={p_rej.stdout!r}"

            p_reuse = subprocess.run(
                [str(exe), "--port", "0", "--fake-agents", "--no-browser"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            assert p_reuse.returncode == 0, f"Expected reuse to succeed, got rc={p_reuse.returncode} err={p_reuse.stderr!r}"
            assert url in p_reuse.stdout, f"Expected reused stdout to contain {url}, got {p_reuse.stdout!r}"
            print("[smoke] 2nd-instance reuse & --no-reuse rejection PASSED", flush=True)
        finally:
            stop_proc(proc)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        # 7. Verify port stopped listening after exit
        deadline_down = time.monotonic() + 5.0
        still_up = True
        while time.monotonic() < deadline_down:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", port)) != 0:
                    still_up = False
                    break
            time.sleep(0.1)
        assert not still_up, f"Port {port} remained open after stopping portable binary"
        print("[smoke] Clean exit & port cleanup PASSED", flush=True)

    print("[smoke] ALL PORTABLE BUNDLE CHECKS PASSED!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
