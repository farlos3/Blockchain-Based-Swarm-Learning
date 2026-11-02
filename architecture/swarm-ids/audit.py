"""On-chain weight audit: can anyone recompute, from the ledger alone, the weights a round's
leader (SL) or server (FL) says it merged with?

    python audit.py                                   # every SL record in results/runs -> results/audit.json
    python audit.py --runs results/smoke/runs         # the smoke runs  -> results/smoke/audit.json
    python audit.py --workers 8 --out some.json

For every round of every SL record the update records and the aggregation record are read back
from the Fabric ledger (through the gateway) and these are checked, each against the chain and
not against the result file's own word:

hash          the aggregated model's hash on the chain is the record's global_hash
leader        the round was closed by the leader the election rule picks, recomputed here
              (sha256("round-N:members") mod N), not read back from the chain's answer
participants  every node's update is on the chain for this round, and the aggregation lists
              exactly those nodes
samples       each update's n_samples, class_counts and size_bytes on the chain are the ones
              the record says the node trained with; the aggregation's total_samples is their sum
info          the weighting `info` on the chain's aggregation record is the record's `info`,
              every update carries this run's tag, and the round's score is the validation macro-F1
weights       the weights recomputed from what the chain holds equal the weights the record used:
                fedavg   n_samples
                perf     val_f1 of each update's signals
                kl       1 / (1 + lambda * kl) of each update's `kl` signal
                trust    T = alpha*P + beta*C + gamma*H, P = val_acc of the update, C from the
                         aggregation's own info (it needs the model bytes, which are not on
                         the chain), H = the previous round's trust read from the previous
                         aggregation record (neutral in a run's first round)
                medians  no weights
              then normalised; the constants come from weighting.py
fl_equal      the FL record of the same pass has the same global_hash and the same info in every
              round (SL-only runs of E3a have an FL-only twin trained separately: the same
              comparison is reported apart as fl_equal_independent)

A weight passes when it is within TOLERANCE of the recomputed one; `exact` counts the rounds
where every bit matched. Results go to audit.json, which report.py turns into section 5.

Needs the Fabric network and gateway up (the records are on the chains the runs wrote to).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import weighting
from architectures import ledger, node_name

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
TOLERANCE = 1e-12            # the largest |recomputed - used| weight a round may show
SCORE_TOLERANCE = 1e-6       # the gateway keeps the score to six decimals
MAX_FAILURES = 100           # failures listed in audit.json (the counts are always complete)

CHECKS = {
    "hash": "the aggregated model's hash on the chain = the record's global_hash",
    "leader": "the round was closed by the leader the sha256 rule elects (recomputed here)",
    "participants": "every node's update and the aggregation's participant list are on the chain",
    "samples": "n_samples, class_counts and size_bytes on the chain = what the node trained with",
    "info": "the aggregation's info on the chain = the record's info; update tags and score match",
    "weights": "the weights recomputed from the chain's values = the weights the record used",
    "fl_equal": "the FL record of the same pass has the same global_hash and info in every round",
}
INDEPENDENT = "fl_equal_independent"
INDEPENDENT_TEXT = "the separately trained FL-only twin (E3a) has the same global_hash and info"

LedgerError = ledger.LedgerError


# ================================================================ the rules, recomputed

def elected(round_num: int, members: list[str]) -> str:
    """The chaincode's election rule (sl-ledger electLeader), recomputed independently."""
    digest = hashlib.sha256(f"round-{round_num}:{','.join(members)}".encode()).hexdigest()
    return members[int(digest, 16) % len(members)]


def normalise(raw: np.ndarray) -> np.ndarray:
    """Scores to weights summing to 1; equal weights if nothing scores above zero."""
    total = raw.sum()
    return raw / total if total > 0 else np.full(len(raw), 1.0 / len(raw))


def expected_info(method: str, metas: list[dict], consistency: list[float] | None,
                  previous: dict | None) -> dict:
    """What the ledger's values say the round's weighting info must be, as plain lists.

    `metas[k]` is {"n_samples", "class_counts", **signals} of node k as the chain holds it,
    `consistency` the aggregation's own C_k (trust only; the model bytes are not on the chain),
    `previous` the info of the previous merged round of the run from the chain (None in the first).
    Returns {"weights": [...], plus the other info fields this method must carry}.
    """
    if method in ("coordmedian", "geomedian"):
        return {"weights": []}
    if method == "fedavg":
        raw = np.array([float(m["n_samples"]) for m in metas])
        extra = {"n_samples": [int(m["n_samples"]) for m in metas]}
    elif method == "perf":
        raw = np.array([max(float(m["val_f1"]), 0.0) for m in metas])
        extra = {"performance": raw.tolist()}
    elif method == "kl":
        kl = np.array([max(float(m["kl"]), 0.0) for m in metas])
        raw = 1.0 / (1.0 + weighting.LAMBDA_KL * kl)
        extra = {"kl": kl.tolist(), "alpha": raw.tolist()}
    elif method == "trust":
        performance = np.array([min(max(float(m["val_acc"]), 0.0), 1.0) for m in metas])
        c = np.array([float(v) for v in (consistency or [])])
        if len(c) != len(metas):
            raise ValueError(f"the aggregation carries {len(c)} consistency values for {len(metas)} nodes")
        before = None if previous is None else previous.get("trust")
        if before is not None and len(before) == len(metas):
            past = np.array([float(t) for t in before])
        else:
            past = np.full(len(metas), weighting.TRUST_NEUTRAL)
        a, b, g = weighting.TRUST_COEFFICIENTS
        raw = a * performance + b * c + g * past
        extra = {"performance": performance.tolist(), "consistency": c.tolist(),
                 "history": past.tolist(), "trust": raw.tolist()}
    else:
        raise ValueError(f"unknown aggregation {method!r}")
    return {"weights": normalise(raw).tolist(), **extra}


def compare(expected: dict, chain: dict) -> tuple[float, bool, list[str]]:
    """(largest absolute difference over the compared lists, whether every bit matched,
    the problems): `expected`'s fields against the chain's info."""
    worst, exact, problems = 0.0, True, []
    for key, want in expected.items():
        have = chain.get(key)
        if have is None or len(have) != len(want):
            problems.append(f"{key}: expected {len(want)} values, the chain has {None if have is None else len(have)}")
            exact = False
            continue
        if not want:
            continue
        diff = float(np.max(np.abs(np.asarray(have, dtype=float) - np.asarray(want, dtype=float))))
        worst = max(worst, diff)
        exact = exact and diff == 0.0
        if diff > TOLERANCE:
            problems.append(f"{key}: largest difference {diff:.3g}")
    weights = chain.get("weights") or []
    if weights and (min(weights) < 0 or abs(sum(weights) - 1.0) > 1e-9):
        problems.append("weights on the chain are negative or do not sum to 1")
    return worst, exact, problems


# ================================================================ reading the chain

class Chain:
    """Cached, retrying reads of the gateway: one config per channel, shared by the threads."""

    def __init__(self, gateway: str) -> None:
        self.gateway = gateway
        self._config: dict[str, dict] = {}
        self._lock = threading.Lock()

    def client(self, channel: str):
        return ledger.LedgerClient(self.gateway, channel=channel, timeout=30.0)

    def members(self, channel: str) -> list[str]:
        with self._lock:
            if channel not in self._config:
                self._config[channel] = self.client(channel).config()
            return self._config[channel]["members"]


def read(call, tries: int = 3):
    """The gateway can drop a request under load: ask again before calling a read failed."""
    for attempt in range(tries):
        try:
            return call()
        except LedgerError as exc:
            if attempt == tries - 1 or "has no aggregation" in str(exc):
                raise
            time.sleep(0.5 * (attempt + 1))


def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True)


# ================================================================ one run

def audit_run(path: Path, chain: Chain) -> dict:
    sl = json.loads(path.read_text(encoding="utf-8"))
    method = sl["aggregation"]
    channel = sl.get("channel") or sl["coordinator"]["channel"]
    tag = f"{sl['dataset']}/{sl['partition']}/{sl['model']}/{sl['imbalance']}/{method}"
    n_nodes = sl.get("n_nodes") or len(sl["nodes"])
    names = [node_name(k) for k in range(n_nodes)]
    twin_path = path.with_name(path.name.replace("sl-", "fl-", 1))
    twin = json.loads(twin_path.read_text(encoding="utf-8")) if twin_path.exists() else None
    separate = bool(twin) and path.parent.name == "cost"       # E3a: FL-only and SL-only trained apart
    fl_check = INDEPENDENT if separate else "fl_equal"

    out = {"file": path.as_posix(), "label": f"{path.parent.name}/{path.name}", "channel": channel,
           "aggregation": method, "rounds": 0, "checks": 0, "failures": [],
           "by_check": defaultdict(lambda: [0, 0]),            # name -> [passed, total]
           "weight_diff": 0.0, "weight_exact": 0, "leaders": Counter(), "members": []}

    def record(name: str, ok: bool, where: str, detail: str = "") -> None:
        out["by_check"][name][1] += 1
        out["checks"] += 1
        if ok:
            out["by_check"][name][0] += 1
        else:
            out["failures"].append(f"{out['label']} {where}: {name}" + (f" ({detail})" if detail else ""))

    client = chain.client(channel)
    try:
        members = chain.members(channel)
    except Exception as exc:                                    # the channel is not on this network
        out["failures"].append(f"{out['label']}: cannot read {channel}: {exc}")
        out["unreadable"] = True
        return finish(out)
    out["members"] = members

    previous: dict | None = None            # info of the previous merged round, as the chain holds it
    if twin and len(twin["history"]) != len(sl["history"]):
        record(fl_check, False, "history", f"{len(twin['history'])} FL rounds, {len(sl['history'])} SL rounds")
    for i, h in enumerate(sl["history"]):
        n = h["trace"]["chain_round"]
        where = f"round {h['round']} (chain {n})"
        try:
            agg = read(lambda: client.aggregation(n))
            rows = read(lambda: client.round_updates(n))
        except Exception as exc:
            record("hash", False, where, f"cannot read the round: {exc}")
            previous = None
            continue
        out["rounds"] += 1
        updates = {u["node_id"]: u for u in rows}
        out["leaders"][agg["aggregator"]] += 1

        # -- hash, leader, participants
        record("hash", agg["aggregated_hash"] == h["global_hash"], where)
        want = elected(n, members)
        record("leader", agg["aggregator"] == want == h["trace"]["leader"], where,
               f"elected {want}, chain {agg['aggregator']}, record {h['trace']['leader']}")
        record("participants", sorted(agg["participants"]) == sorted(names) == sorted(updates), where,
               f"chain {sorted(updates)}, aggregation {sorted(agg['participants'])}")

        # -- the nodes' own records: samples, class counts, size, tag, signals
        metas, tags_ok, samples_ok = [], True, True
        for k, name in enumerate(names):
            up = updates.get(name)
            if up is None:
                samples_ok = False
                continue
            try:
                payload = json.loads(up["model"])
                meta = {"n_samples": int(up["n_samples"]), "class_counts": payload["class_counts"],
                        **payload["signals"]}
                tags_ok = tags_ok and payload["run"] == tag
            except (ValueError, KeyError, TypeError):
                samples_ok, tags_ok = False, False
                continue
            samples_ok = (samples_ok and up["n_samples"] == sl["nodes"][k]["train"]
                          and payload["class_counts"] == sl["nodes"][k]["class_counts"]
                          and up["size_bytes"] == sl["model_bytes"])
            metas.append(meta)
        samples_ok = (samples_ok and len(metas) == n_nodes
                      and agg["total_samples"] == sum(m["n_samples"] for m in metas))
        record("samples", samples_ok, where)

        # -- the info on the chain, and the score
        try:
            on_chain = json.loads(agg["model"])
            info_ok = (on_chain.get("run") == tag and canon(on_chain.get("info")) == canon(h["info"]))
        except (ValueError, TypeError, AttributeError):
            on_chain, info_ok = {}, False
        info = on_chain.get("info") or {}
        record("info", info_ok and tags_ok and abs(agg["accuracy"] - h["val_macro_f1"]) <= SCORE_TOLERANCE, where,
               "" if info_ok else "the info differs from the record's")

        # -- the weights, from the chain's values only
        if len(metas) == n_nodes and info:
            try:
                expected = expected_info(method, metas, info.get("consistency"), previous if i else None)
                worst, exact, problems = compare(expected, info)
                if info.get("method") != method:
                    problems.append(f"info.method is {info.get('method')!r}")
                if method == "trust":
                    c = info.get("consistency") or []
                    if any(not 0.0 <= float(v) <= 1.0 for v in c):
                        problems.append("a consistency value is outside [0, 1]")
                if i and method == "trust" and previous is None:
                    problems.append("the previous aggregation is not this run's")
                out["weight_diff"] = max(out["weight_diff"], worst)
                out["weight_exact"] += bool(exact and not problems)
                record("weights", not problems, where, "; ".join(problems))
            except (ValueError, KeyError, TypeError) as exc:
                record("weights", False, where, f"{type(exc).__name__}: {exc}")
        else:
            record("weights", False, where, "the nodes' records or the aggregation's info are incomplete")
        previous = on_chain.get("info") if on_chain.get("run") == tag else None

        # -- FL = SL
        if twin and i < len(twin["history"]):
            f = twin["history"][i]
            ok = f["global_hash"] == h["global_hash"] and canon(f["info"]) == canon(h["info"])
            record(fl_check, ok, where)
    if twin:
        record(fl_check, twin["final_hash"] == sl["final_hash"], "final model")
    return finish(out)


def finish(out: dict) -> dict:
    out["by_check"] = {k: list(v) for k, v in out["by_check"].items()}
    out["failed"] = sum(total - passed for passed, total in out["by_check"].values()) + (1 if out.get("unreadable") else 0)
    return out


# ================================================================ the grid

def audit(runs: Path, gateway: str, workers: int, limit: int | None = None, log=print) -> dict:
    files = sorted(runs.rglob("sl-*.json"))
    if not files:
        raise FileNotFoundError(f"no SL records in {runs}")
    if limit:
        files = files[:limit]
    chain = Chain(gateway)
    done = [0]

    def one(path: Path) -> dict:
        result = audit_run(path, chain)
        done[0] += 1
        if done[0] % 20 == 0 or done[0] == len(files):
            log(f"  audited {done[0]}/{len(files)} runs")
        return result

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        runs_out = list(pool.map(one, files))

    by_check: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    per_agg: dict[str, dict] = {}
    rotation: dict[str, dict] = {}
    for r in runs_out:
        for name, (passed, total) in r["by_check"].items():
            by_check[name][0] += passed
            by_check[name][1] += total
        a = per_agg.setdefault(r["aggregation"], {"runs": 0, "rounds": 0, "checks": 0, "failed": 0,
                                                  "weights_max_abs_diff": 0.0, "weights_exact_rounds": 0})
        a["runs"] += 1
        a["rounds"] += r["rounds"]
        a["checks"] += r["checks"]
        a["failed"] += r["failed"]
        a["weights_max_abs_diff"] = max(a["weights_max_abs_diff"], r["weight_diff"])
        a["weights_exact_rounds"] += r["weight_exact"]
        entry = rotation.setdefault(r["channel"], {"members": len(r["members"]), "led": Counter()})
        entry["led"].update(r["leaders"])
    failures = [f for r in runs_out for f in r["failures"]]
    names = dict(CHECKS)
    if INDEPENDENT in by_check:
        names[INDEPENDENT] = INDEPENDENT_TEXT
    return {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S"), "seconds": round(time.perf_counter() - started, 1),
        "gateway": gateway, "runs_dir": (runs.relative_to(HERE) if runs.is_relative_to(HERE) else runs).as_posix(),
        "runs": len(runs_out), "rounds": sum(r["rounds"] for r in runs_out),
        "checks": sum(r["checks"] for r in runs_out), "failed": sum(r["failed"] for r in runs_out),
        "check_names": names,
        "by_check": {k: {"passed": v[0], "total": v[1]} for k, v in by_check.items()},
        "constants": {"lambda_kl": weighting.LAMBDA_KL, "trust_coefficients": list(weighting.TRUST_COEFFICIENTS),
                      "trust_neutral": weighting.TRUST_NEUTRAL, "tolerance": TOLERANCE},
        "per_aggregation": {a: per_agg[a] for a in weighting.AGGREGATIONS if a in per_agg},
        "rotation": {ch: {"members": e["members"], "leaders": len(e["led"]), "led": dict(e["led"])}
                     for ch, e in sorted(rotation.items())},
        "failures": failures[:MAX_FAILURES], "failures_total": len(failures),
        "per_run": [{"run": r["label"], "channel": r["channel"], "aggregation": r["aggregation"],
                     "rounds": r["rounds"], "failed": r["failed"]} for r in runs_out],
    }


def lower_priority() -> None:
    """The audit may run while a grid trains: do not compete with it for the CPU."""
    try:
        import psutil

        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Recompute every SL round's weights from the Fabric ledger.",
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=__doc__.split("\n\n", 1)[1])
    parser.add_argument("--runs", type=Path, default=RESULTS / "runs", help="folder searched for sl-*.json")
    parser.add_argument("--out", type=Path, help="default: audit.json beside the runs folder")
    parser.add_argument("--gateway", default=ledger.DEFAULT_URL)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--limit", type=int, help="audit only the first N records (a quick look)")
    args = parser.parse_args()
    lower_priority()
    runs = args.runs.resolve()
    out = (args.out or runs.parent / "audit.json").resolve()
    print(f"auditing the SL records in {runs} against {args.gateway}")
    try:
        result = audit(runs, args.gateway, args.workers, args.limit)
    except FileNotFoundError as exc:
        sys.exit(str(exc))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(f"{result['runs']} runs, {result['rounds']} rounds, {result['checks']} checks, "
          f"{result['failed']} failed -> {out}")
    for name, c in result["by_check"].items():
        print(f"  {name:22s} {c['passed']}/{c['total']}")
    for a, s in result["per_aggregation"].items():
        print(f"  {a:12s} {s['runs']:4d} runs {s['rounds']:5d} rounds  max |dw| {s['weights_max_abs_diff']:.2e}  "
              f"bit-exact {s['weights_exact_rounds']}/{s['rounds']}")
    for f in result["failures"][:10]:
        print("  FAIL", f)
    sys.exit(1 if result["failed"] else 0)


if __name__ == "__main__":
    main()
