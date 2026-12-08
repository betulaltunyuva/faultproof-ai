"""Fails (exit 1) when a tracked file contains something shaped like a real credential (API key, token, private key).

Uses the same patterns as ``make_share_zip.py``. Tests build their obviously fake keys from parts ("AIza" + "...") so they never
match; nothing is exempt. Only the location and the kind are printed, never the value.

    python scripts/secret_scan.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from make_share_zip import SECRET_SHAPE  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BINARY = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".zip", ".db", ".woff", ".woff2"}


def main() -> int:
    files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8").split("\0")
    hits: list[str] = []
    for rel in filter(None, files):
        path = ROOT / rel
        if path.suffix.lower() in BINARY or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            for m in SECRET_SHAPE.finditer(line):
                hits.append(f"{rel}:{n}: looks like a credential ({m.group(0)[:4]}...)")
    if ".env" in files:
        hits.append(".env is tracked by git")
    for h in hits:
        print(h)
    print(f"secret scan: {len([f for f in files if f])} tracked files, {len(hits)} finding(s)")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
