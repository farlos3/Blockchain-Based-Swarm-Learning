"""Tests for the learning core: the weighting mechanisms, the imbalance handling, the models and
the round loop. All on the CPU with synthetic data (data.load is not called), except the last
test, which compares the CUDA-graph step with the plain one and skips without a GPU.

Two ways to run:
    python test_federation.py     (no pytest needed)
    pytest test_federation.py

No Fabric network is needed: the round loop is driven by two in-memory coordinators that do what
architectures.py's do, one keeping `history` in memory (FL) and one reading it back as JSON (SL).
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path

os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")

import numpy as np
import torch
from sklearn.metrics import balanced_accuracy_score, f1_score, precision_recall_fscore_support

import data
import federation
import models
import weighting
from federation import Hyper, Update

HERE = Path(__file__).resolve().parent
CLASSES = ["benign", "flood", "scan", "mitm", "inject"]
SHAPES = ((40, 15), (45, 19))


# ================================================================ synthetic data

def synthetic_federation(n_features: int = 12, seed: int = 0, benign: int = 0) -> data.Federation:
    """Three nodes with different class mixes (one lacks two classes entirely, one holds a single
    row of a rare class), each class a Gaussian blob so a few steps of training can learn it."""
    rng = np.random.default_rng(seed)
    centres = rng.normal(0, 2.0, (len(CLASSES), n_features))

    def rows(counts: list[int]) -> tuple[np.ndarray, np.ndarray]:
        y = np.concatenate([np.full(n, c, dtype=np.int64) for c, n in enumerate(counts)])
        X = centres[y] + rng.normal(0, 1.0, (len(y), n_features))
        order = rng.permutation(len(y))
        return X[order].astype(np.float32), y[order]

    mixes = [[150, 100, 50, 0, 0], [20, 120, 120, 40, 1], [90, 0, 30, 60, 90]]
    nodes = []
    for k, mix in enumerate(mixes):
        Xt, yt = rows(mix)
        Xv, yv = rows([max(1, n // 8) if n else 0 for n in mix])
        nodes.append(data.Node(f"node{k + 1}", Xt, yt, Xv, yv))
    X_test, y_test = rows([60] * len(CLASSES))
    return data.Federation("edge", "dir0.5", seed, list(CLASSES), [f"f{i}" for i in range(n_features)],
                           nodes, X_test, y_test, benign)


class FakeCoordinator:
    """What architectures.py's coordinators do to `combine`, without the server or the ledger.
    `via_json` makes it the SL: metas and the history it passes on survive a JSON round trip."""

    def __init__(self, name: str, via_json: bool) -> None:
        self.name, self.via_json = name, via_json
        self.history: dict | None = None
        self.log: list[tuple] = []

    def _wire(self, value):
        return json.loads(json.dumps(value)) if self.via_json else value

    def open(self, tag: str, n_nodes: int) -> dict:
        self.history = None
        return {"tag": tag, "nodes": n_nodes}

    def merge(self, round_num: int, updates: list[Update], combine):
        metas = self._wire([{"node": f"Org{u.node + 1}MSP", "n_samples": u.n_samples,
                             "class_counts": u.class_counts, **u.signals} for u in updates])
        merged, info = combine(metas, [u.params for u in updates], self.history)
        self.log.append((round_num, [m["n_samples"] for m in metas]))
        return merged, self._wire(info), {"upload_bytes": sum(u.params.nbytes for u in updates)}

    def publish(self, round_num: int, merged: np.ndarray, score: float, info: dict) -> dict:
        self.history = self._wire(info)
        return {"download_bytes": merged.nbytes * 3}

    def close(self) -> dict:
        return {"merges": len(self.log)}


def metas_and_params(n: int = 4, size: int = 50, seed: int = 0):
    rng = np.random.default_rng(seed)
    start = rng.normal(size=size).astype(np.float32)
    params = [(start + rng.normal(scale=0.1, size=size)).astype(np.float32) for _ in range(n)]
    metas = [{"node": f"Org{k + 1}MSP", "n_samples": int(rng.integers(100, 1000)),
              "class_counts": [1, 2, 3], "val_acc": float(rng.uniform(0.6, 0.99)),
              "val_f1": float(rng.uniform(0.3, 0.95)), "kl": float(rng.uniform(0.0, 2.0))}
             for k in range(n)]
    return start, metas, params


# ================================================================ weighting

def test_fedavg_equals_np_average_by_samples():
    start, metas, params = metas_and_params()
    merged, info = weighting.combine("fedavg", start, metas, params, None)
    n = [m["n_samples"] for m in metas]
    assert merged.dtype == np.float32
    assert np.allclose(merged, np.average(np.stack(params).astype(np.float64), axis=0, weights=n), atol=1e-6)
    assert np.allclose(info["weights"], np.array(n) / sum(n))


def test_coordmedian_is_np_median_and_matches_eai():
    start, metas, params = metas_and_params(n=5)
    merged, info = weighting.combine("coordmedian", start, metas, params, None)
    assert np.array_equal(merged, np.median(np.stack(params).astype(np.float64), axis=0).astype(np.float32))
    assert info["weights"] == []
    eai = eai_functions()
    if eai:
        assert merged.tobytes() == eai["merge"]("coordmedian", params, [1.0] * len(params)).tobytes()


def test_geomedian_matches_eai_and_resists_an_outlier():
    start, metas, params = metas_and_params(n=5)
    merged, info = weighting.combine("geomedian", start, metas, params, None)
    assert info["weights"] == []
    eai = eai_functions()
    if eai:
        assert merged.tobytes() == eai["merge"]("geomedian", params, [1.0] * len(params)).tobytes()
    # one node sends a wildly different model: the mean follows it, the geometric median stays put
    poisoned = params[:-1] + [params[0] + 100.0]
    honest = np.median(np.stack(params[:-1]).astype(np.float64), axis=0)
    geo, _ = weighting.combine("geomedian", start, metas, poisoned, None)
    mean, _ = weighting.combine("fedavg", start, [{**m, "n_samples": 1} for m in metas], poisoned, None)
    assert np.linalg.norm(geo - honest) < 0.2 * np.linalg.norm(mean - honest)


def eai_functions() -> dict | None:
    """EAI's own merge, weighted_median and weiszfeld, lifted out of swarm.py by source (importing
    it would shadow this folder's models and data)."""
    path = HERE.parent / "EAI" / "swarm.py"
    if not path.exists():
        return None
    tree = ast.parse(path.read_text(encoding="utf-8"))
    keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("merge", "weighted_median", "weiszfeld")]
    namespace = {"np": np}
    exec(compile(ast.Module(keep, []), str(path), "exec"), namespace)
    return namespace


def test_perf_weights_follow_local_macro_f1():
    start, metas, params = metas_and_params()
    merged, info = weighting.combine("perf", start, metas, params, None)
    f1 = np.array([m["val_f1"] for m in metas])
    assert np.allclose(info["weights"], f1 / f1.sum())
    assert np.allclose(merged, np.average(np.stack(params).astype(np.float64), axis=0, weights=f1), atol=1e-6)


def test_kl_alpha_is_in_unit_interval_and_falls_with_divergence():
    start, metas, params = metas_and_params()
    metas[0]["kl"] = 0.0
    _, info = weighting.combine("kl", start, metas, params, None)
    alpha = np.array(info["alpha"])
    assert alpha[0] == 1.0 and ((alpha > 0) & (alpha <= 1)).all()
    kl = np.array(info["kl"])
    assert np.allclose(alpha, 1 / (1 + weighting.LAMBDA_KL * kl))
    order = np.argsort(kl)
    assert (np.diff(alpha[order]) <= 0).all()
    assert np.isclose(sum(info["weights"]), 1.0)


def test_trust_weights_sum_to_one_and_use_history():
    start, metas, params = metas_and_params()
    _, first = weighting.combine("trust", start, metas, params, None)
    assert np.isclose(sum(first["weights"]), 1.0)
    assert first["history"] == [weighting.TRUST_NEUTRAL] * len(metas)      # no history yet: neutral
    a, b, g = weighting.TRUST_COEFFICIENTS
    expected = a * np.array(first["performance"]) + b * np.array(first["consistency"]) + g * np.array(first["history"])
    assert np.allclose(first["trust"], expected)
    # node 0 was trusted least last round: it gets less weight now than with no history
    past = {"trust": [0.0] + [1.0] * (len(metas) - 1)}
    _, second = weighting.combine("trust", start, metas, params, past)
    assert np.isclose(sum(second["weights"]), 1.0)
    assert second["history"] == past["trust"]
    assert second["weights"][0] < first["weights"][0]
    assert second["weights"] != first["weights"]


def test_trust_consistency_is_zero_for_an_update_against_the_swarm():
    start = np.zeros(6, dtype=np.float32)
    toward = np.ones(6, dtype=np.float32)
    params = [toward, toward * 1.5, toward * 2.0, -toward * 0.5]
    metas = [{"node": f"Org{k}MSP", "n_samples": 10, "class_counts": [], "val_acc": 0.9} for k in range(4)]
    _, info = weighting.combine("trust", start, metas, params, None)
    consistency = np.array(info["consistency"])
    assert consistency[3] == 0.0 and (consistency[:3] > 0.9).all()
    assert info["weights"][3] < min(info["weights"][:3])


def test_trust_zero_update_has_no_consistency():
    start = np.ones(4, dtype=np.float32)
    metas = [{"node": "Org1MSP", "n_samples": 1, "class_counts": [], "val_acc": 0.5}]
    _, info = weighting.combine("trust", start, metas, [start.copy()], None)
    assert info["consistency"] == [0.0] and info["weights"] == [1.0]


def test_combine_contract_for_every_aggregation():
    start, metas, params = metas_and_params()
    for method in weighting.AGGREGATIONS:
        merged, info = weighting.combine(method, start, metas, params, None)
        assert merged.dtype == np.float32 and merged.shape == start.shape, method
        assert info["method"] == method
        if method in ("coordmedian", "geomedian"):
            assert info["weights"] == []
        else:
            assert len(info["weights"]) == len(metas) and np.isclose(sum(info["weights"]), 1.0), method
        assert json.loads(json.dumps(info)) == info, method
        again, info_again = weighting.combine(method, start, metas, params, None)
        assert again.tobytes() == merged.tobytes() and info_again == info, method
    for bad in ({"method": "nope"},):
        try:
            weighting.combine(bad["method"], start, metas, params, None)
        except ValueError:
            pass
        else:
            raise AssertionError("an unknown aggregation was accepted")


def test_weights_keep_node_order():
    start, metas, params = metas_and_params()
    _, info = weighting.combine("fedavg", start, metas, params, None)
    assert info["weights"] == [m["n_samples"] / sum(m["n_samples"] for m in metas) for m in metas]
    flipped, flipped_info = weighting.combine("fedavg", start, metas[::-1], params[::-1], None)
    assert flipped_info["weights"] == info["weights"][::-1]


def test_info_as_json_is_bit_identical_history():
    # the SL leader reads `history` back from the ledger as JSON; it must merge the same bits
    # as the FL server holding the info itself
    for method in weighting.AGGREGATIONS:
        start, metas, params = metas_and_params(seed=1)
        merged1, info1 = weighting.combine(method, start, metas, params, None)
        start2, metas2, params2 = metas_and_params(seed=2)
        metas2 = [{**m, "val_acc": m["val_acc"] + 1 / 3 * 1e-3} for m in metas2]
        wire = json.loads(json.dumps(info1))
        merged_a, info_a = weighting.combine(method, merged1, metas2, params2, info1)
        merged_b, info_b = weighting.combine(method, merged1, metas2, params2, wire)
        assert merged_a.tobytes() == merged_b.tobytes(), method
        assert json.dumps(info_a, sort_keys=True) == json.dumps(info_b, sort_keys=True), method


# ================================================================ imbalance

def test_focal_with_gamma_zero_is_cross_entropy():
    g = torch.Generator().manual_seed(0)
    logits, y = torch.randn(64, 7, generator=g), torch.randint(0, 7, (64,), generator=g)
    ones = torch.ones(7)
    ce = torch.nn.functional.cross_entropy(logits, y)
    assert torch.allclose(federation.batch_loss(logits, y, ones, 0.0), ce, atol=1e-6)
    focal = federation.batch_loss(logits, y, ones, 2.0)
    assert 0 < focal < ce                      # easy examples are discounted, never amplified
    confident = torch.zeros(4, 7)
    confident[torch.arange(4), 0] = 30.0       # a row it already gets right counts for nothing
    assert federation.batch_loss(confident, torch.zeros(4, dtype=torch.long), ones, 2.0) < 1e-10


def test_weighted_loss_is_torch_weighted_ce_and_ignores_absent_classes():
    counts = np.array([500, 50, 0, 5, 0])
    w = federation.class_weights(counts, "weighted")
    assert w[2] == 0 and w[4] == 0 and (w[[0, 1, 3]] > 0).all()
    assert w[3] > w[1] > w[0]                                       # rarer, heavier
    assert np.isclose(w[[0, 1, 3]].mean(), 1.0)
    assert np.array_equal(federation.class_weights(counts, "none"), np.ones(5, dtype=np.float32))
    assert np.array_equal(federation.class_weights(counts, "focal"), np.ones(5, dtype=np.float32))
    g = torch.Generator().manual_seed(1)
    logits = torch.randn(40, 5, generator=g)
    y = torch.tensor([0, 1, 3] * 13 + [0])
    wt = torch.from_numpy(w)
    assert torch.allclose(federation.batch_loss(logits, y, wt, 0.0),
                          torch.nn.functional.cross_entropy(logits, y, weight=wt), atol=1e-6)
    # a row of a class the node does not hold would count for nothing (it cannot occur in its data)
    absent = torch.tensor([2, 4, 0])
    assert torch.allclose(wt[absent], torch.tensor([0.0, 0.0, float(w[0])]))


def test_oversampling_draws_balanced_classes():
    y = np.array([0] * 900 + [1] * 90 + [3] * 10, dtype=np.int64)
    index = federation.ClassIndex(y, 5)
    drawn = index.draw(30_000, torch.Generator().manual_seed(3)).numpy()
    freq = np.bincount(y[drawn], minlength=5) / len(drawn)
    assert freq[2] == 0 and freq[4] == 0                    # classes the node lacks are never drawn
    assert np.allclose(freq[[0, 1, 3]], 1 / 3, atol=0.02)
    # a class of one row is drawn over and over, an index is always a valid row
    assert drawn.min() >= 0 and drawn.max() < len(y)
    one = federation.ClassIndex(np.array([0, 0, 0, 2], dtype=np.int64), 3)
    assert set(np.array([0, 0, 0, 2])[one.draw(200, torch.Generator().manual_seed(0)).numpy()]) == {0, 2}


def test_oversampling_makes_a_balanced_epoch_inside_local_train():
    fed = synthetic_federation()
    shard = federation.Shard.of(fed.nodes[0], fed.n_classes, "cpu")
    batches = []
    original = shard.index.draw

    def spy(n, generator):
        order = original(n, generator)
        batches.append(np.bincount(fed.nodes[0].y_train[order.numpy()], minlength=fed.n_classes))
        return order

    shard.index.draw = spy
    net = models.build("mlp", fed.n_features, fed.n_classes, 0)
    federation.local_train(net, models.get_params(net), shard, 0, fed.class_counts(0), "oversample",
                           Hyper(rounds=1, batch=64), 1e-3, 5)
    held = fed.class_counts(0) > 0
    assert len(batches) == 1 and len(fed.nodes[0].y_train) == batches[0].sum()
    assert batches[0][held].min() > 0.2 * batches[0].sum() / held.sum()
    assert (batches[0][~held] == 0).all()


# ================================================================ models

def test_every_model_builds_and_backpropagates():
    for n_features, n_classes in SHAPES:
        for name in models.ARCHITECTURES:
            net = models.build(name, n_features, n_classes, seed=3)
            flat = models.get_params(net)
            assert flat.dtype == np.float32 and 5_000 < flat.size < 150_000, (name, flat.size)
            x = torch.randn(16, n_features)
            y = torch.randint(0, n_classes, (16,))
            logits = net(x)
            assert logits.shape == (16, n_classes), name
            torch.nn.functional.cross_entropy(logits, y).backward()
            assert all(p.grad is not None and torch.isfinite(p.grad).all() for p in net.parameters()), name
            # same seed, same weights; set/get round-trips; the hash is of the float32 bytes
            assert models.hash_params(models.get_params(models.build(name, n_features, n_classes, 3))) == models.hash_params(flat)
            models.set_params(net, flat * 2)
            assert np.array_equal(models.get_params(net), flat * 2)
            assert models.size_bytes(flat) == 4 * flat.size
        assert set(models.LEARNING_RATES) == set(models.ARCHITECTURES)


def test_cnn_pooling_is_adaptive_max_pooling():
    for length in (40, 45, 61):
        edges = models._bin_edges(length, models.CNN_BINS)
        h = torch.randn(2, 5, length)
        ours = torch.stack([h[:, :, a:b].amax(dim=2) for a, b in edges], dim=2)
        assert torch.equal(ours, torch.nn.functional.adaptive_max_pool1d(h, models.CNN_BINS)), length


# ================================================================ evaluation and signals

def test_evaluate_matches_sklearn():
    fed = synthetic_federation(seed=4)
    net = models.build("mlp", fed.n_features, fed.n_classes, 0)
    params = models.get_params(net)
    out = federation.evaluate(net, params, fed.X_test, fed.y_test, fed.classes, fed.benign)
    models.set_params(net, params)
    net.eval()
    with torch.no_grad():
        pred = net(torch.from_numpy(fed.X_test)).argmax(dim=1).numpy()
    y = fed.y_test
    assert np.isclose(out["macro_f1"], f1_score(y, pred, average="macro", labels=range(5), zero_division=0))
    assert np.isclose(out["weighted_f1"], f1_score(y, pred, average="weighted", labels=range(5), zero_division=0))
    assert np.isclose(out["accuracy"], (y == pred).mean())
    assert np.isclose(out["balanced_accuracy"], balanced_accuracy_score(y, pred))
    p, r, f, s = precision_recall_fscore_support(y, pred, labels=range(5), zero_division=0)
    for c, name in enumerate(fed.classes):
        got = out["per_class"][name]
        assert np.allclose([got["precision"], got["recall"], got["f1"]], [p[c], r[c], f[c]]) and got["support"] == s[c]
    attack, called = y != fed.benign, pred != fed.benign
    tp, fp, fn, tn = (attack & called).sum(), (~attack & called).sum(), (attack & ~called).sum(), (~attack & ~called).sum()
    binary = out["binary"]
    assert np.isclose(binary["detection_rate"], tp / (tp + fn)) and np.isclose(binary["fpr"], fp / (fp + tn))
    assert np.isclose(binary["precision"], tp / max(tp + fp, 1))
    assert sum(map(sum, out["confusion"])) == len(y) and out["n"] == len(y) and out["loss"] > 0


def test_macro_f1_leaves_out_classes_with_no_rows():
    matrix = np.array([[8, 2, 0], [1, 9, 0], [0, 0, 0]])
    assert np.isclose(federation.macro_f1(matrix), f1_score([0] * 10 + [1] * 10, [0] * 8 + [1] * 2 + [0] + [1] * 9, average="macro"))


def test_kl_divergence_values():
    p = np.array([0.5, 0.5, 0.0])
    assert federation.kl_divergence(p, p) < 1e-9          # q is floored, so not exactly 0
    assert np.isclose(federation.kl_divergence(p, np.array([0.25, 0.25, 0.5])), np.log(2))
    assert federation.kl_divergence(p, np.array([1.0, 0.0, 0.0])) > 10      # floored, not infinite
    assert np.isfinite(federation.kl_divergence(np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0])))


def test_signals_are_python_floats_in_range():
    fed = synthetic_federation()
    net = models.build("mlp", fed.n_features, fed.n_classes, 0)
    start = models.get_params(net)
    u = federation.local_train(net, start, federation.Shard.of(fed.nodes[0], fed.n_classes, "cpu"), 0,
                               fed.class_counts(0), "none", Hyper(rounds=1, batch=64), 1e-3, 1)
    assert set(u.signals) == {"val_acc", "val_f1", "kl"}
    assert all(type(v) is float for v in u.signals.values())
    assert 0 <= u.signals["val_acc"] <= 1 and 0 <= u.signals["val_f1"] <= 1 and u.signals["kl"] >= 0
    assert u.n_samples == len(fed.nodes[0].y_train) and u.class_counts == fed.class_counts(0).tolist()
    assert u.params.dtype == np.float32 and u.seconds > 0
    json.dumps({"node": "x", **u.signals})


def test_kl_signal_is_zero_when_the_global_model_predicts_the_label_mix():
    fed = synthetic_federation()
    shard = federation.Shard.of(fed.nodes[1], fed.n_classes, "cpu")
    net = models.build("mlp", fed.n_features, fed.n_classes, 0)
    params = models.get_params(net)
    # a model whose output ignores the input and puts the node's label mix in its softmax
    flat = np.zeros_like(params)
    mix = np.bincount(fed.nodes[1].y_val, minlength=fed.n_classes) / len(fed.nodes[1].y_val)
    flat[-fed.n_classes:] = np.log(np.maximum(mix, 1e-30))               # output bias
    signals = federation.node_signals(net, flat, params, shard, fed.n_classes)
    assert signals["kl"] < 1e-6
    uniform = federation.node_signals(net, np.zeros_like(params), params, shard, fed.n_classes)
    assert uniform["kl"] > 0.05


def test_local_train_is_deterministic_for_a_seed():
    fed = synthetic_federation()
    shard = federation.Shard.of(fed.nodes[0], fed.n_classes, "cpu")
    for mode in federation.IMBALANCE:
        runs = []
        for _ in range(2):
            net = models.build("cnn", fed.n_features, fed.n_classes, 0)       # has dropout
            runs.append(federation.local_train(net, models.get_params(net), shard, 0, fed.class_counts(0), mode,
                                               Hyper(rounds=1, batch=64), 1e-3, 77))
        assert runs[0].params.tobytes() == runs[1].params.tobytes(), mode
        assert runs[0].signals == runs[1].signals, mode
    other = federation.local_train(net, models.get_params(net), shard, 0, fed.class_counts(0), "none",
                                   Hyper(rounds=1, batch=64), 1e-3, 78)
    assert other.params.tobytes() != runs[0].params.tobytes()


def test_local_training_moves_the_model_and_learns():
    fed = synthetic_federation()
    shard = federation.Shard.of(fed.nodes[0], fed.n_classes, "cpu")
    net = models.build("mlp", fed.n_features, fed.n_classes, 0)
    start = models.get_params(net)
    before = federation.node_signals(net, start, start, shard, fed.n_classes)["val_f1"]
    u = federation.local_train(net, start, shard, 0, fed.class_counts(0), "none",
                               Hyper(rounds=1, epochs=5, batch=32), 3e-3, 1)
    assert not np.array_equal(u.params, start) and u.signals["val_f1"] > before


# ================================================================ the round loop

def test_train_runs_every_aggregation_and_imbalance_and_the_coordinators_agree():
    fed = synthetic_federation()
    hyper = Hyper(rounds=2, batch=64)
    for aggregation in weighting.AGGREGATIONS:
        for imbalance in federation.IMBALANCE:
            coordinators = [FakeCoordinator("fl", via_json=False), FakeCoordinator("sl", via_json=True)]
            records, params = federation.train(fed, "mlp", aggregation, imbalance, coordinators, hyper,
                                               seed=5, log=lambda line: None)
            assert [r["architecture"] for r in records] == ["fl", "sl"]
            fl, sl = records
            assert fl["final_hash"] == sl["final_hash"] == models.hash_params(params)
            assert [h["global_hash"] for h in fl["history"]] == [h["global_hash"] for h in sl["history"]]
            assert [h["info"] for h in fl["history"]] == [h["info"] for h in sl["history"]]
            for h in fl["history"]:
                assert h["info"]["method"] == aggregation
                assert 0 <= h["worst_node_f1"] <= 1 and 0 <= h["val_macro_f1"] <= 1
                assert h["worst_node_f1"] == min(h["val_by_node"])
                assert len(h["val_by_node"]) == 3 and len(h["train_seconds"]) == 3
                assert h["train_wall"] == max(h["train_seconds"])
                json.dumps(h)
            assert [h["round"] for h in fl["history"]] == [1, 2]
            if aggregation == "trust":          # round 2 read round 1's trust back as history
                assert fl["history"][1]["info"]["history"] == fl["history"][0]["info"]["trust"]
    # the record
    assert fl["dataset"] == "edge" and fl["partition"] == "dir0.5" and fl["model"] == "mlp"
    assert fl["aggregation"] == "geomedian" and fl["imbalance"] == "focal" and fl["seed"] == 5
    assert fl["classes"] == CLASSES and fl["n_features"] == 12 and fl["device"] == "cpu"
    assert [n["train"] for n in fl["nodes"]] == [len(n.y_train) for n in fed.nodes]
    assert fl["nodes"][2]["class_counts"] == fed.class_counts(2).tolist()
    assert fl["n_parameters"] == params.size and fl["model_bytes"] == 4 * params.size
    assert fl["bytes_exchanged"] > 0 and set(fl["seconds"]) >= {"train", "coordination", "wall"}
    assert fl["coordinator"] == {"tag": "edge/dir0.5/mlp/focal/geomedian", "nodes": 3, "merges": 2}
    assert {"macro_f1", "accuracy", "balanced_accuracy", "weighted_f1", "per_class", "binary", "confusion",
            "loss"} <= set(fl["test"])
    assert set(fl["test"]["per_class"]) == set(CLASSES)
    assert set(fl["test"]["binary"]) == {"detection_rate", "fpr", "precision", "f1"}
    json.dumps(records)


def test_train_learns_and_is_deterministic():
    fed = synthetic_federation()
    hyper = Hyper(rounds=6, epochs=2, batch=32)
    runs = [federation.train(fed, "mlp", "fedavg", "none", [FakeCoordinator("fl", False)], hyper, seed=9,
                             log=lambda line: None) for _ in range(2)]
    assert runs[0][1].tobytes() == runs[1][1].tobytes()
    history = runs[0][0][0]["history"]
    assert history[-1]["val_macro_f1"] > history[0]["val_macro_f1"] and runs[0][0][0]["test"]["macro_f1"] > 0.5


def test_train_runs_every_model():
    fed = synthetic_federation()
    for name in models.ARCHITECTURES:
        records, params = federation.train(fed, name, "trust", "oversample", [FakeCoordinator("fl", False)],
                                           Hyper(rounds=1, batch=128), seed=2, log=lambda line: None)
        assert records[0]["model"] == name and params.size == records[0]["n_parameters"]


def test_train_stops_when_coordinators_disagree():
    class Cheat(FakeCoordinator):
        def merge(self, round_num, updates, combine):
            merged, info, trace = super().merge(round_num, updates, combine)
            return merged + np.float32(1e-6), info, trace

    class Liar(FakeCoordinator):
        def merge(self, round_num, updates, combine):
            merged, info, trace = super().merge(round_num, updates, combine)
            return merged, {**info, "weights": list(reversed(info["weights"]))}, trace

    fed = synthetic_federation()
    for bad in (Cheat("sl", True), Liar("sl", True)):
        try:
            federation.train(fed, "mlp", "perf", "none", [FakeCoordinator("fl", False), bad],
                             Hyper(rounds=1, batch=64), log=lambda line: None)
        except RuntimeError as exc:
            assert "sl" in str(exc)
        else:
            raise AssertionError("a coordinator that disagreed was not caught")


def test_train_rejects_unknown_names():
    fed = synthetic_federation()
    for aggregation, imbalance in (("nope", "none"), ("fedavg", "nope")):
        try:
            federation.train(fed, "mlp", aggregation, imbalance, [], Hyper(rounds=1), log=lambda line: None)
        except ValueError:
            pass
        else:
            raise AssertionError((aggregation, imbalance))


# ================================================================ the GPU

def test_cuda_step_matches_the_plain_step():
    if not (torch.cuda.is_available() and torch.cuda.device_count() > 0):   # an empty CUDA_VISIBLE_DEVICES says True, 0
        print("  (no CUDA: skipped)", end=" ")
        return
    fed = synthetic_federation()
    cpu_shard = federation.Shard.of(fed.nodes[0], fed.n_classes, "cpu")
    gpu_shard = federation.Shard.of(fed.nodes[0], fed.n_classes, "cuda")
    hyper = Hyper(rounds=1, epochs=2, batch=64)
    counts = fed.class_counts(0)
    # the models without dropout match the eager path to float rounding; the ones with dropout draw
    # their masks from a different stream inside a graph, so there only the shape of the result is checked
    for mode in federation.IMBALANCE:
        cpu_net = models.build("mlp", fed.n_features, fed.n_classes, 0)
        start = models.get_params(cpu_net)
        want = federation.local_train(cpu_net, start, cpu_shard, 0, counts, mode, hyper, 1e-3, 11)
        gpu_net = models.build("mlp", fed.n_features, fed.n_classes, 0).to("cuda")
        got = federation.local_train(gpu_net, start, gpu_shard, 0, counts, mode, hyper, 1e-3, 11)
        assert np.allclose(got.params, want.params, atol=2e-3), (mode, float(np.abs(got.params - want.params).max()))
        again = federation.local_train(gpu_net, start, gpu_shard, 0, counts, mode, hyper, 1e-3, 11)
        assert again.params.tobytes() == got.params.tobytes(), mode            # replays are repeatable
        assert gpu_net._cuda_steps                                              # the graph was used
    # a full batch through the graph against the same step run eagerly on the GPU, strictly
    net = models.build("mlp", fed.n_features, fed.n_classes, 0).to("cuda")
    twin = models.build("mlp", fed.n_features, fed.n_classes, 0).to("cuda")
    x = torch.randn(hyper.batch, fed.n_features, device="cuda")
    y = torch.randint(0, fed.n_classes, (hyper.batch,), device="cuda")
    weight = federation.class_weights(np.array([50, 40, 30, 20, 10]), "weighted")
    step = federation.CudaStep.of(net, fed.n_features, fed.n_classes, hyper, 1e-3, 2.0)
    step.reset()
    step.set_weight(weight)
    optimizer = torch.optim.Adam(twin.parameters(), lr=1e-3, weight_decay=hyper.weight_decay)
    for _ in range(3):
        step(x, y)
        optimizer.zero_grad()
        federation.batch_loss(twin(x), y, torch.from_numpy(weight).cuda(), 2.0).backward()
        optimizer.step()
    assert np.allclose(models.get_params(net), models.get_params(twin), atol=1e-6)
    # every model runs forward and backward on the GPU under deterministic algorithms
    torch.use_deterministic_algorithms(True)
    for name in models.ARCHITECTURES:
        for n_features, n_classes in SHAPES:
            net = models.build(name, n_features, n_classes, 0).to("cuda")
            net.train()
            xb = torch.randn(32, n_features, device="cuda")
            torch.nn.functional.cross_entropy(net(xb), torch.randint(0, n_classes, (32,), device="cuda")).backward()
    for name in models.ARCHITECTURES:                  # and through the graph, end to end
        records, _ = federation.train(fed, name, "kl", "weighted", [FakeCoordinator("fl", False)],
                                      Hyper(rounds=2, batch=64), seed=2, device="cuda", log=lambda line: None)
        assert records[0]["device"] == "cuda" and records[0]["test"]["macro_f1"] > 0


if __name__ == "__main__":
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
