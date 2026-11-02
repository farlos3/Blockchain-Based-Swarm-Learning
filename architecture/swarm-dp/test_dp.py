"""Tests for dp.py and the `privatize` hook of swarm-ids/federation.py. CPU only, no Fabric.

    python test_dp.py        (CUDA_VISIBLE_DEVICES=-1 recommended)
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "swarm-ids"))

import dp                                                   # noqa: E402
import federation                                           # noqa: E402
from federation import Hyper                                # noqa: E402
from test_federation import FakeCoordinator, synthetic_federation   # noqa: E402


def test_sigma():
    assert abs(dp.sigma(1.0, 1e-5, 1.0) - 4.8448) < 5e-4, dp.sigma(1.0, 1e-5, 1.0)
    assert abs(dp.sigma(0.1) - 10 * dp.sigma(1.0)) < 1e-9
    assert dp.sigma(math.inf) == 0.0 and dp.sigma(None) == 0.0


def test_clip_bounds():
    rng = np.random.default_rng(0)
    X = rng.normal(0, 3, (500, 40)).astype(np.float32)
    for c in (1.0, 5.0):
        assert dp.row_norms(dp.clip_rows(X, c)).max() <= c * (1 + 1e-6)
    assert dp.resolve_clip(X, "median") == float(np.median(dp.row_norms(X)))
    small = X * 1e-3
    assert np.array_equal(dp.clip_rows(small, 1.0), small)         # inside the ball: untouched
    v = rng.normal(size=1000).astype(np.float32) * 5
    out = dp.privatize_update(v, 1.0, math.inf, 1e-5, rng, noise_multiplier=1e-12)
    assert np.linalg.norm(out) <= 1.0 + 1e-3


def test_noise_std():
    X = np.zeros((1000, 1000), dtype=np.float32)
    out = dp.privatize_features(X, 1.0, 1.0, 1e-5, np.random.default_rng(1))
    assert abs(out.std() / dp.sigma(1.0) - 1) < 0.03, out.std()
    d = dp.privatize_update(np.zeros(1_000_000, dtype=np.float32), 2.0, 1.0, 1e-5, np.random.default_rng(2))
    assert abs(d.std() / (dp.sigma(1.0) * 2.0) - 1) < 0.03, d.std()
    z = dp.privatize_update(np.zeros(1_000_000, dtype=np.float32), 2.0, None, 1e-5,
                            np.random.default_rng(2), noise_multiplier=0.5)
    assert abs(z.std() / 1.0 - 1) < 0.03


def test_determinism_and_test_split():
    fed = synthetic_federation()
    cfg = dp.DPConfig(feature_epsilon=1.0, feature_clip="median")
    a, b, c = dp.apply_feature_dp(fed, cfg, 7), dp.apply_feature_dp(fed, cfg, 7), dp.apply_feature_dp(fed, cfg, 8)
    for k in range(len(fed.nodes)):
        assert a.nodes[k].X_train.tobytes() == b.nodes[k].X_train.tobytes()
        assert a.nodes[k].X_val.tobytes() == b.nodes[k].X_val.tobytes()
        assert a.nodes[k].X_train.tobytes() != c.nodes[k].X_train.tobytes()
        assert a.nodes[k].X_train.tobytes() != fed.nodes[k].X_train.tobytes()
        assert a.nodes[k].y_train is fed.nodes[k].y_train
    assert a.X_test is fed.X_test and a.y_test is fed.y_test         # test split untouched
    assert dp.apply_feature_dp(fed, dp.DPConfig(), 1) is fed         # off: the same object
    # split_budget divides epsilon by N: noise std grows by N
    whole = dp.apply_feature_dp(fed, dp.DPConfig(feature_epsilon=3.0, feature_clip=1.0), 1)
    split = dp.apply_feature_dp(fed, dp.DPConfig(feature_epsilon=3.0, feature_clip=1.0, split_budget=True), 1)
    assert 2.5 < split.nodes[0].X_train.std() / whole.nodes[0].X_train.std() < 3.5   # N = 3 nodes
    assert dp.DPConfig().name == "none"
    assert dp.DPConfig(feature_epsilon=1).name == "feat-eps1"
    assert dp.DPConfig(update_epsilon=1).name == "upd-eps1"
    assert dp.DPConfig(feature_epsilon=1, update_epsilon=5).name == "both-f1-u5"


def run(hook, rounds=2):
    fed = synthetic_federation()
    coordinators = [FakeCoordinator("fl", via_json=False), FakeCoordinator("sl", via_json=True)]
    return federation.train(fed, "mlp", "fedavg", "none", coordinators, Hyper(rounds=rounds, batch=64),
                            seed=3, log=lambda line: None, privatize=hook)


def test_train_hook():
    cfg = dp.DPConfig(update_epsilon=5.0, update_clip=1.0)
    hook = dp.UpdatePrivatizer(cfg, 3, seed=11)
    records, params = run(hook)
    fl, sl = records
    assert fl["final_hash"] == sl["final_hash"]                      # FL and SL merged the same noisy updates
    assert fl["dp"]["name"] == "upd-eps5" and fl["dp"]["nodes"] == 3
    json.dumps(records)
    again = run(dp.UpdatePrivatizer(cfg, 3, seed=11))[1]
    assert again.tobytes() == params.tobytes()
    other = run(dp.UpdatePrivatizer(cfg, 3, seed=12))[1]
    assert other.tobytes() != params.tobytes()
    # epsilon = inf: bit for bit the run without the hook, and no dp key without describe()
    plain_records, plain = run(None)
    inf_records, inf = run(dp.UpdatePrivatizer(dp.DPConfig(update_epsilon=math.inf), 3, seed=11))
    assert plain.tobytes() == inf.tobytes()
    assert "dp" not in plain_records[0] and inf_records[0]["dp"]["update_epsilon"] == "inf"
    json.dumps(inf_records)


def test_accountant():
    prev = 0.0
    for r in (1, 2, 5, 10, 30, 100):
        e = dp.rdp_epsilon(1.0, r)
        assert e > prev
        prev = e
    prev = math.inf
    for z in (0.5, 1.0, 2.0, 5.0):
        e = dp.rdp_epsilon(z, 10)
        assert e < prev
        prev = e
    hand = 0.5 + math.sqrt(2 * math.log(1e5))                       # z = 1, R = 1
    assert abs(dp.rdp_epsilon(1.0, 1) - hand) < 1e-9, (dp.rdp_epsilon(1.0, 1), hand)
    assert abs(hand - 5.2985) < 1e-3
    assert dp.total_epsilon(1.0, 1e-5, 30) > dp.total_epsilon(1.0, 1e-5, 1)


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print(f"ok  {name}")
    print(f"{len(tests)} tests passed")
