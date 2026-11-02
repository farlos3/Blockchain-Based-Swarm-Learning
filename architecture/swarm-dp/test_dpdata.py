"""Tests for the swarm-dp data layer (dpdata.py): the Federation contract, every class present,
no exact record shared between the pool and the test split, partitions that deal every row once
and the same way every time, the pooled z-score, and a fast load.

    python test_dpdata.py        (no pytest needed)
    pytest test_dpdata.py

A dataset that has not been prepared (python dpdata.py prepare) is skipped.
"""

from __future__ import annotations

import time

import numpy as np

import dpdata

ROWS = 50_000       # a pool small enough that every load takes about a second
_FED: dict[tuple, object] = {}


def _datasets() -> list[str]:
    return [d for d in dpdata.DATASETS if dpdata.is_prepared(d)]


def _fed(dataset: str, partition: str = "dir0.5", seed: int = 7):
    key = (dataset, partition, seed)
    if key not in _FED:
        _FED[key] = dpdata.load(dataset, partition, 5, ROWS, seed)
    return _FED[key]


def test_summary_policy_and_describe():
    for d in _datasets():
        r = dpdata.summary(d)
        assert r["dedup_policy"] == "exact-records", d
        info = dpdata.describe(d)
        assert info["classes"] == r["classes"] and info["features"] == r["features"]
        assert info["classes"][info["benign"]] == dpdata.BENIGN_CLASS[d] or d == "ciciomt"
        assert set(info["pool"]) == set(info["classes"]) == set(info["test"])


def test_contract_shapes_and_dtypes():
    for d in _datasets():
        for part in dpdata.PARTITIONS:
            f = _fed(d, part)
            assert f.partition == part and len(f.nodes) == 5
            assert len(f.features) == f.n_features and len(f.classes) == f.n_classes
            assert f.classes[f.benign] == dpdata.BENIGN_CLASS[d] or d == "ciciomt"
            for n in f.nodes:
                for X, y in ((n.X_train, n.y_train), (n.X_val, n.y_val)):
                    assert X.dtype == np.float32 and y.dtype == np.int64
                    assert X.ndim == 2 and X.shape == (len(y), f.n_features) and len(y) > 0
                    assert np.isfinite(X).all()
                    assert y.min() >= 0 and y.max() < f.n_classes
            assert f.X_test.dtype == np.float32 and f.y_test.dtype == np.int64
            assert f.X_test.shape == (len(f.y_test), f.n_features)
            assert f.test_seen is not None and f.test_seen.shape == f.y_test.shape


def test_every_class_present():
    for d in _datasets():
        f = _fed(d)
        train = np.concatenate([n.y_train for n in f.nodes])
        assert set(np.unique(train)) == set(range(f.n_classes)), (d, set(range(f.n_classes)) - set(np.unique(train)))
        r = dpdata.describe(d)
        for c, name in enumerate(f.classes):
            assert (f.y_test == c).any() == (r["test"][name] > 0), (d, name)


def test_no_record_shared_between_pool_and_test():
    for d in _datasets():
        if d == "ciciomt":
            p = dpdata.swdata.processed("iomt")
        else:
            p = dpdata.processed(d)
        pool, test = p.record[~p.is_test], p.record[p.is_test]
        assert len(test) and len(pool)
        assert not np.isin(test, pool).any(), d
        assert len(np.unique(p.record)) == len(p.record), f"{d}: duplicate records in the sample"


def test_partitions_add_up_and_are_deterministic():
    for d in _datasets():
        for part in dpdata.PARTITIONS:
            a, b = _fed(d, part), dpdata.load(d, part, 5, ROWS, 7)
            for na, nb in zip(a.nodes, b.nodes):
                assert (na.y_train == nb.y_train).all() and (na.y_val == nb.y_val).all()
                assert np.array_equal(na.X_train, nb.X_train)
            total = sum(len(n.y_train) + len(n.y_val) for n in a.nodes)
            assert total <= ROWS and total > 0.9 * min(ROWS, total + 1)
            sizes = [len(n.y_train) + len(n.y_val) for n in a.nodes]
            assert min(sizes) >= dpdata.swdata.min_node_rows(total, 5), (d, part, sizes)
        assert not np.array_equal(_fed(d, "dir0.5", 7).nodes[0].y_train, dpdata.load(d, "dir0.5", 5, ROWS, 8).nodes[0].y_train)


def test_iid_is_balanced_and_dirichlet_is_skewed():
    for d in _datasets():
        iid, skew = _fed(d, "iid"), _fed(d, "dir0.1")
        sizes = [len(n.y_train) + len(n.y_val) for n in iid.nodes]
        assert max(sizes) - min(sizes) <= iid.n_classes
        share = lambda f: np.mean([(f.class_counts(k) > 0).sum() for k in range(5)])
        assert share(skew) < share(iid), d


def test_pooled_scaling():
    for d in _datasets():
        f = _fed(d)
        X = np.concatenate([n.X_train for n in f.nodes]).astype(np.float64)
        assert np.abs(X.mean(0)).max() < 1e-3, d
        std = X.std(0)
        assert ((np.abs(std - 1) < 1e-3) | (std < 1e-9)).all(), d


def test_loading_is_fast():
    for d in _datasets():
        _fed(d)
        t = time.time()
        dpdata.load(d, "dir0.1", 5, ROWS, 1234)
        assert time.time() - t < 15, (d, time.time() - t)


if __name__ == "__main__":
    if not _datasets():
        print("  SKIP  no processed data (run: python dpdata.py prepare)")
    else:
        print("  datasets under test:", ", ".join(_datasets()))
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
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
