"""What one run cost in CPU, RAM, GPU and blockchain resources.

    from monitor import Monitor
    with Monitor(channel="swarm-sedge-mlp") as mon:
        ...                                     # train, bench, anything
    result = mon.result(rounds=30, nodes=5, off_chain_bytes_per_round=...)

A background thread samples the machine every `interval` seconds while the block runs
(host CPU %, RAM, GPU utilisation and memory, this process's resident memory with its children,
and the Fabric containers' CPU and memory as `docker stats` sees them). Around the block, when a
channel is given, the gateway's /resources is read twice and the difference is what the run cost
the blockchain layer: CPU seconds of every peer and of the orderer, blocks and transactions of
that chain, and the ledger volumes' growth. The peers' and orderer's own counters miss the
chaincode containers and the gateway, which is why `docker stats` is sampled as well.

Nothing here may break a run: a gateway that is down, a machine without nvidia-smi or a Docker
CLI that is slow leave a message in result()["errors"] and a null in the field it would have
filled.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psutil

from architectures import ledger, load_client_module

cost = load_client_module("cost")
hostmetrics = load_client_module("hostmetrics")

MB = 1024 * 1024
# `docker stats` samples twice a second apart, so one call takes a couple of seconds; it runs
# on its own thread at this period instead of holding up the 1 Hz sampler
CONTAINER_PERIOD_S = 5.0
# where the ledgers live inside the containers (compose.yaml); `docker system df -v`, which
# hostmetrics.volume_metrics uses, walks every volume of every project and takes ~30 s here
LEDGER_PATHS = {"orderer": "/var/hyperledger/production/orderer"}
PEER_LEDGER_PATH = "/var/hyperledger/production"
UNITS = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "KIB": 1024, "MIB": MB, "GIB": 1024 ** 3}


def _stats(values: list[float], digits: int = 1) -> tuple[float | None, float | None]:
    """(mean, peak) of a series, None when it is empty."""
    if not values:
        return None, None
    return round(sum(values) / len(values), digits), round(max(values), digits)


def _group_of(name: str) -> str:
    """Which part of the Fabric deployment a container is."""
    if name.startswith("peer0."):
        return "peers"
    if name.startswith("orderer"):
        return "orderer"
    if name.startswith("sl-ledger"):
        return "chaincode"
    if name.startswith("sl-gateway"):
        return "gateway"
    return "other"


def _bytes_of(text: str) -> float:
    """'123.2MiB' -> bytes."""
    text = text.strip()
    for i, ch in enumerate(text):
        if ch.isalpha():
            return float(text[:i]) * UNITS.get(text[i:].upper(), 1)
    return float(text or 0)


class Monitor:
    """Context manager measuring one run; see the module docstring."""

    def __init__(self, channel: str | None = None, gateway: str = ledger.DEFAULT_URL, interval: float = 1.0,
                 gpu_interval: float = 2.0, containers: bool = True, ledger_size: bool = True,
                 keep_series: bool = False, baseline: dict | None = None) -> None:
        self.channel, self.interval, self.gpu_interval = channel, interval, gpu_interval
        self.baseline = baseline or None             # idle_baseline()'s result, to report net CPU
        self.use_containers, self.use_ledger_size, self.keep_series = containers, ledger_size, keep_series
        self.client = ledger.LedgerClient(gateway, channel=channel, timeout=15.0) if channel else None
        self.errors: dict[str, str] = {}
        self.cpu: list[float] = []
        self.ram_mb: list[float] = []
        self.ram_pct: list[float] = []
        self.gpu_util: list[float] = []
        self.gpu_mem: list[float] = []
        self.rss_mb: list[float] = []
        self.containers: dict[str, dict[str, list[float]]] = {}
        self.series: list[dict] = []
        self.seconds = 0.0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._before = self._after = None
        self._sized_before = self._sized_after = False
        self._t_before = self._t_after = 0.0
        self._running = False

    @classmethod
    def idle_baseline(cls, channel: str, gateway: str = ledger.DEFAULT_URL, seconds: float = 20.0) -> dict:
        """CPU the Fabric nodes burn per second while nothing is running (gossip, leader
        election, garbage collection), measured by watching them idle for `seconds`. Pass the
        result as `baseline=` to the Monitor of a run: its fabric figures then also give the
        net CPU, because on a ten-organization network the idle peers use about as much CPU as
        a light load does, and a run's raw delta would charge that to the blockchain."""
        with cls(channel=channel, gateway=gateway, containers=False, ledger_size=False) as idle:
            time.sleep(seconds)
        fabric = idle.result()["fabric"]
        if not fabric:
            return {}
        window = fabric["window_seconds"]
        return {"seconds": window, "peer_cpu_per_s": round(fabric["peer_cpu_seconds"] / window, 4),
                "orderer_cpu_per_s": round(fabric["orderer_cpu_seconds"] / window, 4),
                "cpu_per_s_by_node": {n: round(v / window, 4) for n, v in fabric["cpu_seconds"].items()}}

    # ---------------------------------------------------------------- lifecycle

    def __enter__(self) -> "Monitor":
        self._process = psutil.Process()
        self._torch_reset()
        self._before, self._sized_before, self._t_before = self._fabric_snapshot(volumes=self.use_ledger_size)
        hostmetrics.cpu_percent()                   # the first reading has no window yet
        self._started = time.perf_counter()
        self._stop.clear()
        self._running = True
        self._threads = [threading.Thread(target=self._host_loop, name="monitor-host", daemon=True)]
        if self.use_containers:
            self._threads.append(threading.Thread(target=self._container_loop, name="monitor-docker", daemon=True))
        for thread in self._threads:
            thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop.set()
        self.seconds = time.perf_counter() - self._started
        # the counters are read before waiting for the samplers: a `docker stats` call that is
        # still running would otherwise stretch the window the CPU seconds are summed over
        if not self.cpu:                            # a run shorter than one interval still gets a reading
            self._sample_host()
        self._after, self._sized_after, self._t_after = self._fabric_snapshot(volumes=self.use_ledger_size)
        for thread in self._threads:
            thread.join(timeout=10)

    # ---------------------------------------------------------------- sampling

    def _host_loop(self) -> None:
        next_gpu = 0.0
        while not self._stop.wait(self.interval):
            try:
                with_gpu = time.perf_counter() >= next_gpu
                if with_gpu:
                    next_gpu = time.perf_counter() + self.gpu_interval
                self._sample_host(with_gpu)
            except Exception as exc:                # a sampler must never take the run down
                self.errors["host"] = f"{type(exc).__name__}: {exc}"

    def _sample_host(self, with_gpu: bool = True) -> None:
        cpu = hostmetrics.cpu_percent()
        memory = psutil.virtual_memory()
        ram = (memory.total - memory.available) / MB
        rss = self._rss_mb()
        self.cpu.append(cpu)
        self.ram_mb.append(ram)
        self.ram_pct.append(memory.percent)
        self.rss_mb.append(rss)
        row = {"t": round(time.perf_counter() - self._started, 1), "cpu_pct": cpu, "ram_mb": round(ram), "rss_mb": round(rss)}
        if with_gpu:
            gpus = self._gpu()
            if gpus:
                self.gpu_util.append(max(g["utilisation_percent"] for g in gpus))
                self.gpu_mem.append(sum(g["memory_used_mb"] for g in gpus))
                row["gpu_util"], row["gpu_mem_mb"] = self.gpu_util[-1], self.gpu_mem[-1]
        if self.keep_series:
            self.series.append(row)

    @staticmethod
    def _gpu() -> list[dict]:
        try:
            return hostmetrics.gpu_metrics()        # [] without a driver, never raises
        except Exception:
            return []

    def _rss_mb(self) -> float:
        """Resident memory of this process and everything it started (torch workers, ...)."""
        total = 0
        try:
            total = self._process.memory_info().rss
            for child in self._process.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except psutil.Error:
                    pass
        except psutil.Error:
            pass
        return total / MB

    def _container_loop(self) -> None:
        while True:
            try:
                self._sample_containers()
            except Exception as exc:
                self.errors["containers"] = f"{type(exc).__name__}: {exc}"
                return                              # no Docker CLI: do not keep failing
            if self._stop.wait(CONTAINER_PERIOD_S):
                return

    def _sample_containers(self) -> None:
        out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                             capture_output=True, text=True, timeout=30, check=True).stdout
        groups: dict[str, list[float]] = {}
        for line in out.splitlines():
            entry = json.loads(line)
            group = _group_of(entry["Name"])
            cpu = float(entry["CPUPerc"].rstrip("%") or 0)
            mem = _bytes_of(entry["MemUsage"].split("/")[0]) / MB
            sums = groups.setdefault(group, [0.0, 0.0])
            sums[0] += cpu
            sums[1] += mem
        for group, (cpu, mem) in groups.items():
            series = self.containers.setdefault(group, {"cpu_pct": [], "mem_mb": []})
            series["cpu_pct"].append(cpu)
            series["mem_mb"].append(mem)

    # ---------------------------------------------------------------- the chain's counters

    def _fabric_snapshot(self, volumes: bool):
        """(cost.Snapshot of the gateway's /resources, whether the ledger sizes were read, when
        the counters were read); (None, False, 0) without a channel or when the gateway does
        not answer."""
        if self.client is None:
            return None, False, 0.0
        try:
            resources = self.client.resources()
            taken = time.perf_counter()              # the CPU counters are as of this moment
            sizes = self._ledger_volumes(resources) if volumes else []
            return cost.Snapshot.take(resources, {"ledger_volumes": sizes}, channel=self.channel), bool(sizes), taken
        except Exception as exc:
            self.errors["fabric"] = f"{type(exc).__name__}: {exc}"
            return None, False, 0.0

    def _ledger_volumes(self, resources: dict) -> list[dict]:
        """Disk used by the orderer's and every peer's ledger, read with `du` inside each
        container (in parallel: a few hundred ms), in the shape cost.Snapshot expects."""
        targets = []
        for node in resources.get("nodes", []):
            if node["name"] == "orderer":
                targets.append(("orderer", "orderer.swarm.local", LEDGER_PATHS["orderer"]))
            elif m := re.fullmatch(r"Org(\d+)MSP", node["name"]):
                targets.append((node["name"], f"peer0.org{m[1]}.swarm.local", PEER_LEDGER_PATH))

        def size(target) -> dict:
            name, container, path = target
            out = subprocess.run(["docker", "exec", container, "du", "-sk", path], capture_output=True,
                                 text=True, timeout=30, check=True).stdout
            return {"name": name, "size_bytes": int(out.split()[0]) * 1024}

        try:
            with ThreadPoolExecutor(max_workers=len(targets) or 1) as pool:
                return list(pool.map(size, targets))
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
            self.errors["ledger_size"] = f"{type(exc).__name__}: {exc}"
            return []

    @staticmethod
    def _torch():
        torch = sys.modules.get("torch")            # only when the run uses it: never import it here
        return torch if torch is not None and torch.cuda.is_available() and torch.cuda.is_initialized() else None

    def _torch_reset(self) -> None:
        torch = self._torch()
        if torch is not None:
            torch.cuda.reset_peak_memory_stats()

    # ---------------------------------------------------------------- the result

    def result(self, rounds: int = 0, nodes: int = 0, off_chain_bytes_per_round: int = 0) -> dict:
        """Everything measured, JSON-safe. `rounds`, `nodes` and `off_chain_bytes_per_round`
        feed cost.measure (per-round and per-transaction costs); leave them 0 to get only the
        totals."""
        self.stop()
        torch = self._torch()
        cpu_mean, cpu_peak = _stats(self.cpu)
        ram_mean, ram_peak = _stats(self.ram_mb, 0)
        gpu_mean, gpu_peak = _stats(self.gpu_util)
        out = {
            "seconds": round(self.seconds, 2),
            "samples": len(self.cpu),
            "interval_s": self.interval,
            "host": {
                "cpu_pct_mean": cpu_mean, "cpu_pct_peak": cpu_peak,
                "ram_mb_mean": ram_mean, "ram_mb_peak": ram_peak, "ram_pct_peak": _stats(self.ram_pct)[1],
                "gpu_util_mean": gpu_mean, "gpu_util_peak": gpu_peak,
                "gpu_mem_mb_peak": _stats(self.gpu_mem, 0)[1],
            },
            "process": {
                "rss_peak_mb": _stats(self.rss_mb)[1],
                "rss_mean_mb": _stats(self.rss_mb)[0],
                "cuda_peak_mb": round(torch.cuda.max_memory_allocated() / MB, 1) if torch is not None else None,
            },
            "fabric": self._fabric(rounds, nodes, off_chain_bytes_per_round),
            "containers": {
                group: {"cpu_pct_mean": _stats(s["cpu_pct"])[0], "cpu_pct_peak": _stats(s["cpu_pct"])[1],
                        "mem_mb_peak": _stats(s["mem_mb"], 0)[1], "samples": len(s["cpu_pct"])}
                for group, s in sorted(self.containers.items())} or None,
            "errors": dict(self.errors),
        }
        if self.keep_series:
            out["series"] = self.series
        return out

    def _fabric(self, rounds: int, nodes: int, off_chain_bytes_per_round: int) -> dict | None:
        before, after = self._before, self._after
        if before is None or after is None:
            return None
        cpu = {name: round(after.cpu_seconds.get(name, 0.0) - value, 2) for name, value in before.cpu_seconds.items()}
        peers = {name: v for name, v in cpu.items() if name != "orderer"}
        sized = self._sized_before and self._sized_after
        window = self._t_after - self._t_before      # between the two reads of the counters
        if not sized:                       # keep cost.measure from reading a missing size as growth
            before.ledger_bytes = after.ledger_bytes = 0
        out = {
            "channel": self.channel,
            "window_seconds": round(window, 2),                  # what the CPU and block deltas span
            "blocks": max(after.blocks - before.blocks, 0.0),
            "transactions": max(after.transactions - before.transactions, 0.0),
            # growth of the orderer's and peers' ledgers on disk; None when either size was unreadable
            "ledger_bytes": max(after.ledger_bytes - before.ledger_bytes, 0) if sized else None,
            "cpu_seconds": cpu,                                  # per peer (OrgNMSP) and the orderer
            "peer_cpu_seconds": round(sum(peers.values()), 2),
            "orderer_cpu_seconds": cpu.get("orderer", 0.0),
            "resident_mb_peak": {name: round(max(v, before.resident_mb.get(name, 0.0)), 1)
                                 for name, v in after.resident_mb.items()},
            "cost": cost.measure(before, after, rounds, nodes, window, off_chain_bytes_per_round),
        }
        if self.baseline:                                     # what the run cost beyond idling
            out["idle_baseline"] = self.baseline
            out["net_peer_cpu_seconds"] = round(max(out["peer_cpu_seconds"] - self.baseline["peer_cpu_per_s"] * window, 0.0), 2)
            out["net_orderer_cpu_seconds"] = round(max(out["orderer_cpu_seconds"] - self.baseline["orderer_cpu_per_s"] * window, 0.0), 2)
        return out
