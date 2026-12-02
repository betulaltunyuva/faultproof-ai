"""Rebuild the ablation reports (Markdown, JSON, CSV) from the stored results.

  backend\\.venv\\Scripts\\python.exe scripts\\ablation_report.py --labels ablation-mock
  backend\\.venv\\Scripts\\python.exe scripts\\ablation_report.py --labels ablation-gemini --name gemini

Reads ``experiments/results/ablation.db`` only; writes ``experiments/reports/ablation_<name>.*``. Phase 5 files are never touched.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.experiments.ablation import write_reports  # noqa: E402
from app.experiments.store import ExperimentStore  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--labels", required=True, help="comma separated batch labels")
    parser.add_argument("--name", default=None, help="file name part (default: the first label)")
    parser.add_argument("--db", default=str(ROOT / "experiments" / "results" / "ablation.db"))
    parser.add_argument("--reports-dir", default=str(ROOT / "experiments" / "reports"))
    args = parser.parse_args()
    labels = [x.strip() for x in args.labels.split(",")]
    runs = ExperimentStore(args.db).runs(labels)
    if not runs:
        print("no stored runs for these labels")
        return 1
    for path in write_reports(runs, Path(args.reports_dir), args.name or labels[0]):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
