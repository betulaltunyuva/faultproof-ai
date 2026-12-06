"""Build a ZIP of the project that is safe to share, and scan it before declaring it safe.

  backend\\.venv\\Scripts\\python.exe scripts\\make_share_zip.py            # -> ..\\faultproof-ai-share.zip
  backend\\.venv\\Scripts\\python.exe scripts\\make_share_zip.py --out C:\\temp\\share.zip

What goes in: the files Git tracks plus new files that are not ignored (so everything in ``.gitignore`` stays out: ``.env``,
``.venv``, ``node_modules``, ``dist``, databases, caches). On top of that, this script always leaves out ``.env*`` (except
``.env.example``), logs, ``.claude/``, ``experiments/results/`` and any archive. ``.env.example`` is included: it has no values.

Then the finished ZIP is scanned: no ``.env`` entry, no archive/database/log inside, the exact value of the local
``LLM_API_KEY`` (if there is a ``.env``) nowhere in any entry, and no secret-shaped string except the clearly fake keys used by tests
(``backend/tests/``). The key is only compared in memory; it is never printed. Exit code 0 only if the scan is clean.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_PARTS = {".git", ".venv", "venv", "node_modules", "dist", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".claude", ".idea", ".vscode"}
EXCLUDED_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".log", ".zip", ".7z", ".tar", ".gz", ".pyc", ".pem", ".key"}
SECRET_SHAPE = re.compile(
    r"AIza[0-9A-Za-z_\-]{30,}|\bAQ\.[A-Za-z0-9_\-]{30,}|sk-[A-Za-z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
)
FAKE_KEY_ALLOWED_IN = ("backend/tests/",)  # tests contain obviously fake keys on purpose


def wanted(path: str) -> bool:
    p = Path(path)
    name = p.name
    if name.startswith(".env") and name != ".env.example":
        return False
    if any(part in EXCLUDED_PARTS for part in p.parts):
        return False
    if p.suffix.lower() in EXCLUDED_SUFFIXES:
        return False
    if path.startswith("experiments/results/") and name != ".gitkeep":
        return False
    return True


def candidate_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode("utf-8")
    return sorted({f for f in out.split("\0") if f and (ROOT / f).is_file() and wanted(f)})


def local_key() -> bytes | None:
    env = ROOT / ".env"
    if not env.is_file():
        return None
    for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("LLM_API_KEY="):
            value = line.split("=", 1)[1].strip().strip("\"'")
            return value.encode() if value else None
    return None


def scan(zip_path: Path) -> list[str]:
    """Problems found in the finished archive (paths and kinds only, never values)."""
    problems: list[str] = []
    key = local_key()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            base = Path(name).name
            if base.startswith(".env") and base != ".env.example":
                problems.append(f"{name}: environment file in the archive")
            if Path(name).suffix.lower() in EXCLUDED_SUFFIXES or any(p in EXCLUDED_PARTS for p in Path(name).parts):
                problems.append(f"{name}: file type/folder that must not be shared")
            data = zf.read(info)
            if key and key in data:
                problems.append(f"{name}: contains the exact local API key")
            if SECRET_SHAPE.search(data.decode("utf-8", "ignore")) and not name.split("/", 1)[-1].startswith(FAKE_KEY_ALLOWED_IN):
                problems.append(f"{name}: secret-shaped string outside the tests")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=str(ROOT.parent / "faultproof-ai-share.zip"))
    args = parser.parse_args()
    out = Path(args.out).resolve()
    if ROOT in out.parents:
        parser.error("write the ZIP outside the project folder")
    files = candidate_files()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.write(ROOT / f, f"faultproof-ai/{f}")
    problems = scan(out)
    print(f"{len(files)} files -> {out} ({out.stat().st_size / 1024:.0f} KiB)")
    if problems:
        out.unlink()
        print("SCAN FAILED, the ZIP was deleted:")
        for p in problems:
            print("  -", p)
        return 1
    print("scan clean: no .env, no key, no secret-shaped strings outside tests, no caches/databases/logs/archives")
    return 0


if __name__ == "__main__":
    sys.exit(main())
