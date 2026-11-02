"""Load curve of the Fabric network through the real gateway: how many transactions per second
it commits, and how latency grows, as the offered rate rises (the PenTiDef / Caliper style
test, here with the project's own chaincode and gateway).

    python bench.py --tps 5 20 50 --seconds 60            # writes results/bench/tps-<n>.json
    python bench.py --tps 5 --seconds 10 --gateway http://127.0.0.1:8899

It loads the chain `swarm-bench-load` (swarms.conf: `bench 10 load`, ten organizations) with
SubmitUpdate, the transaction every node sends each round, carrying the same kind of JSON
metadata as the real runs. The scheduler is open loop: transaction i is issued at i / tps
seconds whatever happened to the earlier ones, the way independent organizations send theirs,
so a saturated network shows as latency and failures instead of the client slowing down to
match it. Organizations take turns, and every (round, node) pair is used once, starting at the
chain's first free round (nothing aggregates there, so no round is ever closed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np

from architectures import ledger, node_name, percentiles
from monitor import Monitor

HERE = Path(__file__).resolve().parent
CHAIN, MODEL = "bench", "load"
CHANNEL = ledger.channel_for(CHAIN, MODEL)
ORGS = 10
PAYLOAD_CLASSES = 19                 # CICIoMT2024: the longest class_counts a real update carries
TX_TIMEOUT_S = 60.0                  # beyond this a transaction counts as failed
COOLDOWN_S = 10.0                    # between two rates, so one does not inherit the other's backlog


def first_free_round(client) -> int:
    """The first round number that holds no update. Rounds fill from 1 without gaps (only this
    script writes here), so the boundary is found by doubling and bisecting: a long earlier
    run can have filled hundreds, more than LedgerClient.next_free_round looks past."""
    busy = lambda r: bool(client.round_updates(r))
    high = 1
    while busy(high):
        high *= 2
    low = high // 2                                  # busy (or 0), high is free
    while high - low > 1:
        mid = (low + high) // 2
        low, high = (mid, high) if busy(mid) else (low, mid)
    return high


def payload(tag: str, i: int) -> str:
    """A metadata string of the size a real update carries (class counts and a few signals)."""
    rng = np.random.default_rng(i)
    return json.dumps({"run": tag, "class_counts": [int(c) for c in rng.integers(0, 100_000, PAYLOAD_CLASSES)],
                       "signals": {"val_f1": float(rng.random()), "val_acc": float(rng.random())}},
                      separators=(",", ":"))


def run_rate(tps: float, seconds: float, gateway: str, workers: int | None, out: Path, baseline: dict | None = None) -> dict:
    client = ledger.LedgerClient(gateway, channel=CHANNEL, timeout=TX_TIMEOUT_S)
    config = client.config()
    if len(config["members"]) < ORGS:
        raise ledger.LedgerError(f"{CHANNEL} has {len(config['members'])} organizations, not {ORGS}")
    first_round = first_free_round(client)
    total = int(round(tps * seconds))
    workers = workers or min(512, max(64, int(tps * 8)))
    tag = f"bench/tps-{tps:g}"
    stamp = datetime.now().isoformat(timespec="seconds")
    results: list[dict | None] = [None] * total
    lock = threading.Lock()
    origin = [0.0]

    def send(i: int, due: float) -> None:
        node, round_num = i % ORGS, first_round + i // ORGS
        digest = hashlib.sha256(f"{stamp}/{tag}/{i}".encode()).hexdigest()
        started = time.perf_counter()
        row = {"i": i, "node": node, "round": round_num, "due_s": due, "start_s": started - origin[0]}
        try:
            reply = client.submit_update(node_name(node), round_num, digest, 1_000_000, 100, payload(tag, i))
            row.update(ok=True, gateway_ms=reply.get("latency_ms"))
        except Exception as exc:                   # a timeout mid-read is not a LedgerError either
            row.update(ok=False, error=f"{type(exc).__name__}: {exc}"[:160])
        finished = time.perf_counter()
        row["wall_ms"] = (finished - started) * 1000
        row["end_s"] = finished - origin[0]
        with lock:
            results[i] = row

    with Monitor(channel=CHANNEL, gateway=gateway, baseline=baseline) as monitor:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            origin[0] = time.perf_counter()
            for i in range(total):
                due = i / tps
                wait = origin[0] + due - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
                pool.submit(send, i, due)          # open loop: never waits for an earlier one
            issued_s = time.perf_counter() - origin[0]
        # leaving the pool waited for every outstanding transaction (each bounded by TX_TIMEOUT_S)
    observed = monitor.result()

    rows = [r for r in results if r is not None]
    ok = [r for r in rows if r["ok"]]
    failed = [r for r in rows if not r["ok"]]
    errors: dict[str, int] = {}
    for r in failed:
        errors[r["error"]] = errors.get(r["error"], 0) + 1
    duration = max((r["end_s"] for r in rows), default=0.0)
    lat = lambda key, rs: {k: v for k, v in percentiles([r[key] for r in rs if r.get(key) is not None]).items()}
    p99 = lambda key, rs: round(float(np.percentile([r[key] for r in rs], 99)), 1) if rs else None
    in_window = [r for r in ok if r["end_s"] <= seconds]
    per_second = np.bincount([int(r["end_s"]) for r in ok], minlength=int(np.ceil(duration)) or 1).tolist()
    summary = {
        "tps_target": tps, "seconds": seconds, "workers": workers, "channel": CHANNEL,
        "started_at": stamp, "first_round": first_round, "sent": total,
        "ok": len(ok), "failed": len(failed), "success_rate": round(len(ok) / total, 4) if total else None,
        "errors": errors,
        "issued_s": round(issued_s, 2),                # time to issue all of them: ~seconds unless the client lagged
        "duration_s": round(duration, 2),              # until the last reply
        "achieved_tps": round(len(ok) / duration, 2) if duration else None,
        "window_tps": round(len(in_window) / seconds, 2),   # commits that completed inside the offered window
        "client_latency_ms": {**lat("wall_ms", ok), "p99": p99("wall_ms", ok)},
        "gateway_latency_ms": {**lat("gateway_ms", ok), "p99": p99("gateway_ms", ok)},
        "schedule_lag_ms": percentiles([(r["start_s"] - r["due_s"]) * 1000 for r in rows]),
        "committed_per_second": per_second,
        "monitor": observed,
        "tx_columns": ["i", "node", "round", "due_s", "start_s", "end_s", "wall_ms", "gateway_ms", "ok"],
        "tx": [[r["i"], r["node"], r["round"], round(r["due_s"], 3), round(r["start_s"], 3), round(r["end_s"], 3),
                round(r["wall_ms"], 1), r.get("gateway_ms"), r["ok"]] for r in rows],
    }
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"tps-{tps:g}.json"
    path.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    fabric = observed["fabric"] or {}
    print(f"  {tps:g} tps x {seconds:g}s: {len(ok)}/{total} ok, {summary['achieved_tps']} tx/s achieved, "
          f"latency p50/p95/p99 {summary['client_latency_ms'].get('p50')}/{summary['client_latency_ms'].get('p95')}/"
          f"{summary['client_latency_ms'].get('p99')} ms, blocks +{fabric.get('blocks')}, "
          f"peer CPU {fabric.get('peer_cpu_seconds')}s (net {fabric.get('net_peer_cpu_seconds')}s), "
          f"orderer CPU {fabric.get('orderer_cpu_seconds')}s -> {path.name}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tps", type=float, nargs="+", default=[5, 20, 50], help="offered rates, one run each")
    parser.add_argument("--seconds", type=float, default=60, help="how long each rate is offered")
    parser.add_argument("--gateway", default=ledger.DEFAULT_URL)
    parser.add_argument("--workers", type=int, default=None, help="threads in flight (default: 8 per tps, 64..512)")
    parser.add_argument("--out", type=Path, default=HERE / "results" / "bench")
    parser.add_argument("--idle-seconds", type=float, default=20, help="watch the idle network this long first, to report net CPU (0 skips)")
    args = parser.parse_args()
    print(f"bench on {CHANNEL} via {args.gateway}")
    baseline = Monitor.idle_baseline(CHANNEL, args.gateway, args.idle_seconds) if args.idle_seconds else None
    if baseline:
        print(f"  idle network: peers {baseline['peer_cpu_per_s']} CPU-s/s, orderer {baseline['orderer_cpu_per_s']} CPU-s/s")
    for k, tps in enumerate(args.tps):
        if k:
            time.sleep(COOLDOWN_S)
        run_rate(tps, args.seconds, args.gateway, args.workers, args.out, baseline)


if __name__ == "__main__":
    main()
