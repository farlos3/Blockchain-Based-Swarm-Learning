"""Local training at each node and the round loop that hands every round's updates to one or
more coordinators (FL server, SL swarm on Fabric).

CONTRACT (fixed; architectures.py and run.py are written against it).

The loop is the one centric/federation.py runs: every node trains from the global model, then
the merge is done by whoever coordinates. Swarm learning changes only who merges and how the
merge is agreed on, so a round trains once and hands the same updates to each coordinator,
each of which must return the same global model bit for bit. What this adds to centric:

* imbalance handling inside each node (`IMBALANCE`), because under a Dirichlet partition a node
  sees a few classes in very different amounts and only its own class counts are known to it;
* the signals the weighting mechanisms need (`val_acc`, `val_f1`, `kl`), computed after every
  node's local training whichever aggregation is in use, so the update metadata has the same
  shape for every run;
* a many-class evaluation: macro-F1 is the headline, with accuracy, balanced accuracy, weighted
  F1, per-class precision/recall/F1 and the attack-vs-benign rates next to it.
"""

from __future__ import annotations

import os

# cuBLAS reads this when it starts, so before torch is imported anywhere
os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")

import functools
import gc
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Protocol

import numpy as np
import torch
from torch import nn

import models
import weighting
from data import Federation, Node

IMBALANCE = ("none", "oversample", "weighted", "focal")

PROBS_FLOOR = 1e-12       # predicted class probabilities are floored here before a KL divergence
# rows scored at once: 16,384 made the BiLSTM's pass peak at 7.2 GB, more than the 6 GB card, and
# Windows spilled the rest into system RAM (~40x slower); 2,048 peaks at ~1 GB for every model
EVAL_CHUNK = 2048


@dataclass(frozen=True)
class Hyper:
    rounds: int = 30
    epochs: int = 1             # local epochs per round
    batch: int = 256
    weight_decay: float = 1e-4
    focal_gamma: float = 2.0


@dataclass
class Update:
    node: int                   # index into Federation.nodes
    params: np.ndarray          # flat float32, after local training
    n_samples: int              # training rows the node trained on
    class_counts: list[int]     # training rows per class, length Federation.n_classes
    signals: dict[str, float] = field(default_factory=dict)   # what weighting needs from the node
    seconds: float = 0.0        # local training wall time


# metas, params, history -> merged params, info (see weighting.combine)
Combine = Callable[[list[dict], list[np.ndarray], "dict | None"], "tuple[np.ndarray, dict]"]


class Coordinator(Protocol):
    name: str                   # "fl" or "sl"

    def open(self, tag: str, n_nodes: int) -> dict:
        """Start a run; returns what the record should say about the coordinator."""

    def merge(self, round_num: int, updates: list[Update], combine: Combine) -> tuple[np.ndarray, dict, dict]:
        """Build each node's meta, call combine, return (merged, info, trace)."""

    def publish(self, round_num: int, merged: np.ndarray, score: float, info: dict) -> dict:
        """Close the round with the merged model and the weighting info; returns a trace."""

    def close(self) -> dict:
        """End the run; returns totals for the record."""


# ================================================================ a node's data on the device

class ClassIndex:
    """A node's rows grouped by class, to draw class-balanced batches without ever looking at
    another node's data."""

    def __init__(self, y: np.ndarray, n_classes: int) -> None:
        counts = np.bincount(y, minlength=n_classes)
        self.order = torch.from_numpy(np.argsort(y, kind="stable"))
        self.counts = torch.from_numpy(counts)
        self.starts = torch.from_numpy(np.cumsum(counts) - counts)
        self.present = torch.from_numpy(np.flatnonzero(counts))

    def draw(self, n: int, generator: torch.Generator) -> torch.Tensor:
        """n row indices: a class chosen uniformly among the classes the node has, then a row
        of that class uniformly. Every class is seen about equally often however rare it is."""
        cls = self.present[torch.randint(len(self.present), (n,), generator=generator)]
        within = (torch.rand(n, generator=generator, dtype=torch.float64) * self.counts[cls]).long()
        within = torch.minimum(within, self.counts[cls] - 1)       # rand < 1, but rounding
        return self.order[self.starts[cls] + within]


@dataclass
class Shard:
    """One node's splits as tensors on the training device, made once per run."""
    X_train: torch.Tensor
    y_train: torch.Tensor
    X_val: torch.Tensor
    y_val: torch.Tensor
    y_val_np: np.ndarray
    index: ClassIndex

    @classmethod
    def of(cls, node: Node, n_classes: int, device: str) -> "Shard":
        return cls(torch.from_numpy(node.X_train).to(device), torch.from_numpy(node.y_train).to(device),
                   torch.from_numpy(node.X_val).to(device), torch.from_numpy(node.y_val).to(device),
                   node.y_val, ClassIndex(node.y_train, n_classes))


# ================================================================ the loss

def class_weights(counts: np.ndarray, imbalance: str) -> np.ndarray:
    """Per-class loss weights. `weighted` is the node's own inverse class frequency, scaled so
    the classes it has average 1, and 0 for classes it has none of; every other mode is 1."""
    if imbalance != "weighted":
        return np.ones(len(counts), dtype=np.float32)
    inverse = np.zeros(len(counts))
    present = counts > 0
    if not present.any():                  # a node with no rows: nothing to weigh
        return np.ones(len(counts), dtype=np.float32)
    inverse[present] = 1.0 / counts[present]
    inverse *= present.sum() / inverse.sum()
    return inverse.astype(np.float32)


def batch_loss(logits: torch.Tensor, y: torch.Tensor, weight: torch.Tensor, gamma: float) -> torch.Tensor:
    """Weighted focal cross-entropy: sum_i w[y_i] (1 - p_i)^gamma CE_i / sum_i w[y_i], where p_i
    is the probability given to the true class. gamma = 0 is cross-entropy, and with weights
    that is exactly torch's CE with `weight=` (its mean divides by the weights of the batch's
    labels, as this does). It is written with per-sample CE, not gather, because gather's
    backward is not deterministic on CUDA."""
    ce = nn.functional.cross_entropy(logits, y, reduction="none")
    if gamma:
        ce = ce * (1.0 - torch.exp(-ce)).clamp(min=0.0) ** gamma
    w = weight[y]
    return (w * ce).sum() / w.sum()


_LIVE_STEPS: list["CudaStep"] = []       # every step captured since the last release_gpu()
_CAPTURE: dict = {}                      # the streams every capture of this process shares


def _capture_streams() -> tuple[torch.cuda.Stream, torch.cuda.Stream]:
    """One warm-up stream and one capture stream for the whole process.

    Every capture used to make its own, and each new stream got its own cuBLAS workspace
    (CUBLAS_WORKSPACE_CONFIG=:4096:8 is 32 MB) that PyTorch never frees: ~66 MB per run, for good.
    A lane of ~70 passes grew from 0.5 GB to 2.2 GB and ran the 6 GB card out of memory; Windows
    then paged the card's memory and the GPU hung. Made once, they are reused by every capture."""
    if not _CAPTURE:
        _CAPTURE.update(side=torch.cuda.Stream(), capture=torch.cuda.Stream())
    return _CAPTURE["side"], _CAPTURE["capture"]


def release_gpu() -> None:
    """Free the captured steps of finished runs (their graphs, so the shared pool can be reused)
    and the allocator's unused cache."""
    while _LIVE_STEPS:
        _LIVE_STEPS.pop().release()
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


class CudaStep:
    """One optimizer step of local training on a GPU, its full batches replayed from a CUDA graph.

    These models are tiny: a batch costs the GPU microseconds, while launching its few hundred
    kernels one by one from Python costs milliseconds. A captured graph launches them all at
    once. A graph is bound to fixed memory, so the network, its Adam state, the batch and the
    per-class loss weights stay at fixed addresses, and a node's round resets or refills them in
    place: `reset()` for Adam, `set_weight()` for the loss weights. Focal's gamma is fixed in
    the captured step, so it is part of what a step is keyed on. Oversampling needs nothing
    here: it only changes which rows the host puts into the batch. The last, short batch of an
    epoch runs eagerly through the same optimizer.
    """

    def __init__(self, net: nn.Module, n_features: int, n_classes: int, hyper: Hyper, lr: float,
                 gamma: float) -> None:
        self.net, self.gamma = net, gamma
        self.x = torch.zeros(hyper.batch, n_features, device="cuda")
        self.y = torch.zeros(hyper.batch, dtype=torch.long, device="cuda")
        self.w = torch.ones(n_classes, device="cuda")
        self.optimizer = torch.optim.Adam(net.parameters(), lr=lr, betas=(0.9, 0.999),
                                          weight_decay=hyper.weight_decay, capturable=True)
        # capture needs a few eager steps first, on a side stream; they move the weights,
        # so the weights are put back afterwards and reset() clears the optimizer
        saved = [p.detach().clone() for p in net.parameters()]
        side, capture = _capture_streams()
        side.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(side):
            for _ in range(3):
                self.optimizer.zero_grad(set_to_none=True)
                batch_loss(net(self.x), self.y, self.w, gamma).backward()
                self.optimizer.step()
        torch.cuda.current_stream().wait_stream(side)
        self.graph = torch.cuda.CUDAGraph()
        self.optimizer.zero_grad(set_to_none=True)
        with torch.cuda.graph(self.graph, stream=capture):
            batch_loss(net(self.x), self.y, self.w, gamma).backward()
            self.optimizer.step()
        with torch.no_grad():
            for p, s in zip(net.parameters(), saved):
                p.copy_(s)
        _LIVE_STEPS.append(self)

    def release(self) -> None:
        """Free the graph's memory pool now; the step cannot be called afterwards."""
        self.graph.reset()
        self.optimizer.zero_grad(set_to_none=True)
        self.net.__dict__.pop("_cuda_steps", None)

    @classmethod
    def of(cls, net: nn.Module, n_features: int, n_classes: int, hyper: Hyper, lr: float,
           gamma: float) -> "CudaStep":
        """The step for this network and setting, captured on first use and kept on the net."""
        cache = net.__dict__.setdefault("_cuda_steps", {})
        key = (n_features, n_classes, hyper.batch, hyper.weight_decay, lr, gamma)
        if key not in cache:
            cache[key] = cls(net, n_features, n_classes, hyper, lr, gamma)
        return cache[key]

    def reset(self) -> None:
        """A fresh Adam."""
        with torch.no_grad():
            for state in self.optimizer.state.values():
                for value in state.values():
                    value.zero_()

    def set_weight(self, weight: np.ndarray) -> None:
        self.w.copy_(torch.from_numpy(weight))

    def __call__(self, x: torch.Tensor, y: torch.Tensor) -> None:
        if len(y) == len(self.y):
            self.x.copy_(x)
            self.y.copy_(y)
            self.graph.replay()
        else:
            self.optimizer.zero_grad(set_to_none=False)
            batch_loss(self.net(x), y, self.w, self.gamma).backward()
            self.optimizer.step()


def round_seed(seed: int, round_num: int, node: int) -> int:
    return int(np.random.SeedSequence([seed, round_num, node]).generate_state(1)[0])


def local_train(net: nn.Module, start: np.ndarray, shard: Shard, index: int, counts: np.ndarray,
                imbalance: str, hyper: Hyper, lr: float, seed: int) -> Update:
    """`hyper.epochs` epochs of Adam on the node's training split, starting from `start`, then
    the signals the weighting mechanisms read.

    A fresh optimizer every round: a node keeps no state between rounds beyond its data. An
    epoch is len(train) rows whichever imbalance mode: `oversample` draws them class-balanced
    (with replacement), the others shuffle the node's rows once.
    """
    started = time.perf_counter()
    if imbalance not in IMBALANCE:
        raise ValueError(f"unknown imbalance mode {imbalance!r}; one of {IMBALANCE}")
    models.set_params(net, start)
    net.train()
    device = next(net.parameters()).device
    torch.manual_seed(seed)                              # dropout masks, on every device
    order_rng = torch.Generator().manual_seed(seed)      # batch order and oversampling, on the CPU
    X, y = shard.X_train, shard.y_train
    n, n_classes = len(y), len(counts)
    weight = class_weights(counts, imbalance)
    gamma = hyper.focal_gamma if imbalance == "focal" else 0.0
    if device.type == "cuda":
        step = CudaStep.of(net, X.shape[1], n_classes, hyper, lr, gamma)
        step.reset()
        step.set_weight(weight)
    else:
        optimizer = torch.optim.Adam(net.parameters(), lr=lr, betas=(0.9, 0.999),
                                     weight_decay=hyper.weight_decay)
        w = torch.from_numpy(weight)

        def step(xb: torch.Tensor, yb: torch.Tensor) -> None:
            optimizer.zero_grad()
            batch_loss(net(xb), yb, w, gamma).backward()
            optimizer.step()

    for _ in range(hyper.epochs if n else 0):
        if imbalance == "oversample":
            order = shard.index.draw(n, order_rng)
        else:
            order = torch.randperm(n, generator=order_rng)
        order = order.to(device)
        for begin in range(0, n, hyper.batch):
            batch = order[begin:begin + hyper.batch]
            step(X[batch], y[batch])
    params = models.get_params(net)
    signals = node_signals(net, start, params, shard, n_classes)
    return Update(index, params, n, [int(c) for c in counts], signals, time.perf_counter() - started)


# ================================================================ signals and evaluation

def _forward(net: nn.Module, X: torch.Tensor) -> torch.Tensor:
    net.eval()
    with torch.no_grad():
        return torch.cat([net(X[i:i + EVAL_CHUNK]) for i in range(0, len(X), EVAL_CHUNK)]).float()


def confusion(y: np.ndarray, pred: np.ndarray, n_classes: int) -> np.ndarray:
    """Rows are the true class, columns the predicted one."""
    return np.bincount(y * n_classes + pred, minlength=n_classes * n_classes).reshape(n_classes, n_classes)


def class_scores(matrix: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Precision, recall, F1 and support per class (0 where undefined)."""
    tp = np.diag(matrix).astype(np.float64)
    support, predicted = matrix.sum(axis=1), matrix.sum(axis=0)
    precision = np.divide(tp, predicted, out=np.zeros(len(tp)), where=predicted > 0)
    recall = np.divide(tp, support, out=np.zeros(len(tp)), where=support > 0)
    both = precision + recall
    f1 = np.divide(2 * precision * recall, both, out=np.zeros(len(tp)), where=both > 0)
    return precision, recall, f1, support


def macro_f1(matrix: np.ndarray) -> float:
    """Mean F1 over the classes that occur in the labels: a class a node or a split does not
    hold is not scored as a zero."""
    _, _, f1, support = class_scores(matrix)
    return float(f1[support > 0].mean()) if (support > 0).any() else 0.0


def kl_divergence(p: np.ndarray, q: np.ndarray) -> float:
    """D_KL(p || q) in nats; q is floored and renormalised so it is positive wherever p is."""
    q = np.maximum(q, PROBS_FLOOR)
    q = q / q.sum()
    mask = p > 0
    return float(max((p[mask] * np.log(p[mask] / q[mask])).sum(), 0.0))


def node_signals(net: nn.Module, start: np.ndarray, params: np.ndarray, shard: Shard,
                 n_classes: int) -> dict[str, float]:
    """What the weighting mechanisms read from a node, computed on its validation split:
    val_acc and val_f1 of its freshly trained model (Kamran's P_i; IoT-FKGDL-SL's performance),
    and kl = D_KL(P_i || P_t) of BFLIDS Eq. 2: P_i the node's label distribution, P_t the mean
    class distribution the round's global model (`start`) predicts on those rows."""
    y = shard.y_val_np
    if len(y) == 0:
        return {"val_acc": 0.0, "val_f1": 0.0, "kl": 0.0}
    models.set_params(net, params)
    pred = _forward(net, shard.X_val).argmax(dim=1).cpu().numpy()
    matrix = confusion(y, pred, n_classes)
    models.set_params(net, start)
    global_probs = torch.softmax(_forward(net, shard.X_val), dim=1).mean(dim=0).cpu().numpy().astype(np.float64)
    label_dist = np.bincount(y, minlength=n_classes) / len(y)
    return {"val_acc": float(np.trace(matrix) / len(y)), "val_f1": macro_f1(matrix),
            "kl": kl_divergence(label_dist, global_probs)}


def evaluate(net: nn.Module, params: np.ndarray, X: np.ndarray, y: np.ndarray,
             classes: list[str], benign: int) -> dict:
    """The model `params` on (X, y): macro-F1 (the headline: every class counts the same however
    rare), accuracy, balanced accuracy (mean recall), weighted F1, per-class precision / recall /
    F1 / support, and the binary view with attack as the positive class (any non-benign class is
    a detection). Classes absent from y are left out of the macro figures, not scored as zeros."""
    models.set_params(net, params)
    device = next(net.parameters()).device
    logits = _forward(net, torch.from_numpy(X).to(device))
    truth = torch.from_numpy(y).to(device)
    loss = float(nn.functional.cross_entropy(logits, truth))
    matrix = confusion(y, logits.argmax(dim=1).cpu().numpy(), len(classes))
    precision, recall, f1, support = class_scores(matrix)
    held = support > 0
    tn = int(matrix[benign, benign])
    fp = int(matrix[benign].sum() - tn)                  # benign flagged as some attack
    fn = int(matrix[:, benign].sum() - tn)               # attacks called benign
    tp = int(matrix.sum() - matrix[benign].sum() - fn)   # attacks called any attack
    det = tp / (tp + fn) if tp + fn else 0.0
    prec = tp / (tp + fp) if tp + fp else 0.0
    return {
        "macro_f1": float(f1[held].mean()), "accuracy": float(np.trace(matrix) / matrix.sum()),
        "balanced_accuracy": float(recall[held].mean()),
        "weighted_f1": float((f1 * support).sum() / support.sum()),
        "per_class": {name: {"precision": float(precision[c]), "recall": float(recall[c]),
                             "f1": float(f1[c]), "support": int(support[c])}
                      for c, name in enumerate(classes)},
        "binary": {"detection_rate": det, "fpr": fp / (fp + tn) if fp + tn else 0.0,
                   "precision": prec, "f1": 2 * prec * det / (prec + det) if prec + det else 0.0},
        "confusion": matrix.tolist(), "loss": loss, "n": int(len(y)),
    }


# ================================================================ the round loop

def _combine(aggregation: str, start: np.ndarray, metas: list[dict], params: list[np.ndarray],
             history: dict | None) -> tuple[np.ndarray, dict]:
    return weighting.combine(aggregation, start, metas, params, history)


def _canonical(info: dict) -> str:
    return json.dumps(info, sort_keys=True)


def train(*args, **kwargs):
    """`_train`, and the GPU memory of its captured steps is given back when it ends, however it ends."""
    try:
        return _train(*args, **kwargs)
    finally:
        release_gpu()


def _train(fed: Federation, model_name: str, aggregation: str, imbalance: str,
           coordinators: list[Coordinator], hyper: Hyper = Hyper(), seed: int = 42,
           device: str = "cpu", log: Callable[[str], None] = print,
           privatize: "Callable[[int, np.ndarray, list[Update]], list[Update]] | None" = None
           ) -> tuple[list[dict], np.ndarray]:
    """Every round: each node trains from the global model, every coordinator merges the same
    updates, and all coordinators must agree bit for bit. Returns one record per coordinator
    and the final global parameters.

    A record's history has, per round, the merged model's macro-F1 on the pooled validation
    splits of all nodes and on the node where it is worst (`worst_node_f1`: what the swarm's
    least served node gets), each node's training seconds, the weighting `info`, and the
    coordinator's own `trace` (what merge() and publish() returned, publish's keys last).

    `privatize(round, start, updates) -> updates` (differential privacy on the updates, see
    swarm-dp/dp.py) runs once per round right after the nodes trained and before any coordinator
    sees the updates, so FL and SL merge the same noisy updates and the SL ledger hashes what the
    node actually committed. The signals (val_f1, val_acc, kl) were computed before the noise in
    local_train, so they are not privatized. If it has a `.describe()`, its JSON-safe dict is
    stored under `dp` in every record. None keeps the old behaviour.
    """
    if aggregation not in weighting.AGGREGATIONS:
        raise ValueError(f"unknown aggregation {aggregation!r}; one of {weighting.AGGREGATIONS}")
    if imbalance not in IMBALANCE:
        raise ValueError(f"unknown imbalance mode {imbalance!r}; one of {IMBALANCE}")
    torch.use_deterministic_algorithms(True)
    n_classes, n_nodes = fed.n_classes, len(fed.nodes)
    net = models.build(model_name, fed.n_features, n_classes, seed).to(device)
    params = models.get_params(net)
    lr = models.LEARNING_RATES[model_name]
    shards = [Shard.of(node, n_classes, device) for node in fed.nodes]
    counts = [fed.class_counts(k) for k in range(n_nodes)]
    tag = f"{fed.dataset}/{fed.partition}/{model_name}/{imbalance}/{aggregation}"
    opened = [c.open(tag, n_nodes) for c in coordinators]

    histories: list[list[dict]] = [[] for _ in coordinators]
    started = time.perf_counter()
    for r in range(1, hyper.rounds + 1):
        start = params
        updates = [local_train(net, start, shards[k], k, counts[k], imbalance, hyper, lr,
                               round_seed(seed, r, k)) for k in range(n_nodes)]
        if privatize is not None:
            updates = privatize(r, start, updates)
        combine = functools.partial(_combine, aggregation, start)

        merges, merge_seconds = [], []
        for c in coordinators:
            began = time.perf_counter()
            merges.append(c.merge(r, updates, combine))
            merge_seconds.append(time.perf_counter() - began)
        merged, info = merges[0][0], merges[0][1]
        if merged.dtype != np.float32 or merged.shape != start.shape:
            raise RuntimeError(f"{tag} round {r}: {coordinators[0].name} returned a "
                               f"{merged.dtype} {merged.shape} model, not float32 {start.shape}")
        for c, (other, other_info, _) in zip(coordinators, merges):
            if other.tobytes() != merged.tobytes():
                raise RuntimeError(f"{tag} round {r}: {c.name} produced a different global model "
                                   f"than {coordinators[0].name}")
            if _canonical(other_info) != _canonical(info):
                raise RuntimeError(f"{tag} round {r}: {c.name} reports different weighting info "
                                   f"than {coordinators[0].name}")

        # the merged model on every node's own validation split
        models.set_params(net, merged)
        pooled = np.zeros((n_classes, n_classes), dtype=np.int64)
        by_node = []
        for shard in shards:
            y = shard.y_val_np
            pred = _forward(net, shard.X_val).argmax(dim=1).cpu().numpy() if len(y) else y
            matrix = confusion(y, pred, n_classes)
            pooled += matrix
            by_node.append(macro_f1(matrix))
        score, worst = macro_f1(pooled), min(by_node)
        params = merged

        train_seconds = [u.seconds for u in updates]
        for c, (_, _, trace), spent, history in zip(coordinators, merges, merge_seconds, histories):
            trace = dict(trace)
            began = time.perf_counter()
            trace.update(c.publish(r, merged, score, info))
            spent += time.perf_counter() - began
            history.append({
                "round": r, "val_macro_f1": score, "worst_node_f1": worst, "val_by_node": by_node,
                "train_seconds": train_seconds, "train_wall": max(train_seconds),
                "global_hash": models.hash_params(params), "info": info,
                "coordination_seconds": spent, "trace": trace,
            })
        log(f"{tag:46s} r{r:3d}  val F1 {score:.4f}  worst node {worst:.4f}  "
            f"train {max(train_seconds):6.2f}s  " + "  ".join(
                f"{c.name} {h[-1]['coordination_seconds']:5.2f}s" for c, h in zip(coordinators, histories)))

    wall = time.perf_counter() - started
    test = evaluate(net, params, fed.X_test, fed.y_test, fed.classes, fed.benign)
    # the test rows whose feature vector no node ever trained on: packet-level data repeats
    # vectors (93% of Edge-IIoTset's test rows), so the full score partly measures recall of
    # vectors already seen; this one measures generalisation alone
    seen = getattr(fed, "test_seen", None)
    unseen = None if seen is None or seen.all() else evaluate(
        net, params, fed.X_test[~seen], fed.y_test[~seen], fed.classes, fed.benign)
    closed = [c.close() for c in coordinators]
    records = []
    for c, history, opening, closing in zip(coordinators, histories, opened, closed):
        records.append({
            "architecture": c.name, "dataset": fed.dataset, "partition": fed.partition,
            "model": model_name, "aggregation": aggregation, "imbalance": imbalance,
            "seed": seed, "data_seed": fed.seed, "device": device, "rounds": hyper.rounds,
            "hyper": asdict(hyper), "learning_rate": lr,
            "classes": list(fed.classes), "n_features": fed.n_features, "benign": fed.benign,
            "nodes": [{"name": node.name, "train": len(node.y_train), "val": len(node.y_val),
                       "class_counts": [int(v) for v in counts[k]]}
                      for k, node in enumerate(fed.nodes)],
            "n_parameters": int(params.size), "model_bytes": models.size_bytes(params),
            "history": history, "test": test, "test_unseen": unseen,
            "final_hash": models.hash_params(params),
            "bytes_exchanged": sum(h["trace"].get("upload_bytes", 0) + h["trace"].get("download_bytes", 0)
                                   for h in history),
            # what this architecture alone takes: the shared training (the nodes train in
            # parallel in a real swarm, so a round costs its slowest node) plus its own merging
            # and agreement; `wall` is the joint run here, every coordinator included
            "seconds": {"train": sum(h["train_wall"] for h in history),
                        "train_sum": sum(sum(h["train_seconds"]) for h in history),
                        "coordination": sum(h["coordination_seconds"] for h in history),
                        "wall": wall},
            "trained_with": [o.name for o in coordinators],
            "coordinator": {**opening, **closing},
            **({"dp": privatize.describe()} if hasattr(privatize, "describe") else {}),
        })
    return records, params
