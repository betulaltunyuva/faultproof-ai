"""Builds the phase 5 report (Markdown + CSV + summary JSON for the dashboard) from the experiment results database.

  backend\\.venv\\Scripts\\python.exe scripts\\experiment_report.py --labels phase5 --mock-labels trial-mock \\
      --commentary experiments/reports/phase5_findings.md

``--labels``: batches with the real LLM and the baseline (the headline results).
``--mock-labels``: batches run with the mock LLM; reported separately as a flow check.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.experiments.report import build_report, runs_csv  # noqa: E402
from app.experiments.scenarios import load_scenarios  # noqa: E402
from app.experiments.store import ExperimentStore  # noqa: E402
from app.experiments.summary import build_summary  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(ROOT / "experiments" / "results" / "experiments.db"))
    parser.add_argument("--labels", required=True, help="comma separated batch labels with real-LLM and baseline runs")
    parser.add_argument("--mock-labels", default="", help="comma separated batch labels run with the mock LLM")
    parser.add_argument("--scenario-dir", default=str(ROOT / "experiments" / "scenarios"))
    parser.add_argument("--out-dir", default=str(ROOT / "experiments" / "reports"))
    parser.add_argument("--name", default="phase5")
    parser.add_argument("--commentary", default=None, help="Markdown file with the written findings, embedded in the report")
    parser.add_argument("--summary-only", action="store_true", help="write only <name>_summary.json (keep the existing report and CSV)")
    args = parser.parse_args()

    store = ExperimentStore(args.db)
    real = store.runs([s for s in args.labels.split(",") if s])
    mock = store.runs([s for s in args.mock_labels.split(",") if s]) if args.mock_labels else []
    commentary = Path(args.commentary).read_text(encoding="utf-8") if args.commentary and Path(args.commentary).exists() else ""

    scenarios = load_scenarios(Path(args.scenario_dir))
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if not args.summary_only:
        report = build_report(real, mock, scenarios, generated_at, commentary)
        (out / f"{args.name}_report.md").write_text(report, encoding="utf-8")
        (out / f"{args.name}_runs.csv").write_text(runs_csv(real + mock), encoding="utf-8")
    summary = build_summary(real, mock, scenarios, generated_at)
    text = json.dumps(summary, indent=2, ensure_ascii=False) + chr(10)
    (out / f"{args.name}_summary.json").write_text(text, encoding="utf-8")
    print(f"{len(real)} real runs, {len(mock)} mock runs -> {out / (args.name + '_summary.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
