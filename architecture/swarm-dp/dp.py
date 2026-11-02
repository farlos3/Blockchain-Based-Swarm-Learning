"""Differential privacy for the swarm-IDS study: noise on a node's features and on its updates.

The user's definition: DP adds noise so that the data of a host cannot be tracked back, in two
places: the FEATURES a node trains on and the UPDATES it shares. SwarmSense-DNN (arXiv 2606.11803,
Eq. 22-23) does the first: F~ = F + N(0, sigma^2 I), sigma = Delta * sqrt(2 ln(1.25/delta)) / eps,
Delta = 1 by L2-clipping the feature vectors, delta = 1e-5, eps_i = eps / N per node.

Usage:
    import dp
    cfg = dp.DPConfig(feature_epsilon=1.0, update_epsilon=None, feature_clip="median")
    fed2 = dp.apply_feature_dp(fed, cfg, seed=42)           # nodes' X_train / X_val noised once
    hook = dp.UpdatePrivatizer(cfg, n_nodes=len(fed.nodes), seed=42)
    federation.train(fed2, ..., privatize=hook)             # update DP, before any coordinator
    dp.rdp_epsilon(noise_multiplier=1.0, rounds=30, delta=1e-5)   # honest total over R rounds

Pure numpy; no Fabric imports. epsilon None or inf means "no noise" (and no clipping).
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, replace
from typing import Union

import numpy as np

TAG_TRAIN, TAG_VAL, TAG_UPDATE = 1, 2, 3          # seed-sequence tags: one stream per purpose
Clip = Union[float, str]


def sigma(epsilon: float, delta: float = 1e-5, sensitivity: float = 1.0) -> float:
    """Classical Gaussian mechanism: sensitivity * sqrt(2 ln(1.25/delta)) / epsilon."""
    if epsilon is None or math.isinf(epsilon):
        return 0.0
    if epsilon <= 0:
        raise ValueError("epsilon must be positive")
    return sensitivity * math.sqrt(2.0 * math.log(1.25 / delta)) / epsilon


def _off(epsilon) -> bool:
    return epsilon is None or math.isinf(epsilon)


def noise_rng(seed: int, round_num: int, node: int, tag: int) -> np.random.Generator:
    """Deterministic noise stream, so reruns and FL/SL see the same noise."""
    return np.random.default_rng(np.random.SeedSequence([seed, round_num, node, tag]))


@dataclass(frozen=True)
class DPConfig:
    feature_epsilon: float | None = None
    update_epsilon: float | None = None
    delta: float = 1e-5
    feature_clip: Clip = 1.0              # float, or "median" (median row norm of the node's own rows)
    update_clip: float = 1.0
    split_budget: bool = False            # paper: eps_i = eps / N for each node

    @property
    def name(self) -> str:
        feat, upd = not _off(self.feature_epsilon), not _off(self.update_epsilon)
        if feat and upd:
            return f"both-f{self.feature_epsilon:g}-u{self.update_epsilon:g}"
        if feat:
            return f"feat-eps{self.feature_epsilon:g}"
        if upd:
            return f"upd-eps{self.update_epsilon:g}"
        return "none"

    def per_node(self, epsilon: float | None, n_nodes: int) -> float | None:
        if _off(epsilon):
            return epsilon
        return epsilon / n_nodes if self.split_budget else epsilon

    def describe(self, n_nodes: int | None = None) -> dict:
        """JSON-safe description for the record (inf is written as the string 'inf')."""
        def j(v):
            return "inf" if isinstance(v, float) and math.isinf(v) else v
        d = {"name": self.name, "feature_epsilon": j(self.feature_epsilon),
             "update_epsilon": j(self.update_epsilon), "delta": self.delta,
             "feature_clip": self.feature_clip, "update_clip": self.update_clip,
             "split_budget": self.split_budget}
        if n_nodes is not None:
            d["nodes"] = n_nodes
        return d


# ================================================================ feature DP

def row_norms(X: np.ndarray) -> np.ndarray:
    return np.linalg.norm(X.astype(np.float64), axis=1)


def resolve_clip(X: np.ndarray, clip: Clip) -> float:
    """A numeric clip, or the median row L2 norm of X (computed locally by the node)."""
    if isinstance(clip, str):
        if clip != "median":
            raise ValueError(f"clip must be a number or 'median', not {clip!r}")
        return float(np.median(row_norms(X))) if len(X) else 1.0
    return float(clip)


def clip_rows(X: np.ndarray, clip: float) -> np.ndarray:
    """Scale every row down so its L2 norm is at most `clip` (rows already inside are untouched)."""
    norms = row_norms(X)
    scale = np.minimum(1.0, clip / np.maximum(norms, 1e-12))
    return (X.astype(np.float64) * scale[:, None]).astype(np.float32)


def privatize_features(X: np.ndarray, clip: Clip, epsilon: float | None, delta: float,
                       rng: np.random.Generator, clip_value: float | None = None) -> np.ndarray:
    """Clip each row to L2 `clip` (the sensitivity), then add N(0, sigma^2) element-wise.
    `clip_value` lets a node reuse the clip it resolved on its training rows for X_val."""
    if _off(epsilon):
        return X
    c = clip_value if clip_value is not None else resolve_clip(X, clip)
    noise = rng.normal(0.0, sigma(epsilon, delta, c), X.shape)
    return (clip_rows(X, c) + noise).astype(np.float32)


def apply_feature_dp(fed, config: DPConfig, seed: int):
    """A copy of the Federation whose nodes' X_train and X_val are privatized once; the test split
    and the labels are untouched."""
    if _off(config.feature_epsilon):
        return fed
    out = copy.copy(fed)
    eps = config.per_node(config.feature_epsilon, len(fed.nodes))
    nodes = []
    for k, node in enumerate(fed.nodes):
        c = resolve_clip(node.X_train, config.feature_clip)
        Xt = privatize_features(node.X_train, c, eps, config.delta, noise_rng(seed, 0, k, TAG_TRAIN), c)
        Xv = privatize_features(node.X_val, c, eps, config.delta, noise_rng(seed, 0, k, TAG_VAL), c)
        nodes.append(replace(node, X_train=Xt, X_val=Xv))
    out.nodes = nodes
    return out


# ================================================================ update DP

def privatize_update(delta_vec: np.ndarray, clip: float, epsilon: float | None, delta: float,
                     rng: np.random.Generator, noise_multiplier: float | None = None) -> np.ndarray:
    """DP-FedAvg step: clip the update to L2 `clip`, add N(0, (sigma*clip)^2) to every coordinate.
    sigma comes from (epsilon, delta), or is `noise_multiplier` z directly."""
    if noise_multiplier is None and _off(epsilon):
        return delta_vec
    z = noise_multiplier if noise_multiplier is not None else sigma(epsilon, delta, 1.0)
    v = delta_vec.astype(np.float64)
    norm = float(np.linalg.norm(v))
    if norm > clip:
        v = v * (clip / norm)
    v = v + rng.normal(0.0, z * clip, v.shape)
    return v.astype(np.float32)


class UpdatePrivatizer:
    """The `privatize` hook of federation.train: every node commits start + noisy clipped delta."""

    def __init__(self, config: DPConfig, n_nodes: int, seed: int,
                 noise_multiplier: float | None = None) -> None:
        self.config, self.n_nodes, self.seed, self.z = config, n_nodes, seed, noise_multiplier

    def __call__(self, round_num: int, start: np.ndarray, updates: list) -> list:
        eps = self.config.per_node(self.config.update_epsilon, self.n_nodes)
        if self.z is None and _off(eps):
            return updates
        out = []
        for u in updates:
            d = privatize_update(u.params - start, self.config.update_clip, eps, self.config.delta,
                                 noise_rng(self.seed, round_num, u.node, TAG_UPDATE), self.z)
            out.append(replace(u, params=(start + d).astype(np.float32)))
        return out

    def describe(self) -> dict:
        d = self.config.describe(self.n_nodes)
        if self.z is not None:
            d["noise_multiplier"] = self.z
        return d


# ================================================================ accounting

def rdp_epsilon(noise_multiplier: float, rounds: int, delta: float = 1e-5) -> float:
    """Total (eps, delta) after `rounds` compositions of the plain Gaussian mechanism (no
    subsampling) with noise multiplier z: RDP(alpha) = rounds*alpha/(2 z^2), converted by
    eps = RDP(alpha) + ln(1/delta)/(alpha-1), minimised over alpha > 1 (closed form
    alpha* = 1 + z*sqrt(2 ln(1/delta)/rounds))."""
    if noise_multiplier <= 0:
        return math.inf
    z, r, ld = noise_multiplier, rounds, math.log(1.0 / delta)
    alpha = 1.0 + z * math.sqrt(2.0 * ld / r)
    return r * alpha / (2.0 * z * z) + ld / (alpha - 1.0)


def total_epsilon(per_round_epsilon: float, delta: float, rounds: int) -> float:
    """Total epsilon when each of `rounds` rounds applies the paper's sigma for per_round_epsilon
    (noise multiplier sqrt(2 ln(1.25/delta))/epsilon), composed by RDP. Reported next to the
    per-application epsilon so both are stated."""
    return rdp_epsilon(sigma(per_round_epsilon, delta, 1.0), rounds, delta)
