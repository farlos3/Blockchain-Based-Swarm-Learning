"""Tests for what the swarm-ids experiments rest on in data.py: the sampling budget and floor,
a partition that deals every row once and the same way every time, no exact record shared
between the pool and the test split (and a test split that is later traffic), every class
present, and the pooled z-score.

Two ways to run:
    python test_data.py        (no pytest needed)
    pytest test_data.py

No Fabric network and no raw data are needed; the tests that read data/processed/ skip a
dataset that has not been prepared (python data.py prepare).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

import data

HERE = Path(__file__).resolve().parent
ROWS = 50_000       # a pool small enough that every load takes about a second


def _ready(dataset: str) -> bool:
    report = data.PROCESSED / f"{dataset}.json"
    return (data.PROCESSED / f"{dataset}.parquet").exists() and report.exists()         and json.loads(report.read_text()).get("dedup_policy") == data.DEDUP_POLICY


def _datasets() -> list[str]:
    return [d for d in data.DATASETS if _ready(d)]


_FED: dict[tuple, data.Federation] = {}


def fed(dataset: str, partition: str = "dir0.5", rows: int = ROWS, seed: int = data.SEED, nodes: int = data.NODES):
    key = (dataset, partition, rows, seed, nodes)
    if key not in _FED:
        _FED[key] = data.load(dataset, partition, nodes, rows, seed)
    return _FED[key]


def hellinger_to_global(f: data.Federation) -> np.ndarray:
    counts = np.stack([np.bincount(np.r_[n.y_train, n.y_val], minlength=f.n_classes) for n in f.nodes])
    overall = counts.sum(0) / counts.sum()
    return np.array([np.sqrt(0.5 * np.sum((np.sqrt(r / r.sum()) - np.sqrt(overall)) ** 2)) for r in counts])


def digest(f: data.Federation) -> str:
    h = hashlib.sha256()
    for n in f.nodes:
        for a in (n.X_train, n.y_train, n.X_val, n.y_val):
            h.update(a.tobytes())
    return h.hexdigest()


# ---------------------------------------------------------------- no data needed

def test_allocate_floor_and_proportion():
    avail = np.array([100, 5_000, 400_000, 2_900, 120_000])
    take = data.allocate(avail, 20_000, 3_000)
    assert take.sum() == 20_000
    assert take[0] == 100 and take[3] == 2_900                # at or under the floor: kept whole
    assert take[1] == 3_000                                   # share would be 195: held at the floor
    assert abs(take[2] / take[4] - 400_000 / 120_000) < 0.01  # the rest stays proportional
    assert np.array_equal(data.allocate(avail, 10**9, 3_000), avail)   # budget over the release: all of it


def test_allocate_never_exceeds_what_a_class_has():
    avail = np.array([4_000, 3_500, 90_000])
    take = data.allocate(avail, 50_000, 3_000)
    assert (take <= avail).all() and take.sum() == 50_000


def test_row_hash_is_exact_and_ignores_sign_of_zero():
    a = np.array([[1.0, 0.0], [1.0, -0.0], [1.0, 2.0], [2.0, 1.0]], dtype=np.float32)
    h = data.row_hash(a)
    assert h[0] == h[1] and len({*h}) == 3


def test_pooled_scaler_equals_the_scaler_of_the_concatenation():
    rng = np.random.default_rng(0)
    parts = [rng.normal(loc=k, scale=1 + k, size=(100 * (k + 1), 3)) for k in range(3)]
    parts = [np.column_stack([p, np.full(len(p), 7.0)]) for p in parts]      # a column with no spread
    mean, scale = data.pooled_scaler([(len(p), p.mean(0), p.var(0)) for p in parts])
    everything = np.concatenate(parts)
    assert np.allclose(mean, everything.mean(0)) and np.allclose(scale[:3], everything.std(0)[:3])
    assert scale[3] == 1.0


def test_partition_rows_synthetic():
    y = np.random.default_rng(1).integers(0, 6, 12_000)
    for partition in data.PARTITIONS:
        dealt = data.partition_rows(y, partition, 5, 42, 200)
        flat = np.sort(np.concatenate(dealt))
        assert np.array_equal(flat, np.arange(len(y))), partition          # every row once
        assert all(len(d) >= 200 for d in dealt)
        again = data.partition_rows(y, partition, 5, 42, 200)
        assert all(np.array_equal(a, b) for a, b in zip(dealt, again))
    other = data.partition_rows(y, "dir0.1", 5, 43, 200)
    assert not all(np.array_equal(a, b) for a, b in zip(data.partition_rows(y, "dir0.1", 5, 42, 200), other))


def test_single_row_class_goes_to_train():
    y = np.array([0] * 50 + [1] + [2] * 2 + [3] * 10)
    train, val = data._split_node(y, np.arange(len(y)), np.random.default_rng(0))
    assert 50 in train and 50 not in val                       # the lone class-1 row
    assert (y[val] == 2).sum() == 1 and (y[train] == 2).sum() == 1
    assert (y[val] == 0).sum() == 5 and (y[val] == 3).sum() == 1
    assert len(train) + len(val) == len(y) and not set(train) & set(val)


# ---------------------------------------------------------------- on the processed data

def test_partition_counts_add_up_to_the_pool():
    for dataset in _datasets():
        p = data.processed(dataset)
        pool = int((~p.is_test).sum())
        for partition in data.PARTITIONS:
            f = fed(dataset, partition, rows=pool)
            assert sum(len(n.y_train) + len(n.y_val) for n in f.nodes) == pool, (dataset, partition)
            small = fed(dataset, partition)
            assert sum(len(n.y_train) + len(n.y_val) for n in small.nodes) == ROWS, (dataset, partition)
            assert len(small.nodes) == data.NODES and [n.name for n in small.nodes] == [
                f"node{k}" for k in range(1, data.NODES + 1)]
        print(f"      {dataset}: pool {pool:,} rows, every partition adds up")


def test_partition_is_deterministic_per_seed():
    for dataset in _datasets():
        for partition in data.PARTITIONS:
            a = fed(dataset, partition)
            b = data.load(dataset, partition, data.NODES, ROWS, data.SEED)
            assert digest(a) == digest(b), (dataset, partition)
            other = fed(dataset, partition, seed=data.SEED + 1)
            assert digest(a) != digest(other), (dataset, partition)


def test_partition_is_identical_across_processes():
    # string hashing is salted per process; a partition that depended on it would differ
    for dataset in _datasets()[:1]:
        probe = ("import hashlib, data; f = data.load(%r, 'dir0.1', 5, 20000, 42); "
                 "print(hashlib.sha256(b''.join(n.y_train.tobytes() for n in f.nodes)).hexdigest())" % dataset)
        digests = {subprocess.run([sys.executable, "-c", probe], cwd=HERE, capture_output=True,
                                  text=True, check=True).stdout.strip() for _ in range(2)}
        assert len(digests) == 1, digests


def test_min_rows_per_node_is_honoured():
    for dataset in _datasets():
        for partition in data.PARTITIONS:
            f = fed(dataset, partition)
            floor = data.min_node_rows(ROWS, data.NODES)
            for n in f.nodes:
                assert len(n.y_train) + len(n.y_val) >= floor, (dataset, partition, n.name)
                assert len(n.y_train) > 0 and len(n.y_val) > 0


def test_iid_is_close_to_the_global_mix_and_dirichlet_is_skewed():
    seeds = range(data.SEED, data.SEED + 4)
    for dataset in _datasets():
        mean = {p: np.mean([hellinger_to_global(fed(dataset, p, seed=sd)).mean() for sd in seeds])
                for p in data.PARTITIONS}
        assert max(hellinger_to_global(fed(dataset, "iid")).max(), 0) < 0.05, dataset
        assert mean["iid"] < mean["dir0.5"] and mean["iid"] < mean["dir0.1"], (dataset, mean)
        # a pool that is almost all one class (Edge without its identifier columns) leaves little
        # to skew, so the order of the two Dirichlet partitions is only required where classes matter
        top = np.bincount(data.processed(dataset).y[~data.processed(dataset).is_test]).max() / (~data.processed(dataset).is_test).sum()
        if top < 0.8:
            assert mean["dir0.5"] < mean["dir0.1"], (dataset, mean)
        print(f"      {dataset}: mean Hellinger over {len(seeds)} seeds  iid {mean['iid']:.3f}  "
              f"dir0.5 {mean['dir0.5']:.3f}  dir0.1 {mean['dir0.1']:.3f}  (largest class {top:.0%})")


def test_no_record_is_shared_between_the_pool_and_the_test_split():
    for dataset in _datasets():
        p = data.processed(dataset)
        assert len(np.unique(p.record)) == len(p.record), f"{dataset}: a record occurs twice in the sample"
        assert np.intersect1d(p.record[~p.is_test], p.record[p.is_test]).size == 0, dataset
        # nodes only ever hold pool rows, and the federation's test split is the processed one whole
        f = fed(dataset, "dir0.1", rows=int((~p.is_test).sum()))
        assert len(f.y_test) == int(p.is_test.sum()), dataset
        held = sum(len(n.y_train) + len(n.y_val) for n in f.nodes)
        assert held == int((~p.is_test).sum()), dataset


def test_edge_test_split_is_later_traffic_than_the_pool():
    if "edge" not in _datasets():
        return
    p = data.processed("edge")
    for name in np.unique(p.file):
        in_file = p.file == name
        pool, test = p.row[in_file & ~p.is_test], p.row[in_file & p.is_test]
        if len(pool) and len(test):
            assert pool.max() < test.min(), (name, int(pool.max()), int(test.min()))
    # the share is a fifth of each file's deduplicated rows
    report = p.report["by_file"]
    for name, v in report.items():
        total = v["dedup_pool"] + v["dedup_test"]
        assert abs(v["dedup_test"] - round(data.TEST_SHARE * total)) <= 1, (name, v)


def test_every_class_is_present_in_the_pool_and_the_test_split():
    for dataset in _datasets():
        p = data.processed(dataset)
        want = 15 if dataset == "edge" else 19
        assert len(p.classes) == want, (dataset, len(p.classes))
        assert set(np.unique(p.y[~p.is_test])) == set(range(want)), dataset
        assert set(np.unique(p.y[p.is_test])) == set(range(want)), dataset
        assert p.report["dedup_policy"] == "exact-records"


def test_test_seen_flags_rows_whose_vector_the_pool_has():
    for dataset in _datasets():
        f = fed(dataset, "dir0.5")
        assert f.test_seen is not None and f.test_seen.dtype == bool and len(f.test_seen) == len(f.y_test)
        p = data.processed(dataset)
        expected = np.isin(p.vec[p.is_test], p.vec[~p.is_test])      # the whole pool is dealt at ROWS
        full = fed(dataset, "dir0.5", rows=int((~p.is_test).sum()))
        assert np.array_equal(full.test_seen, expected), dataset
        assert f.test_seen.sum() <= full.test_seen.sum()             # a smaller pool has seen less


def test_sampling_floor_and_proportions():
    for dataset in _datasets():
        report = json.loads((data.PROCESSED / f"{dataset}.json").read_text())
        for split, budget in (("pool", data.ROWS), ("test", data.TEST_ROWS)):
            avail, drawn = report["rows_dedup_by_split"][split], report["rows_sampled"][split]
            floor = report["floor"][split]
            for c in report["classes"]:
                assert min(avail[c], floor) <= drawn[c] <= avail[c], (dataset, split, c, avail[c], drawn[c])
            assert sum(drawn.values()) == min(budget, sum(avail.values())), (dataset, split)
            # classes that were neither held at the floor nor taken whole share one sampling rate
            rates = [drawn[c] / avail[c] for c in report["classes"] if floor < drawn[c] < avail[c]]
            assert not rates or max(rates) / min(rates) < 1.02, (dataset, split, rates)


def test_every_class_is_drawn_from_all_its_files():
    for dataset in _datasets():
        report = data.processed(dataset).report
        for name in report["classes"]:
            files = {f: v for f, v in report["by_file"].items() if v["class"] == name}
            total = sum(v["dedup_pool"] for v in files.values())
            if report["rows_sampled"]["pool"][name] < 1000 or total == 0:
                continue
            for f, v in files.items():
                # a file holding a visible share of the class's rows must appear in the sample
                if v["dedup_pool"] >= 0.01 * total:
                    assert v["sampled_pool"] > 0, (dataset, name, f, v)
            # and no file is over-represented: the rate is the class's own rate everywhere
            rate = report["rows_sampled"]["pool"][name] / report["rows_dedup_by_split"]["pool"][name]
            for f, v in files.items():
                if v["dedup_pool"] >= 2_000:
                    assert abs(v["sampled_pool"] / v["dedup_pool"] - rate) < 0.1 * rate + 0.02, (dataset, name, f)


def test_pooled_scaling_gives_zero_mean_unit_variance():
    for dataset in _datasets():
        f = fed(dataset, "dir0.1")
        X = np.concatenate([n.X_train for n in f.nodes]).astype(np.float64)
        spread = X.std(0)
        live = spread > 1e-6
        assert live.sum() >= f.n_features // 2, (dataset, int((~live).sum()))
        assert np.abs(X.mean(0)).max() < 1e-2, (dataset, np.abs(X.mean(0)).max())     # a constant column is centred too
        assert np.abs(spread[live] - 1).max() < 1e-2, (dataset, np.abs(spread[live] - 1).max())
        assert np.isfinite(X).all() and np.isfinite(f.X_test).all()


def test_contract_shapes_and_dtypes():
    for dataset in _datasets():
        f = fed(dataset, "dir0.5")
        assert isinstance(f, data.Federation) and f.dataset == dataset and f.partition == "dir0.5"
        assert f.n_classes == len(data.processed(dataset).classes) == len(set(f.classes))
        assert f.n_classes == (19 if dataset == "iomt" else 15), f.n_classes
        assert f.classes[f.benign] == data.BENIGN_CLASS[dataset]
        assert f.n_features == len(f.features) == f.nodes[0].X_train.shape[1] == f.X_test.shape[1]
        for n in f.nodes:
            assert n.X_train.dtype == n.X_val.dtype == np.float32
            assert n.y_train.dtype == n.y_val.dtype == np.int64
            assert len(n.X_train) == len(n.y_train) and len(n.X_val) == len(n.y_val)
            assert n.y_train.max() < f.n_classes and n.y_train.min() >= 0
        assert f.X_test.dtype == np.float32 and f.y_test.dtype == np.int64
        assert len(f.X_test) == len(f.y_test) and len(f.X_test) <= data.TEST_ROWS
        assert (f.class_counts(0) == np.bincount(f.nodes[0].y_train, minlength=f.n_classes)).all()
        assert set(np.unique(f.y_test)) <= set(range(f.n_classes))


def test_loading_is_fast():
    import time
    for dataset in _datasets():
        data.processed(dataset)         # the parquet is read once per process
        t = time.time()
        data.load(dataset, "dir0.1", data.NODES, data.ROWS, 1234)
        assert time.time() - t < 10, (dataset, time.time() - t)


if __name__ == "__main__":
    if not _datasets():
        print("  SKIP  no processed data (run: python data.py prepare); only the unit tests run")
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
