"""Zero-code transfer check: proves a new system was added WITHOUT touching the agent code.

  python scripts/zero_code_check.py snapshot   # record sha256 of the core agent code (before integrating a system)
  python scripts/zero_code_check.py verify     # diff against the snapshot + scan for hardcoded system identifiers

Exit code 1 when a core file changed since the snapshot or a hardcoded identifier is found. The identifiers scanned for are
derived from systems/*.yaml (system id, container names, service ids that are not generic), plus a literal list for the third system.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "docs" / "zero_code_baseline.json"
DECLARED = ROOT / "docs" / "zero_code_declared_changes.json"  # {file: reason}: general-purpose fixes made DURING the integration, reported openly
CORE = ["backend/app/agents", "backend/app/slo", "backend/app/durability", "backend/app/simulation", "backend/app/tools",
        "backend/app/adapters", "backend/app/schemas", "backend/app/security", "backend/app/chaos", "backend/app/api", "backend/app/main.py",
        "recovery-executor/executor"]
SCAN = ["backend/app", "recovery-executor/executor"]
LITERALS = ["file-processing-demo", "fileproc", "file_processing", "File Processing", "file worker", "file_worker"]


def core_files() -> list[Path]:
    out: list[Path] = []
    for rel in CORE:
        p = ROOT / rel
        out += [p] if p.is_file() else sorted(x for x in p.rglob("*.py") if "__pycache__" not in x.parts)
    return out


def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def snapshot() -> None:
    data = {str(p.relative_to(ROOT)).replace("\\", "/"): digest(p) for p in core_files()}
    BASELINE.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"snapshot of {len(data)} core files -> {BASELINE.relative_to(ROOT)}")


def third_system_identifiers() -> list[str]:
    ids = list(LITERALS)
    for f in (ROOT / "systems").glob("file_processing.yaml"):
        cfg = yaml.safe_load(f.read_text(encoding="utf-8"))
        ids += [cfg["system_id"]] + [s["container"] for s in cfg["services"] if s.get("container")]
    return sorted(set(ids))


def verify() -> int:
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    now = {str(p.relative_to(ROOT)).replace("\\", "/"): digest(p) for p in core_files()}
    changed = sorted(k for k in base if k in now and now[k] != base[k])
    added = sorted(set(now) - set(base))
    removed = sorted(set(base) - set(now))
    hits: list[str] = []
    pats = [re.compile(re.escape(i), re.I) for i in third_system_identifiers()]
    for rel in SCAN:
        for p in sorted((ROOT / rel).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if any(r.search(line) for r in pats):
                    hits.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()[:100]}")
    declared: dict[str, str] = json.loads(DECLARED.read_text(encoding="utf-8")) if DECLARED.exists() else {}
    undeclared = [c for c in changed + added + removed if c not in declared]
    stale = [d for d in declared if d not in changed + added]  # a declared change that did not happen is a wrong report
    print(f"core files compared: {len(base)}; changed: {len(changed)}; added: {len(added)}; removed: {len(removed)}; hardcoded identifier hits: {len(hits)}")
    print(f"declared general-purpose changes: {len(declared)}; undeclared changes: {len(undeclared)}")
    for c in changed + added:
        print(f"  {'DECLARED' if c in declared else 'CHANGED'}: {c}" + (f" - {declared[c]}" if c in declared else ""))
    for label, items in (("REMOVED", removed), ("HIT", hits), ("STALE-DECLARATION", stale)):
        for i in items:
            print(f"  {label}: {i}")
    return 1 if (undeclared or hits or stale) else 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("snapshot", "verify"):
        sys.exit(__doc__)
    if sys.argv[1] == "snapshot":
        snapshot()
    else:
        sys.exit(verify())
