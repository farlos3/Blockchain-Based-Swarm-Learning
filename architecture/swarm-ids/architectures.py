"""The two coordinators being compared: a central server (FL) and a swarm whose rounds are
agreed on Hyperledger Fabric (SL).

FL (Bilal et al., Fig. 1)                 SL (Warnat-Herresthal et al. 2021, on Fabric)
--------------------------------------    ------------------------------------------------
a central server owns the global model    no server: every round one node is the leader,
                                          elected by the chaincode's sha256 rule
clients send weights to the server        nodes commit sha256(weights) to the ledger, signed
                                          by their own organization, then hand the weights
                                          to the leader peer to peer
the server weighs the clients with what   the leader weighs the nodes with what the LEDGER
they report, nobody can check it          holds for them (n_samples, class counts, signals
                                          such as val_f1), merges only updates whose bytes
                                          match, and records the merged model's hash plus
                                          the weights it used, so anyone can recompute them
star traffic: 2 * K * P per round         peer traffic: 2 * (K - 1) * P (the leader keeps
                                          its own update), plus small ledger transactions

Both call the same `combine(metas, params, history)` (see weighting.py) on the same values, so
the two produce the same global model bit for bit; what SL adds is who may merge, the audit
trail, and the time and resources spent agreeing on both. Every round's trace says where that
time went (the gateway's own latency_ms of every transaction, the wall time of the concurrent
submits, the wait for the block to reach the reading peer, merge, record, verify).

On-chain layout (chains made for this study; the chaincode is unchanged, the JSON lives in the
`model` string field that SubmitUpdate and RecordAggregation already have):

    update       n_samples = the real count;  model = {"run": tag, "class_counts": [...], "signals": {...}}
    aggregation  accuracy  = the round's score;  model = {"run": tag, "info": {...}}   (info.weights etc.)

Usage (what federation.train does with it):

    from architectures import CentralServer, FabricSwarm
    coordinators = [CentralServer(), FabricSwarm("sedge", "mlp")]     # channel swarm-sedge-mlp
    for c in coordinators:
        c.open(tag, n_nodes)
    for each round:
        merged, info, trace = c.merge(r, updates, combine)             # same updates for both
        trace |= c.publish(r, merged, score, info)
    c.close()

CONTRACT (fixed; federation.train and run.py are written against it): both implement
federation.Coordinator. Node k is organisation Org{k+1}MSP.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import numpy as np

if TYPE_CHECKING:           # only for the annotations: importing federation pulls in data.py
    from federation import Combine, Update

REPO = Path(__file__).resolve().parents[2]
CLIENT = REPO / "poc" / "sl-fabric" / "client"

# A payload this big is a mistake (weights, a whole history) rather than a signal: the chain
# keeps every byte of it forever, on every peer.
MAX_JSON_BYTES = 4096
VISIBLE_TIMEOUT_S = 30.0
VISIBLE_POLL_S = 0.2


def load_client_module(name: str):
    """One of poc/sl-fabric/client's modules (ledger, cost, hostmetrics), loaded by path under
    its own name: that directory also has a data.py and a models.py, which must not shadow the
    ones here. Shared by every module of this folder that needs them."""
    key = f"sl_fabric_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, CLIENT / f"{name}.py")
    module = sys.modules[key] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ledger = load_client_module("ledger")


def node_name(index: int) -> str:
    """Client k of a scenario is organization k+1 of the network (configtx SwarmN profiles)."""
    return f"Org{index + 1}MSP"


def chain_for(dataset: str, nodes: int) -> str:
    """The swarms.conf dataset name of a swarm: sedge/siomt with 5 nodes, sedge3, sedge10."""
    short = {"edge": "sedge", "iomt": "siomt"}[dataset]
    return short if nodes == 5 else f"{short}{nodes}"


# ================================================================ what goes on the chain

def hash_params(flat: np.ndarray) -> str:
    """sha256 of the float32 bytes: what a node commits to on the ledger (as models.hash_params)."""
    return hashlib.sha256(np.ascontiguousarray(flat, dtype=np.float32).tobytes()).hexdigest()


def size_bytes(flat: np.ndarray) -> int:
    return flat.size * 4


def plain(value):
    """A JSON-safe copy: numpy scalars and arrays become Python numbers and lists (a float32
    widens exactly), tuples become lists, keys become strings. Python's JSON writes a float with
    its shortest round-trip repr, so a value read back from the ledger is the same bits."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, np.ndarray):
        return plain(value.tolist())
    if isinstance(value, np.generic):
        return value.item()
    return value


def encode(obj) -> str:
    """Compact JSON, the form stored in the ledger's `model` field."""
    text = json.dumps(plain(obj), separators=(",", ":"))
    if len(text.encode()) > MAX_JSON_BYTES:
        raise ValueError(f"{len(text)} bytes of metadata is too much for a ledger record")
    return text


def round_trip(obj):
    """What the object becomes after the ledger: FL passes its values through this too, so both
    architectures hand `combine` exactly the same Python values."""
    return json.loads(encode(obj))


def node_meta(node: str, n_samples: int, class_counts, signals: dict) -> dict:
    """The dict `combine` receives for one node (see weighting.py)."""
    return {"node": node, "n_samples": int(n_samples),
            "class_counts": [int(c) for c in class_counts], **round_trip(signals)}


def percentiles(values: list[float]) -> dict:
    values = [v for v in values if v is not None]
    if not values:
        return {}
    a = np.asarray(values, dtype=float)
    return {"n": len(a), "mean": round(float(a.mean()), 1), "p50": round(float(np.percentile(a, 50)), 1),
            "p95": round(float(np.percentile(a, 95)), 1), "max": round(float(a.max()), 1)}


# ================================================================ FL: the server

class CentralServer:
    """Federated learning as in the paper: one aggregator every client trusts. It weighs the
    clients with the metadata they hand it."""

    name = "fl"

    def open(self, tag: str, n_nodes: int) -> dict:
        self.tag, self.n_nodes = tag, n_nodes
        self.history: dict | None = None          # the previous round's info, kept in memory
        self.rounds = 0
        return {"topology": "star", "aggregator": "server"}

    def merge(self, round_num: int, updates: list[Update], combine: Combine) -> tuple[np.ndarray, dict, dict]:
        updates = sorted(updates, key=lambda u: u.node)
        metas = [node_meta(node_name(u.node), u.n_samples, u.class_counts, u.signals) for u in updates]
        started = time.perf_counter()
        merged, info = combine(metas, [u.params for u in updates], self.history)
        merge_s = time.perf_counter() - started
        self._info = round_trip(info)             # JSON-safe, as SL stores it
        size = size_bytes(merged)
        # Table 9's formula: every client uploads P floats and downloads P floats
        return merged, self._info, {
            "round": round_num, "leader": "server", "accepted": len(updates), "rejected": 0,
            "merge_s": merge_s, "upload_bytes": len(updates) * size, "download_bytes": self.n_nodes * size,
        }

    def publish(self, round_num: int, merged: np.ndarray, score: float, info: dict) -> dict:
        self.history = self._info                 # what the next merge sees
        self.rounds += 1
        return {"coordination_s": 0.0, "verified": True}

    def close(self) -> dict:
        return {"rounds": self.rounds}


# ================================================================ SL: the swarm on Fabric

class FabricSwarm:
    """Swarm learning: the round's leader merges, and Fabric decides who that is and keeps
    every node honest about what it sent and what it received. The weighting signals are read
    back from the ledger, where each node's own organization signed them."""

    name = "sl"

    def __init__(self, chain: str, model: str, gateway: str = ledger.DEFAULT_URL, client=None) -> None:
        self.channel = ledger.channel_for(chain, model)
        self.client = client or ledger.LedgerClient(gateway, channel=self.channel)

    # ---------------------------------------------------------------- open

    def open(self, tag: str, n_nodes: int) -> dict:
        self.tag = tag
        self.nodes = [node_name(k) for k in range(n_nodes)]
        config = self.client.config()
        members = config["members"]
        # every node must be a member, and enough of them to close a round
        outsiders = [n for n in self.nodes if n not in members]
        if outsiders or n_nodes < config["quorum"]:
            raise ledger.LedgerError(
                f"{self.channel} has members {members} and quorum {config['quorum']}, which "
                f"does not fit {n_nodes} nodes ({self.nodes[0]}..{self.nodes[-1]}). Was "
                "poc/sl-fabric/network/swarms.conf deployed with ./network.sh deploy?")
        # a run starts after anything already on this chain: rounds are never reused
        committed = self.client.committed_rounds()
        self.offset = self.client.next_free_round(max(committed, default=0))
        self.client.timing = ledger.LedgerTiming()
        self.merges = 0                            # chain round of the n-th merge: offset + n
        self.rejected = 0
        self.leaders: dict[str, int] = {}
        self._submit_ms: list[float] = []          # gateway latency_ms of every update transaction
        self._record_ms: list[float] = []
        self._pending: dict = {}
        return {"topology": "peer-to-peer", "channel": self.channel, "members": members,
                "quorum": config["quorum"], "first_ledger_round": self.offset + 1}

    # ---------------------------------------------------------------- merge

    def merge(self, round_num: int, updates: list[Update], combine: Combine) -> tuple[np.ndarray, dict, dict]:
        updates = sorted(updates, key=lambda u: u.node)
        if not updates or updates[-1].node >= len(self.nodes):
            raise ValueError(f"updates from nodes {[u.node for u in updates]} do not fit {len(self.nodes)} nodes")
        started = time.perf_counter()
        self.merges += 1
        chain_round = self.offset + self.merges    # not round_num: rounds are never reused on a chain
        names = [self.nodes[u.node] for u in updates]

        t = time.perf_counter()
        leader = self.client.leader(chain_round)
        leader_s = time.perf_counter() - t
        self.leaders[leader] = self.leaders.get(leader, 0) + 1

        # the previous merged round of this run, as the chain holds it (None on the first)
        t = time.perf_counter()
        history = self._history(chain_round - 1) if self.merges > 1 else None
        history_s = time.perf_counter() - t

        # 1. every node commits to its weights, concurrently, as separate organizations would;
        #    the orderer then batches the round into a block or two. A rejection raises: the
        #    round cannot close. (LedgerTiming's += is not thread-safe, so the timings are
        #    taken here from the gateway's own latency_ms and a clock per call)
        hashes = [hash_params(u.params) for u in updates]
        payloads = [encode({"run": self.tag, "class_counts": u.class_counts, "signals": u.signals})
                    for u in updates]

        def submit(i: int) -> tuple[float, float | None]:
            t0 = time.perf_counter()
            reply = self.client.submit_update(names[i], chain_round, hashes[i], size_bytes(updates[i].params),
                                              int(updates[i].n_samples), payloads[i])
            return (time.perf_counter() - t0) * 1000, reply.get("latency_ms")

        t = time.perf_counter()
        with ThreadPoolExecutor(max_workers=len(updates)) as pool:
            timings = list(pool.map(submit, range(len(updates))))
        submit_wall_s = time.perf_counter() - t
        client_ms = [round(c, 1) for c, _ in timings]
        gateway_ms = [g for _, g in timings]
        self._submit_ms += [g for g in gateway_ms if g is not None]

        # 2. the leader reads the round back from the ledger and accepts only updates whose
        #    bytes match what the node committed to; the weights' inputs are the ledger's
        t = time.perf_counter()
        rows, polls = self._once_visible(lambda: self.client.round_updates(chain_round),
                                         lambda r: len(r) >= len(updates), f"round {chain_round}'s updates")
        visible_wait_s = time.perf_counter() - t
        records = {r["node_id"]: r for r in rows}
        accepted, metas, rejected = [], [], []
        for i, u in enumerate(updates):
            record = records.get(names[i])
            meta = self._meta_of(record, hashes[i])
            if meta is None:
                rejected.append(names[i])
            else:
                accepted.append(u)
                metas.append(meta)
        self.rejected += len(rejected)
        if not accepted:
            raise ledger.LedgerError(f"round {chain_round}: no update matched what the ledger holds")

        t = time.perf_counter()
        merged, info = combine(metas, [u.params for u in accepted], history)
        merge_s = time.perf_counter() - t
        info = round_trip(info)

        size = size_bytes(merged)
        # the leader keeps its own update; every node (accepted or not) downloads the merge
        uploads = sum(self.nodes[u.node] != leader for u in accepted)
        downloads = sum(n != leader for n in self.nodes)
        wall = time.perf_counter() - started
        self._pending = {"chain_round": chain_round, "leader": leader, "coordination_s": wall - merge_s}
        return merged, info, {
            "round": round_num, "chain_round": chain_round, "leader": leader,
            "nodes": names, "accepted": len(accepted), "rejected": len(rejected), "rejected_nodes": rejected,
            "leader_s": leader_s, "history_s": history_s,
            "submit_latency_ms": gateway_ms,       # the gateway's SubmitTransaction time per node
            "submit_client_ms": client_ms,         # the same call as the client saw it
            "submit_wall_s": submit_wall_s,        # all nodes' submits, concurrent
            "visible_wait_s": visible_wait_s, "visible_polls": polls,
            "merge_s": merge_s, "meta_bytes": [len(p.encode()) for p in payloads],
            "upload_bytes": uploads * size, "download_bytes": downloads * size,
        }

    def _meta_of(self, record: dict | None, expected_hash: str) -> dict | None:
        """The node's meta from its ledger record, or None if the record is missing, carries
        other bytes than the node holds, or has a `model` field that is not this run's payload."""
        if record is None or record["weight_hash"] != expected_hash:
            return None
        try:
            payload = json.loads(record["model"])
            if payload["run"] != self.tag:
                return None
            return node_meta(record["node_id"], record["n_samples"], payload["class_counts"], payload["signals"])
        except (ValueError, KeyError, TypeError):
            return None

    def _history(self, chain_round: int) -> dict | None:
        """`info` of the previous merged round, from that round's aggregation record."""
        record, _ = self._once_visible(lambda: self.client.aggregation(chain_round), lambda _: True,
                                       f"round {chain_round}'s aggregation")
        try:
            payload = json.loads(record["model"])
        except (ValueError, TypeError):
            return None
        return payload["info"] if payload.get("run") == self.tag else None

    # ---------------------------------------------------------------- publish

    def publish(self, round_num: int, merged: np.ndarray, score: float, info: dict) -> dict:
        """3. the leader closes the round with the merged model's hash and the weighting info;
        4. every node checks the model it is handed against that hash before training on it."""
        started = time.perf_counter()
        chain_round, leader = self._pending["chain_round"], self._pending["leader"]
        merged_hash = hash_params(merged)
        info = round_trip(info)
        payload = encode({"run": self.tag, "info": info})
        score = float(score) if np.isfinite(score) else 0.0

        t = time.perf_counter()
        reply = self.client.record_aggregation(leader, chain_round, merged_hash, score, payload)
        record_wall_s = time.perf_counter() - t
        record_ms = reply.get("latency_ms")
        if record_ms is not None:
            self._record_ms.append(record_ms)

        t = time.perf_counter()
        recorded, _ = self._once_visible(lambda: self.client.aggregation(chain_round), lambda _: True,
                                         f"round {chain_round}'s aggregation")
        verified = recorded["aggregated_hash"] == merged_hash
        info_verified = json.loads(recorded["model"]) == {"run": self.tag, "info": info}
        verify_s = time.perf_counter() - t

        publish_s = time.perf_counter() - started
        return {"record_latency_ms": record_ms, "record_wall_s": record_wall_s, "verify_s": verify_s,
                "info_bytes": len(payload.encode()), "verified": verified and info_verified,
                "coordination_s": self._pending["coordination_s"] + publish_s}

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _once_visible(read, ready, what: str, timeout: float = VISIBLE_TIMEOUT_S):
        """Read until a just-committed write shows up on the peer being read; returns the value
        and how many reads it took.

        A submit returns once the submitting organization's peer has committed the block; the
        peer a read is evaluated on can receive that block a moment later. A real node reads
        its own peer and waits for the block in the same way. Nothing is retried on the write
        side, so this cannot record anything twice.
        """
        deadline = time.perf_counter() + timeout
        polls = 0
        while True:
            polls += 1
            try:
                value = read()
                if ready(value):
                    return value, polls
            except ledger.LedgerError as exc:
                if "has no aggregation" not in str(exc):
                    raise
            if time.perf_counter() > deadline:
                raise ledger.LedgerError(f"{what} did not reach the reading peer within {timeout:.0f}s")
            time.sleep(VISIBLE_POLL_S)

    def close(self) -> dict:
        return {
            "rounds": self.merges,
            "ledger_calls": {"submit": len(self._submit_ms), "record": len(self._record_ms)},
            "tx_latency_ms": {"submit": percentiles(self._submit_ms), "record": percentiles(self._record_ms)},
            "ledger_read_ms": self.client.timing.read_ms,      # reads are made from one thread
            "rejected_updates": self.rejected,
            "leader_rounds": self.leaders,
            "last_ledger_round": self.offset + self.merges,
        }

