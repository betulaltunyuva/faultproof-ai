"""Calibration of the root-cause weights: the validator's input dump (off by default), the offline replay, the metrics and the learned
ranking model of scripts/rca_calibration.py (fake HTTP, scripted LLM, no Docker)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.agents import hypothesis_validator as hv
from tests.test_hypothesis_testing import WRONG_FIRST, ProbeWorld, ScriptedLLM, diagnose

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import rca_calibration as cal  # noqa: E402

pytestmark = pytest.mark.anyio


async def test_the_validator_writes_nothing_unless_the_dump_is_switched_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(hv.DUMP_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    await diagnose(ProbeWorld().handler, ScriptedLLM(diagnosis=[WRONG_FIRST]))
    assert list(tmp_path.rglob("*.json")) == []


async def test_the_dump_holds_everything_the_final_ranking_was_computed_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hv.DUMP_ENV, str(tmp_path / "dumps"))
    await diagnose(ProbeWorld().handler, ScriptedLLM(diagnosis=[WRONG_FIRST]))
    (dump,) = (tmp_path / "dumps").glob("*.json")
    doc = json.loads(dump.read_text(encoding="utf-8"))
    assert dump.name == "INC-001-1.json" and doc["system_id"] == "fake"
    assert {"names", "llm_conf", "affected", "origins", "evidence", "tests", "ranking"} <= set(doc)
    assert doc["tests"], "the read-only tests that ran are part of the record"

    # the offline replay computes the same ranking from the record alone
    from tests.test_hypothesis_testing import TESTED

    replay = cal.Replay.__new__(cal.Replay)
    replay.hv, replay.base = hv, {n: float(getattr(hv, n)) for n in cal.WEIGHT_NAMES}
    from app.schemas.analysis import Evidence, ProbeResult

    replay.Evidence, replay.ProbeResult = Evidence, ProbeResult
    replay._validators = {"fake": hv.HypothesisValidator(TESTED, None)}  # type: ignore[arg-type]
    case = cal.Case("s", "fake", ["db"], doc)
    assert [s for s, _ in replay.scores(case)] == [r["service"] for r in doc["ranking"]]
    # ...and a weight change acts on the replay only for that call
    before = hv.W_PROBE_FAILED
    replay.scores(case, {"W_PROBE_FAILED": 0.0})
    assert hv.W_PROBE_FAILED == before


def test_the_metrics_count_top1_all_causes_in_top_k_and_the_reciprocal_rank() -> None:
    one = cal.Case("a", "x", ["db"], {})
    two = cal.Case("b", "x", ["db", "api"], {})
    m = cal.metrics([
        (one, [("db", 0.9), ("api", 0.2)]),  # right
        (one, [("api", 0.8), ("db", 0.5)]),  # second
        (two, [("db", 0.7), ("api", 0.6), ("w", 0.1)]),  # both causes in the top 2
        (two, [("db", 0.7), ("w", 0.6), ("api", 0.1)]),  # top-1 right, but not both causes in the top 2
    ])
    assert m["cases"] == 4 and m["top1"] == 0.75 and m["all_true_in_top_k"] == 0.5
    assert m["mrr"] == pytest.approx((1 + 0.5 + 1 + 1) / 4)
    assert m["min_margin"] == pytest.approx(-0.3)


def test_the_learned_ranking_model_puts_the_true_cause_first_on_separable_data() -> None:
    # feature 0 marks the true cause, feature 1 is noise that favours the wrong one half of the time
    data = []
    for i in range(12):
        noise = 1.0 if i % 2 else 0.0
        data.append(({"cause": [1.0, 0.0], "victim": [0.0, noise]}, ["cause"]))
    w = cal.fit(data, 2)
    assert w[0] > 0 and w[0] > abs(w[1])
    assert cal.learned_ranking(w, {"cause": [1.0, 0.0], "victim": [0.0, 1.0]})[0][0] == "cause"
