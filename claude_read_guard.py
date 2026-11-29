"""Per-invocation Claude Read gate: only uploaded images in one task directory."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

IMAGE_NAME = re.compile(r"^[0-9a-f]{32}\.(?:png|jpg|webp|gif)$")


def main() -> int:
    try:
        allowed = Path(sys.argv[1]).resolve(strict=True)
        event = json.load(sys.stdin)
        target = Path(event["tool_input"]["file_path"])
        if (event["tool_name"] == "Read" and target.is_file() and not target.is_symlink()
                and target.resolve(strict=True).parent == allowed and IMAGE_NAME.fullmatch(target.name)):
            return 0
    except (IndexError, KeyError, TypeError, ValueError, OSError, json.JSONDecodeError):
        pass
    print("Read is limited to this discussion's uploaded images", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
