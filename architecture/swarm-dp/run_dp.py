"""Runner of the swarm-dp study: IoT-23, CICIoT2023 and CICIoMT2024 trained as swarms on Fabric.

    python run_dp.py --dry-run                  # the plan and the run count
    python run_dp.py                            # everything (resumes: finished runs are skipped)
    python run_dp.py --only T2                  # one experiment: T2, T3a or T3b
    python run_dp.py --datasets iot23 --rows 20000 --rounds 2 --results results/smoke

Experiments (every run is one `federation.train` pass: FL and SL merge the same updates, so the
two records must carry the same final hash)
    T2   baseline: dataset x model {mlp, cnn} x aggregation {fedavg, trust}, Dirichlet 0.5
    T3a  data preparation: CNN + FedAvg, partition {iid, dir0.5, dir0.1} x imbalance {none, oversample, weighted}
    T3b  differential privacy: CNN + FedAvg, Dirichlet 0.5, feature DP (paper clip 1.0 and a clip
         matched to the node's data) and update DP, eps in {10, 5, 1, 0.1}, delta 1e-5 (the paper's
         values), then a tuned sweep: feature eps in {1000, 300, 100, 30} with the matched clip, and
         update DP with the noise multiplier z in {0.001, 0.003, 0.01, 0.03} (total eps by RDP)

Files: results/runs/<dataset>/<fl|sl>-<run name>.json. Lanes are one process per (dataset, model),
because a Fabric channel belongs to one dataset and model, at most `--lanes` at a time.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "swarm-ids"))     # federation, architectures, weighting, models, data

DATASETS = ("iot23", "ciciot23", "ciciomt")
CHAIN = {"iot23": "siot23", "ciciot23": "sciciot", "ciciomt": "siomt"}     # swarms.conf names
MODELS = ("mlp", "cnn")
AGGREGATIONS = ("fedavg", "trust")
PARTITIONS = ("iid", "dir0.5", "dir0.1")
IMBALANCES = ("none", "oversample", "weighted")
EPSILONS = (10.0, 5.0, 1.0, 0.1)                 # the paper's
EPSILONS_TUNED = (1000.0, 300.0, 100.0, 30.0)    # feature DP where the data still carries signal
Z_TUNED = (0.001, 0.003, 0.01, 0.03)             # update DP: noise multiplier, sigma = z * clip
DELTA = 1e-5
DEFAULT_ROWS, DEFAULT_ROUNDS, DEFAULT_LANES = 200_000, 20, 2
SEED = 42


@dataclass(frozen=True)
class Job:
    exp: str
    dataset: str
    model: str = "cnn"
    aggregation: str = "fedavg"
    partition: str = "dir0.5"
    imbalance: str = "none"
    dp: tuple = ("none", None, None)       # (mode, epsilon or z, clip): none | feat | upd | updz

    @property
    def dp_name(self) -> str:
        mode, eps, clip = self.dp
        return "none" if mode == "none" else f"{mode}-{'z' if mode == 'updz' else 'eps'}{eps:g}-clip{clip}"

    @property
    def name(self) -> str:
        return f"{self.model}-{self.aggregation}-{self.partition}-{self.imbalance}-{self.dp_name}"

    @property
    def lane(self) -> tuple[str, str]:
        return self.dataset, self.model

    def paths(self, runs: Path) -> dict[str, Path]:
        return {arch: runs / self.dataset / f"{arch}-{self.name}.json" for arch in ("fl", "sl")}


def plan(datasets, only) -> list[Job]:
    jobs: dict[Job, None] = {}              # insertion-ordered set: a cell shared by experiments runs once
    for ds in datasets:
        if "T2" in only:
            for model in MODELS:
                for agg in AGGREGATIONS:
                    jobs[Job("T2", ds, model, agg)] = None
        if "T3a" in only:
            for part in PARTITIONS:
                for imb in IMBALANCES:
                    jobs[Job("T3a", ds, "cnn", "fedavg", part, imb)] = None
        if "T3b" in only:
            for eps in EPSILONS:
                for clip in (1.0, "median"):
                    jobs[Job("T3b", ds, dp=("feat", eps, clip))] = None
                jobs[Job("T3b", ds, dp=("upd", eps, 1.0))] = None
            for eps in EPSILONS_TUNED:
                jobs[Job("T3b", ds, dp=("feat", eps, "median"))] = None
            for z in Z_TUNED:
                jobs[Job("T3b", ds, dp=("updz", z, 1.0))] = None
    return list(jobs)


def _config(job: Job):
    import dp

    mode, eps, clip = job.dp
    if mode == "feat":
        return dp.DPConfig(feature_epsilon=eps, delta=DELTA, feature_clip=clip)
    if mode == "upd":
        return dp.DPConfig(update_epsilon=eps, delta=DELTA, update_clip=clip)
    if mode == "updz":                         # eps field holds the noise multiplier z
        return dp.DPConfig(delta=DELTA, update_clip=clip)
    return dp.DPConfig()


def _total_epsilon(job: Job, rounds: int):
    """Epsilon summed over all rounds by RDP composition (no subsampling): the honest budget of an
    update-DP run. The paper states epsilon per application; a feature-DP run noises the data once."""
    import dp

    mode, v, _ = job.dp
    if mode == "updz":
        return dp.rdp_epsilon(v, rounds, DELTA)
    if mode == "upd":
        return dp.total_epsilon(v, DELTA, rounds)
    return v if mode == "feat" else None


def run_lane(jobs: list[Job], results: str, rows: int, rounds: int, gateway: str, device: str) -> list[str]:
    import federation
    from architectures import CentralServer, FabricSwarm

    import dp
    import dpdata

    results = Path(results)
    runs = results / "runs"
    failures, cache = [], {}
    log_path = results / "logs" / f"{jobs[0].dataset}-{jobs[0].model}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out = log_path.open("a", encoding="utf-8")

    def log(line: str) -> None:
        out.write(line + "\n")
        out.flush()

    for k, job in enumerate(jobs, 1):
        paths = job.paths(runs)
        if all(p.exists() for p in paths.values()):
            continue
        started = time.perf_counter()
        try:
            key = (job.dataset, job.partition)
            if key not in cache:
                cache.clear()
                cache[key] = dpdata.load(job.dataset, job.partition, 5, rows, SEED)
            fed, cfg = cache[key], _config(job)
            hook = None
            if cfg.feature_epsilon is not None:
                fed = dp.apply_feature_dp(fed, cfg, SEED)
            if cfg.update_epsilon is not None:
                hook = dp.UpdatePrivatizer(cfg, len(fed.nodes), SEED)
            elif job.dp[0] == "updz":
                hook = dp.UpdatePrivatizer(cfg, len(fed.nodes), SEED, noise_multiplier=job.dp[1])
            coordinators = [CentralServer(), FabricSwarm(CHAIN[job.dataset], job.model, gateway)]
            records, _ = federation.train(fed, job.model, job.aggregation, job.imbalance, coordinators,
                                          federation.Hyper(rounds=rounds), SEED, device, log, privatize=hook)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            for record in records:
                record.update(experiment=job.exp, dp_mode=job.dp[0], dp_epsilon=job.dp[1], dp_clip=job.dp[2],
                              dp_delta=DELTA, dp_total_epsilon=_total_epsilon(job, rounds), rows_budget=rows, finished=stamp, name=job.name,
                              elapsed_s=round(time.perf_counter() - started, 1))
                path = paths[record["architecture"]]
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(record), encoding="utf-8")
                tmp.replace(path)
            test = records[0]["test"]
            same = records[0]["final_hash"] == records[1]["final_hash"]
            line = (f"[{job.dataset}-{job.model}] {k}/{len(jobs)} {job.exp} {job.name}  macro-F1 "
                    f"{test['macro_f1']:.4f} acc {test['accuracy']:.4f}  FL=SL {same}  "
                    f"{time.perf_counter() - started:.0f}s")
            print(line, flush=True)
            log(line)
            if not same:
                failures.append(f"{job.dataset}/{job.name}: FL and SL differ")
        except Exception as exc:                  # a failed run must not stop the lane
            msg = f"{job.dataset}/{job.name}: {type(exc).__name__}: {exc}"
            print("FAILED " + msg, flush=True)
            log("FAILED " + msg)
            failures.append(msg)
            if len(failures) >= 3 and all(f.startswith(job.dataset) for f in failures[-3:]):
                break
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 1)[1])
    parser.add_argument("--only", nargs="+", choices=("T2", "T3a", "T3b"), default=["T2", "T3a", "T3b"])
    parser.add_argument("--datasets", nargs="+", choices=DATASETS, default=list(DATASETS))
    parser.add_argument("--rows", type=int, default=DEFAULT_ROWS)
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    parser.add_argument("--lanes", type=int, default=DEFAULT_LANES)
    parser.add_argument("--results", type=Path, default=HERE / "results")
    parser.add_argument("--gateway", default="http://127.0.0.1:8899")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    jobs = plan(args.datasets, set(args.only))
    todo = [j for j in jobs if not all(p.exists() for p in j.paths(args.results / "runs").values())]
    lanes: dict[tuple, list[Job]] = {}
    for j in todo:
        lanes.setdefault(j.lane, []).append(j)
    print(f"{len(jobs)} runs planned, {len(jobs) - len(todo)} finished, {len(todo)} to run in {len(lanes)} lanes "
          f"(rows {args.rows:,}, rounds {args.rounds}, {args.lanes} at a time) -> {args.results}", flush=True)
    if args.dry_run or not todo:
        for lane, js in lanes.items():
            print(f"  lane {lane[0]}-{lane[1]:5s} {len(js):3d} runs")
        return
    failures: list[str] = []
    with ProcessPoolExecutor(args.lanes, mp_context=mp.get_context("spawn")) as pool:
        futures = [pool.submit(run_lane, js, str(args.results), args.rows, args.rounds, args.gateway, args.device)
                   for js in lanes.values()]
        for f in futures:
            failures += f.result()
    print(f"done, {len(failures)} failures", flush=True)
    for f in failures[:20]:
        print("  " + f)
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
