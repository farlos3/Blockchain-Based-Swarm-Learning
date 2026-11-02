"""Run the Swarm-IDS experiment grid under FL and under SL on the real Fabric network.

    python run.py --dry-run                         # the plan: runs, lanes, estimated time
    python run.py --experiment E1 E2                # the 48 + 132 FL+SL runs (resumes where it stopped)
    python run.py --experiment E3                   # cost, scaling, load curve: ALONE on the machine
    python run.py --experiment E1 --datasets edge --models mlp --aggregations fedavg --rounds 3
    python run.py --smoke                           # 5,000 rows, 2 rounds, every aggregation -> results/smoke
    python run.py --probe --lanes 2                 # timing probe at the full row budget -> results/probe
    python run.py --check --experiment E1 E2        # no training: which runs are missing, FL = SL, monitor

Experiments (the plan's section 5; every run is a pass of `federation.train`):

    E1   dataset {edge, iomt} x model {mlp, cnn, bilstm, transformer} x aggregation (6),
         partition dir0.5, imbalance none, 5 nodes. FL and SL in one pass.            48 runs
    E2   dataset x partition {iid, dir0.5, dir0.1} x imbalance (4) x aggregation (6), model
         cnn, 5 nodes. FL and SL in one pass. The E1 cell (cnn, dir0.5, none) is shared.
                                                                     144 cells, 132 beyond E1
    E3a  cost: FL-only and SL-only as separate runs, mlp, fedavg and trust, edge, dir0.5,
         none, seeds 1 2 3 (seed = data deal and training).                             12 runs
    E3b  scaling: SL-only, mlp, fedavg, edge, 3 / 5 / 10 nodes (chains sedge3/sedge/sedge10)
    E3c  load curve: bench.py at 5 / 20 / 50 TPS for 60 s
    E3   = E3a + E3b + E3c. They measure cost, so nothing else may run on the network or the
         GPU: they run one after another in a single process, after E1/E2 when both are asked
         for, and the machine is checked for being quiet first (--skip-quiet-check).

Files. results/runs/<dataset>/<arch>-<model>-<partition>-<imbalance>-<aggregation>.json (arch
= fl | sl; one file per coordinator), results/runs/cost/<arch>-<aggregation>-seed<k>.json,
results/runs/scale/sl-nodes<n>.json, results/bench/tps-<n>.json (bench.py). A run is skipped when
all its files exist, so an interrupted grid resumes where it stopped (--force reruns). Each
record is federation.train's record plus: experiment / experiments (the cell belongs to E1, E2
or both), n_nodes (`nodes` is train's per-node list), rows_budget, rows, resources (the
Monitor of the whole run: host, process, fabric of the SL channel; FL and SL records of one pass
carry the same one, since both coordinators ran inside it) and finished / elapsed_s.

Lanes. One lane is one Fabric channel (dataset x model), whose runs go one after another: two
runs on one chain would race for round numbers. Lanes run in parallel processes (--lanes);
the longest lane starts first. In E1+E2 the two cnn lanes hold 72 runs each and the other six
lanes 6 each, so --lanes 3 keeps the six short lanes busy on the third worker while the cnn
lanes run. Logs: results/logs/<dataset>-<model>.log (per round), results/logs/run.log (this
program's own lines). Parallel lanes share the host, so E1/E2 `resources` say how many lanes
were running; only E3 resource figures are clean.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import subprocess
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

# cuBLAS reads this when it starts, so before torch is imported anywhere
os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")

import data
import federation
import models
import weighting
from architectures import CentralServer, FabricSwarm, chain_for, ledger
from federation import Hyper

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"

DATASETS = data.DATASETS
MODELS = tuple(models.ARCHITECTURES)
AGGREGATIONS = weighting.AGGREGATIONS
PARTITIONS = data.PARTITIONS
IMBALANCES = federation.IMBALANCE
NODES = data.NODES
SEED = data.SEED

E1_PARTITION, E1_IMBALANCE = "dir0.5", "none"
E2_MODEL = "cnn"
COST_MODEL, COST_AGGREGATIONS, COST_SEEDS, COST_DATASETS = "mlp", ("fedavg", "trust"), (1, 2, 3), ("edge",)
SCALE_NODES = (3, 5, 10)
BENCH_TPS, BENCH_SECONDS = (5, 20, 50), 60

# ---------------------------------------------------------------- defaults, and how they were chosen
# From the timing probe (`python run.py --probe`; results/probe/probe-*.json), full 500k row budget:
#   seconds per FL+SL round, one lane: mlp 4.7, cnn 6.4-7.0, bilstm 10.5-12.0, transformer 9.4
#   (4.15 s of it is the ledger: two blocks, BatchTimeout 2 s; the rest is training the nodes in turn)
#   same eight probes on 1 / 2 / 3 lanes: 271 s / 214 s / 182 s; the GPU is the shared resource
#   (a heavy run's mean utilisation: 40-68% on 1 lane, 60-87% on 2, 66-98% on 3) and peaks at 4.9 GB with 3 lanes,
#   host RAM at 17.5 GB (13.7 GB with 1) - a 4th lane would not fit the 6 GB card
#   two cnn lanes together do not slow each other (7.0 s/round alone and together): they use the
#   GPU 35% of a round each, and the grid is two 72-run cnn lanes plus six 6-run lanes, so 3 lanes
#   = one worker per cnn lane plus one for all the short lanes (~2.6 h of work, done in ~3 h)
# E1+E2 at rounds 30 / epochs 1 / lanes 3 comes to ~4.9 h (the cnn lanes: 72 runs x ~205 s x 1.2
# while the third lane competes), well inside the ~10 h budget, so the plan's 30 rounds and one
# local epoch are kept.
DEFAULT_ROUNDS = 30
DEFAULT_EPOCHS = 1
DEFAULT_ROWS = data.ROWS
DEFAULT_LANES = 3
STAGGER_S = 25                  # seconds between the first lanes' starts (CUDA + data load peak RAM)
LANE_FAILURES = 3               # consecutive failed runs after which a lane stops
THREADS_PER_LANE = 2            # torch CPU threads: the merges are numpy, the training is on the GPU
# for --dry-run only: seconds per round of one FL+SL pass (train all nodes + both merges + the
# per-round validation) at the full budget, and the fixed cost of a run (model build, CUDA graph,
# test evaluation, monitor start/stop); from the probe. LANE_SLOWDOWN is how much longer a run
# takes with that many lanes running, for the grid's mix (measured: all-heavy mix 1.41 on 2 lanes
# and 1.66 on 3, two cnn lanes 1.0)
SECONDS_PER_ROUND = {"mlp": 4.7, "cnn": 6.75, "bilstm": 11.2, "transformer": 9.45}
RUN_FIXED_S = 3.0
LANE_SLOWDOWN = {1: 1.0, 2: 1.1, 3: 1.2}

# E3 must run alone: no other experiment process, the GPU idle, and the host CPU under
# QUIET_CPU_PCT for QUIET_SECONDS. Measured idle: 17-26% (ten Fabric peers in Docker plus the
# desktop), one training run alone 26-29% mean, so the CPU limit only catches something heavy
# (a data build, a compile); the process list and the GPU are what tell a lane from nothing
QUIET_SECONDS, QUIET_CPU_PCT, QUIET_GPU_PCT = 6.0, 50.0, 10.0
IDLE_SECONDS = 20.0

SMOKE_ROWS, SMOKE_ROUNDS, PROBE_ROUNDS = 5_000, 2, 2
PROBE_STARTED = [0.0]               # when the probe's lanes started: its wall time is the lane throughput


# ================================================================ the plan

@dataclass(frozen=True)
class Job:
    """One pass of federation.train: a cell of the grid and the coordinators it is run under."""
    experiment: str                 # E1 | E2 | E3a | E3b (E1 for a cell both E1 and E2 contain)
    dataset: str
    model: str
    partition: str
    imbalance: str
    aggregation: str
    nodes: int = NODES
    seed: int = SEED
    archs: tuple[str, ...] = ("fl", "sl")

    @property
    def chain(self) -> str:
        return chain_for(self.dataset, self.nodes)

    @property
    def channel(self) -> str:
        return ledger.channel_for(self.chain, self.model)

    @property
    def lane(self) -> str:
        return f"{self.dataset}-{self.model}"

    @property
    def label(self) -> str:
        return (f"{self.experiment} {self.dataset}/{self.model}/{self.partition}/{self.imbalance}/"
                f"{self.aggregation}" + (f"/n{self.nodes}" if self.nodes != NODES or self.experiment == "E3b" else "")
                + (f"/seed{self.seed}" if self.experiment.startswith("E3a") else ""))

    @property
    def experiments(self) -> list[str]:
        """Every experiment whose grid contains this cell."""
        if self.experiment in ("E3a", "E3b"):
            return [self.experiment]
        out = []
        if self.partition == E1_PARTITION and self.imbalance == E1_IMBALANCE:
            out.append("E1")
        if self.model == E2_MODEL:
            out.append("E2")
        return out or [self.experiment]

    def paths(self, runs: Path) -> dict[str, Path]:
        """arch -> where its record goes."""
        out = {}
        for arch in self.archs:
            if self.experiment == "E3a":
                prefix = "" if self.dataset == "edge" else f"{self.dataset}-"
                out[arch] = runs / "cost" / f"{prefix}{arch}-{self.aggregation}-seed{self.seed}.json"
            elif self.experiment == "E3b":
                out[arch] = runs / "scale" / f"{arch}-nodes{self.nodes}.json"
            else:
                out[arch] = runs / self.dataset / (f"{arch}-{self.model}-{self.partition}-"
                                                   f"{self.imbalance}-{self.aggregation}.json")
        return out


def grid_cells(dataset_list, model_list, partition_list, imbalance_list, aggregation_list, experiment: str):
    for d in dataset_list:
        for m in model_list:
            for p in partition_list:
                for i in imbalance_list:
                    for a in aggregation_list:
                        yield Job(experiment, d, m, p, i, a)


def plan_grid(experiments: list[str], args) -> list[Job]:
    """E1 and E2 jobs, each cell once (E1 first), in the order a lane should run them."""
    datasets = args.datasets or list(DATASETS)
    model_list = args.models or list(MODELS)
    aggs = args.aggregations or list(AGGREGATIONS)
    jobs: dict[tuple, Job] = {}
    if "E1" in experiments:
        for job in grid_cells(datasets, model_list, [E1_PARTITION], [E1_IMBALANCE], aggs, "E1"):
            if job.partition in (args.partitions or [job.partition]) and job.imbalance in (args.imbalance or [job.imbalance]):
                jobs[(job.dataset, job.model, job.partition, job.imbalance, job.aggregation)] = job
    if "E2" in experiments and E2_MODEL in model_list:
        for job in grid_cells(datasets, [E2_MODEL], args.partitions or list(PARTITIONS),
                              args.imbalance or list(IMBALANCES), aggs, "E2"):
            jobs.setdefault((job.dataset, job.model, job.partition, job.imbalance, job.aggregation), job)
    # one federation per (dataset, partition) at a time: group the lane's runs by it
    order = lambda j: (j.experiment != "E1", PARTITIONS.index(j.partition), IMBALANCES.index(j.imbalance),
                       AGGREGATIONS.index(j.aggregation))
    return sorted(jobs.values(), key=lambda j: (j.dataset, j.model) + order(j))


def plan_cost(args) -> list[Job]:
    """E3a: FL-only and SL-only as separate runs, interleaved per seed so slow drift of the
    machine falls on both architectures alike."""
    out = []
    for dataset in args.datasets or list(COST_DATASETS):
        for seed in COST_SEEDS:
            for aggregation in COST_AGGREGATIONS:
                for arch in ("fl", "sl"):
                    out.append(Job("E3a", dataset, COST_MODEL, E1_PARTITION, E1_IMBALANCE, aggregation,
                                   seed=seed, archs=(arch,)))
    return out


def plan_scale(args) -> list[Job]:
    return [Job("E3b", "edge", COST_MODEL, E1_PARTITION, E1_IMBALANCE, "fedavg", nodes=n, archs=("sl",))
            for n in SCALE_NODES]


def smoke_jobs() -> list[Job]:
    """Every aggregation once on edge/mlp and once on iomt/cnn. The iomt/cnn set also walks
    through the partitions and imbalance modes, so those paths run once as well."""
    jobs = [Job("E1", "edge", "mlp", E1_PARTITION, E1_IMBALANCE, a) for a in AGGREGATIONS]
    for k, a in enumerate(AGGREGATIONS):
        jobs.append(Job("E2", "iomt", "cnn", PARTITIONS[(k + 1) % 3] if k else E1_PARTITION,
                        IMBALANCES[k % len(IMBALANCES)], a))
    return jobs


def probe_jobs(args) -> list[Job]:
    return [Job("E1", d, m, E1_PARTITION, E1_IMBALANCE, "fedavg")
            for d in args.datasets or DATASETS for m in args.models or MODELS]


def lanes_of(jobs: list[Job]) -> dict[str, list[Job]]:
    out: dict[str, list[Job]] = {}
    for job in jobs:
        out.setdefault(job.lane, []).append(job)
    return out


def estimate_seconds(jobs: list[Job], rounds: int) -> float:
    return sum(rounds * SECONDS_PER_ROUND[j.model] * (1 if len(j.archs) > 1 else 0.85) + RUN_FIXED_S for j in jobs)


def makespan(lane_seconds: list[float], lanes: int) -> float:
    """Longest-first list scheduling of the lanes onto `lanes` workers, each slowed by the contention."""
    slow = LANE_SLOWDOWN.get(lanes, 1.0 + 0.22 * (lanes - 1))
    free = [0.0] * max(1, lanes)
    for seconds in sorted(lane_seconds, reverse=True):
        free[free.index(min(free))] += seconds * slow
    return max(free)


# ================================================================ settings handed to the lane processes

@dataclass
class Settings:
    results: Path
    rows: int
    rounds: int
    epochs: int
    gateway: str
    device: str
    force: bool
    lanes: int = 1                      # lanes running at once (recorded with the resources)
    containers: bool = False            # sample `docker stats` too (E3 only: the cost experiments)
    baseline: dict | None = None        # Monitor.idle_baseline(), E3
    stagger_s: float = 0.0

    @property
    def runs(self) -> Path:
        return self.results / "runs"

    @property
    def logs(self) -> Path:
        return self.results / "logs"


@dataclass
class LaneTask:
    name: str
    jobs: list[Job]
    delay_s: float = 0.0


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    os.replace(tmp, path)               # a half-written record is never mistaken for a finished run


def finished(job: Job, st: Settings) -> bool:
    return all(p.exists() for p in job.paths(st.runs).values())


# ================================================================ one run, one lane

def run_job(job: Job, st: Settings, feds: dict, log) -> dict:
    """Train `job` once under its coordinators and write one record per coordinator."""
    from monitor import Monitor

    key = (job.dataset, job.partition, job.nodes, st.rows, job.seed)
    if key not in feds:
        feds.clear()                                    # one federation at a time: ~100-250 MB each
        feds[key] = data.load(job.dataset, job.partition, job.nodes, st.rows, job.seed)
    fed = feds[key]
    hyper = Hyper(rounds=st.rounds, epochs=st.epochs)
    coordinators = [CentralServer() if arch == "fl" else FabricSwarm(job.chain, job.model, st.gateway)
                    for arch in job.archs]
    started = time.perf_counter()
    with Monitor(channel=job.channel, gateway=st.gateway, containers=st.containers, baseline=st.baseline) as mon:
        records, _ = federation.train(fed, job.model, job.aggregation, job.imbalance, coordinators,
                                      hyper, job.seed, st.device, log)
    off_chain = int(records[-1]["bytes_exchanged"] / max(hyper.rounds, 1))      # the SL record when there is one
    resources = mon.result(rounds=hyper.rounds, nodes=job.nodes, off_chain_bytes_per_round=off_chain)
    resources["concurrent_lanes"] = st.lanes
    elapsed = time.perf_counter() - started
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    paths = job.paths(st.runs)
    for record in records:
        record.update(
            experiment=job.experiments[0], experiments=job.experiments, n_nodes=job.nodes,
            rows_budget=st.rows, rows=sum(n["train"] + n["val"] for n in record["nodes"]),
            resources=resources, elapsed_s=round(elapsed, 2), finished=stamp, channel=job.channel)
        write_json(paths[record["architecture"]], record)
    test = records[0]["test"]
    del fed, records, coordinators
    gc.collect()
    return {"macro_f1": test["macro_f1"], "accuracy": test["accuracy"], "elapsed": elapsed}


def lane_main(task: LaneTask, st: Settings) -> dict:
    """One lane, in its own process: its jobs one after another."""
    import torch

    torch.set_num_threads(THREADS_PER_LANE)
    if task.delay_s:
        time.sleep(task.delay_s)
    st.logs.mkdir(parents=True, exist_ok=True)
    log_file = (st.logs / f"{task.name}.log").open("a", encoding="utf-8")

    def log(line: str) -> None:
        log_file.write(line + "\n")
        log_file.flush()

    def say(line: str) -> None:
        log(line)
        print(f"[{task.name}] {line}", flush=True)

    feds: dict = {}
    done, failed, streak = [], [], 0
    started = time.perf_counter()
    todo = [j for j in task.jobs if st.force or not finished(j, st)]
    log(f"--- lane {task.name}: {len(todo)}/{len(task.jobs)} runs, rows {st.rows}, rounds {st.rounds}, "
        f"epochs {st.epochs}, {time.strftime('%Y-%m-%d %H:%M:%S')}")
    for n, job in enumerate(todo, 1):
        try:
            out = run_job(job, st, feds, log)
            line = (f"{n}/{len(todo)} {job.label:58s} {'+'.join(job.archs):5s} macro-F1 {out['macro_f1']:.4f} "
                    f"acc {out['accuracy']:.4f}  {out['elapsed']:6.0f}s")
            spent = time.perf_counter() - started
            say(line + f"  lane eta {spent / n * (len(todo) - n) / 60:5.1f} min")
            done.append(line)
            streak = 0
        except Exception as exc:        # one run failing must not stop the others: it is redone on the next launch
            streak += 1
            say(f"{n}/{len(todo)} {job.label} FAILED: {type(exc).__name__}: {exc}")
            log(traceback.format_exc())
            failed.append(f"{job.label}: {type(exc).__name__}: {exc}")
            feds.clear()
            gc.collect()
            if streak >= LANE_FAILURES:
                say(f"{streak} runs in a row failed; the lane stops")
                break
        finally:
            if st.device == "cuda":
                torch.cuda.empty_cache()
    log_file.close()
    return {"lane": task.name, "done": len(done), "failed": failed, "seconds": time.perf_counter() - started}


# ================================================================ checks before and after

def require_data(datasets: set[str]) -> None:
    missing = [d for d in sorted(datasets) if not (data.PROCESSED / f"{d}.parquet").exists()]
    if missing:
        sys.exit(f"no processed data for {missing}: run `python data.py prepare` first")
    busy = [p for p in _processes() if "data.py" in p[1] and "prepare" in p[1]]
    if busy:
        sys.exit(f"`data.py prepare` is still running (pid {busy[0][0]}): wait for it before training")


def require_channels(jobs: list[Job], gateway: str) -> None:
    """Stop before anything trains when a swarm has no chain on the network."""
    need = {j.channel for j in jobs if "sl" in j.archs}
    if not need:
        return
    try:
        have = {c["channel"] for c in ledger.LedgerClient(gateway).channels()}
    except Exception as exc:
        sys.exit(f"the gateway at {gateway} does not answer ({type(exc).__name__}: {exc}); "
                 "start the Fabric network and its gateway (poc/sl-fabric/network/network.sh start)")
    missing = sorted(need - have)
    if missing:
        sys.exit(f"no Fabric channel for {', '.join(missing)}: add the swarm to "
                 "poc/sl-fabric/network/swarms.conf and create the channel (./network.sh deploy), "
                 "or train FL only")


def _processes() -> list[tuple[int, str]]:
    import psutil

    out = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if p.info["name"] and p.info["name"].lower().startswith("python"):
                out.append((p.info["pid"], " ".join(p.info["cmdline"] or [])))
        except psutil.Error:
            pass
    return out


def ensure_quiet() -> None:
    """E3 measures what a run costs the host and the network, so nothing else may be running."""
    import psutil

    me = {os.getpid(), os.getppid()}
    others = [(pid, cmd) for pid, cmd in _processes()
              if pid not in me and any(w in cmd for w in ("run.py", "bench.py", "data.py", "federation", "train"))
              and "lsp_server" not in cmd]
    if others:
        sys.exit("other experiment processes are running, E3 must run alone: "
                 + "; ".join(f"pid {pid}: {cmd[-90:]}" for pid, cmd in others[:4])
                 + " (--skip-quiet-check overrides)")
    from monitor import hostmetrics

    psutil.cpu_percent(None)
    cpu, gpu = [], []
    end = time.perf_counter() + QUIET_SECONDS
    while time.perf_counter() < end:
        time.sleep(1.0)
        cpu.append(psutil.cpu_percent(None))
        gpus = hostmetrics.gpu_metrics()
        gpu.append(max((g["utilisation_percent"] for g in gpus), default=0.0))
    print(f"quiet check: host CPU peak {max(cpu):.0f}%, GPU peak {max(gpu):.0f}% over {QUIET_SECONDS:g}s", flush=True)
    if max(cpu) > QUIET_CPU_PCT or max(gpu) > QUIET_GPU_PCT:
        sys.exit(f"the machine is not quiet (host CPU peak {max(cpu):.0f}%, GPU peak {max(gpu):.0f}%): "
                 "E3 must run alone (--skip-quiet-check overrides)")


def check_records(job: Job, runs: Path, want_monitor: bool = True) -> list[str]:
    """Problems with the finished records of a job: [] when it is sound."""
    problems, loaded = [], {}
    for arch, path in job.paths(runs).items():
        if not path.exists():
            problems.append(f"missing {path.relative_to(runs.parent)}")
            continue
        try:
            loaded[arch] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            problems.append(f"unreadable {path.name}: {exc}")
    if len(loaded) == 2 and loaded["fl"]["final_hash"] != loaded["sl"]["final_hash"]:
        problems.append(f"FL and SL final_hash differ: {job.label}")
    for arch, rec in loaded.items():
        if rec.get("n_nodes") != job.nodes or rec.get("aggregation") != job.aggregation:
            problems.append(f"{arch}: record does not match its cell")
        if want_monitor:
            res = rec.get("resources") or {}
            if not res.get("host") or res["host"].get("cpu_pct_mean") is None:
                problems.append(f"{arch}: monitor host fields empty")
            if arch == "sl" or job.experiment in ("E3a", "E3b"):
                fabric = res.get("fabric") or {}
                if not fabric.get("blocks") and arch == "sl":
                    problems.append("sl: monitor saw no blocks")
        if arch == "sl":
            trace = [h["trace"] for h in rec["history"]]
            if not all(t.get("verified") for t in trace):
                problems.append("sl: a round was not verified against the ledger")
            if any(None in t["submit_latency_ms"] or t.get("record_latency_ms") is None for t in trace):
                problems.append("sl: a trace lacks the gateway's latency_ms")
    return problems


def report_checks(jobs: list[Job], runs: Path, label: str) -> int:
    bad, total = 0, 0
    for job in jobs:
        total += 1
        problems = check_records(job, runs)
        if problems:
            bad += 1
            print(f"  {job.label}: " + "; ".join(problems))
    print(f"{label}: {total - bad}/{total} runs complete and consistent")
    return bad


# ================================================================ driving the lanes

def say(results: Path, line: str) -> None:
    print(line, flush=True)
    (results / "logs").mkdir(parents=True, exist_ok=True)
    with (results / "logs" / "run.log").open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {line}\n")


def execute(jobs: list[Job], st: Settings, lanes: int, single: str | None = None) -> list[str]:
    """Run the jobs; lanes are grouped by channel (dataset x model) and run in `lanes` processes,
    the longest first. `single` puts every job in one lane of that name, in order (E3, which
    runs alone and mixes channels). Returns the failures."""
    todo = [j for j in jobs if st.force or not finished(j, st)]
    if not todo:
        say(st.results, "every requested run already has its result (use --force to rerun)")
        return []
    groups = {single: todo} if single else lanes_of(todo)
    tasks = [LaneTask(name, js) for name, js in sorted(groups.items(), key=lambda kv: -estimate_seconds(kv[1], st.rounds))]
    workers = max(1, min(lanes, len(tasks)))
    st.lanes = workers
    for k, task in enumerate(tasks[:workers]):
        task.delay_s = k * st.stagger_s
    say(st.results, f"{len(todo)} runs ({sum(1 for j in todo if len(j.archs) > 1)} FL+SL passes) in {len(tasks)} lanes on "
        f"{workers} workers, rows {st.rows}, rounds {st.rounds}, epochs {st.epochs} -> {st.results}")
    failures: list[str] = []
    started = time.perf_counter()
    if workers == 1:                    # in this process: no pool, so a debugger or Ctrl-C behaves
        for task in tasks:
            out = lane_main(task, st)
            failures += out["failed"]
            say(st.results, f"lane {out['lane']} finished: {out['done']} ok, {len(out['failed'])} failed, "
                            f"{out['seconds'] / 60:.1f} min")
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(lane_main, task, st): task.name for task in tasks}
            for future in as_completed(futures):
                try:
                    out = future.result()
                    failures += out["failed"]
                    say(st.results, f"lane {out['lane']} finished: {out['done']} ok, {len(out['failed'])} failed, "
                                    f"{out['seconds'] / 60:.1f} min")
                except Exception as exc:    # a lane process died (out of memory ...)
                    failures.append(f"lane {futures[future]}: {type(exc).__name__}: {exc}")
                    say(st.results, f"lane {futures[future]} DIED: {type(exc).__name__}: {exc}")
    say(st.results, f"done in {(time.perf_counter() - started) / 60:.1f} min, {len(failures)} failures")
    return failures


def run_bench(args, results: Path) -> int:
    """E3c: bench.py at the offered rates, alone. Its marker file says a clean run finished, because
    the tps-*.json from before E3 (measured while other jobs ran) are still in the folder."""
    out = results / "bench"
    marker = out / ".alone-run"
    if marker.exists() and not args.force:
        say(results, f"E3c: {marker} says the load curve was already measured alone (use --force to redo)")
        return 0
    cmd = [sys.executable, "-X", "utf8", "-u", str(HERE / "bench.py"), "--tps", *[f"{t:g}" for t in args.bench_tps],
           "--seconds", f"{args.bench_seconds:g}", "--gateway", args.gateway, "--out", str(out)]
    say(results, "E3c: " + " ".join(cmd[3:]))
    (results / "logs").mkdir(parents=True, exist_ok=True)
    with (results / "logs" / "bench.log").open("a", encoding="utf-8") as log:
        proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace")
        for line in proc.stdout:
            log.write(line)
            print("[bench] " + line, end="", flush=True)
        code = proc.wait()
    if code == 0:
        marker.write_text(json.dumps({"finished": time.strftime("%Y-%m-%dT%H:%M:%S"), "tps": list(args.bench_tps),
                                      "seconds": args.bench_seconds,
                                      "quiet_check_skipped": bool(args.skip_quiet_check)}), encoding="utf-8")
    return code


# ================================================================ command line

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 1)[1])
    parser.add_argument("--experiment", nargs="+", choices=("E1", "E2", "E3", "E3a", "E3b", "E3c"), default=["E1", "E2"])
    parser.add_argument("--datasets", nargs="+", choices=DATASETS, help="default: both (E3a: edge)")
    parser.add_argument("--models", nargs="+", choices=MODELS, help="default: all four (E2 is cnn only)")
    parser.add_argument("--aggregations", nargs="+", choices=AGGREGATIONS, help="default: all six")
    parser.add_argument("--partitions", nargs="+", choices=PARTITIONS, help="E2 default: all three (E1 is dir0.5 only)")
    parser.add_argument("--imbalance", nargs="+", choices=IMBALANCES, help="E2 default: all four (E1 is none only)")
    parser.add_argument("--rows", type=int, help=f"train+val rows drawn per dataset (default {DEFAULT_ROWS:,})")
    parser.add_argument("--rounds", type=int, help=f"default {DEFAULT_ROUNDS}")
    parser.add_argument("--epochs", type=int, default=DEFAULT_EPOCHS, help="local epochs per round")
    parser.add_argument("--lanes", type=int, default=DEFAULT_LANES, help="E1/E2 lanes (processes) at a time; E3 is always 1")
    parser.add_argument("--device", default="cuda" if _cuda() else "cpu")
    parser.add_argument("--results", type=Path, default=RESULTS, help="where runs/ and logs/ go")
    parser.add_argument("--gateway", default=ledger.DEFAULT_URL)
    parser.add_argument("--force", action="store_true", help="rerun runs that already have their files")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and the run count, train nothing")
    parser.add_argument("--check", action="store_true", help="train nothing: list missing runs, FL = SL mismatches, empty monitors")
    parser.add_argument("--smoke", action="store_true", help=f"every aggregation on edge/mlp and iomt/cnn, {SMOKE_ROWS:,} rows, {SMOKE_ROUNDS} rounds -> results/smoke")
    parser.add_argument("--probe", action="store_true", help=f"{PROBE_ROUNDS} rounds at the full budget per dataset x model, timed -> results/probe")
    parser.add_argument("--bench-tps", type=float, nargs="+", default=list(BENCH_TPS))
    parser.add_argument("--bench-seconds", type=float, default=BENCH_SECONDS)
    parser.add_argument("--idle-seconds", type=float, default=IDLE_SECONDS, help="E3: idle-network baseline length (0 skips)")
    parser.add_argument("--skip-quiet-check", action="store_true", help="E3: do not insist on a quiet machine")
    args = parser.parse_args()

    special = "smoke" if args.smoke else "probe" if args.probe else None
    results = args.results if not special else RESULTS / special
    rows = args.rows or (SMOKE_ROWS if args.smoke else DEFAULT_ROWS)
    rounds = args.rounds or (SMOKE_ROUNDS if args.smoke else PROBE_ROUNDS if args.probe else DEFAULT_ROUNDS)
    experiments = set(args.experiment)
    if "E3" in experiments:
        experiments |= {"E3a", "E3b", "E3c"}

    if args.smoke:
        grid, cost = smoke_jobs(), []
    elif args.probe:
        grid, cost = probe_jobs(args), []
    else:
        grid = plan_grid(sorted(experiments & {"E1", "E2"}), args)
        cost = (plan_cost(args) if "E3a" in experiments else []) + (plan_scale(args) if "E3b" in experiments else [])
    bench = "E3c" in experiments and not special

    if args.dry_run or args.check:
        describe(args, grid, cost, bench, results, rows, rounds)
        if args.check:
            bad = report_checks(grid + cost, results / "runs", "check")
            sys.exit(1 if bad else 0)
        return
    if not grid and not cost and not bench:
        sys.exit("nothing to run: the filters leave no run in the chosen experiments")

    if args.device == "cuda" and not _cuda():
        sys.exit("--device cuda needs a CUDA build of PyTorch: use architecture/centric/.venv/Scripts/python.exe")
    require_data({j.dataset for j in grid + cost})
    require_channels(grid + cost, args.gateway)
    # a smoke test or a probe always reruns: its point is to exercise the current code and clock it
    st = Settings(results, rows, rounds, args.epochs, args.gateway, args.device, args.force or bool(special),
                  stagger_s=STAGGER_S)
    failures: list[str] = []

    if grid:
        PROBE_STARTED[0] = time.perf_counter()
        failures += execute(grid, st, args.lanes)
        if args.smoke:
            bad = report_checks(grid, results / "runs", "smoke check")
            failures += ["smoke check failed"] * bad
        if args.probe:
            write_probe(grid, results, args.lanes, rounds, args.models)
    if cost:
        if not args.skip_quiet_check:
            ensure_quiet()
        st = Settings(results, rows, rounds, args.epochs, args.gateway, args.device, args.force, containers=True)
        if args.idle_seconds:
            from monitor import Monitor

            channel = cost[0].channel
            say(results, f"E3: watching the idle network for {args.idle_seconds:g}s ({channel})")
            st.baseline = Monitor.idle_baseline(channel, args.gateway, args.idle_seconds) or None
            say(results, f"E3: idle baseline {st.baseline}")
        failures += execute(cost, st, 1, single="e3")
    if bench:
        if not args.skip_quiet_check and not cost:
            ensure_quiet()
        if run_bench(args, results):
            failures.append("bench.py failed")
    if failures:
        sys.exit(f"{len(failures)} failures:\n  " + "\n  ".join(failures[:20]))


def _cuda() -> bool:
    import torch

    return torch.cuda.is_available() and torch.cuda.device_count() > 0


def describe(args, grid: list[Job], cost: list[Job], bench: bool, results: Path, rows: int, rounds: int) -> None:
    """--dry-run: what would run, what is already done, how long it should take."""
    runs = results / "runs"
    print(f"results {results}   rows {rows:,}   rounds {rounds}   epochs {args.epochs}   lanes {args.lanes}   "
          f"device {args.device}")
    todo_all = []
    for title, jobs in (("grid (E1/E2)", grid), ("cost / scaling (E3a, E3b)", cost)):
        if not jobs:
            continue
        todo = [j for j in jobs if args.force or not all(p.exists() for p in j.paths(runs).values())]
        todo_all += todo
        by_exp: dict[str, int] = {}
        for j in jobs:
            for e in j.experiments:
                by_exp[e] = by_exp.get(e, 0) + 1
        print(f"{title}: {len(jobs)} runs ({', '.join(f'{e} {n}' for e, n in sorted(by_exp.items()))} cells), "
              f"{len(jobs) - len(todo)} finished, {len(todo)} to run")
    if bench:
        print(f"E3c: bench.py at {', '.join(f'{t:g}' for t in args.bench_tps)} TPS x {args.bench_seconds:g} s "
              f"(+ {IDLE_SECONDS:g} s idle baseline, 10 s cooldowns)")
    lane_seconds = {}
    if grid:
        todo_grid = [j for j in grid if args.force or not all(p.exists() for p in j.paths(runs).values())]
        for name, js in sorted(lanes_of(todo_grid).items(), key=lambda kv: -estimate_seconds(kv[1], rounds)):
            lane_seconds[name] = estimate_seconds(js, rounds)
            print(f"  lane {name:22s} {len(js):3d} runs   ~{lane_seconds[name] / 3600:5.2f} h alone   {js[0].channel}")
    est = makespan(list(lane_seconds.values()), args.lanes) if lane_seconds else 0.0
    cost_todo = [j for j in cost if args.force or not all(p.exists() for p in j.paths(runs).values())]
    est_cost = estimate_seconds(cost_todo, rounds) + (IDLE_SECONDS if cost_todo else 0)
    if bench:
        est_cost += (len(args.bench_tps) * (args.bench_seconds + 25) + IDLE_SECONDS)
    print(f"estimate: grid ~{est / 3600:.1f} h on {min(args.lanes, max(len(lane_seconds), 1))} workers"
          + (f", E3 ~{est_cost / 3600:.1f} h alone" if est_cost else "")
          + f"   (to run: {len(todo_all)} passes)")


def write_probe(jobs: list[Job], results: Path, lanes: int, rounds: int, only_models: list[str] | None) -> None:
    """results/probe/probe-<lanes>lanes-r<rounds>[-models].json: seconds per round of every
    dataset x model, and how long the whole probe took on `lanes` workers."""
    rows = []
    for job in jobs:
        path = job.paths(results / "runs")["sl"]
        if not path.exists():
            continue
        rec = json.loads(path.read_text(encoding="utf-8"))
        hist = rec["history"]
        fl = json.loads(job.paths(results / "runs")["fl"].read_text(encoding="utf-8"))
        sl_coord = hist[-1]["coordination_seconds"]
        fl_coord = fl["history"][-1]["coordination_seconds"]
        train_sum = sum(hist[-1]["train_seconds"])
        res = rec["resources"]
        rows.append({
            "dataset": job.dataset, "model": job.model, "rows": rec["rows"], "rounds": rounds,
            "train_s_per_round_sum": round(train_sum, 3), "train_s_per_round_max": round(hist[-1]["train_wall"], 3),
            "sl_coordination_s_per_round": round(sl_coord, 3), "fl_coordination_s_per_round": round(fl_coord, 4),
            "wall_s_per_round": round(rec["seconds"]["wall"] / rounds, 3), "elapsed_s": rec["elapsed_s"],
            "fixed_s": round(rec["elapsed_s"] - rec["seconds"]["wall"], 1),    # build, graph capture, test, monitor
            "cuda_peak_mb": res["process"]["cuda_peak_mb"], "gpu_mem_mb_peak_all": res["host"]["gpu_mem_mb_peak"],
            "rss_peak_mb": res["process"]["rss_peak_mb"], "gpu_util_mean": res["host"]["gpu_util_mean"],
            "ram_mb_peak": res["host"]["ram_mb_peak"],
        })
    out = results / (f"probe-{lanes}lanes-r{rounds}" + (("-" + "+".join(only_models)) if only_models else "") + ".json")
    write_json(out, {"lanes": lanes, "rounds": rounds, "wall_s": round(time.perf_counter() - PROBE_STARTED[0], 1), "runs": rows})
    print(f"{'dataset':6s} {'model':12s} {'rows':>8s} {'train/rd':>9s} {'SL coord':>9s} {'wall/rd':>8s} {'elapsed':>8s} {'cuda MB':>8s} {'RSS MB':>8s}")
    for r in rows:
        print(f"{r['dataset']:6s} {r['model']:12s} {r['rows']:8d} {r['train_s_per_round_sum']:9.2f} "
              f"{r['sl_coordination_s_per_round']:9.2f} {r['wall_s_per_round']:8.2f} {r['elapsed_s']:8.1f} "
              f"{r['cuda_peak_mb'] or 0:8.0f} {r['rss_peak_mb'] or 0:8.0f}")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
