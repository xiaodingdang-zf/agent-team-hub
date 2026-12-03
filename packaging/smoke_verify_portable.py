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
import collections
import http.server
import json
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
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


def stop_proc(proc: subprocess.Popen, use_ctrl_break: bool = False) -> None:
    if proc.poll() is None:
        try:
            if os.name == "nt" and use_ctrl_break:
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


def wait_for_ready_url(proc: subprocess.Popen, timeout: float = 25.0) -> tuple[str, int]:
    """Non-blocking stdout/stderr drain with strict monotonic deadline so silent hangs never block forever."""
    out_q: queue.Queue[str] = queue.Queue()
    out_tail: collections.deque[str] = collections.deque(maxlen=40)
    err_tail: collections.deque[str] = collections.deque(maxlen=40)

    def _drain(stream, buf: collections.deque[str], forward: bool) -> None:
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                buf.append(line)
                if forward:
                    out_q.put(line)
        except OSError:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_tail, True), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_tail, False), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + float(timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out after {timeout:.1f}s waiting for Ready URL.\n"
                f"stdout tail: {''.join(out_tail)[-1000:]!r}\n"
                f"stderr tail: {''.join(err_tail)[-1000:]!r}"
            )
        try:
            line = out_q.get(timeout=min(0.1, remaining))
        except queue.Empty:
            if proc.poll() is not None:
                t_out.join(timeout=0.5)
                t_err.join(timeout=0.5)
                while not out_q.empty():
                    extra = out_q.get_nowait()
                    m = re.search(r"(http://127\.0\.0\.1:(\d+)/)", extra)
                    if m:
                        return m.group(1), int(m.group(2))
                raise RuntimeError(
                    f"Portable binary exited early rc={proc.returncode}.\n"
                    f"stdout tail: {''.join(out_tail)[-1000:]!r}\n"
                    f"stderr tail: {''.join(err_tail)[-1000:]!r}"
                )
            continue
        m = re.search(r"(http://127\.0\.0\.1:(\d+)/)", line)
        if m:
            return m.group(1), int(m.group(2))


def verify_frozen_api_workers(exe: Path, tmp: Path) -> None:
    """Verify frozen --run-worker minimax, openai (chat + key file), and openai --list-models (stdin key) offline."""
    prompt_f = tmp / "frozen_worker_prompt.txt"
    prompt_f.write_text("hello frozen worker", encoding="utf-8")

    # 1. minimax worker: missing key file -> exit code 10
    p_mm = subprocess.run(
        [str(exe), "--run-worker", "minimax", str(tmp / "missing_mm.env"), str(prompt_f)],
        capture_output=True, text=True, timeout=15,
    )
    assert p_mm.returncode == 10, f"minimax missing key expected rc=10, got {p_mm.returncode}: {p_mm.stderr!r}"

    # 2 & 3. openai worker (chat via key file + --list-models via stdin) against local 127.0.0.1 stub
    seen_auth: list[str] = []

    class _StubOpenAI(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_auth.append(self.headers.get("Authorization", ""))
            body = json.dumps({"data": [{"id": "frozen-m1"}, {"id": "frozen-m2"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            seen_auth.append(self.headers.get("Authorization", ""))
            ln = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(ln)
            body = json.dumps({"choices": [{"message": {"content": "frozen-openai-ok"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

    stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubOpenAI)
    stub_url = f"http://127.0.0.1:{stub.server_port}"
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    try:
        key_f = tmp / "frozen_oai.env"
        key_f.write_text("API_KEY=fake_frozen_file_key_1234\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(key_f, 0o600)
        chat_argv = [str(exe), "--run-worker", "openai", str(key_f), stub_url, "frozen-m1", str(prompt_f)]
        assert "fake_frozen_file_key_1234" not in " ".join(chat_argv)
        p_chat = subprocess.run(chat_argv, capture_output=True, text=True, timeout=15)
        assert p_chat.returncode == 0 and "frozen-openai-ok" in p_chat.stdout, f"frozen openai chat failed: rc={p_chat.returncode} out={p_chat.stdout!r} err={p_chat.stderr!r}"

        list_argv = [
            str(exe), "--run-worker", "openai",
            "--list-models", "--protocol", "openai", "--auth", "bearer", "-", stub_url,
        ]
        assert "fake_frozen_stdin_key_5678" not in " ".join(list_argv)
        p_list = subprocess.run(list_argv, input="fake_frozen_stdin_key_5678\n", capture_output=True, text=True, timeout=15)
        assert p_list.returncode == 0 and p_list.stdout.strip().splitlines() == ["frozen-m1", "frozen-m2"], (
            f"frozen openai --list-models failed: rc={p_list.returncode} out={p_list.stdout!r} err={p_list.stderr!r}"
        )
        assert "Bearer fake_frozen_file_key_1234" in seen_auth
        assert "Bearer fake_frozen_stdin_key_5678" in seen_auth
    finally:
        stub.shutdown()
        stub.server_close()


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
        verify_frozen_api_workers(exe, tmp)
        print("[smoke] Direct frozen worker dispatch checks PASSED (fake-agent, claude-read-guard, openai, openai --list-models, minimax)", flush=True)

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
            url, port = wait_for_ready_url(proc, timeout=25.0)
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
            stop_proc(proc, use_ctrl_break=True)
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
