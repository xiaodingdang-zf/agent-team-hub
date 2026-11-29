"""Deterministic subprocess fixture; never contacts a model or network."""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

prompt = sys.argv[-1] if len(sys.argv) > 1 else ""
mode = (re.search(r"MODE=([a-z_]+)", prompt) or [None, "ok"])[1]
if mode == "sleep":
    time.sleep(20)
elif mode == "short_sleep":
    time.sleep(.4)
    print("short sleep complete")
elif mode == "empty":
    print("   ")
    print("fixture diagnostic", file=sys.stderr)
elif mode == "chat_one_fail" and "你是 fake_a" in prompt:
    print("   ")
elif mode == "once_sleep":
    marker = Path("once_sleep.marker")
    if not marker.exists():
        marker.write_text("started")
        time.sleep(20)
    print("recovered")
elif mode == "crash":
    print("crashed", file=sys.stderr)
    sys.exit(1)
elif mode == "login":
    print("Please log in to continue", file=sys.stderr)
    sys.exit(1)
elif mode == "login_words_success":
    print("登录后 sign in unauthorized invalid api key: these words are task content")
elif mode == "envcheck":
    print("LEAK" if "MINIMAX_API_KEY" in os.environ else "CLEAN")
elif mode == "trust":
    print("Trust this workspace before proceeding", file=sys.stderr)
    sys.exit(1)
elif mode == "stdin":
    print("EOF" if sys.stdin.read() == "" else "UNEXPECTED_INPUT")
elif mode == "huge":
    sys.stdout.write("X" * (6 * 1024 * 1024))
elif mode == "network":
    marker = Path("network.marker")
    count = int(marker.read_text()) if marker.exists() else 0
    marker.write_text(str(count + 1))
    if count < 2:
        print("connection reset", file=sys.stderr)
        sys.exit(1)
    print("network recovered")
elif mode == "ineligible":
    print("IneligibleTierError: This client is no longer supported", file=sys.stderr)
    sys.exit(1)
elif mode == "loop":
    print("HANDOFF: fake_b: MODE=loop" if "Your role: fake_a" in prompt else "HANDOFF: fake_a: MODE=loop")
elif mode == "child":
    p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(20)"])
    Path("child.pid").write_text(str(p.pid))
    time.sleep(20)
elif mode == "spawn_exit":
    p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(20)"])
    Path("child.pid").write_text(str(p.pid))
    print("parent finished")
else:
    print("OK")
