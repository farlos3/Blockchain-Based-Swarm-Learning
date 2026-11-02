"""How the round's leader (SL) or the server (FL) weighs the nodes' models: FedAvg, and the
weighting mechanisms compared with it.

CONTRACT (fixed; architectures.py calls `combine` from both coordinators):
`combine` is a pure function of its arguments. FL passes the nodes' metadata from memory, SL
reads the same values back from the ledger, so both produce the same bits. `metas[k]` is
{"node": "Org{k+1}MSP", "n_samples": int, "class_counts": list[int], **Update.signals};
`history` is the `info` this function returned for the previous merged round of the run (None
on the first). The returned `info` must be JSON-safe (floats, ints, lists, str): SL stores it
on the ledger, and the next round reads it back as `history`.

What each mechanism takes from the paper, and where the paper leaves a choice (every such choice
is a constant below, so it can be changed in one place):

fedavg       w_k = n_k / sum n. The baseline (McMahan et al.; BFLIDS Eq. 1).
perf         IoT-FKGDL-SL (Tang et al., IoT-J 2024) Eq. 25: phi_global = sum_s alpha_s phi_s with
             alpha_s in [0, 1], "based on the amount of node data or model performance". No
             formula is given, so: alpha_s proportional to the macro-F1 of the node's local model
             on its own validation split (signal `val_f1`), normalised to sum to 1. The data
             amount n_k does not multiply it (the paper offers it as the alternative).
kl           BFLIDS (Sensors 2024, 24, 4591) Eq. 3 to 5: alpha_i = 1 / (1 + lambda D_KL(P_i||P_t)),
             omega_avg = sum alpha_i omega_i / sum alpha_i, omega^{t+1} = omega^t + eta (...).
             The paper does not give lambda (LAMBDA_KL = 1) and Eq. 5 as printed adds the whole
             average to the old model, which cannot be meant; it is read as a server step
             omega^{t+1} = omega^t + eta (omega_avg - omega^t) with eta = SERVER_STEP = 1, which
             is Eq. 4. P_i is "the client's data distribution" (Algorithm 1, step 7) and P_t "the
             global model distribution": here the node's validation label distribution and the
             mean predicted class distribution of the round's global model on those same rows
             (the node computes it, signal `kl`, from the round's start parameters). n_k does
             not multiply alpha_i ("data quality over sheer volume"). The paper's adaptive local
             learning rate (Eq. 6) is a local-training rule, not an aggregation weight, and is
             not implemented.
trust        Kamran et al. (Sci. Rep. 16:26072, 2026): T_i^t = alpha P_i + beta C_i + gamma H_i and
             w^{t+1} = sum_i T_i^t / sum_j T_j^t * w_i^t (both equations are images in the PDF).
             P_i = performance contribution: the node's local validation accuracy (Table 5's
             "accuracy contribution", signal `val_acc`). C_i = update consistency, "similarity
             between local updates and global learning behaviour": cosine between the node's
             update (omega_i - start) and the mean update of the round, floored at 0 so an update
             pointing against the swarm earns no consistency. H_i = historical trust: the node's
             T of the previous merged round, read back from `history`; in the first round there
             is none, so H = TRUST_NEUTRAL = 0.5, the middle of [0, 1]. The paper gives no
             alpha, beta, gamma: TRUST_COEFFICIENTS = (0.4, 0.4, 0.2), summing to 1 so T stays in
             [0, 1]. Table 5's fourth parameter, participation frequency, is constant here (every
             node submits every round) and so left out. n_k does not multiply T_i.
coordmedian  coordinate-wise median of the nodes' vectors (HPE Swarm Learning, EAI Table 2),
geomedian    and their geometric median by Weiszfeld's algorithm. Unweighted, as the EAI swarm
             ran them, and like EAI's code these are ports: swarm.weighted_median/weiszfeld.

All arithmetic is float64, in node order, with reductions numpy performs in a fixed order (no
BLAS), so the same inputs give the same bits wherever the merge runs. `info` holds only Python
floats, ints, strs and lists of them, so a JSON round trip changes nothing.
"""

from __future__ import annotations

import numpy as np

AGGREGATIONS = ("fedavg", "perf", "kl", "trust", "coordmedian", "geomedian")

LAMBDA_KL = 1.0                       # BFLIDS Eq. 3's sensitivity; not given in the paper
SERVER_STEP = 1.0                     # BFLIDS Eq. 5's eta; 1 makes the merge Eq. 4's average
TRUST_COEFFICIENTS = (0.4, 0.4, 0.2)  # alpha, beta, gamma of Kamran's T_i; not given in the paper
TRUST_NEUTRAL = 0.5                   # H_i in a run's first round, when there is no history


def combine(method: str, start: np.ndarray, metas: list[dict], params: list[np.ndarray],
            history: dict | None) -> tuple[np.ndarray, dict]:
    """Merge the nodes' flat float32 parameter vectors `params` (node order, as `metas`) into
    one float32 vector. `start` is the global model the round began from. Returns the merged
    vector and `info`, which holds at least "weights": the normalised weight of each node
    (node order; empty for the medians)."""
    if method not in AGGREGATIONS:
        raise ValueError(f"unknown aggregation {method!r}; one of {AGGREGATIONS}")
    if not params or len(params) != len(metas):
        raise ValueError(f"{len(params)} parameter vectors for {len(metas)} metas")
    stack = np.stack([np.asarray(p, dtype=np.float64) for p in params])
    start64 = np.asarray(start, dtype=np.float64)

    if method == "coordmedian":
        merged, info = np.median(stack, axis=0), {"method": method, "weights": []}
    elif method == "geomedian":
        merged, info = weiszfeld(stack), {"method": method, "weights": []}
    else:
        raw, extra = _SCORES[method](start64, metas, stack, history)
        weights = _normalise(raw)
        merged = _average(stack, weights)
        if method == "kl" and SERVER_STEP != 1.0:
            merged = start64 + SERVER_STEP * (merged - start64)
        info = {"method": method, "weights": weights.tolist(), **extra}
    return merged.astype(np.float32), info


# ================================================================ the weights

def _fedavg(start: np.ndarray, metas: list[dict], stack: np.ndarray, history: dict | None):
    n = np.array([float(m["n_samples"]) for m in metas])
    return n, {"n_samples": [int(m["n_samples"]) for m in metas]}


def _perf(start: np.ndarray, metas: list[dict], stack: np.ndarray, history: dict | None):
    f1 = np.array([max(float(m["val_f1"]), 0.0) for m in metas])
    return f1, {"performance": f1.tolist()}


def _kl(start: np.ndarray, metas: list[dict], stack: np.ndarray, history: dict | None):
    kl = np.array([max(float(m["kl"]), 0.0) for m in metas])
    alpha = 1.0 / (1.0 + LAMBDA_KL * kl)                                       # Eq. 3
    return alpha, {"kl": kl.tolist(), "alpha": alpha.tolist()}


def _trust(start: np.ndarray, metas: list[dict], stack: np.ndarray, history: dict | None):
    performance = np.array([min(max(float(m["val_acc"]), 0.0), 1.0) for m in metas])
    consistency = _consistency(stack - start)
    previous = None if history is None else history.get("trust")
    if previous is not None and len(previous) == len(metas):
        past = np.array([float(t) for t in previous])
    else:
        past = np.full(len(metas), TRUST_NEUTRAL)
    a, b, g = TRUST_COEFFICIENTS
    trust = a * performance + b * consistency + g * past
    return trust, {"performance": performance.tolist(), "consistency": consistency.tolist(),
                   "history": past.tolist(), "trust": trust.tolist()}


def _consistency(delta: np.ndarray) -> np.ndarray:
    """Cosine of each node's update with the round's mean update, floored at 0. A node whose
    update (or the mean) is exactly zero has no direction to agree with: 0. The reductions are
    numpy sums, not BLAS products, so their order does not depend on the machine's threads."""
    mean = delta.mean(axis=0)
    norms = np.sqrt((delta * delta).sum(axis=1)) * np.sqrt((mean * mean).sum())
    dots = (delta * mean).sum(axis=1)
    cosine = np.divide(dots, norms, out=np.zeros(len(delta)), where=norms > 0)
    return np.clip(cosine, 0.0, 1.0)


_SCORES = {"fedavg": _fedavg, "perf": _perf, "kl": _kl, "trust": _trust}


def _normalise(raw: np.ndarray) -> np.ndarray:
    """Scores to weights summing to 1; if no node scores above zero, equal weights."""
    if not np.isfinite(raw).all() or (raw < 0).any():
        raise ValueError(f"weights must be finite and non-negative, got {raw}")
    total = raw.sum()
    return raw / total if total > 0 else np.full(len(raw), 1.0 / len(raw))


def _average(stack: np.ndarray, weights: np.ndarray) -> np.ndarray:
    return (weights[:, None] * stack).sum(axis=0)


# ================================================================ the medians (EAI swarm.py)

def weiszfeld(points: np.ndarray, weights: np.ndarray | None = None, tol: float = 1e-7,
              max_iter: int = 1000) -> np.ndarray:
    """The point minimising sum_k w_k * ||z - x_k||: start at the weighted mean, then move to
    the inverse-distance-weighted mean until the step is below tol (relative). Equal weights
    by default."""
    w = np.ones(len(points)) if weights is None else np.asarray(weights, dtype=np.float64)
    z = (w[:, None] * points).sum(axis=0) / w.sum()
    for _ in range(max_iter):
        distance = np.linalg.norm(points - z, axis=1)
        if (distance < 1e-12).any():           # z sits on a node's vector: that is the median
            return points[int(np.argmin(distance))]
        inverse = w / distance
        nxt = (inverse[:, None] * points).sum(axis=0) / inverse.sum()
        if np.linalg.norm(nxt - z) <= tol * max(np.linalg.norm(z), 1.0):
            return nxt
        z = nxt
    return z
