"""Tests for audit.py and report.py: the weight recomputation agrees with weighting.combine for
every aggregation, a tampered weight or leader is caught, the report builds from whatever
exists (nothing, or the smoke runs) without a section failing and shows a missing cell as a dash.

Two ways to run:
    python test_report.py        (no pytest needed)
    pytest test_report.py

No Fabric network is needed except for the two `live` tests, which are skipped when the gateway
does not answer or results/smoke/runs is missing.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

import audit
import report
import weighting

HERE = Path(__file__).resolve().parent
SMOKE = HERE / "results" / "smoke" / "runs"


class Skipped(unittest.SkipTest):          # pytest reports it as a skip
    pass


def synthetic(n_nodes: int = 5, size: int = 40, seed: int = 0):
    rng = np.random.default_rng(seed)
    start = rng.normal(size=size).astype(np.float32)
    params = [(start + rng.normal(scale=0.1, size=size)).astype(np.float32) for _ in range(n_nodes)]
    metas = [{"node": f"Org{k + 1}MSP", "n_samples": int(rng.integers(100, 2000)),
              "class_counts": [int(c) for c in rng.integers(0, 50, 4)],
              "val_f1": float(rng.uniform(0.1, 0.9)), "val_acc": float(rng.uniform(0.2, 0.95)),
              "kl": float(rng.uniform(0.0, 2.0))} for k in range(n_nodes)]
    return start, params, metas


# ================================================================ audit.py

def test_expected_info_matches_combine_for_every_aggregation():
    """What audit.py recomputes from the chain's values is what weighting.combine used, bit for bit,
    in a run's first round and in a later one (trust reads the previous round's info)."""
    for method in weighting.AGGREGATIONS:
        history = None
        for round_ in range(3):
            start, params, metas = synthetic(seed=round_)
            _, info = weighting.combine(method, start, metas, params, history)
            info = json.loads(json.dumps(info))                       # what the ledger returns
            expected = audit.expected_info(method, metas, info.get("consistency"), history)
            worst, exact, problems = audit.compare(expected, info)
            assert not problems, (method, round_, problems)
            assert exact and worst == 0.0, (method, round_, worst)
            history = info


def test_trust_uses_the_neutral_history_only_in_the_first_round():
    start, params, metas = synthetic()
    _, first = weighting.combine("trust", start, metas, params, None)
    assert first["history"] == [weighting.TRUST_NEUTRAL] * len(metas)
    _, second = weighting.combine("trust", start, metas, params, first)
    assert second["history"] == first["trust"]
    # recomputed with the wrong history the weights differ, and the audit sees it
    wrong = audit.expected_info("trust", metas, second["consistency"], None)
    _, _, problems = audit.compare(wrong, json.loads(json.dumps(second)))
    assert problems


def test_a_tampered_weight_is_caught():
    start, params, metas = synthetic()
    for method in ("fedavg", "perf", "kl", "trust"):
        _, info = weighting.combine(method, start, metas, params, None)
        info = json.loads(json.dumps(info))
        expected = audit.expected_info(method, metas, info.get("consistency"), None)
        assert not audit.compare(expected, info)[2]
        info["weights"][0] += 0.01
        info["weights"][1] -= 0.01                                    # still sums to 1
        assert audit.compare(expected, info)[2], method
    # a median has no weights: a leader that claims some is caught
    _, info = weighting.combine("coordmedian", start, metas, params, None)
    info = json.loads(json.dumps(info))
    info["weights"] = [0.2] * 5
    assert audit.compare(audit.expected_info("coordmedian", metas, None, None), info)[2]


def test_the_election_rule():
    members = [f"Org{k}MSP" for k in range(1, 6)]
    # the leaders the chain elected for two rounds of a smoke run (results/smoke, channel swarm-sedge-mlp)
    assert audit.elected(9, members) == "Org2MSP"
    assert audit.elected(10, members) == "Org4MSP"
    assert {audit.elected(n, members) for n in range(1, 60)} == set(members)      # every org leads sometimes


def test_normalise_falls_back_to_equal_weights():
    assert np.allclose(audit.normalise(np.zeros(4)), 0.25)
    assert np.allclose(audit.normalise(np.array([1.0, 3.0])), [0.25, 0.75])


def _gateway_up() -> bool:
    try:
        audit.ledger.LedgerClient(audit.ledger.DEFAULT_URL, timeout=3.0).health()
        return True
    except Exception:
        return False


def test_live_audit_of_the_smoke_runs_passes():
    if not SMOKE.exists() or not _gateway_up():
        raise Skipped("needs results/smoke/runs and the Fabric gateway")
    result = audit.audit(SMOKE, audit.ledger.DEFAULT_URL, workers=2, limit=4, log=lambda _: None)
    assert result["runs"] == 4 and result["failed"] == 0, result["failures"]
    assert result["by_check"]["weights"]["total"] == result["rounds"]


def test_live_audit_catches_a_forged_record():
    if not SMOKE.exists() or not _gateway_up():
        raise Skipped("needs results/smoke/runs and the Fabric gateway")
    tmp = Path(tempfile.mkdtemp())
    try:
        (tmp / "edge").mkdir()
        for arch in ("sl", "fl"):
            shutil.copy(SMOKE / "edge" / f"{arch}-mlp-dir0.5-none-trust.json", tmp / "edge")
        path = tmp / "edge" / "sl-mlp-dir0.5-none-trust.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["history"][1]["info"]["weights"][0] += 0.01             # the record claims other weights than the chain holds
        record["history"][0]["trace"]["leader"] = "Org1MSP"            # ... and another leader
        path.write_text(json.dumps(record), encoding="utf-8")
        result = audit.audit(tmp, audit.ledger.DEFAULT_URL, workers=1, log=lambda _: None)
        names = {f.split(": ")[1].split(" ")[0] for f in result["failures"]}
        assert {"leader", "info", "fl_equal"} <= names, result["failures"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ================================================================ report.py

def test_formatting_helpers():
    assert report.num(None) == report.DASH and report.num(float("nan")) == report.DASH
    assert report.num(0.12345) == "0.123" and report.pct(0.5) == "50.0%"
    assert report.span([1.0, 3.0], 1) == "2.0 [1.0-3.0]" and report.span([None]) == report.DASH
    assert report.table(["a", "b"], [[1, 2]]) == ["| a | b |", "|---|---:|", "| 1 | 2 |", ""]
    assert report.mean_of([None, 1.0, 3.0]) == 2.0 and report.mean_of([]) is None
    assert report.table(["|x|"], [["a|b"]])[0] == "| \\|x\\| |"        # a pipe in a cell must not add a column


def _args(results: Path, runs: Path | None = None, bias: Path | None = None, bench: Path | None = None):
    return SimpleNamespace(results=results, runs=runs or results / "runs", bias=bias, bench=bench, audit=None)


def _build(results: Path, args) -> str:
    plan = report.builtin_plan()
    data = report.load_data(args, plan)
    figs = report.Figures(results / "figures")
    return report.build(data, figs, args)


def test_the_report_builds_with_no_results():
    tmp = Path(tempfile.mkdtemp())
    try:
        text = _build(tmp, _args(tmp))
        assert "0 จาก 198" in text                                    # 180 E1/E2 passes + 12 + 3 + 3 files planned
        assert "ไม่สำเร็จ" not in text, "a section failed on empty results"
        for heading in ("## 1.", "## 2.", "## 3.", "## 4.", "## 5.", "## 6."):
            assert heading in text, heading
        assert "ยังไม่ได้ตรวจ: รัน `python audit.py`" in text
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_report_builds_from_the_smoke_runs_with_dashes_for_missing_cells():
    if not SMOKE.exists():
        raise Skipped("needs results/smoke/runs")
    tmp = Path(tempfile.mkdtemp())
    try:
        text = _build(tmp, _args(tmp, runs=SMOKE, bias=HERE / "results" / "bias", bench=HERE / "results" / "bench"))
        assert "ไม่สำเร็จ" not in text, "a section failed on the smoke runs"
        assert f"| MLP | " in text and report.DASH in text
        # E1 cells that were not run are dashes, the ones that were are numbers
        row = next(line for line in text.splitlines() if line.startswith("| 1D-CNN | ") and "–" in line)
        assert row.count("–") >= 5
        assert (tmp / "figures" / "e1_macro_f1.png").exists()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_plan_copy_matches_the_documented_grid():
    plan = report.builtin_plan()
    e1 = [j for j in plan.grid if "E1" in j.experiments]
    e2 = [j for j in plan.grid if "E2" in j.experiments]
    assert len(e1) == 48 and len(e2) == 144 and len(plan.grid) == 180     # the 12 shared cells are counted once
    assert len(plan.cost) == 12 and len(plan.scale) == 3


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = skipped = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except Skipped as why:
            skipped += 1
            print(f"  SKIP  {name}: {why}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed - skipped}/{len(tests)} passed, {skipped} skipped")
    raise SystemExit(1 if failed else 0)
