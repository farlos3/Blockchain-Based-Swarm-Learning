"""Tests for the two coordinators: FL and SL must give the same global model bit for bit and the
same weighting info, with SL reading every node's metadata back from the ledger.

Two ways to run:
    python test_architectures.py     (no pytest needed)
    pytest test_architectures.py

The offline tests run SL against a fake gateway that enforces the chaincode's rules; the live
ones need the Fabric network (poc/sl-fabric/network/network.sh start, with the swarms.conf
channels deployed) and are skipped when the gateway does not answer.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import unittest
import time
from dataclasses import dataclass, field

import numpy as np

import architectures
import weighting
from architectures import CentralServer, FabricSwarm, hash_params, ledger, node_name

try:
    from federation import Update
except Exception:                   # data.py / models.py may be mid-edit; the tests only need the shape
    @dataclass
    class Update:
        node: int
        params: np.ndarray
        n_samples: int
        class_counts: list[int]
        signals: dict = field(default_factory=dict)
        seconds: float = 0.0


class Skipped(unittest.SkipTest):          # pytest reports it as a skip
    pass


# ================================================================ a gateway that is a dict

class FakeLedgerClient(ledger.LedgerClient):
    """The real LedgerClient (paths, bodies, parsing) over an in-memory chaincode: the rules of
    SubmitUpdate / RecordAggregation / the leader election, records stored as the chaincode
    stores them (model is a string), and a gateway-style latency_ms in every write's reply.

    `stale` makes a read right after a write miss the first `stale` times, as a peer that has
    not yet received the block does."""

    def __init__(self, members: list[str], stale: int = 0, delay: float = 0.002) -> None:
        super().__init__("http://fake", channel="swarm-fake-test")
        self.members, self.quorum = members, len(members) // 2 + 1
        self.updates: dict[int, dict[str, dict]] = {}
        self.aggregations: dict[int, dict] = {}
        self.stale, self.delay = stale, delay
        self.reads: dict[tuple, int] = {}
        self.lock = threading.Lock()
        self.submit_threads: set[int] = set()
        self.tamper: dict[tuple[int, str], dict] = {}        # (round, node) -> fields to overwrite on read
        self.calls: list[str] = []

    def leader_of(self, round_num: int) -> str:
        digest = hashlib.sha256(f"round-{round_num}:{','.join(self.members)}".encode()).hexdigest()
        return self.members[int(digest, 16) % len(self.members)]

    def _call(self, method: str, path: str, body: dict | None = None):
        started = time.perf_counter()
        path = path.split("?")[0]
        body = json.loads(json.dumps(body)) if body is not None else None      # must be JSON
        time.sleep(self.delay)
        try:
            with self.lock:
                self.calls.append(f"{method} {path}")
                return json.loads(json.dumps(self._handle(method, path, body)))
        finally:
            self._last_ms = (time.perf_counter() - started) * 1000
            self.timing.calls += 1

    def _stale(self, kind: str, round_num: int) -> bool:
        key = (kind, round_num)
        self.reads[key] = self.reads.get(key, 0) + 1
        return self.reads[key] <= self.stale

    def _handle(self, method: str, path: str, body: dict | None):
        if path == "/config":
            return {"members": self.members, "quorum": self.quorum}
        if path == "/rounds":
            return sorted(self.aggregations)
        if m := re.fullmatch(r"/leader/(\d+)", path):
            return {"round": int(m[1]), "leader": self.leader_of(int(m[1]))}
        if m := re.fullmatch(r"/rounds/(\d+)/updates", path):
            r = int(m[1])
            if self.updates.get(r) and self._stale("updates", r):
                return []
            rows = [dict(rec, **self.tamper.get((r, node), {})) for node, rec in sorted(self.updates.get(r, {}).items())]
            return rows
        if m := re.fullmatch(r"/rounds/(\d+)/aggregation", path):
            r = int(m[1])
            if r not in self.aggregations or self._stale("aggregation", r):
                raise ledger.LedgerError(f"round {r} has no aggregation")
            return self.aggregations[r]
        if m := re.fullmatch(r"/nodes/(\w+)/updates", path):
            self.submit_threads.add(threading.get_ident())
            return self._submit(m[1], body)
        if m := re.fullmatch(r"/nodes/(\w+)/aggregations", path):
            return self._record(m[1], body)
        raise AssertionError(f"the fake gateway has no {method} {path}")

    def _submit(self, me: str, b: dict) -> dict:
        r = b["round"]
        if me not in self.members:
            raise ledger.LedgerError(f"{me} is not a member of this swarm")
        if len(b["weight_hash"]) != 64:
            raise ledger.LedgerError("weight_hash must be a 64-character sha256 hex digest")
        if b["n_samples"] <= 0:
            raise ledger.LedgerError(f"n_samples must be positive, got {b['n_samples']}")
        if not isinstance(b["model"], str) or not isinstance(b["n_samples"], int) or not isinstance(b["size_bytes"], int):
            raise ledger.LedgerError("model must be a string, the counts integers")
        if r in self.aggregations:
            raise ledger.LedgerError(f"round {r} is already aggregated, no further updates accepted")
        if me in self.updates.get(r, {}):
            raise ledger.LedgerError(f"{me} already submitted an update for round {r}")
        self.updates.setdefault(r, {})[me] = {
            "type": "model_update", "round": r, "node_id": me, "weight_hash": b["weight_hash"],
            "size_bytes": b["size_bytes"], "n_samples": b["n_samples"], "model": b["model"], "timestamp": int(time.time())}
        return {"submitted_by": me, "channel": self.channel, "round": r, "latency_ms": 100 + len(self.updates[r])}

    def _record(self, me: str, b: dict) -> dict:
        r = b["round"]
        if me != self.leader_of(r):
            raise ledger.LedgerError(f"round {r} belongs to {self.leader_of(r)}, {me} cannot aggregate it")
        if len(b["aggregated_hash"]) != 64:
            raise ledger.LedgerError("aggregated_hash must be a 64-character sha256 hex digest")
        if r in self.aggregations:
            raise ledger.LedgerError(f"round {r} already has an aggregation")
        updates = self.updates.get(r, {})
        if len(updates) < self.quorum:
            raise ledger.LedgerError(f"round {r} has {len(updates)} updates, quorum is {self.quorum}")
        self.aggregations[r] = {
            "type": "aggregation", "round": r, "aggregator": me, "aggregated_hash": b["aggregated_hash"],
            "participant_count": len(updates), "participants": sorted(updates),
            "total_samples": sum(u["n_samples"] for u in updates.values()),
            "accuracy": float(f"{b['accuracy']:.6f}"), "model": b["model"], "timestamp": int(time.time())}
        return {"aggregated_by": me, "channel": self.channel, "round": r, "latency_ms": 200}


# ================================================================ helpers

def make_updates(rng: np.random.Generator, n_nodes: int = 5, size: int = 600, signals: bool = True) -> list[Update]:
    """Random float32 'trained' parameters with the metadata a node would report."""
    counts = rng.integers(0, 5000, size=(n_nodes, 19))
    counts[:, 0] += 100
    updates = []
    for k in range(n_nodes):
        sig = {"val_f1": np.float32(rng.random()), "val_acc": float(rng.random()), "kl": float(rng.random() * 2)} if signals else {}
        updates.append(Update(k, rng.normal(size=size).astype(np.float32), int(counts[k].sum()),
                              [int(c) for c in counts[k]], sig, 0.1))
    return updates


def canonical(info: dict) -> str:
    return json.dumps(info, sort_keys=True)


class StubCombine:
    """A deterministic merge that depends on the metadata AND on the history, and remembers what
    it was handed, so a coordinator that drops either is caught."""

    def __init__(self) -> None:
        self.seen: list[tuple[list[dict], dict | None]] = []

    def __call__(self, metas, params, history):
        self.seen.append((metas, history))
        n = np.array([float(m["n_samples"]) for m in metas])
        weights = n / n.sum()
        step = 0 if history is None else history["step"] + 1
        merged = (weights[:, None] * np.stack(params).astype(np.float64)).sum(axis=0) * (1 + 0.01 * step)
        info = {"weights": weights.tolist(), "step": step, "val_f1": [m.get("val_f1") for m in metas],
                "counts": [m["class_counts"][:3] for m in metas]}
        return merged.astype(np.float32), info


def run_round(coordinator, r: int, updates, combine, score: float = 0.5, info_from=None):
    merged, info, trace = coordinator.merge(r, updates, combine)
    trace = dict(trace)
    trace.update(coordinator.publish(r, merged, score, info if info_from is None else info_from))
    return merged, info, trace


def swarm_on(fake: FakeLedgerClient, n_nodes: int = 5) -> tuple[FabricSwarm, dict]:
    swarm = FabricSwarm("sfake", "test", client=fake)
    return swarm, swarm.open("edge/dir0.5/mlp/none/fedavg", n_nodes)


MEMBERS5 = [node_name(k) for k in range(5)]
TAG = "edge/dir0.5/mlp/none/fedavg"


# ================================================================ offline: FL = SL on a fake gateway

def test_chain_for_and_node_names():
    assert architectures.chain_for("edge", 5) == "sedge" and architectures.chain_for("iomt", 5) == "siomt"
    assert architectures.chain_for("edge", 3) == "sedge3" and architectures.chain_for("edge", 10) == "sedge10"
    assert node_name(0) == "Org1MSP" and node_name(9) == "Org10MSP"
    assert ledger.channel_for("sedge", "mlp") == "swarm-sedge-mlp"
    assert FabricSwarm("sedge10", "transformer", client=object()).channel == "swarm-sedge10-transformer"


def test_hash_matches_models():
    try:
        import models
    except Exception:
        return
    flat = np.random.default_rng(0).normal(size=100).astype(np.float32)
    assert hash_params(flat) == models.hash_params(flat) and architectures.size_bytes(flat) == models.size_bytes(flat)


def test_fl_equals_sl_bit_for_bit_over_three_rounds():
    rng = np.random.default_rng(1)
    fake = FakeLedgerClient(MEMBERS5, stale=2)                  # a peer that lags: reads must retry
    fl, sl = CentralServer(), FabricSwarm("sfake", "test", client=fake)
    for c in (fl, sl):
        c.open(TAG, 5)
    stub_fl, stub_sl = StubCombine(), StubCombine()
    for r in range(1, 4):
        updates = make_updates(rng)
        a, info_a, trace_a = run_round(fl, r, updates, stub_fl)
        b, info_b, trace_b = run_round(sl, r, updates, stub_sl)
        assert a.tobytes() == b.tobytes(), f"round {r}: merged models differ"
        assert canonical(info_a) == canonical(info_b), f"round {r}: infos differ"
        assert info_a == info_b and info_a["step"] == r - 1
        # what combine received: identical metas (from memory vs read back from the ledger)
        assert stub_fl.seen[-1] == stub_sl.seen[-1], f"round {r}: metas / history differ"
        assert trace_b["verified"] and trace_a["verified"]
    assert stub_sl.seen[0][1] is None and stub_sl.seen[2][1]["step"] == 1      # history came from the chain
    closing = sl.close()
    assert closing["rounds"] == 3 and closing["rejected_updates"] == 0
    assert closing["ledger_calls"] == {"submit": 15, "record": 3}
    assert closing["tx_latency_ms"]["submit"]["n"] == 15 and closing["tx_latency_ms"]["record"]["p50"] == 200
    assert fl.close() == {"rounds": 3}


def test_sl_reads_metadata_from_the_ledger_not_from_the_updates():
    rng = np.random.default_rng(2)
    fake = FakeLedgerClient(MEMBERS5)
    sl, _ = swarm_on(fake)
    updates = make_updates(rng)
    stub = StubCombine()
    run_round(sl, 1, updates, stub)
    metas, history = stub.seen[0]
    assert history is None and [m["node"] for m in metas] == MEMBERS5
    for u, m in zip(updates, metas):
        record = fake.updates[1][node_name(u.node)]
        assert m["n_samples"] == record["n_samples"] == u.n_samples and isinstance(m["n_samples"], int)
        assert m["class_counts"] == u.class_counts
        assert m["val_f1"] == float(u.signals["val_f1"]) and m["val_acc"] == u.signals["val_acc"]
        payload = json.loads(record["model"])                    # the chain holds the signed signals
        assert payload["run"] == TAG and payload["class_counts"] == u.class_counts
        assert payload["signals"]["kl"] == u.signals["kl"]
        assert record["weight_hash"] == hash_params(u.params) and record["size_bytes"] == u.params.size * 4
        assert len(record["model"].encode()) < 1024


def test_aggregation_record_holds_hash_score_and_info():
    rng = np.random.default_rng(3)
    fake = FakeLedgerClient(MEMBERS5)
    sl, _ = swarm_on(fake)
    merged, info, trace = run_round(sl, 1, make_updates(rng), StubCombine(), score=0.123456789)
    record = fake.aggregations[1]
    assert record["aggregated_hash"] == hash_params(merged)
    assert record["accuracy"] == 0.123457 and record["aggregator"] == fake.leader_of(1) == trace["leader"]
    assert json.loads(record["model"]) == {"run": TAG, "info": info}
    assert len(record["model"].encode()) < 1024 and trace["info_bytes"] == len(record["model"].encode())


def test_trace_has_the_timing_breakdown():
    rng = np.random.default_rng(4)
    fake = FakeLedgerClient(MEMBERS5, delay=0.01)
    sl, _ = swarm_on(fake)
    updates = make_updates(rng, size=1000)
    _, _, t = run_round(sl, 1, updates, StubCombine())
    for key in ("round", "chain_round", "leader", "nodes", "accepted", "rejected", "submit_latency_ms", "submit_client_ms",
                "submit_wall_s", "visible_wait_s", "merge_s", "record_latency_ms", "record_wall_s", "verify_s",
                "coordination_s", "upload_bytes", "download_bytes", "verified"):
        assert key in t, key
    assert t["accepted"] == 5 and t["rejected"] == 0 and t["nodes"] == MEMBERS5 and t["chain_round"] == 1
    assert len(t["submit_latency_ms"]) == 5 and all(ms > 100 for ms in t["submit_latency_ms"])   # the gateway's figure
    assert all(ms >= 10 for ms in t["submit_client_ms"]) and t["record_latency_ms"] == 200
    # concurrent submits: the wall time is one call, not five in a row
    assert t["submit_wall_s"] < 0.8 * sum(t["submit_client_ms"]) / 1000, (t["submit_wall_s"], t["submit_client_ms"])
    assert len(fake.submit_threads) > 1
    assert t["coordination_s"] >= t["submit_wall_s"] + t["visible_wait_s"] + t["record_wall_s"] + t["verify_s"] - 1e-3
    # the leader keeps its own weights: 4 of 5 updates go up, 4 of 5 nodes download the merge
    size = 1000 * 4
    assert t["leader"] in MEMBERS5 and t["upload_bytes"] == 4 * size and t["download_bytes"] == 4 * size


def test_fl_trace():
    fl = CentralServer()
    fl.open(TAG, 5)
    _, _, t = run_round(fl, 1, make_updates(np.random.default_rng(5), size=100), StubCombine())
    assert t["leader"] == "server" and t["accepted"] == 5 and t["coordination_s"] == 0.0
    assert t["upload_bytes"] == 5 * 400 and t["download_bytes"] == 5 * 400 and t["merge_s"] >= 0


def test_a_tampered_update_is_rejected_and_not_merged():
    rng = np.random.default_rng(6)
    fake = FakeLedgerClient(MEMBERS5)
    fake.tamper[(1, "Org3MSP")] = {"weight_hash": "0" * 64}             # the bytes held differ from the ledger's
    sl, _ = swarm_on(fake)
    stub = StubCombine()
    _, _, t = run_round(sl, 1, make_updates(rng), stub)
    assert t["accepted"] == 4 and t["rejected"] == 1 and t["rejected_nodes"] == ["Org3MSP"]
    assert [m["node"] for m in stub.seen[0][0]] == ["Org1MSP", "Org2MSP", "Org4MSP", "Org5MSP"]
    assert sl.close()["rejected_updates"] == 1


def test_an_update_with_unreadable_metadata_is_rejected():
    rng = np.random.default_rng(7)
    fake = FakeLedgerClient(MEMBERS5)
    fake.tamper[(1, "Org2MSP")] = {"model": "not json"}
    fake.tamper[(1, "Org4MSP")] = {"model": json.dumps({"run": "someone/else", "class_counts": [1], "signals": {}})}
    sl, _ = swarm_on(fake)
    _, _, t = run_round(sl, 1, make_updates(rng), StubCombine())
    assert t["rejected_nodes"] == ["Org2MSP", "Org4MSP"] and t["accepted"] == 3


def test_membership_and_quorum_are_checked():
    for members, n_nodes in ((MEMBERS5[:3], 5), (MEMBERS5, 2)):
        fake = FakeLedgerClient(members)
        try:
            FabricSwarm("sfake", "test", client=fake).open(TAG, n_nodes)
        except ledger.LedgerError as exc:
            assert "does not fit" in str(exc)
        else:
            raise AssertionError(f"{len(members)} members with {n_nodes} nodes was accepted")
    swarm, opening = swarm_on(FakeLedgerClient(MEMBERS5), 5)
    assert opening["quorum"] == 3 and opening["first_ledger_round"] == 1 and opening["channel"] == "swarm-sfake-test"


def test_a_run_starts_at_the_next_free_round():
    rng = np.random.default_rng(8)
    fake = FakeLedgerClient(MEMBERS5)
    first, opening = swarm_on(fake)
    run_round(first, 1, make_updates(rng), StubCombine())
    run_round(first, 2, make_updates(rng), StubCombine())
    fake.updates[3] = {"Org1MSP": {"node_id": "Org1MSP"}}                    # a run cut short left this behind
    second, opening = swarm_on(fake)
    assert opening["first_ledger_round"] == 4
    stub = StubCombine()
    _, _, t = run_round(second, 1, make_updates(rng), stub)
    assert t["chain_round"] == 4 and stub.seen[0][1] is None                  # no history from the other run
    # a 0-based round counter (EAI style) does not matter: chain rounds come from the merge count
    third, _ = swarm_on(fake)
    _, _, t = run_round(third, 0, make_updates(rng), StubCombine())
    assert t["chain_round"] == 5


def test_json_payloads_survive_numpy_types_and_stay_small():
    signals = {"val_f1": np.float32(0.8125), "n": np.int64(7), "flag": np.bool_(True), "vec": np.arange(3)}
    meta = architectures.node_meta("Org1MSP", np.int64(10), np.array([4, 6]), signals)
    assert meta == {"node": "Org1MSP", "n_samples": 10, "class_counts": [4, 6], "val_f1": 0.8125, "n": 7,
                    "flag": True, "vec": [0, 1, 2]}
    assert type(meta["n_samples"]) is int and type(meta["n"]) is int and type(meta["val_f1"]) is float
    x = 0.1 + 0.2                                                           # exact round trip of a float
    assert json.loads(architectures.encode({"x": x}))["x"] == x
    try:
        architectures.encode({"weights": list(range(5000))})
    except ValueError:
        pass
    else:
        raise AssertionError("an oversized payload was accepted")


def test_fl_equals_sl_for_every_weighting_method():
    for method in weighting.AGGREGATIONS:
        rng = np.random.default_rng(10)
        fake = FakeLedgerClient(MEMBERS5, stale=1)
        fl, sl = CentralServer(), FabricSwarm("sfake", "test", client=fake)
        for c in (fl, sl):
            c.open(f"edge/dir0.5/mlp/none/{method}", 5)
        params = rng.normal(size=600).astype(np.float32)
        for r in range(1, 4):
            updates = make_updates(rng)
            for u in updates:
                u.params = (params + 0.05 * rng.normal(size=params.size)).astype(np.float32)
            combine = lambda metas, ps, history, start=params: weighting.combine(method, start, metas, ps, history)
            a, info_a, _ = run_round(fl, r, updates, combine)
            b, info_b, t = run_round(sl, r, updates, combine)
            assert a.tobytes() == b.tobytes(), f"{method} round {r}: merged models differ"
            assert canonical(info_a) == canonical(info_b), f"{method} round {r}: infos differ"
            assert t["verified"] and len(json.dumps(info_b)) < 1024, (method, len(json.dumps(info_b)))
            params = a
        if method == "trust":                                              # H_i of round r is T_i of round r - 1
            last = json.loads(fake.aggregations[3]["model"])["info"]
            before = json.loads(fake.aggregations[2]["model"])["info"]
            assert last["history"] == before["trust"]
        print(f"      {method}: 3 rounds FL = SL, info {len(fake.aggregations[3]['model'])} bytes on chain")


def test_monitor_never_breaks_a_run():
    import monitor
    # no channel: only the host and this process are measured
    with monitor.Monitor(interval=0.2, containers=False) as mon:
        time.sleep(0.7)
    r = mon.result()
    assert r["fabric"] is None and r["samples"] >= 2 and r["host"]["cpu_pct_peak"] is not None
    assert r["process"]["rss_peak_mb"] > 0 and r["seconds"] >= 0.7 and r["errors"] == {}
    json.dumps(r)
    # a gateway that is down: the error is reported, the block still runs, nothing raises
    with monitor.Monitor(channel="swarm-x-y", gateway="http://127.0.0.1:1", interval=0.2, containers=False) as mon:
        time.sleep(0.3)
    r = mon.result(rounds=3, nodes=5)
    assert r["fabric"] is None and "fabric" in r["errors"] and "cannot reach the gateway" in r["errors"]["fabric"]
    assert monitor.Monitor.idle_baseline("swarm-x-y", "http://127.0.0.1:1", seconds=0.2) == {}
    json.dumps(r)


# ================================================================ live: the real network

def gateway_up() -> bool:
    try:
        return "swarm-sedge3-mlp" in ledger.LedgerClient().health()["channels"]
    except Exception:
        return False


def test_live_two_rounds_on_fabric():
    if not gateway_up():
        raise Skipped("gateway down, or swarm-sedge3-mlp not deployed")
    import monitor

    rng = np.random.default_rng(11)
    sl, fl = FabricSwarm("sedge3", "mlp"), CentralServer()
    tag = f"test/live/{int(time.time())}"
    start = rng.normal(size=2000).astype(np.float32)
    combine = lambda metas, ps, history: weighting.combine("trust", start, metas, ps, history)
    baseline = monitor.Monitor.idle_baseline(sl.channel, seconds=4)
    assert baseline["peer_cpu_per_s"] > 0 and set(baseline["cpu_per_s_by_node"]) >= {"orderer", "Org1MSP", "Org10MSP"}
    with monitor.Monitor(channel=sl.channel, interval=0.5, baseline=baseline) as mon:
        for c in (fl, sl):
            c.open(tag, 3)
        rounds = []
        for r in (1, 2):
            updates = make_updates(rng, n_nodes=3, size=2000)
            for u in updates:
                u.params = (start + 0.05 * rng.normal(size=start.size)).astype(np.float32)
            a, info_a, _ = run_round(fl, r, updates, combine)
            b, info_b, trace = run_round(sl, r, updates, combine)
            assert a.tobytes() == b.tobytes() and canonical(info_a) == canonical(info_b)
            rounds.append((b, info_b, trace))
            start = a
        sl_closing = sl.close()
    result = mon.result(rounds=2, nodes=3, off_chain_bytes_per_round=sum(t["upload_bytes"] + t["download_bytes"] for *_, t in rounds) // 2)

    client = ledger.LedgerClient(channel=sl.channel)
    for k, (merged, info, trace) in enumerate(rounds):
        chain_round = trace["chain_round"]
        aggregation = client.aggregation(chain_round)
        assert aggregation["aggregated_hash"] == hash_params(merged) and trace["verified"]
        assert json.loads(aggregation["model"]) == {"run": tag, "info": info}
        records = client.round_updates(chain_round)
        assert [r["node_id"] for r in records] == MEMBERS5[:3] and all(len(r["model"]) < 1024 for r in records)
        assert all(ms and ms > 0 for ms in trace["submit_latency_ms"]) and trace["record_latency_ms"] > 0
        assert aggregation["aggregator"] == trace["leader"] == client.leader(chain_round)
    # the second round's history came off the chain and is the first round's info
    assert rounds[1][1]["history"] == rounds[0][1]["trust"]
    assert rounds[1][2]["chain_round"] == rounds[0][2]["chain_round"] + 1

    fabric = result["fabric"]
    assert fabric["blocks"] >= 2 and fabric["transactions"] >= 8, fabric       # 3 + 1 per round, 2 rounds
    assert fabric["peer_cpu_seconds"] > 0 and 0 <= fabric["net_peer_cpu_seconds"] <= fabric["peer_cpu_seconds"]
    assert result["host"]["cpu_pct_peak"] is not None and result["process"]["rss_peak_mb"] > 0
    assert fabric["cost"]["per_round"]["blocks"] >= 1 and not result["errors"], result["errors"]
    json.dumps(result)                                                           # JSON-safe
    t = rounds[1][2]
    print(f"      round: coordination {t['coordination_s']:.2f}s (submit wall {t['submit_wall_s']:.2f}s, "
          f"visible {t['visible_wait_s']:.2f}s, record {t['record_wall_s']:.2f}s, verify {t['verify_s']:.2f}s), "
          f"submit gateway ms {t['submit_latency_ms']}, record {t['record_latency_ms']} ms")
    print(f"      monitor: {result['seconds']}s, blocks +{fabric['blocks']}, tx +{fabric['transactions']}, "
          f"peer CPU {fabric['peer_cpu_seconds']}s (net {fabric['net_peer_cpu_seconds']}s of idle {baseline['peer_cpu_per_s']}/s), orderer {fabric['orderer_cpu_seconds']}s, "
          f"ledger +{fabric['ledger_bytes']} B, host CPU peak {result['host']['cpu_pct_peak']}%, "
          f"containers {json.dumps(result['containers'])}")
    print(f"      close: {json.dumps(sl_closing)}")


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
