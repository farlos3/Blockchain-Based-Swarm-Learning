"""Turn the Swarm-IDS result files into results/REPORT.md (Thai) and results/figures/*.png.

    python report.py                                    # results/runs, results/bias, results/bench, results/audit.json
    python report.py --results results/smoke --runs results/smoke/runs --bias results/bias --bench results/bench
    python report.py --no-plan-import                   # do not import run.py (and torch) for the expected-run counts

Every number in the report is read from files: the run records (run.py), the bias audit
(bias.py), the load curve (bench.py) and the ledger audit (audit.py). Nothing is typed in except
the text around them and the formulas' constants, which come from weighting.py. It works on a
partial grid: a cell that has no record shows "-", and the header counts how many of the runs
run.py plans exist. The figures carry English labels (the plotting font has no Thai glyphs).

Sections: 1 data and bias (point 1) · 2 E1 aggregation comparison (point 4) ·
3 E2 non-IID and imbalance (point 2) · 4 what the blockchain costs (point 3) · 5 the on-chain
weight audit · 6 limitations.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import traceback
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402

import weighting  # noqa: E402  (numpy only: the aggregation names and constants)

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
PREVIOUS_POLICY = HERE / "data" / "work" / "previous-policy"
CONFIGTX = HERE.parents[1] / "poc" / "sl-fabric" / "network" / "configtx.yaml"

AGGS = weighting.AGGREGATIONS
AGG_NAME = {"fedavg": "FedAvg", "perf": "Performance", "kl": "KL", "trust": "Trust",
            "coordmedian": "Coord-median", "geomedian": "Geo-median"}
MODELS = ("mlp", "cnn", "bilstm", "transformer")
MODEL_NAME = {"mlp": "MLP", "cnn": "1D-CNN", "bilstm": "BiLSTM", "transformer": "Transformer"}
DATASETS = ("edge", "iomt")
DATASET_NAME = {"edge": "Edge-IIoTset", "iomt": "CICIoMT2024"}
PARTITIONS = ("iid", "dir0.5", "dir0.1")
IMBALANCES = ("none", "oversample", "weighted", "focal")
E1_PARTITION, E1_IMBALANCE, E2_MODEL = "dir0.5", "none", "cnn"
RARE_CLASSES = 3                  # how many of the rarest classes section 3 follows
MIN_CLASS_ROWS = 20               # data.MIN_CLASS_ROWS: a class with fewer rows "does not survive" a rule

# colours: the dataviz skill's reference palette, slots 1-6 in fixed order (validated adjacent
# pairs); the aggregations keep their colour in every figure, and a marker shape of their own
# because three of the slots sit below 3:1 on the surface (identity is never colour alone)
BLUE, ORANGE, AQUA, YELLOW, MAGENTA, GREEN, VIOLET, RED = (
    "#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948")
CATEGORICAL = [BLUE, ORANGE, AQUA, YELLOW, MAGENTA, GREEN, VIOLET, RED]
AGG_COLOR = dict(zip(AGGS, CATEGORICAL))
AGG_MARKER = dict(zip(AGGS, ("o", "s", "^", "D", "v", "P")))
INK, INK2, MUTED, GRID, SURFACE = "#0b0b0b", "#52514e", "#898781", "#e3e2de", "#fcfcfb"
SEQ = LinearSegmentedColormap.from_list("blue", ["#eaf2fd", "#cde2fb", "#9ec5f4", "#6da7ec", "#3987e5",
                                                  "#256abf", "#184f95", "#0d366b"])
SEQ.set_bad("#eeeeea")

DASH = "–"
TEST_SPLIT = {"edge": "20% ท้ายของทุกไฟล์ (ตามเวลา capture)", "iomt": "capture test ทางการ (คนละ capture กับ train)"}


def warn(text: str) -> None:
    print(f"report.py: {text}", file=sys.stderr)


# ================================================================ formatting

def num(x, digits: int = 3) -> str:
    return DASH if x is None or (isinstance(x, float) and not math.isfinite(x)) else f"{x:.{digits}f}"


def pct(x, digits: int = 1) -> str:
    return DASH if x is None or (isinstance(x, float) and not math.isfinite(x)) else f"{100 * x:.{digits}f}%"


def integer(x) -> str:
    return DASH if x is None else f"{int(round(x)):,}"


def signed(x, digits: int = 1) -> str:
    return DASH if x is None else f"{x:+.{digits}f}"


def mean_of(values) -> float | None:
    values = [v for v in values if v is not None and math.isfinite(v)]
    return statistics.fmean(values) if values else None


def span(values, digits: int = 2, scale: float = 1.0) -> str:
    """'mean [min-max]' of a few repeats (the three seeds)."""
    values = [v * scale for v in values if v is not None and math.isfinite(v)]
    if not values:
        return DASH
    if len(values) == 1:
        return f"{values[0]:.{digits}f}"
    return f"{statistics.fmean(values):.{digits}f} [{min(values):.{digits}f}-{max(values):.{digits}f}]"


def percentile(values, q: float) -> float | None:
    values = [v for v in values if v is not None]
    return float(np.percentile(values, q)) if values else None


def table(header: list[str], rows: list[list], align: str | None = None) -> list[str]:
    align = align or "l" + "r" * (len(header) - 1)
    rule = ["---:" if a == "r" else ":---:" if a == "c" else "---" for a in align]
    cell = lambda c: str(c).replace("|", "\\|")                 # a pipe inside a cell would add a column
    lines = ["| " + " | ".join(cell(h) for h in header) + " |", "|" + "|".join(rule) + "|"]
    lines += ["| " + " | ".join(cell(c) for c in row) + " |" for row in rows]
    return lines + [""]


def bold(text: str) -> str:
    return f"**{text}**"


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    except ValueError as exc:
        warn(f"{path} is not readable JSON ({exc})")
        return None


# ================================================================ the plan: how many runs to expect

@dataclass
class PlannedJob:
    """The part of run.Job this report uses, for when run.py cannot be imported."""
    experiment: str
    dataset: str
    model: str
    partition: str
    imbalance: str
    aggregation: str
    nodes: int = 5
    seed: int = 42
    archs: tuple = ("fl", "sl")
    experiments: list = field(default_factory=list)

    def paths(self, runs: Path) -> dict[str, Path]:
        out = {}
        for arch in self.archs:
            if self.experiment == "E3a":
                out[arch] = runs / "cost" / f"{arch}-{self.aggregation}-seed{self.seed}.json"
            elif self.experiment == "E3b":
                out[arch] = runs / "scale" / f"{arch}-nodes{self.nodes}.json"
            else:
                out[arch] = runs / self.dataset / (f"{arch}-{self.model}-{self.partition}-"
                                                   f"{self.imbalance}-{self.aggregation}.json")
        return out


def builtin_plan() -> SimpleNamespace:
    """A copy of run.py's grid, used only when run.py cannot be imported."""
    cells: dict = {}
    for d in DATASETS:
        for m in MODELS:
            for a in AGGS:
                cells[(d, m, E1_PARTITION, E1_IMBALANCE, a)] = PlannedJob("E1", d, m, E1_PARTITION, E1_IMBALANCE, a,
                                                                          experiments=["E1"])
        for p in PARTITIONS:
            for i in IMBALANCES:
                for a in AGGS:
                    key = (d, E2_MODEL, p, i, a)
                    if key in cells:
                        cells[key].experiments.append("E2")
                    else:
                        cells[key] = PlannedJob("E2", d, E2_MODEL, p, i, a, experiments=["E2"])
    cost = [PlannedJob("E3a", "edge", "mlp", E1_PARTITION, E1_IMBALANCE, a, seed=s, archs=(arch,), experiments=["E3a"])
            for s in (1, 2, 3) for a in ("fedavg", "trust") for arch in ("fl", "sl")]
    scale = [PlannedJob("E3b", "edge", "mlp", E1_PARTITION, E1_IMBALANCE, "fedavg", nodes=n, archs=("sl",),
                        experiments=["E3b"]) for n in (3, 5, 10)]
    return SimpleNamespace(grid=list(cells.values()), cost=cost, scale=scale, bench_tps=(5, 20, 50), source="copy")


def get_plan(use_run: bool) -> SimpleNamespace:
    """run.py's own grid when it imports (it pulls in torch, without touching the GPU)."""
    if use_run:
        try:
            import run

            args = SimpleNamespace(datasets=None, models=None, aggregations=None, partitions=None, imbalance=None)
            return SimpleNamespace(grid=run.plan_grid(["E1", "E2"], args), cost=run.plan_cost(args),
                                   scale=run.plan_scale(args), bench_tps=tuple(run.BENCH_TPS), source="run.py")
        except Exception as exc:                        # no torch in this environment, a half-edited run.py ...
            warn(f"run.py could not be imported ({type(exc).__name__}: {exc}); using the built-in copy of its grid")
    return builtin_plan()


# ================================================================ the data

@dataclass
class Data:
    runs_dir: Path
    results: Path
    bias_dir: Path
    bench_dir: Path
    audit_path: Path
    plan: SimpleNamespace
    ev: dict = field(default_factory=dict)         # (arch, dataset, model, partition, imbalance, aggregation) -> record
    cost: list = field(default_factory=list)
    scale: list = field(default_factory=list)
    bench: list = field(default_factory=list)
    bias: dict = field(default_factory=dict)
    processed: dict = field(default_factory=dict)
    previous: dict = field(default_factory=dict)
    audit: dict | None = None

    def rec(self, arch, dataset, model, partition, imbalance, aggregation):
        return self.ev.get((arch, dataset, model, partition, imbalance, aggregation))

    def either(self, dataset, model, partition, imbalance, aggregation):
        """The SL record when there is one, else the FL record: they hold the same model."""
        return (self.rec("sl", dataset, model, partition, imbalance, aggregation)
                or self.rec("fl", dataset, model, partition, imbalance, aggregation))

    def e1(self, dataset, model, aggregation):
        return self.either(dataset, model, E1_PARTITION, E1_IMBALANCE, aggregation)

    def e2(self, dataset, partition, imbalance, aggregation):
        return self.either(dataset, E2_MODEL, partition, imbalance, aggregation)


def load_data(args, plan) -> Data:
    results = args.results.resolve()
    d = Data(args.runs.resolve(), results, (args.bias or results / "bias").resolve(),
             (args.bench or results / "bench").resolve(), (args.audit or results / "audit.json").resolve(), plan)
    for path in sorted(d.runs_dir.rglob("*.json")) if d.runs_dir.exists() else []:
        rel = path.relative_to(d.runs_dir).parts
        record = load_json(path)
        if not isinstance(record, dict) or "architecture" not in record:
            continue
        if rel[0] == "cost":
            d.cost.append(record)
        elif rel[0] == "scale":
            d.scale.append(record)
        elif len(rel) == 2:
            d.ev[(record["architecture"], record["dataset"], record["model"], record["partition"],
                  record["imbalance"], record["aggregation"])] = record
    for path in sorted(d.bench_dir.glob("tps-*.json")) if d.bench_dir.exists() else []:
        b = load_json(path)
        if b:
            b["_file"] = path
            d.bench.append(b)
    d.bench.sort(key=lambda b: b["tps_target"])
    for name in DATASETS:
        d.bias[name] = load_json(d.bias_dir / f"{name}.json")
        d.processed[name] = load_json(HERE / "data" / "processed" / f"{name}.json")
        d.previous[name] = load_json(PREVIOUS_POLICY / f"{name}-bias-previous.json")
    d.audit = load_json(d.audit_path)
    return d


# ================================================================ figures

def style_axes(ax, grid: str = "y") -> None:
    ax.set_facecolor(SURFACE)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=INK2, labelsize=8)
    if grid:
        ax.grid(axis=grid, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.xaxis.label.set_color(INK2)
    ax.yaxis.label.set_color(INK2)


class Figures:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.made: list[str] = []
        folder.mkdir(parents=True, exist_ok=True)

    def save(self, fig, name: str) -> str:
        fig.savefig(self.folder / name, dpi=150, facecolor=SURFACE)
        plt.close(fig)
        self.made.append(name)
        return f"figures/{name}"


def agg_legend(fig, aggs=AGGS, y: float = 0.0, ncol: int = 6) -> None:
    handles = [Line2D([], [], marker=AGG_MARKER[a], color=AGG_COLOR[a], markerfacecolor=AGG_COLOR[a], markersize=7,
                      linewidth=2, label=AGG_NAME[a]) for a in aggs]
    fig.legend(handles=handles, loc="lower center", ncol=ncol, frameon=False, fontsize=8, labelcolor=INK,
               bbox_to_anchor=(0.5, y))


def dotplot(ax, values: dict, models=MODELS, aggs=AGGS, step: float = 0.13) -> None:
    """One dot per (model, aggregation): models on the x axis, the six aggregations side by side."""
    n = len(aggs)
    for j, agg in enumerate(aggs):
        xs, ys = [], []
        for i, m in enumerate(models):
            v = values.get((m, agg))
            if v is not None:
                xs.append(i + (j - (n - 1) / 2) * step)
                ys.append(v)
        ax.scatter(xs, ys, s=38, marker=AGG_MARKER[agg], color=AGG_COLOR[agg], edgecolor=SURFACE, linewidth=0.8,
                   zorder=3)
    ax.set_xticks(range(len(models)), [MODEL_NAME[m] for m in models])
    ax.set_xlim(-0.6, len(models) - 0.4)
    style_axes(ax)


def heatmap(ax, matrix, xlabels, ylabels, vmin: float, vmax: float, fmt: str = "{:.2f}", fontsize: float = 7,
            rotate: int = 0) -> None:
    m = np.ma.masked_invalid(np.asarray(matrix, dtype=float))
    ax.imshow(m, cmap=SEQ, vmin=vmin, vmax=vmax, aspect="auto")
    span_ = max(vmax - vmin, 1e-9)
    for i in range(m.shape[0]):
        for j in range(m.shape[1]):
            if m.mask[i, j]:
                ax.text(j, i, DASH, ha="center", va="center", fontsize=fontsize, color=MUTED)
            else:
                dark = (m[i, j] - vmin) / span_ > 0.55
                ax.text(j, i, fmt.format(m[i, j]), ha="center", va="center", fontsize=fontsize,
                        color="#ffffff" if dark else INK)
    ax.set_xticks(range(len(xlabels)), xlabels, fontsize=fontsize + 0.5, color=INK2, rotation=rotate,
                  ha="right" if rotate else "center")
    ax.set_yticks(range(len(ylabels)), ylabels, fontsize=fontsize + 0.5, color=INK2)
    for side in ax.spines.values():
        side.set_visible(False)
    ax.tick_params(length=0)


def ylim_pad(ax, values, floor=None, ceil=None, pad: float = 0.08) -> None:
    values = [v for v in values if v is not None and math.isfinite(v)]
    if not values:
        return
    lo, hi = min(values), max(values)
    room = max(hi - lo, 0.02) * pad + 0.01
    ax.set_ylim(lo - room if floor is None else floor, hi + room if ceil is None else ceil)


# ================================================================ pairs and the FL = SL check

def equality(d: Data) -> dict:
    """FL and SL of every pass that has both: same final model, same model every round, same
    weighting info, every SL round verified against the ledger."""
    pairs = [(fl, d.rec("sl", *k[1:])) for k, fl in d.ev.items() if k[0] == "fl"]
    pairs = [(fl, sl) for fl, sl in pairs if sl is not None]
    rounds = same_rounds = same_info = 0
    for fl, sl in pairs:
        for a, b in zip(fl["history"], sl["history"]):
            rounds += 1
            same_rounds += a["global_hash"] == b["global_hash"]
            same_info += json.dumps(a["info"], sort_keys=True) == json.dumps(b["info"], sort_keys=True)
    sl_all = [r for k, r in d.ev.items() if k[0] == "sl"]
    sl_rounds = sum(len(r["history"]) for r in sl_all)
    return {"pairs": len(pairs), "same_final": sum(fl["final_hash"] == sl["final_hash"] for fl, sl in pairs),
            "rounds": rounds, "same_rounds": same_rounds, "same_info": same_info,
            "sl_rounds": sl_rounds, "verified": sum(bool(h["trace"].get("verified")) for r in sl_all for h in r["history"]),
            "rejected": sum(r["coordinator"].get("rejected_updates", 0) for r in sl_all)}


def pair_mark(d: Data, dataset, model, aggregation) -> str:
    """'' when FL and SL of an E1 cell agree, ' (FL != SL)' when they do not, ' (SL only)' ..."""
    fl = d.rec("fl", dataset, model, E1_PARTITION, E1_IMBALANCE, aggregation)
    sl = d.rec("sl", dataset, model, E1_PARTITION, E1_IMBALANCE, aggregation)
    if fl and sl:
        return "" if fl["final_hash"] == sl["final_hash"] else " (FL != SL)"
    return " (SL only)" if sl else " (FL only)"


# ================================================================ header and set-up

def progress(d: Data) -> tuple[list[str], dict]:
    def done(job) -> bool:
        return all(p.exists() for p in job.paths(d.runs_dir).values())

    e1 = [j for j in d.plan.grid if "E1" in j.experiments]
    e2 = [j for j in d.plan.grid if "E2" in j.experiments]
    bench_want = [d.bench_dir / f"tps-{t:g}.json" for t in d.plan.bench_tps]
    rows = [("E1", "dataset x model x aggregation, dir0.5, imbalance none (FL+SL ต่อ pass)", len(e1), sum(map(done, e1))),
            ("E2", "1D-CNN, partition x imbalance x aggregation x dataset (FL+SL ต่อ pass)", len(e2), sum(map(done, e2))),
            ("E3a", "FL-only / SL-only แยก run, MLP, fedavg + trust, 3 seed (ไฟล์)", len(d.plan.cost), sum(map(done, d.plan.cost))),
            ("E3b", "SL-only 3 / 5 / 10 node (ไฟล์)", len(d.plan.scale), sum(map(done, d.plan.scale))),
            ("E3c", "bench.py 5 / 20 / 50 TPS (ไฟล์)", len(bench_want), sum(p.exists() for p in bench_want))]
    lines = table(["ชุด", "ขอบเขต", "ที่แผนกำหนด", "มีผลแล้ว"], [[a, b, c, e] for a, b, c, e in rows], "llrr")
    shared = sum(1 for j in d.plan.grid if len(j.experiments) > 1)
    lines += [f"cell ของ E1 กับ E2 ที่เป็นอันเดียวกัน ({shared} pass: 1D-CNN, dir0.5, imbalance none) นับครั้งเดียวในยอดรวม "
              f"รวมทั้งหมด = {len(d.plan.grid)} pass ของ E1/E2 + {len(d.plan.cost)} + {len(d.plan.scale)} + {len(bench_want)} ไฟล์ของ E3", ""]
    grid_have = sum(map(done, d.plan.grid))
    summary = {"total": (grid_have + rows[2][3] + rows[3][3] + rows[4][3], len(d.plan.grid) + rows[2][2] + rows[3][2] + rows[4][2])}
    return lines, summary


def first_record(d: Data):
    for r in list(d.ev.values()) + d.cost + d.scale:
        return r
    return None


def setup_section(d: Data) -> list[str]:
    out = []
    for name in DATASETS:
        r = next((r for k, r in d.ev.items() if k[1] == name), None)
        if r:
            out.append([DATASET_NAME[name], r["n_nodes"], integer(r["rows"]), integer(r["test"]["n"]),
                        r["n_features"], len(r["classes"]), r["rounds"], r["hyper"]["epochs"], r["hyper"]["batch"],
                        r["seed"]])
    if not out:
        return []
    lines = table(["ชุด", "node", "แถวเทรน+val", "แถวทดสอบ", "features", "classes", "rounds", "local epoch", "batch", "seed"],
                  out, "lrrrrrrrrr")
    r = first_record(d)
    rates = ", ".join(f"{MODEL_NAME[m]} {lr:g}" for m, lr in sorted(
        {(k[2], rec["learning_rate"]) for k, rec in d.ev.items()}, key=lambda t: MODELS.index(t[0])))
    return lines + [f"Adam (weight decay {r['hyper']['weight_decay']:g}), learning rate {rates}, focal gamma "
                    f"{r['hyper']['focal_gamma']:g}, validation 10% ต่อ node (stratified), ทุก node เข้าทุกรอบ · "
                    f"ผลทั้งหมดของ E1/E2 เป็น **seed เดียว ({r['seed']})** จึงไม่มีช่วงความเชื่อมั่น "
                    "ส่วนความผันผวนระหว่าง seed วัดไว้ใน E3a (หัวข้อ 4.3)", ""]


# ================================================================ 1. data and bias

def bias_section(d: Data, figs: Figures) -> list[str]:
    out = ["## 1. ข้อมูลและ bias (โจทย์ข้อ 1)", ""]
    have = [n for n in DATASETS if d.bias.get(n)]
    if not have:
        return out + [f"_ยังไม่มีผล bias audit ใน `{d.bias_dir}`: รัน `python bias.py`_", ""]
    out += ["วิธีดึง sample เดิมมี bias สามทาง: **ตัวระบุ** (IP, port, timestamp, checksum, sequence number) "
            "บอกคลาสหรือไฟล์ capture ได้โดยไม่ต้องดูพฤติกรรมของทราฟฟิก · **การสุ่มจาก capture เดียวต่อคลาส** "
            "ทำให้ sample ไม่เป็นตัวแทนของคลาส · **กฎกรอง/dedup** ทำให้บางคลาสหายหรือสัดส่วนเพี้ยน "
            "`bias.py` วัดทั้งสามด้วยตัวเลขก่อนและหลังตัด column (\"ก่อน\" = ทุก column ของ release รวมตัวระบุ, "
            "\"หลัง\" = features ที่โมเดลได้เห็นจริง)", ""]

    # what was done
    rows = []
    for n in have:
        p, b = d.processed.get(n), d.bias[n]
        if not p:
            continue
        removed = b["duplicates"]["duplicate_records_removed"]
        rows.append([DATASET_NAME[n], integer(p["release_rows"]), len(p["classes"]), len(p["dropped"]),
                     len(p.get("derived") or {}), len(p["features"]), integer(removed), TEST_SPLIT.get(n, p["test_split"])])
    if rows:
        out += ["### 1.0 สิ่งที่ `data.py` ทำ", ""]
        out += table(["ชุด", "แถวใน release", "classes", "column ที่ตัด (ตัวระบุ)", "indicator ที่สร้างแทน",
                      "features ที่ใช้", "record ซ้ำที่ลบ", "การแบ่ง test"], rows, "lrrrrrrl")
        out += ["ตัด column ที่ระบุตัวตนของ capture (address, port, timestamp, checksum, raw sequence/ack, stream/transaction id, "
                "payload text) แล้วเก็บเฉพาะสิ่งที่มันบอกเกี่ยวกับพฤติกรรมเป็น indicator หยาบ (protocol flags, หมวดของ service) · "
                "dedup เฉพาะ record ที่ซ้ำ**ทั้งแถวดิบ** (รวมตัวระบุและ timestamp) ไม่ dedup ตาม feature vector · "
                "สุ่มแต่ละคลาสให้ทั่วทุกไฟล์ของคลาสนั้น ตามสัดส่วนจริงของ release พร้อม floor 3,000 แถว/คลาส · "
                "Edge: test = 20% ท้ายของทุกไฟล์ (เรียงตามเวลา capture) · CICIoMT: ใช้ train/test ทางการ (คนละ capture) "
                "แล้วลบแถวใน test ที่ซ้ำกับ train", ""]

    # 1.1 leakage
    out += ["### 1.1 column เดียวบอกคลาสได้แค่ไหน (single-feature leakage)", "",
            "ทดสอบทีละ column: decision tree ลึก 3 ชั้น (8 leaf) ใช้ column นั้นคนเดียว วัด macro-F1 บนแถวที่กันไว้ "
            "ต้นไม้นี้แยก 15–19 คลาสไม่ได้ถ้า column ไม่รั่ว จึงตั้งธงเมื่อ macro-F1 ≥ 0.25, หรือ column เดียวแยกได้ ≥ 2 คลาส "
            "(F1 ≥ 0.90), หรือบอกไฟล์ capture ของแถวได้ดีกว่าเดาเสียงข้างมาก ≥ 0.25 (`file_gain`)", ""]
    rows = []
    for n in have:
        leak = d.bias[n]["leakage"]
        for stage, name in (("before", "ก่อนตัด"), ("after", "หลังตัด")):
            s = leak[stage]
            rows.append([DATASET_NAME[n], name, s["columns"], num(s["max_macro_f1"]), f"`{s['max_feature']}`",
                         len(s["flagged"]), ", ".join(f"`{f}`" for f in s["flagged"][:6]) or DASH])
    out += table(["ชุด", "", "column", "macro-F1 สูงสุดของ column เดียว", "column นั้น", "column ที่ถูกธง", "ชื่อ"],
                 rows, "llrrlrl")
    for n in have:
        flagged = [c for c in d.bias[n]["leakage"]["columns"] if c["flagged"]]
        if flagged:
            out += [f"{DATASET_NAME[n]} ที่ถูกธง: " + "; ".join(
                f"`{c['feature']}` (macro-F1 {c['macro_f1']:.3f}, แยกคลาสได้ {c['classes_identified']}, "
                f"file_gain {num(c['file_gain'], 2)}, {'ตัดแล้ว' if c['kind'] == 'dropped' else 'ยังอยู่'})"
                for c in flagged[:6]), ""]
    for n in have:
        out += [f"![leakage {n}](bias/{n}-leakage.png)", ""]

    # 1.2 fingerprint
    out += ["### 1.2 โมเดลรู้ไหมว่าแถวมาจาก capture ไฟล์ไหน (capture fingerprint)", "",
            "ภายในคลาสเดียวกันที่มีหลายไฟล์ random forest ทายไฟล์จาก feature ได้แค่ไหน ค่าที่รายงานคือ \"lift\" = "
            "ความแม่นยำที่ทายไฟล์ได้ − ความแม่นยำของการเดาไฟล์ที่ใหญ่สุด (0 = ทายไฟล์ไม่ได้เลย) เฉลี่ยต่อคลาส", ""]
    rows = []
    for n in have:
        for scope, s in d.bias[n]["fingerprint"].items():
            label = "ไฟล์ใน sample ที่เทรน" if scope == "pool_files" else "ทุกไฟล์ของ release"
            rows.append([DATASET_NAME[n], label, len(s["classes"]), num(s["mean_lift_before"], 2),
                         num(s["mean_lift_after"], 2)])
    out += table(["ชุด", "ขอบเขต", "classes ที่มีหลายไฟล์", "lift ก่อนตัด", "lift หลังตัด"], rows, "llrrr")
    if "edge" in have:
        k = len(d.bias["edge"]["fingerprint"]["pool_files"]["classes"])
        files = max((c["files"] for c in d.bias["edge"]["fingerprint"]["pool_files"]["classes"].values()), default=0)
        names = ", ".join(d.bias["edge"]["fingerprint"]["pool_files"]["classes"])
        out += [f"Edge: มีหลายไฟล์เฉพาะ {names} ({files} ไฟล์) จึงวัดได้ {k} คลาส ส่วนคลาสโจมตีแต่ละคลาสมาจากไฟล์เดียว "
                "(ไฟล์ = คลาส) การรั่วของ capture ในคลาสเหล่านั้นจึงแสดงเป็นการรั่วของ column เดียวในหัวข้อ 1.1 แทน", ""]
    for n in have:
        out += [f"![fingerprint {n}](bias/{n}-fingerprint.png)", ""]

    # 1.3 duplicates
    out += ["### 1.3 record ซ้ำ และ train กับ test ปนกันไหม", ""]
    rows = []
    for n in have:
        du = d.bias[n]["duplicates"]
        rows.append([DATASET_NAME[n], integer(du["release_rows"]), integer(du["duplicate_records_removed"]),
                     pct(du["duplicate_record_rate"], 3), integer(du.get("test_records_also_in_train_removed")),
                     du["train_test_record_overlap_in_sample"], du["duplicate_records_inside_sample"]])
    out += table(["ชุด", "แถวใน release", "record ซ้ำที่ลบ", "อัตรา", "แถว test ที่ซ้ำกับ train (ลบแล้ว)",
                  "record ที่ train/test ใช้ร่วมกันใน sample", "record ซ้ำภายใน sample"], rows, "lrrrrrr")
    if "edge" in have and not d.bias["edge"]["duplicates"].get("files_where_a_pool_row_is_later_than_a_test_row"):
        out += ["Edge: ในทุกไฟล์ แถวที่เทรนมาก่อนแถวทดสอบในเวลา capture (ตรวจแล้ว ไม่มีไฟล์ที่ฝ่าฝืน)", ""]

    # 1.4 representativeness
    out += ["### 1.4 sample เป็นตัวแทนของ release ไหม (representativeness)", "",
            "(ก) สัดส่วนคลาสของ sample เทียบ release หลัง dedup (total variation, 0 = เท่ากันเป๊ะ; floor ทำให้คลาสหายากถูกยกขึ้นโดยตั้งใจ) "
            "(ข) KS statistic ต่อ feature ระหว่าง sample กับตัวอย่างอ้างอิงขนาดใหญ่ที่สุ่มสม่ำเสมอทุกไฟล์ (20,000 แถว/คลาส) "
            "แสดง median และ max ตาม feature เฉลี่ยต่อคลาส เทียบกับ sample ที่ดึงจาก**ไฟล์เดียว**ของคลาสนั้น "
            "(สิ่งที่การดึงแบบเดิมทำ) ค่าวิกฤต 95% คือระดับที่ต่ำกว่านั้นแยกจากการสุ่มไม่ได้", ""]
    rows = []
    for n in have:
        rep = d.bias[n]["representativeness"]
        for split in ("pool", "test"):
            ours, naive = rep["ks_sample_vs_reference"].get(split, {}), rep["ks_single_file_vs_reference"].get(split, {})
            both = [c for c in naive if c in ours]
            tv = rep["class_shares"][split]["total_variation_dedup_vs_sample"]
            if both:
                rows.append([DATASET_NAME[n], "train/val" if split == "pool" else "test", num(tv, 3), len(both),
                             f"{mean_of([ours[c]['median'] for c in both]):.4f} / {mean_of([ours[c]['max'] for c in both]):.3f}",
                             f"{mean_of([naive[c]['median'] for c in both]):.4f} / {mean_of([naive[c]['max'] for c in both]):.3f}",
                             num(mean_of([ours[c]["critical_95"] for c in both]), 3)])
            else:
                rows.append([DATASET_NAME[n], "train/val" if split == "pool" else "test", num(tv, 3), 0, DASH, DASH, DASH])
    out += table(["ชุด", "split", "TV ของสัดส่วนคลาส", "classes ที่เทียบได้", "sample ของเรา: KS median / max",
                  "ไฟล์เดียว: KS median / max", "ค่าวิกฤต 95%"], rows, "llrrrrr")
    for n in have:
        out += [f"![representativeness {n}](bias/{n}-representativeness.png)", ""]

    # 1.5 vectors
    out += ["### 1.5 จำนวน feature vector ที่ต่างกัน และคลาสที่แยกกันไม่ได้ (เพดานระดับ packet/window)", "",
            "แถวต่างกันแต่ feature vector เหมือนกันหมด โมเดลใดก็แยกไม่ได้ ถ้าอยู่คนละคลาสก็คือ conflict "
            "**สัดส่วน conflict คือเพดานของความแม่นยำระดับ packet**; \"seen\" คือสัดส่วนแถว test ที่มี vector เดียวกันอยู่ใน sample ที่เทรน "
            "(ถ้าสูง ผล test วัดการจำมากกว่าการวางนัยทั่วไป จึงรายงาน `test_unseen` แยกในหัวข้อ 2)", ""]
    for n in have:
        v = d.bias[n]["vectors"]
        out += [f"**{DATASET_NAME[n]}**: {integer(v['totals']['rows'])} แถว มี vector ต่างกันเพียง "
                f"{integer(v['totals']['distinct_vectors'])} ชุด ({pct(v['totals']['distinct_vectors'] / v['totals']['rows'], 2)}) · "
                f"แถวที่ vector ซ้ำกับต่างคลาส {pct(v['totals']['conflict_share'])} · "
                f"แถว test ที่ vector เคยอยู่ใน pool ทั้ง release {pct(v['totals']['test_rows_with_a_seen_vector'])}", ""]
        rows = []
        classes = d.bias[n]["classes"]
        for c in classes:
            rel, strict = v["release"][c], v["strict_rule"]["per_class"][c]
            samp = v["split_overlap_sample"].get(c, {})
            rows.append([c, integer(rel["rows"]), integer(rel["distinct_vectors"]),
                         f"{rel['rows'] / max(rel['distinct_vectors'], 1):,.0f}", pct(rel["conflict_share"]),
                         integer(strict["rows_surviving"]), integer(samp.get("test_rows")), pct(samp.get("seen_any_class"))])
        out += table(["class", "แถวใน release", "vector ต่างกัน", "แถว/vector", "สัดส่วน conflict",
                      "แถวที่เหลือหลังกฎเข้ม", "แถว test ใน sample", "seen"], rows, "lrrrrrrr")
        out += [f"![vectors {n}](bias/{n}-vectors.png)", ""]

    # 1.6 strict rule
    out += ["### 1.6 กฎเดิม (dedup บน vector + ทิ้ง conflict) ทำให้คลาสหาย", "",
            f"กฎเข้ม: dedup บน feature vector แล้วทิ้งแถวที่ vector ซ้ำกับต่างคลาส คลาสที่เหลือน้อยกว่า {MIN_CLASS_ROWS} แถวถือว่าไม่รอด "
            "นโยบายแรกใช้ features ก่อนมี indicator ของ protocol/service จึงทำให้ Edge เหลือ 6/15 คลาส "
            "เมื่อเพิ่ม indicator กฎเดียวกันเหลือ 9/15 และเปลี่ยนเป็น dedup เฉพาะ record ซ้ำทั้งแถว (นโยบายปัจจุบัน) ได้ครบทุกคลาส", ""]
    rows = []
    for n in have:
        v = d.bias[n]["vectors"]
        total = len(d.bias[n]["classes"])
        prev = d.previous.get(n)
        in_sample = sum(1 for c in d.bias[n]["classes"]
                        if d.bias[n]["vectors"]["split_overlap_sample"].get(c, {}).get("test_rows", 0) > 0)
        rows.append([DATASET_NAME[n], f"{len(prev['classes'])}/{total}" if prev else DASH,
                     f"{v['strict_rule']['classes_surviving']}/{total}", integer(v["strict_rule"]["rows_surviving"]),
                     f"{in_sample}/{total}"])
    out += table(["ชุด", "กฎเข้ม + features เดิม (นโยบายแรก)", "กฎเข้ม + indicator protocol/service",
                  "แถวที่เหลือ (กฎเข้ม + indicator)", "คลาสที่มีใน test ของนโยบายปัจจุบัน"], rows, "lrrrr")
    for n in have:
        lost = [c for c, s in d.bias[n]["vectors"]["strict_rule"]["per_class"].items() if s["rows_surviving"] < MIN_CLASS_ROWS]
        if lost:
            out += [f"{DATASET_NAME[n]}: คลาสที่กฎเข้มทำให้หาย: " + ", ".join(
                f"{c} ({d.bias[n]['vectors']['strict_rule']['per_class'][c]['rows_surviving']} แถว)" for c in lost), ""]
        prev = d.previous.get(n)
        if prev and len(prev["classes"]) < len(d.bias[n]["classes"]):
            out += [f"{DATASET_NAME[n]}: นโยบายแรกเหลือ " + ", ".join(prev["classes"]), ""]

    # 1.7 partitions
    out += ["### 1.7 ความเบ้ของการแบ่งข้อมูลให้ node (non-IID)", "",
            "แบ่ง 5 node ด้วย Dirichlet label skew (Hsu et al. 2019) α = 0.5 และ 0.1 เทียบ IID Hellinger distance คือระยะระหว่างสัดส่วนคลาสของ node "
            "กับสัดส่วนรวม (0 = เหมือนกัน, 1 = ไม่ซ้อนกันเลย) แต่ละ node มีแถวขั้นต่ำ 5% ของส่วนแบ่งเท่าๆ กัน", ""]
    rows = []
    for n in have:
        for p in PARTITIONS:
            s = d.bias[n]["partitions"].get(p)
            if not s:
                continue
            rows.append([DATASET_NAME[n], p, f"{integer(min(s['node_rows']))}-{integer(max(s['node_rows']))}",
                         num(s["hellinger_mean"], 3), num(s["hellinger_max"], 3), sum(s["classes_absent_per_node"])])
    out += table(["ชุด", "partition", "แถวต่อ node (ต่ำสุด-สูงสุด)", "Hellinger เฉลี่ย", "Hellinger สูงสุด",
                  "คลาสที่ขาดจาก node (รวมทุก node)"], rows, "llrrrr")
    for n in have:
        for p in ("dir0.5", "dir0.1"):
            if (d.bias_dir / f"{n}-partition-{p}.png").exists():
                out += [f"![partition {n} {p}](bias/{n}-partition-{p}.png)", ""]
    return out


# ================================================================ 2. E1

def e1_values(d: Data, getter) -> dict:
    """(dataset) -> {(model, aggregation): value} over the E1 cells that exist."""
    out = {}
    for ds in DATASETS:
        vals = {}
        for m in MODELS:
            for a in AGGS:
                r = d.e1(ds, m, a)
                v = getter(r) if r else None
                if v is not None:
                    vals[(m, a)] = v
        out[ds] = vals
    return out


def fig_e1_scores(d: Data, figs: Figures) -> str | None:
    full = e1_values(d, lambda r: r["test"]["macro_f1"])
    unseen = e1_values(d, lambda r: r["test_unseen"]["macro_f1"] if r.get("test_unseen") else None)
    sets = [ds for ds in DATASETS if full[ds]]
    if not sets:
        return None
    rows = [("test: all rows", full)] + ([("test_unseen: rows whose vector no node trained on", unseen)]
                                         if any(unseen[ds] for ds in sets) else [])
    fig, axes = plt.subplots(len(rows), len(sets), figsize=(5.4 * len(sets), 3.2 * len(rows) + 0.5), squeeze=False)
    for r, (title, vals) in enumerate(rows):
        for c, ds in enumerate(sets):
            ax = axes[r][c]
            dotplot(ax, vals[ds])
            ax.set_title(f"{DATASET_NAME[ds]}: {title}", fontsize=9, loc="left")
            if c == 0:
                ax.set_ylabel("macro-F1 (0-1; axis not from 0)")
            ylim_pad(ax, list(vals[ds].values()))
    agg_legend(fig, y=0.0)
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    return figs.save(fig, "e1_macro_f1.png")


def fig_e1_worst(d: Data, figs: Figures) -> str | None:
    vals = e1_values(d, lambda r: r["history"][-1]["worst_node_f1"])
    sets = [ds for ds in DATASETS if vals[ds]]
    if not sets:
        return None
    fig, axes = plt.subplots(1, len(sets), figsize=(5.4 * len(sets), 3.5), squeeze=False)
    for c, ds in enumerate(sets):
        ax = axes[0][c]
        dotplot(ax, vals[ds])
        ax.set_title(f"{DATASET_NAME[ds]}: worst node's validation macro-F1, last round", fontsize=9, loc="left")
        if c == 0:
            ax.set_ylabel("macro-F1 of the worst node (0-1)")
        ylim_pad(ax, list(vals[ds].values()))
    agg_legend(fig)
    fig.tight_layout(rect=(0, 0.1, 1, 1))
    return figs.save(fig, "e1_worst_node.png")


def fig_e1_convergence(d: Data, figs: Figures) -> str | None:
    sets = [ds for ds in DATASETS if any(d.e1(ds, m, a) for m in MODELS for a in AGGS)]
    if not sets:
        return None
    fig, axes = plt.subplots(len(sets), len(MODELS), figsize=(3.3 * len(MODELS), 2.7 * len(sets) + 0.6),
                             sharex=True, squeeze=False)
    for r, ds in enumerate(sets):
        for c, m in enumerate(MODELS):
            ax = axes[r][c]
            style_axes(ax)
            ys = []
            for a in AGGS:
                rec = d.e1(ds, m, a)
                if not rec:
                    continue
                x = [h["round"] for h in rec["history"]]
                y = [h["val_macro_f1"] for h in rec["history"]]
                ys += y
                ax.plot(x, y, color=AGG_COLOR[a], linewidth=1.6, marker=AGG_MARKER[a], markersize=3.5,
                        markevery=max(len(x) // 6, 1), markeredgecolor=SURFACE, markeredgewidth=0.5)
            if ys:
                ylim_pad(ax, ys)
            else:
                ax.text(0.5, 0.5, "no run yet", transform=ax.transAxes, ha="center", va="center", fontsize=8.5, color=MUTED)
                ax.set_yticks([])
            ax.set_title(f"{DATASET_NAME[ds]} · {MODEL_NAME[m]}", fontsize=8.5, loc="left")
            if c == 0:
                ax.set_ylabel("validation macro-F1 (0-1)")
            if r == len(sets) - 1:
                ax.set_xlabel("round")
    agg_legend(fig)
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    return figs.save(fig, "e1_convergence.png")


def best_model(d: Data, ds: str) -> str | None:
    scores = {m: mean_of([d.e1(ds, m, a)["test"]["macro_f1"] for a in AGGS if d.e1(ds, m, a)]) for m in MODELS}
    scores = {m: s for m, s in scores.items() if s is not None}
    return max(scores, key=scores.get) if scores else None


def fig_e1_recall(d: Data, figs: Figures, ds: str) -> tuple[str, str, list[str]] | None:
    m = best_model(d, ds)
    if m is None:
        return None
    recs = {a: d.e1(ds, m, a) for a in AGGS if d.e1(ds, m, a)}
    order = sorted(recs, key=lambda a: -recs[a]["test"]["macro_f1"])
    classes = next(iter(recs.values()))["classes"]
    matrix = np.array([[recs[a]["test"]["per_class"][c]["recall"] if recs[a]["test"]["per_class"][c]["support"] else np.nan
                        for a in order] for c in classes])
    labels = [AGG_NAME[a] + ("\n(best)" if i == 0 else "\n(worst)" if i == len(order) - 1 and len(order) > 1 else "")
              for i, a in enumerate(order)]
    fig, ax = plt.subplots(figsize=(1.0 * len(order) + 3.0, 0.3 * len(classes) + 1.5))
    heatmap(ax, matrix, labels, classes, 0.0, 1.0, "{:.2f}", fontsize=7)
    ax.set_title(f"{DATASET_NAME[ds]} · {MODEL_NAME[m]}: per-class recall on the test split "
                 "(columns by macro-F1, best to worst)", fontsize=8.5, loc="left")
    fig.tight_layout()
    return figs.save(fig, f"e1_recall_{ds}.png"), m, order


def fig_weights(d: Data, figs: Figures) -> tuple[str, str, str] | None:
    """How the weights evolve: one cell that has the perf, kl and trust runs."""
    for ds, m in [("edge", "cnn")] + [(a, b) for a in DATASETS for b in MODELS]:
        recs = {a: d.e1(ds, m, a) for a in ("perf", "kl", "trust")}
        if all(recs.values()):
            break
    else:
        have = [(ds, m) for ds in DATASETS for m in MODELS if any(d.e1(ds, m, a) for a in ("perf", "kl", "trust"))]
        if not have:
            return None
        ds, m = have[0]
        recs = {a: d.e1(ds, m, a) for a in ("perf", "kl", "trust")}
    recs = {a: r for a, r in recs.items() if r}
    fed = d.e1(ds, m, "fedavg")
    nodes = len(next(iter(recs.values()))["nodes"])
    fig, axes = plt.subplots(1, len(recs), figsize=(4.0 * len(recs), 3.3), squeeze=False, sharey=True)
    for ax, (a, rec) in zip(axes[0], recs.items()):
        style_axes(ax)
        x = [h["round"] for h in rec["history"]]
        for k in range(nodes):
            y = [h["info"]["weights"][k] for h in rec["history"]]
            ax.plot(x, y, color=CATEGORICAL[k], linewidth=1.6, marker="o", markersize=3, markevery=max(len(x) // 6, 1),
                    markeredgecolor=SURFACE, label=f"node{k + 1}")
            if fed:
                ax.axhline(fed["history"][0]["info"]["weights"][k], color=CATEGORICAL[k], linewidth=0.8, linestyle=":",
                           alpha=0.8)
        ax.set_title(AGG_NAME[a], fontsize=9, loc="left")
        ax.set_xlabel("round")
    axes[0][0].set_ylabel("weight of the node (sums to 1)")
    handles = [Line2D([], [], color=CATEGORICAL[k], linewidth=2, marker="o", markersize=4, label=f"node{k + 1}")
               for k in range(nodes)]
    handles.append(Line2D([], [], color=INK2, linewidth=0.9, linestyle=":", label="FedAvg weight (n_k share)"))
    fig.legend(handles=handles, loc="lower center", ncol=nodes + 1, frameon=False, fontsize=8, labelcolor=INK)
    fig.tight_layout(rect=(0, 0.08, 1, 1))
    return figs.save(fig, "e1_weights.png"), ds, m


def e1_section(d: Data, figs: Figures) -> list[str]:
    out = ["## 2. E1: weighting เทียบกับ FedAvg (โจทย์ข้อ 4)", ""]
    e1_cells = [(ds, m, a) for ds in DATASETS for m in MODELS for a in AGGS if d.e1(ds, m, a)]
    if not e1_cells:
        return out + ["_ยังไม่มีผล E1_", ""]
    out += [f"เทียบ aggregation 6 แบบ (FedAvg, Performance, KL, Trust, Coord-median, Geo-median) บน dataset 2 ชุด × โมเดล 4 แบบ "
            f"ที่ partition {E1_PARTITION}, imbalance {E1_IMBALANCE}, 5 node (มีผล {len(e1_cells)}/48 cell) "
            "FL กับ SL เทรนครั้งเดียวต่อรอบแล้วรวมแยกกัน จึงได้โมเดลเดียวกันทุกบิต: ตัวเลขในหัวข้อนี้เป็นของทั้ง FL และ SL", ""]
    eq = equality(d)
    if eq["pairs"]:
        out += [f"**FL = SL:** {eq['same_final']}/{eq['pairs']} pass โมเดลสุดท้ายเหมือนกันทุกบิต (`final_hash`) · "
                f"{eq['same_rounds']:,}/{eq['rounds']:,} รอบ global model เหมือนกัน · {eq['same_info']:,}/{eq['rounds']:,} รอบ weighting info เหมือนกัน · "
                f"รอบ SL ที่ตรวจ hash กับ ledger ผ่าน {eq['verified']:,}/{eq['sl_rounds']:,} · update ที่ leader ปฏิเสธ {eq['rejected']}", ""]

    out += ["### 2.1 macro-F1 บน test (ค่าสูงสุดของแถวเป็นตัวหนา)", ""]
    wins = Counter()
    for ds in DATASETS:
        rows = []
        for m in MODELS:
            vals = {a: (d.e1(ds, m, a)["test"]["macro_f1"] if d.e1(ds, m, a) else None) for a in AGGS}
            good = {a: v for a, v in vals.items() if v is not None}
            best = max(good, key=good.get) if good else None
            if best and len(good) == len(AGGS):
                wins[best] += 1
            rows.append([MODEL_NAME[m]] + [(bold(num(vals[a])) if a == best else num(vals[a])) + pair_mark(d, ds, m, a) * (vals[a] is not None)
                                           for a in AGGS])
        if any(len(r) > 1 and r[1:] != [DASH] * len(AGGS) for r in rows):
            n_test = next((d.e1(ds, m, a)["test"]["n"] for m in MODELS for a in AGGS if d.e1(ds, m, a)), None)
            out += [f"**{DATASET_NAME[ds]}** (macro-F1 บน test กลาง {integer(n_test)} แถว)", ""]
            out += table(["โมเดล"] + [AGG_NAME[a] for a in AGGS], rows, "l" + "r" * len(AGGS))
    out += ["`–` = ยังไม่มี run (FL = SL เทียบ `final_hash` ต่อ pass; ถ้าต่างจะมีหมายเหตุ `(FL != SL)` ในช่อง)", ""]
    full = sum(wins.values())
    if full:
        out += ["cell ที่ครบทั้ง 6 aggregation: " + ", ".join(f"{AGG_NAME[a]} ชนะ {wins[a]}" for a in AGGS if wins[a]) + f" (จาก {full} cell)", ""]
    f = fig_e1_scores(d, figs)
    if f:
        out += [f"![macro-F1 ต่อ aggregation]({f})", ""]

    # deltas against FedAvg
    cols = [(ds, m) for ds in DATASETS for m in MODELS if d.e1(ds, m, "fedavg")]
    if cols:
        out += ["### 2.2 ต่างจาก FedAvg กี่จุด macro-F1 (aggregation − FedAvg, หน่วย: จุดเปอร์เซ็นต์)", ""]
        rows = []
        for a in AGGS[1:]:
            row = [AGG_NAME[a]]
            diffs = []
            for ds, m in cols:
                r = d.e1(ds, m, a)
                v = 100 * (r["test"]["macro_f1"] - d.e1(ds, m, "fedavg")["test"]["macro_f1"]) if r else None
                diffs.append(v)
                row.append(signed(v))
            row.append(signed(mean_of(diffs)))
            rows.append(row)
        out += table(["aggregation"] + [f"{'Edge' if ds == 'edge' else 'IoMT'} {MODEL_NAME[m]}" for ds, m in cols] + ["เฉลี่ย"],
                     rows, "l" + "r" * (len(cols) + 1))
        seeds = noise_scale(d)
        if seeds:
            out += [f"ผลเป็น seed เดียว ความต่างที่เล็กกว่าความผันผวนระหว่าง seed จึงยังบอกไม่ได้ว่า aggregation ไหนดีกว่า: "
                    f"ใน E3a (MLP, Edge, seed 1-3) macro-F1 ของแบบเดียวกันต่างกันได้สูงสุด {seeds:.1f} จุด", ""]

    # the other metrics, averaged over the models
    out += ["### 2.3 ตัวชี้วัดอื่น เฉลี่ยทุกโมเดล", "",
            "accuracy / balanced accuracy / การตรวจจับแบบ binary (ทุกคลาสที่ไม่ใช่ benign นับเป็น attack: detection rate = recall ของ attack, "
            "FPR = benign ที่ถูกเรียกว่า attack) / macro-F1 ของแถว test ที่ **ไม่มี node ไหนเคยเทรนด้วย vector เดียวกัน** (`test_unseen`) "
            "เทียบกับ macro-F1 ของ test ทั้งหมด / macro-F1 ของ node ที่แย่ที่สุดบน validation ของรอบสุดท้าย (fairness)", ""]
    for ds in DATASETS:
        rows = []
        for a in AGGS:
            rs = [d.e1(ds, m, a) for m in MODELS if d.e1(ds, m, a)]
            if not rs:
                continue
            rows.append([AGG_NAME[a], len(rs), num(mean_of([r["test"]["macro_f1"] for r in rs])),
                         num(mean_of([r["test"]["accuracy"] for r in rs])),
                         num(mean_of([r["test"]["balanced_accuracy"] for r in rs])),
                         num(mean_of([r["test"]["binary"]["detection_rate"] for r in rs])),
                         num(mean_of([r["test"]["binary"]["fpr"] for r in rs]), 4),
                         num(mean_of([r["test_unseen"]["macro_f1"] if r.get("test_unseen") else None for r in rs])),
                         num(mean_of([r["history"][-1]["worst_node_f1"] for r in rs]))])
        if rows:
            out += [f"**{DATASET_NAME[ds]}**", ""]
            out += table(["aggregation", "จำนวนโมเดลที่เฉลี่ย", "macro-F1", "accuracy", "balanced acc", "detection rate", "FPR",
                          "macro-F1 unseen", "worst-node F1"], rows, "lrrrrrrrr")
    rows = []
    for ds in DATASETS:
        for m in MODELS:
            for a in AGGS:
                r = d.e1(ds, m, a)
                if r:
                    t, u = r["test"], r.get("test_unseen")
                    rows.append([DATASET_NAME[ds], MODEL_NAME[m], AGG_NAME[a], num(t["macro_f1"]), num(t["accuracy"]),
                                 num(t["balanced_accuracy"]), num(t["binary"]["detection_rate"]), num(t["binary"]["fpr"], 4),
                                 num(u["macro_f1"]) if u else DASH, integer(u["n"]) if u else DASH,
                                 num(r["history"][-1]["worst_node_f1"])])
    if rows:
        out += ["<details><summary>ตารางเต็มทุก cell ของ E1</summary>", ""]
        out += table(["ชุด", "โมเดล", "aggregation", "macro-F1", "accuracy", "balanced acc", "detection", "FPR",
                      "macro-F1 unseen", "แถว unseen", "worst-node F1"], rows, "lllrrrrrrrr")
        out += ["</details>", ""]
    seen_note = [f"{DATASET_NAME[ds]} {pct(d.bias[ds]['vectors']['totals']['test_rows_with_a_seen_vector'])}"
                 for ds in DATASETS if d.bias.get(ds)]
    if seen_note:
        out += ["สัดส่วนแถว test ที่ vector เคยอยู่ใน pool (ทั้ง release): " + ", ".join(seen_note) +
                " — ยิ่งสูงยิ่งต้องดู `unseen` ประกอบ (หัวข้อ 1.5)", ""]
    f = fig_e1_worst(d, figs)
    if f:
        out += ["### 2.4 ความเป็นธรรมต่อ node (worst-node F1)", "",
                "macro-F1 ของโมเดลรวมบน validation ของแต่ละ node แล้วเอา node ที่แย่ที่สุด (ภายใต้ non-IID แต่ละ node เห็นคลาสไม่ครบ "
                "โมเดลรวมที่ดีต่อ node หนึ่งอาจแย่ต่ออีก node)", "", f"![worst-node F1]({f})", ""]

    out += ["### 2.5 recall ต่อคลาส: aggregation ที่ดีที่สุดกับแย่ที่สุด", ""]
    for ds in DATASETS:
        made = fig_e1_recall(d, figs, ds)
        if made:
            f, m, order = made
            ranking = (f"คอลัมน์เรียงตาม macro-F1 จาก {AGG_NAME[order[0]]} (สูงสุด) ถึง {AGG_NAME[order[-1]]} (ต่ำสุด)"
                       if len(order) > 1 else f"มีผลเพียง {AGG_NAME[order[0]]} จึงยังเทียบไม่ได้")
            out += [f"{DATASET_NAME[ds]}: โมเดลที่ macro-F1 เฉลี่ยสูงสุดคือ {MODEL_NAME[m]}; {ranking}", "",
                    f"![per-class recall {ds}]({f})", ""]
    f = fig_e1_convergence(d, figs)
    if f:
        out += ["### 2.6 การลู่เข้า", "",
                "macro-F1 ของโมเดลรวมบน validation (รวมทุก node) ต่อรอบ", "", f"![convergence]({f})", ""]
        rows = []
        marks = (5, 10, 20)
        for ds in DATASETS:
            for a in AGGS:
                rs = [d.e1(ds, m, a) for m in MODELS if d.e1(ds, m, a)]
                if not rs:
                    continue
                at = lambda r_, k: next((h["val_macro_f1"] for h in r_["history"] if h["round"] == k), None)
                rows.append([DATASET_NAME[ds], AGG_NAME[a]] + [num(mean_of([at(r, k) for r in rs])) for k in marks]
                            + [num(mean_of([r["history"][-1]["val_macro_f1"] for r in rs]))])
        if rows:
            out += table(["ชุด", "aggregation"] + [f"รอบ {k}" for k in marks] + ["รอบสุดท้าย"], rows, "llrrrr")
    made = fig_weights(d, figs)
    if made:
        f, ds, m = made
        out += ["### 2.7 น้ำหนักที่ใช้เปลี่ยนไปอย่างไร", "",
                f"น้ำหนักของแต่ละ node ต่อรอบ ({DATASET_NAME[ds]}, {MODEL_NAME[m]}) เส้นจุดคือน้ำหนักของ FedAvg (สัดส่วน n_k) "
                "ที่ไม่เปลี่ยนตามรอบ; น้ำหนักทั้งหมดอ่านจาก `info` ของ record (ซึ่งอยู่บน ledger ด้วย) · "
                "Performance ตาม val macro-F1 ของ node, KL ลดน้ำหนักของ node ที่ label distribution ต่างจากที่โมเดลรวมทำนาย, "
                "Trust คือ T = αP + βC + γH ปรับตามรอบเพราะ H มาจาก T ของรอบก่อน", "", f"![weights]({f})", ""]
    return out


def noise_scale(d: Data) -> float | None:
    """Largest spread of test macro-F1 (points) across the E3a seeds of one (architecture, aggregation)."""
    groups = defaultdict(list)
    for r in d.cost:
        groups[(r["architecture"], r["aggregation"])].append(r["test"]["macro_f1"])
    spreads = [100 * (max(v) - min(v)) for v in groups.values() if len(v) >= 2]
    return max(spreads) if spreads else None


# ================================================================ 3. E2

def e2_matrix(d: Data, ds: str, agg: str, getter) -> np.ndarray:
    m = np.full((len(PARTITIONS), len(IMBALANCES)), np.nan)
    for i, p in enumerate(PARTITIONS):
        for j, imb in enumerate(IMBALANCES):
            r = d.e2(ds, p, imb, agg)
            if r:
                v = getter(r)
                m[i, j] = np.nan if v is None else v
    return m


def fig_e2_heatmaps(d: Data, figs: Figures, ds: str) -> str | None:
    mats = {a: e2_matrix(d, ds, a, lambda r: r["test"]["macro_f1"]) for a in AGGS}
    finite = np.concatenate([m[np.isfinite(m)] for m in mats.values()])
    if not finite.size:
        return None
    vmin, vmax = float(finite.min()), float(finite.max())
    fig, axes = plt.subplots(2, 3, figsize=(10.5, 5.6))
    for ax, a in zip(axes.flat, AGGS):
        heatmap(ax, mats[a], list(IMBALANCES), list(PARTITIONS), vmin, vmax, "{:.2f}", fontsize=7.5)
        ax.set_title(AGG_NAME[a], fontsize=9, loc="left")
    fig.suptitle(f"{DATASET_NAME[ds]} · {MODEL_NAME[E2_MODEL]}: test macro-F1 (rows: partition, columns: imbalance handling; "
                 f"darker = higher, scale {vmin:.2f}-{vmax:.2f})", fontsize=9, x=0.02, ha="left")
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    return figs.save(fig, f"e2_heatmap_{ds}.png")


def fig_e2_partition(d: Data, figs: Figures) -> str | None:
    sets = [ds for ds in DATASETS if any(d.e2(ds, p, E1_IMBALANCE, a) for p in PARTITIONS for a in AGGS)]
    if not sets:
        return None
    fig, axes = plt.subplots(1, len(sets), figsize=(5.0 * len(sets), 3.6), squeeze=False)
    for ax, ds in zip(axes[0], sets):
        style_axes(ax)
        ys = []
        for a in AGGS:
            y = [(d.e2(ds, p, E1_IMBALANCE, a)["test"]["macro_f1"] if d.e2(ds, p, E1_IMBALANCE, a) else np.nan)
                 for p in PARTITIONS]
            ys += [v for v in y if np.isfinite(v)]
            ax.plot(range(len(PARTITIONS)), y, color=AGG_COLOR[a], marker=AGG_MARKER[a], markersize=5, linewidth=1.8,
                    markeredgecolor=SURFACE)
        ax.set_xticks(range(len(PARTITIONS)), ["IID", "Dirichlet 0.5", "Dirichlet 0.1"])
        ax.set_title(f"{DATASET_NAME[ds]} · {MODEL_NAME[E2_MODEL]}, imbalance none", fontsize=9, loc="left")
        ax.set_ylabel("test macro-F1 (0-1)")
        ylim_pad(ax, ys)
    agg_legend(fig)
    fig.tight_layout(rect=(0, 0.1, 1, 1))
    return figs.save(fig, "e2_partition_effect.png")


def rare_classes(d: Data, ds: str) -> list[str]:
    """The rarest classes of the training data that the test split also holds."""
    r = next((x for k, x in d.ev.items() if k[1] == ds and k[2] == E2_MODEL), None)
    if not r:
        return []
    total = np.sum([n["class_counts"] for n in r["nodes"]], axis=0)
    ranked = [(int(total[i]), c) for i, c in enumerate(r["classes"]) if r["test"]["per_class"][c]["support"] > 0]
    return [c for _, c in sorted(ranked)[:RARE_CLASSES]]


def e2_section(d: Data, figs: Figures) -> list[str]:
    out = ["## 3. E2: non-IID และ imbalance (โจทย์ข้อ 2)", ""]
    cells = [(ds, p, i, a) for ds in DATASETS for p in PARTITIONS for i in IMBALANCES for a in AGGS if d.e2(ds, p, i, a)]
    if not cells:
        return out + ["_ยังไม่มีผล E2_", ""]
    out += [f"{MODEL_NAME[E2_MODEL]} 5 node: partition (IID, Dirichlet 0.5, Dirichlet 0.1) × imbalance handling ระดับ node × aggregation 6 แบบ "
            f"(มีผล {len(cells)}/144 cell) imbalance handling ทำภายใน node ด้วยข้อมูลของ node เอง: "
            "`none` = cross-entropy · `oversample` = สุ่ม batch แบบ class-balanced · `weighted` = CE ถ่วงด้วย 1/n_c ของ node · "
            "`focal` = focal loss (γ = 2)", ""]
    out += ["### 3.1 macro-F1 ของทุก cell", "", "แต่ละ heatmap คือ aggregation หนึ่งแบบ (แถว = partition, คอลัมน์ = imbalance handling, สเกลสีร่วมกันทุกช่องของชุดเดียวกัน)", ""]
    for ds in DATASETS:
        f = fig_e2_heatmaps(d, figs, ds)
        if f:
            out += [f"![E2 heatmap {ds}]({f})", ""]
    f = fig_e2_partition(d, figs)
    if f:
        out += ["### 3.2 aggregation ไหนทนความเบ้ของ label ได้ดีกว่า", "",
                "macro-F1 ที่ imbalance `none` เมื่อ partition เบ้ขึ้น (IID → Dirichlet 0.5 → 0.1)", "", f"![partition effect]({f})", ""]

    out += ["### 3.3 aggregation ที่ดีที่สุดในแต่ละ cell", ""]
    for ds in DATASETS:
        rows, any_ = [], False
        for p in PARTITIONS:
            row = [p]
            for imb in IMBALANCES:
                vals = {a: d.e2(ds, p, imb, a)["test"]["macro_f1"] for a in AGGS if d.e2(ds, p, imb, a)}
                if vals:
                    a = max(vals, key=vals.get)
                    row.append(f"{AGG_NAME[a]} ({vals[a]:.3f})" + ("" if len(vals) == len(AGGS) else f" [{len(vals)}/6]"))
                    any_ = True
                else:
                    row.append(DASH)
            rows.append(row)
        if any_:
            out += [f"**{DATASET_NAME[ds]}** (macro-F1 ในวงเล็บ; `[k/6]` = มีผลแค่ k aggregation)", ""]
            out += table(["partition"] + list(IMBALANCES), rows, "l" + "l" * len(IMBALANCES))

    out += ["### 3.4 imbalance handling ช่วยคลาสหายากไหม", "",
            f"คลาสหายาก = {RARE_CLASSES} คลาสที่มีแถวเทรนน้อยที่สุดและมีใน test; ตัวเลขเป็นค่าเฉลี่ยข้าม aggregation ที่มีผลใน cell นั้น "
            "(recall ของคลาสนั้นบน test กลาง)", ""]
    for ds in DATASETS:
        rare = rare_classes(d, ds)
        if not rare:
            continue
        rows, by_imb = [], defaultdict(list)
        for p in PARTITIONS:
            for imb in IMBALANCES:
                rs = [d.e2(ds, p, imb, a) for a in AGGS if d.e2(ds, p, imb, a)]
                if not rs:
                    continue
                rec = [mean_of([r["test"]["per_class"][c]["recall"] for r in rs]) for c in rare]
                by_imb[imb].append(mean_of(rec))
                rows.append([p, imb, len(rs), num(mean_of([r["test"]["macro_f1"] for r in rs]))]
                            + [num(v) for v in rec] + [num(mean_of(rec))])
        if not rows:
            continue
        out += [f"**{DATASET_NAME[ds]}**", ""]
        out += table(["partition", "imbalance", "aggregation ที่มีผล", "macro-F1"] + [f"recall {c}" for c in rare] + ["recall คลาสหายากเฉลี่ย"],
                     rows, "llrr" + "r" * (len(rare) + 1))
        base = mean_of(by_imb.get("none", []))
        others = {i: mean_of(v) for i, v in by_imb.items() if i != "none" and mean_of(v) is not None}
        if base is not None and others:
            best = max(others, key=others.get)
            out += [f"{DATASET_NAME[ds]}: recall ของคลาสหายากเฉลี่ยทุก partition: " + ", ".join(
                f"{i} {num(mean_of(by_imb[i]))}" for i in IMBALANCES if by_imb.get(i)) +
                f" → วิธีที่ให้ค่าสูงสุดคือ `{best}` ({signed(100 * (others[best] - base))} จุดเทียบ `none`)", ""]
    return out


# ================================================================ 4. what the blockchain costs

STAGES = [("train", "local training (slowest node)", BLUE), ("submit", "submit updates (concurrent tx)", ORANGE),
          ("visible", "wait for the block to reach the reader", AQUA), ("record", "record aggregation (tx)", YELLOW),
          ("verify", "read back and verify", MAGENTA), ("other", "merge, election, ledger reads", MUTED)]


def breakdown(rec: dict) -> dict:
    """Mean seconds per round of one SL record, by what the time was spent on."""
    tr = [h["trace"] for h in rec["history"]]
    mean = lambda key: statistics.fmean(t.get(key, 0.0) for t in tr)
    coord = statistics.fmean(h["coordination_seconds"] for h in rec["history"])
    parts = {"train": statistics.fmean(h["train_wall"] for h in rec["history"]), "submit": mean("submit_wall_s"),
             "visible": mean("visible_wait_s"), "record": mean("record_wall_s"), "verify": mean("verify_s")}
    parts["other"] = max(coord - parts["submit"] - parts["visible"] - parts["record"] - parts["verify"], 0.0)
    parts["coordination"] = coord
    return parts


def e1_sl(d: Data):
    return [(ds, m, a, d.rec("sl", ds, m, E1_PARTITION, E1_IMBALANCE, a)) for ds in DATASETS for m in MODELS for a in AGGS
            if d.rec("sl", ds, m, E1_PARTITION, E1_IMBALANCE, a)]


def fig_breakdown(d: Data, figs: Figures, rows: list) -> str:
    fig, ax = plt.subplots(figsize=(7.6, 0.42 * len(rows) + 2.2))
    style_axes(ax, "x")
    y = np.arange(len(rows))[::-1]
    left = np.zeros(len(rows))
    for key, label, color in STAGES:
        width = np.array([r[1][key] for r in rows])
        ax.barh(y, width, 0.62, left=left, color=color, label=label, edgecolor=SURFACE, linewidth=1.0)
        left += width
    for yi, total in zip(y, left):
        ax.text(total + 0.1, yi, f"{total:.1f}s", va="center", fontsize=7.5, color=INK2)
    ax.set_yticks(y, [r[0] for r in rows], fontsize=8)
    ax.set_xlabel("seconds per round (mean over rounds and the six aggregations)")
    handles, labels = ax.get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=2, frameon=False, fontsize=8, labelcolor=INK)
    fig.tight_layout(rect=(0, 0.2 * 2.2 / fig.get_figheight() * 1.6, 1, 1))
    return figs.save(fig, "cost_round_breakdown.png")


def tx_values(d: Data) -> dict[str, list[float]]:
    out = {"submit": [], "client": [], "record": []}
    for (arch, *_), r in d.ev.items():
        if arch != "sl":
            continue
        for h in r["history"]:
            t = h["trace"]
            out["submit"] += [v for v in t.get("submit_latency_ms", []) if v is not None]
            out["client"] += [v for v in t.get("submit_client_ms", []) if v is not None]
            if t.get("record_latency_ms") is not None:
                out["record"].append(t["record_latency_ms"])
    return out


def fig_tx_hist(figs: Figures, tx: dict) -> str | None:
    panels = [("submit", "SubmitUpdate: gateway latency_ms"), ("record", "RecordAggregation: gateway latency_ms")]
    panels = [(k, t) for k, t in panels if tx[k]]
    if not panels:
        return None
    fig, axes = plt.subplots(1, len(panels), figsize=(5.2 * len(panels), 3.3), squeeze=False)
    for ax, (key, title) in zip(axes[0], panels):
        style_axes(ax)
        v = np.asarray(tx[key], dtype=float)
        hi = np.percentile(v, 99.5)
        ax.hist(v[v <= hi], bins=40, color=BLUE, edgecolor=SURFACE, linewidth=0.6)
        for q, ls in ((50, "-"), (95, "--"), (99, ":")):
            ax.axvline(np.percentile(v, q), color=ORANGE, linewidth=1.3, linestyle=ls, label=f"p{q} = {np.percentile(v, q):,.0f} ms")
        ax.set_title(f"{title} (n = {len(v):,})", fontsize=9, loc="left")
        ax.set_xlabel("latency (ms)")
        ax.set_ylabel("transactions")
        ax.legend(frameon=False, fontsize=8, labelcolor=INK)
    fig.tight_layout()
    return figs.save(fig, "cost_tx_latency.png")


def block_config() -> tuple[str | None, str | None]:
    try:
        text = CONFIGTX.read_text(encoding="utf-8")
    except OSError:
        return None, None
    import re

    timeout = re.search(r"BatchTimeout:\s*(\S+)", text)
    count = re.search(r"MaxMessageCount:\s*(\d+)", text)
    return (timeout.group(1) if timeout else None), (count.group(1) if count else None)


def resource_cell(res: dict | None, *path):
    cur = res
    for p in path:
        if cur is None:
            return None
        cur = cur.get(p)
    return cur


def fabric_cpu(res: dict) -> float | None:
    """Fabric CPU seconds of a run beyond what the idle network burns (net) when the idle baseline was taken, else raw."""
    f = (res or {}).get("fabric")
    if not f:
        return None
    if "net_peer_cpu_seconds" in f:
        return f["net_peer_cpu_seconds"] + f["net_orderer_cpu_seconds"]
    return f["peer_cpu_seconds"] + f["orderer_cpu_seconds"]


def fig_e3a(figs: Figures, groups: dict) -> str | None:
    metrics = [("wall_per_round", "wall time per round (s)"), ("fabric", "Fabric CPU net of idle (CPU-s per run)"),
               ("host_cpu", "host CPU, mean (%)"), ("rss", "process RSS, peak (MB)")]
    keys = [k for k in (("fl", "fedavg"), ("sl", "fedavg"), ("fl", "trust"), ("sl", "trust")) if k in groups]
    if not keys:
        return None
    fig, axes = plt.subplots(1, len(metrics), figsize=(3.2 * len(metrics), 3.4))
    colors = {"fl": BLUE, "sl": ORANGE}
    for ax, (name, title) in zip(axes, metrics):
        style_axes(ax)
        for i, k in enumerate(keys):
            vals = [x[name] for x in groups[k] if x[name] is not None]
            if not vals:
                continue
            ax.bar(i, statistics.fmean(vals), 0.6, color=colors[k[0]], edgecolor=SURFACE)
            ax.scatter([i] * len(vals), vals, s=14, color=INK, zorder=3)
        ax.set_xticks(range(len(keys)), [f"{k[0].upper()}\n{AGG_NAME[k[1]]}" for k in keys], fontsize=7.5)
        ax.set_title(title, fontsize=8.5, loc="left")
    handles = [plt.Rectangle((0, 0), 1, 1, color=colors[a], label=a.upper() + "-only") for a in ("fl", "sl")]
    handles.append(Line2D([], [], marker="o", color=INK, linestyle="", markersize=4, label="each seed"))
    fig.legend(handles=handles, loc="lower center", ncol=3, frameon=False, fontsize=8, labelcolor=INK)
    fig.tight_layout(rect=(0, 0.08, 1, 1))
    return figs.save(fig, "cost_e3a.png")


def cost_summary(r: dict) -> dict:
    res = r.get("resources") or {}
    f = res.get("fabric") or {}
    rounds = max(r["rounds"], 1)
    return {
        "wall_per_round": r["seconds"]["wall"] / rounds, "wall": r["seconds"]["wall"],
        "train": r["seconds"]["train"], "coordination": r["seconds"]["coordination"],
        "f1": r["test"]["macro_f1"], "fabric": fabric_cpu(res), "raw_cpu": (f.get("peer_cpu_seconds", 0) + f.get("orderer_cpu_seconds", 0)) if f else None,
        "blocks": f.get("blocks"), "tx": f.get("transactions"), "ledger": f.get("ledger_bytes"),
        "host_cpu": resource_cell(res, "host", "cpu_pct_mean"), "ram": resource_cell(res, "host", "ram_mb_peak"),
        "gpu_util": resource_cell(res, "host", "gpu_util_mean"), "gpu_mem": resource_cell(res, "host", "gpu_mem_mb_peak"),
        "rss": resource_cell(res, "process", "rss_peak_mb"), "cuda": resource_cell(res, "process", "cuda_peak_mb"),
        "mb_round": r["bytes_exchanged"] / rounds / 1e6, "containers": res.get("containers") or {},
        "baseline": f.get("idle_baseline"), "window": f.get("window_seconds"), "lanes": res.get("concurrent_lanes"),
    }


def e3a_block(d: Data, figs: Figures) -> list[str]:
    out = ["### 4.3 E3a: FL-only เทียบ SL-only (แยก run, รันคนเดียวบนเครื่อง)", ""]
    if not d.cost:
        return out + ["_ยังไม่มีผล E3a_", ""]
    groups = defaultdict(list)
    for r in d.cost:
        groups[(r["architecture"], r["aggregation"])].append(cost_summary(r))
    keys = [k for k in (("fl", "fedavg"), ("sl", "fedavg"), ("fl", "trust"), ("sl", "trust")) if k in groups]
    lanes = sorted({x["lanes"] for g in groups.values() for x in g if x["lanes"] is not None})
    base = next((x["baseline"] for g in groups.values() for x in g if x["baseline"]), None)
    out += [f"MLP, Edge-IIoTset, dir0.5, 5 node, seed 1-3 (seed = การแบ่งข้อมูล + การเทรน) ค่าในตาราง = ค่าเฉลี่ย [ต่ำสุด-สูงสุด] ข้าม seed "
            f"(จำนวน seed: {', '.join(f'{k[0].upper()} {AGG_NAME[k[1]]} = {len(groups[k])}' for k in keys)}) · "
            f"จำนวน lane ที่รันพร้อมกันตามที่บันทึกไว้: {', '.join(map(str, lanes)) or DASH}" +
            (f" · idle baseline ของ Fabric: peer {base['peer_cpu_per_s']:.2f} + orderer {base['orderer_cpu_per_s']:.2f} CPU-s/s "
             f"(วัด {base['seconds']:.0f} วินาทีก่อนรัน) \"net\" = CPU ของ run ลบ baseline × ความยาวหน้าต่างวัด" if base else
             " · ไม่มี idle baseline ในไฟล์ จึงแสดง CPU ดิบ"), ""]
    spec = [
        ("เวลาทั้ง run (เทรน + รวม + ledger), วินาที", lambda x: x["wall"], 1, 1),
        ("วินาทีต่อรอบ", lambda x: x["wall_per_round"], 2, 1),
        ("ในนั้น: เวลา coordinate ของสถาปัตยกรรมนั้น (วินาที/run)", lambda x: x["coordination"], 2, 1),
        ("macro-F1 บน test", lambda x: x["f1"], 4, 1),
        ("Fabric CPU net ของ idle (CPU-s/run)", lambda x: x["fabric"], 1, 1),
        ("Fabric CPU ดิบ peer + orderer (CPU-s/run)", lambda x: x["raw_cpu"], 1, 1),
        ("block ที่เพิ่ม", lambda x: x["blocks"], 0, 1),
        ("transaction", lambda x: x["tx"], 0, 1),
        ("ledger โตบนดิสก์ (KB, ทุกสำเนา)", lambda x: x["ledger"], 0, 1 / 1024),
        ("traffic นอก chain (MB/รอบ)", lambda x: x["mb_round"], 2, 1),
        ("host CPU เฉลี่ย (%)", lambda x: x["host_cpu"], 1, 1),
        ("host RAM peak (MB)", lambda x: x["ram"], 0, 1),
        ("GPU util เฉลี่ย (%)", lambda x: x["gpu_util"], 1, 1),
        ("GPU memory peak (MB)", lambda x: x["gpu_mem"], 0, 1),
        ("process RSS peak (MB)", lambda x: x["rss"], 0, 1),
        ("CUDA memory peak ของ process (MB)", lambda x: x["cuda"], 0, 1),
    ]
    rows = [[name] + [span([fn(x) for x in groups[k]], dig, sc) for k in keys] for name, fn, dig, sc in spec]
    out += table(["ตัวชี้วัด"] + [f"{k[0].upper()} {AGG_NAME[k[1]]}" for k in keys], rows, "l" + "r" * len(keys))
    # the idle control: an FL-only run still reads the SL channel's counters
    fl_net = [x["fabric"] for k in keys if k[0] == "fl" for x in groups[k] if x["fabric"] is not None]
    sl_net = [x["fabric"] for k in keys if k[0] == "sl" for x in groups[k] if x["fabric"] is not None]
    if fl_net and sl_net:
        out += [f"FL-only ไม่เขียนอะไรลง chain เลย ค่า Fabric CPU net ของมัน ({mean_of(fl_net):.1f} CPU-s/run) จึงเป็นตัวควบคุมว่าวิธีวัดไม่ได้นับ "
                f"CPU ของ network ที่ว่างอยู่เข้าไปด้วย เทียบกับ SL-only {mean_of(sl_net):.1f} CPU-s/run: ส่วนต่างคือต้นทุน CPU ของ Fabric ที่เกิดจากการ "
                f"ทำ swarm ({mean_of(sl_net) - mean_of(fl_net):+.1f} CPU-s/run)", ""]
    # docker stats
    cont = [(k, g) for k in keys for g in ["peers", "orderer", "chaincode", "gateway"]
            if any(g in x["containers"] for x in groups[k])]
    if cont:
        rows = []
        for g in ("peers", "orderer", "chaincode", "gateway"):
            row = [g]
            for k in keys:
                cs = [x["containers"][g] for x in groups[k] if g in x["containers"]]
                row.append(span([c["cpu_pct_mean"] for c in cs], 0) + " / " + span([c["mem_mb_peak"] for c in cs], 0))
            rows.append(row)
        out += ["`docker stats` (เฉลี่ยของ CPU % ของ 1 core / หน่วยความจำ peak MB รวมทุก container ของกลุ่ม; peers = peer ทั้ง 10 ตัวของเครือข่าย, "
                "chaincode และ gateway ไม่ได้อยู่ในตัวนับ CPU ของ peer จึงวัดแยก):", ""]
        out += table(["กลุ่ม"] + [f"{k[0].upper()} {AGG_NAME[k[1]]}" for k in keys], rows, "l" + "r" * len(keys))
    f = fig_e3a(figs, {k: v for k, v in groups.items()})
    if f:
        out += [f"![E3a]({f})", ""]
    return out


def scaling_block(d: Data, figs: Figures) -> list[str]:
    out = ["### 4.4 E3b: ขยายจำนวน node 3 / 5 / 10", ""]
    if not d.scale:
        return out + ["_ยังไม่มีผล E3b_", ""]
    recs = sorted(d.scale, key=lambda r: r["n_nodes"])
    timeout, count = block_config()
    rows, series = [], defaultdict(list)
    for r in recs:
        n, rounds = r["n_nodes"], max(r["rounds"], 1)
        s = cost_summary(r)
        tx = r["coordinator"]["tx_latency_ms"]
        b = [breakdown(r)]
        rows.append([n, r["channel"], rounds, num(b[0]["coordination"], 2), num(b[0]["train"] + b[0]["coordination"], 2),
                     num(tx["submit"].get("p50"), 0), num(tx["submit"].get("p95"), 0), num(tx["record"].get("p50"), 0),
                     num((s["tx"] or 0) / rounds, 1), num((s["blocks"] or 0) / rounds, 1),
                     num(s["fabric"] / rounds if s["fabric"] is not None else None, 2),
                     num(s["ledger"] / rounds / 1024 if s["ledger"] is not None else None, 0), num(s["mb_round"], 2)])
        series["n"].append(n)
        series["coord"].append(b[0]["coordination"])
        series["submit_p50"].append(tx["submit"].get("p50"))
        series["tx"].append((s["tx"] or 0) / rounds)
        series["blocks"].append((s["blocks"] or 0) / rounds)
        series["cpu"].append(s["fabric"] / rounds if s["fabric"] is not None else None)
    out += [f"SL-only, MLP, fedavg, Edge-IIoTset, ต่อรอบ (rounds = {recs[0]['rounds']}) · \"CPU net\" = CPU ของ Fabric ลบ idle baseline", ""]
    out += table(["node", "channel", "รอบ", "coordination (s/รอบ)", "รอบทั้งหมด = train + coordination (s)",
                  "submit latency p50 (ms)", "p95 (ms)", "record latency p50 (ms)", "tx/รอบ", "block/รอบ",
                  "Fabric CPU net (CPU-s/รอบ)", "ledger โต (KB/รอบ)", "traffic นอก chain (MB/รอบ)"], rows, "llrrrrrrrrrrr")
    if timeout and count:
        sizes = [r["n_nodes"] for r in recs]
        small = [n for n in sizes if n + 1 < int(count)] or sizes[:1]
        out += [f"**ทำไมจำนวน node ถึงมีผลต่อเวลารอ** orderer ตัด block เมื่อครบ **BatchTimeout {timeout}** หรือครบ **MaxMessageCount {count}** tx "
                "แล้วแต่อย่างใดมาก่อน (`poc/sl-fabric/network/configtx.yaml`) ในหนึ่งรอบ node ทุกตัวส่ง SubmitUpdate พร้อมกัน แล้ว leader ส่ง RecordAggregation ตามหลัง: "
                f"ที่ {', '.join(map(str, small))} node ชุด update มีไม่ถึง {count} tx จึงต้องรอครบ timeout ก่อนตัด block และ aggregation รอ timeout อีกครั้ง "
                f"(2 block ต่อรอบ ≈ 2 × {timeout}) ส่วนที่ {max(sizes)} node ชุด update มี {max(sizes)} tx "
                + ("ครบ MaxMessageCount พอดี orderer จึงตัด block ทันทีโดยไม่ต้องรอ timeout" if max(sizes) >= int(count) else "ยังไม่ถึง MaxMessageCount"), ""]
    p50 = [(r[0], r[5]) for r in rows if r[5] != DASH]
    if len(p50) >= 2:
        lo, hi = float(p50[0][1]), float(p50[-1][1])
        verdict = ("ตรงกับที่คาด: ชุดที่ใหญ่ที่สุดไม่ต้องรอ timeout" if hi < 0.7 * lo else
                   "**ไม่เห็นความต่างที่คาด**: latency ของชุดที่ใหญ่ที่สุดไม่ต่ำกว่าชุดเล็กกว่าอย่างมีนัย "
                   "เวลารอของ ledger จึงไม่ได้ลดลงเมื่อ block เต็ม (ต้องดูจำนวน block ต่อรอบในตารางประกอบ)")
        out += ["ที่วัดได้ submit latency p50: " + ", ".join(f"{n} node = {v} ms" for n, v in p50) + f" → {verdict}", ""]
    f = fig_e3b(figs, series)
    if f:
        out += [f"![E3b]({f})", ""]
    return out


def fig_e3b(figs: Figures, s: dict) -> str | None:
    if len(s["n"]) < 1:
        return None
    fig, axes = plt.subplots(1, 3, figsize=(10.8, 3.3))
    n = s["n"]
    style_axes(axes[0])
    axes[0].plot(n, s["coord"], marker="o", color=BLUE, linewidth=2, markeredgecolor=SURFACE, label="coordination per round")
    if any(v is not None for v in s["submit_p50"]):
        axes[0].plot(n, [v / 1000 if v is not None else np.nan for v in s["submit_p50"]], marker="s", color=ORANGE,
                     linewidth=2, markeredgecolor=SURFACE, label="SubmitUpdate latency p50")
    axes[0].set_ylabel("seconds")
    axes[0].set_title("time on the ledger", fontsize=9, loc="left")
    axes[0].set_ylim(bottom=0)
    axes[0].legend(frameon=False, fontsize=8, labelcolor=INK)
    style_axes(axes[1])
    axes[1].plot(n, s["tx"], marker="o", color=BLUE, linewidth=2, markeredgecolor=SURFACE, label="transactions")
    axes[1].plot(n, s["blocks"], marker="s", color=ORANGE, linewidth=2, markeredgecolor=SURFACE, label="blocks")
    axes[1].set_ylabel("per round")
    axes[1].set_title("what a round writes", fontsize=9, loc="left")
    axes[1].set_ylim(bottom=0)
    axes[1].legend(frameon=False, fontsize=8, labelcolor=INK)
    style_axes(axes[2])
    axes[2].plot(n, s["cpu"], marker="o", color=BLUE, linewidth=2, markeredgecolor=SURFACE)
    axes[2].set_ylabel("CPU-seconds per round")
    axes[2].set_title("Fabric CPU net of idle", fontsize=9, loc="left")
    axes[2].set_ylim(bottom=0)
    for ax in axes:
        ax.set_xticks(n)
        ax.set_xlabel("nodes (organizations in the swarm)")
    fig.tight_layout()
    return figs.save(fig, "cost_e3b_scaling.png")


def bench_block(d: Data, figs: Figures) -> list[str]:
    out = ["### 4.5 E3c: load curve ของ Fabric (`bench.py`)", ""]
    if not d.bench:
        return out + ["_ยังไม่มีผล E3c_", ""]
    marker_path = d.bench_dir / ".alone-run"
    marker = load_json(marker_path)
    stamps = [b["_file"].stat().st_mtime for b in d.bench]
    alone = False
    if marker:
        import time as _t

        finished = _t.mktime(_t.strptime(marker["finished"], "%Y-%m-%dT%H:%M:%S"))
        alone = all(finished - 3600 <= s <= finished + 120 for s in stamps)
    import time as _t

    when = ", ".join(f"tps-{b['tps_target']:g}: {_t.strftime('%Y-%m-%d %H:%M', _t.localtime(s))}" for b, s in zip(d.bench, stamps))
    if alone:
        how = ("`run.py --experiment E3` ตรวจว่าเครื่องว่างก่อนเริ่ม" if not marker.get("quiet_check_skipped") else
               "ไม่มี process ของการทดลองอื่นรันอยู่ แต่ข้ามการตรวจความว่างของเครื่อง (`--skip-quiet-check`) เพราะแอปเดสก์ท็อปทั่วไป"
               "ที่เปิดอยู่ทำให้ GPU เกินเกณฑ์ 10% เล็กน้อย ตัวเลข host CPU และ GPU จึงปนกับแอปเหล่านั้น ส่วน CPU ของ Fabric นับจาก Prometheus ของเครือข่ายเอง")
        out += [f"วัด**คนเดียว**บนเครื่อง (มี `.alone-run`: {how} และเสร็จเมื่อ {marker['finished']}) ไฟล์: {when}", ""]
    else:
        reason = "ไม่มีไฟล์ `.alone-run`" if not marker else "ไฟล์ผลเก่ากว่า `.alone-run` (ไม่ได้มาจากรอบ E3 ที่รันคนเดียว)"
        out += [f"**ยังไม่ใช่ค่าที่วัดคนเดียว** ({reason}): ไฟล์ผลลงเวลา {when} อาจวัดตอนมีงานอื่นรันอยู่ "
                "ค่า latency/CPU จึงใช้ดูแนวโน้มได้ ไม่ใช่ตัวเลขสะอาด · รัน `python run.py --experiment E3` เมื่อเครื่องว่างเพื่อวัดใหม่", ""]
    rows = []
    for b in d.bench:
        lat, gw = b["client_latency_ms"], b["gateway_latency_ms"]
        f = (b.get("monitor") or {}).get("fabric") or {}
        net = (f.get("net_peer_cpu_seconds") + f.get("net_orderer_cpu_seconds")) if "net_peer_cpu_seconds" in f else None
        rows.append([f"{b['tps_target']:g}", b["sent"], pct(b["success_rate"], 1), num(b["achieved_tps"], 1), num(b["window_tps"], 1),
                     num(lat.get("p50"), 0), num(lat.get("p95"), 0), num(lat.get("p99"), 0), num(lat.get("max"), 0),
                     num(gw.get("p50"), 0), integer(f.get("blocks")),
                     num(b["ok"] / f["blocks"], 1) if f.get("blocks") else DASH, num(f.get("peer_cpu_seconds"), 0),
                     num(net, 0), num(f.get("orderer_cpu_seconds"), 1),
                     num(((b.get("monitor") or {}).get("host") or {}).get("cpu_pct_mean"), 0)])
    out += [f"SubmitUpdate จาก 10 org สลับกัน ยิงแบบ open loop (transaction i ส่งที่เวลา i/TPS ไม่รอตัวก่อนหน้า) นาน {d.bench[0]['seconds']:g} วินาทีต่อระดับ "
            "บน channel `swarm-bench-load` latency = ตั้งแต่ส่งจนได้คำตอบหลัง commit (client) และที่ gateway รายงาน (`latency_ms`)", ""]
    out += table(["TPS ที่ยิง", "tx", "สำเร็จ", "TPS ที่ได้ (ถึงคำตอบสุดท้าย)", "TPS ใน window", "latency p50 (ms)", "p95", "p99", "max",
                  "gateway p50 (ms)", "block", "tx ต่อ block", "CPU peer (CPU-s)", "CPU net (CPU-s)", "CPU orderer (CPU-s)",
                  "host CPU (%)"], rows, "r" * 16)
    first, last = d.bench[0]["client_latency_ms"].get("p50"), d.bench[-1]["client_latency_ms"].get("p50")
    timeout, count = block_config()
    if first and last and len(d.bench) > 1 and first > 1.5 * last:
        fill = ", ".join(f"{int(count) / b['tps_target']:.2g} s ที่ {b['tps_target']:g} TPS" for b in d.bench) if count else ""
        out += [f"latency p50 **ลดลง**เมื่อโหลดสูงขึ้น ({first:,.0f} ms ที่ {d.bench[0]['tps_target']:g} TPS → {last:,.0f} ms ที่ {d.bench[-1]['tps_target']:g} TPS) "
                f"เพราะ orderer ตัด block เมื่อครบ {count or 'MaxMessageCount'} tx หรือครบ BatchTimeout {timeout or ''} แล้วแต่อย่างใดมาก่อน: "
                + (f"เวลาที่ tx มาครบ {count} รายการ = {fill} เทียบกับ BatchTimeout {timeout} " if fill else "")
                + "ยิ่งโหลดสูง block ยิ่งเต็มเร็ว tx จึงรอสั้นลง (คอลัมน์ tx ต่อ block คือค่าเฉลี่ยที่วัดได้) "
                "ที่โหลดต่ำค่า latency จึงชนเพดาน BatchTimeout ซึ่งเป็นพารามิเตอร์ของเครือข่าย ไม่ใช่ความสามารถของ peer", ""]
    f = fig_e3c(figs, d.bench)
    if f:
        out += [f"![E3c]({f})", ""]
    return out


def fig_e3c(figs: Figures, bench: list) -> str | None:
    tps = [b["tps_target"] for b in bench]
    fig, axes = plt.subplots(1, 3, figsize=(10.8, 3.4))
    style_axes(axes[0])
    for q, color, mk in (("p50", BLUE, "o"), ("p95", ORANGE, "s"), ("p99", AQUA, "^")):
        y = [b["client_latency_ms"].get(q) for b in bench]
        axes[0].plot(tps, y, marker=mk, color=color, linewidth=2, markeredgecolor=SURFACE, label=q)
    axes[0].set_xlabel("offered load (transactions/s)")
    axes[0].set_ylabel("commit latency, client side (ms)")
    axes[0].set_title("latency against load", fontsize=9, loc="left")
    axes[0].set_ylim(bottom=0)
    axes[0].legend(frameon=False, fontsize=8, labelcolor=INK)
    style_axes(axes[1])
    top = max(tps)
    axes[1].plot([0, top], [0, top], color=GRID, linewidth=1.2, label="offered = achieved")
    axes[1].plot(tps, [b["achieved_tps"] for b in bench], marker="o", color=BLUE, linewidth=2, markeredgecolor=SURFACE,
                 label="achieved (to last reply)")
    axes[1].plot(tps, [b["window_tps"] for b in bench], marker="s", color=ORANGE, linewidth=2, markeredgecolor=SURFACE,
                 label="committed inside the window")
    axes[1].set_xlabel("offered load (transactions/s)")
    axes[1].set_ylabel("throughput (transactions/s)")
    axes[1].set_title("throughput", fontsize=9, loc="left")
    axes[1].legend(frameon=False, fontsize=8, labelcolor=INK)
    style_axes(axes[2])
    peers = [((b.get("monitor") or {}).get("fabric") or {}).get("peer_cpu_seconds") for b in bench]
    orderer = [((b.get("monitor") or {}).get("fabric") or {}).get("orderer_cpu_seconds") for b in bench]
    axes[2].plot(tps, peers, marker="o", color=BLUE, linewidth=2, markeredgecolor=SURFACE, label="peers (all 10)")
    axes[2].plot(tps, orderer, marker="s", color=ORANGE, linewidth=2, markeredgecolor=SURFACE, label="orderer")
    axes[2].set_xlabel("offered load (transactions/s)")
    axes[2].set_ylabel("Fabric CPU-seconds over the run")
    axes[2].set_title("Fabric CPU", fontsize=9, loc="left")
    axes[2].set_ylim(bottom=0)
    axes[2].legend(frameon=False, fontsize=8, labelcolor=INK)
    fig.tight_layout()
    return figs.save(fig, "cost_e3c_load.png")


def cost_section(d: Data, figs: Figures) -> list[str]:
    out = ["## 4. ต้นทุนของ blockchain: latency, เวลา, resource (โจทย์ข้อ 3)", ""]
    lanes = Counter(r["resources"].get("concurrent_lanes") for r in d.ev.values() if r.get("resources"))
    out += ["**ข้อควรระวังเรื่องที่มาของตัวเลข** ผล E1/E2 รัน" + (
        f"พร้อมกัน {', '.join(f'{k} lane ({v} ไฟล์)' for k, v in sorted(lanes.items(), key=lambda t: str(t[0])))} " if lanes else "พร้อมกันหลาย lane ") +
        "บนเครื่องเดียวที่ใช้ GPU และ Fabric ร่วมกัน เวลาเทรนและ resource ของ host/Fabric ใน E1/E2 จึงปนกับงานของ lane อื่น "
        "(CPU และ ledger ที่โตของ Fabric เป็นของทั้งเครือข่าย ไม่ใช่ของ channel เดียว) ใช้เปรียบเทียบสัดส่วนภายในชุดเดียวกันได้เท่านั้น "
        "ส่วน**ตัวเลขที่สะอาดคือ E3** (หัวข้อ 4.3-4.5) ที่รันคนเดียว ด้านเวลาที่ ledger ใช้ (latency ของ transaction) ถูกกำหนดโดยการตัด block ของ orderer "
        "จึงไวต่อโหลดของเครื่องน้อยกว่า", ""]

    # 4.1 round time breakdown
    sl = e1_sl(d)
    by_cell = defaultdict(list)
    for ds, m, a, rec in sl:
        by_cell[(ds, m)].append(rec)
    fl_by_cell = defaultdict(list)
    for ds in DATASETS:
        for m in MODELS:
            for a in AGGS:
                r = d.rec("fl", ds, m, E1_PARTITION, E1_IMBALANCE, a)
                if r:
                    fl_by_cell[(ds, m)].append(r)
    plot_rows = []
    table_rows = []
    for (ds, m), recs in sorted(by_cell.items(), key=lambda t: (DATASETS.index(t[0][0]), MODELS.index(t[0][1]))):
        parts = [breakdown(r) for r in recs]
        avg = {k: statistics.fmean(p[k] for p in parts) for k in parts[0]}
        fl_coord = mean_of([statistics.fmean(h["coordination_seconds"] for h in r["history"]) for r in fl_by_cell.get((ds, m), [])])
        label = f"{'Edge' if ds == 'edge' else 'IoMT'} · {MODEL_NAME[m]}"
        plot_rows.append((label, avg))
        sl_round = avg["train"] + avg["coordination"]
        fl_round = avg["train"] + (fl_coord or 0.0)
        table_rows.append([label, len(recs), f"{r_n(recs[0])}", num(avg["train"], 2), num(fl_coord, 3), num(avg["submit"], 2),
                           num(avg["visible"], 3), num(avg["record"], 2), num(avg["verify"], 3), num(avg["other"], 3),
                           num(avg["coordination"], 2), num(sl_round, 2), num(sl_round / fl_round if fl_round else None, 2)])
    out += ["### 4.1 เวลาต่อรอบ: เทรนเทียบกับค่าใช้จ่ายของ ledger", ""]
    if table_rows:
        out += ["ค่าเฉลี่ยต่อรอบของ cell E1 ทั้ง 6 aggregation (วินาที) · \"train\" = node ที่ช้าที่สุดของรอบ (ใน swarm จริง node เทรนขนานกัน จึงนับเฉพาะตัวที่ช้าสุด; "
                "โปรเซสนี้เทรนทีละ node) ซึ่ง FL กับ SL เทรนเหมือนกัน ส่วนที่ต่างคือการรวมและการตกลงกัน: FL = server รวมใน memory, "
                "SL = submit (node ทุกตัวส่ง tx พร้อมกัน, เวลาของ concurrent submit ทั้งหมด) → รอให้ block ถึง peer ที่อ่าน → leader รวม → record → อ่านกลับมาตรวจ hash", ""]
        if any(k and k > 1 for k in lanes):
            out += ["ช่อง train วัดขณะหลาย lane แย่ง GPU จึงสูงกว่าที่ lane เดียวควรเป็น (และ \"SL ÷ FL\" ที่คำนวณจากมันก็เช่นกัน) ส่วนเวลาของ ledger "
                    "(submit, record) คือเวลารอ block จึงไม่ขึ้นกับ GPU · ตัวเลขเทียบ FL กับ SL ที่สะอาดอยู่ใน E3a (หัวข้อ 4.3)", ""]
        out += table(["cell", "run", "รอบ", "train (s)", "FL merge (s)", "SL submit (s)", "รอ block (s)", "SL record (s)", "verify (s)",
                      "อื่นๆ (s)", "SL coordination (s)", "SL รอบทั้งหมด (s)", "SL ÷ FL"], table_rows, "lrrrrrrrrrrrr")
        out += ["\"อื่นๆ\" = การเลือก leader, อ่าน history, merge, encode metadata ฯลฯ", ""]
        out += [f"![เวลาต่อรอบ]({fig_breakdown(d, figs, plot_rows)})", ""]
    else:
        out += ["_ยังไม่มี run ของ SL ใน E1_", ""]

    # 4.2 transaction latency
    out += ["### 4.2 latency ของ transaction", "",
            "`latency_ms` ที่ gateway ส่งกลับทุก transaction (เวลาที่ SubmitTransaction ใช้: endorse → order → commit บน peer ของ org ที่ส่ง) "
            "รวมจากทุกรอบของทุก run SL ใน E1/E2 · \"client\" คือเวลาที่ฝั่ง client เห็นสำหรับ call เดียวกัน", ""]
    tx = tx_values(d)
    if tx["submit"]:
        timeout, count = block_config()
        rows = []
        for key, name in (("submit", "SubmitUpdate (gateway)"), ("client", "SubmitUpdate (client)"), ("record", "RecordAggregation (gateway)")):
            v = tx[key]
            if v:
                rows.append([name, f"{len(v):,}", num(statistics.fmean(v), 0), num(percentile(v, 50), 0), num(percentile(v, 95), 0),
                             num(percentile(v, 99), 0), num(max(v), 0)])
        out += table(["transaction", "n", "mean (ms)", "p50", "p95", "p99", "max"], rows, "lrrrrrr")
        timeout_s = float(timeout.rstrip("s")) if timeout and timeout.endswith("s") and timeout[:-1].replace(".", "").isdigit() else None
        p50 = percentile(tx["submit"], 50)
        if timeout_s and p50 and 0.8 * timeout_s * 1000 <= p50 <= 1.5 * timeout_s * 1000:
            out += [f"p50 ของ SubmitUpdate ({p50:,.0f} ms) อยู่ใกล้ BatchTimeout ({timeout}): transaction ของรอบหนึ่งมีไม่ถึง {count} รายการ "
                    "orderer จึงรอให้ครบเวลาก่อนตัด block ต้นทุนส่วนใหญ่ของ ledger คือเวลารอนี้ ไม่ใช่งานคำนวณ (รายละเอียดใน 4.4)", ""]
        elif timeout_s and p50:
            out += [f"p50 ของ SubmitUpdate คือ {p50:,.0f} ms เทียบกับ BatchTimeout {timeout} (รายละเอียดการตัด block ใน 4.4)", ""]
        f = fig_tx_hist(figs, tx)
        if f:
            out += [f"![latency]({f})", ""]
    else:
        out += ["_ยังไม่มี trace ของ SL_", ""]

    out += e3a_block(d, figs)
    out += scaling_block(d, figs)
    out += bench_block(d, figs)

    # 4.6 traffic
    out += ["### 4.6 traffic ต่อรอบ: FL เทียบ SL", "",
            "FL ตามสูตร Table 9 ของ Bilal et al.: ทุก client อัปโหลดและดาวน์โหลดโมเดลเต็ม = 2 · K · P · 4 bytes · SL ส่งระหว่าง node ตรงๆ "
            "leader ไม่ต้องส่ง update ของตัวเอง = 2 · (K − 1) · P · 4 bytes บน chain มีเฉพาะ hash กับ JSON metadata (ไม่มี weights) · "
            "ตัวเลขนับจาก record (ไม่ใช่ค่าที่วัดจากเครือข่าย เพราะทุก node อยู่ในโปรเซสเดียว)", ""]
    rows = []
    for m in MODELS:
        fl = next((d.ev[k] for k in d.ev if k[0] == "fl" and k[2] == m and k[3] == E1_PARTITION and k[4] == E1_IMBALANCE), None)
        slr = next((d.ev[k] for k in d.ev if k[0] == "sl" and k[2] == m and k[3] == E1_PARTITION and k[4] == E1_IMBALANCE), None)
        if not (fl and slr):
            continue
        rounds = fl["rounds"]
        meta = mean_of([sum(h["trace"].get("meta_bytes", [])) + h["trace"].get("info_bytes", 0) for h in slr["history"]])
        rows.append([MODEL_NAME[m], integer(fl["n_parameters"]), f"{fl['model_bytes'] / 1e3:.0f}", num(fl["bytes_exchanged"] / rounds / 1e6, 2),
                     num(slr["bytes_exchanged"] / rounds / 1e6, 2), pct(slr["bytes_exchanged"] / fl["bytes_exchanged"], 0),
                     integer(meta)])
    if rows:
        out += table(["โมเดล", "parameters", "ขนาดโมเดล (KB)", "FL (MB/รอบ)", "SL นอก chain (MB/รอบ)", "SL ÷ FL", "SL บน chain: JSON metadata (bytes/รอบ)"],
                     rows, "lrrrrrr")
    else:
        out += ["_ยังไม่มีคู่ FL/SL_", ""]
    return out


def r_n(rec: dict) -> str:
    return str(rec["rounds"])


# ================================================================ 5. audit

CHECK_TEXT = {
    "hash": "hash ของโมเดลรวมบน chain = `global_hash` ของ record",
    "leader": "ผู้ปิดรอบคือ leader ที่คำนวณซ้ำเองจาก sha256(\"round-N:members\") mod จำนวนสมาชิก",
    "participants": "update ของทุก node และรายชื่อผู้เข้าร่วมของ aggregation อยู่บน chain ครบ",
    "samples": "n_samples, class_counts, ขนาดโมเดลบน chain = ที่ node เทรนจริง",
    "info": "`info` ของ aggregation บน chain = `info` ใน record, tag ของ run และคะแนนของรอบตรงกัน",
    "weights": "น้ำหนักที่คำนวณซ้ำจากค่าบน chain = น้ำหนักที่ record บอกว่าใช้",
    "fl_equal": "record ของ FL ใน pass เดียวกันมี global_hash และ info เหมือนกันทุกรอบ",
    "fl_equal_independent": "FL-only ที่เทรนแยก (E3a) มี global_hash และ info เหมือน SL-only ทุกรอบ",
}


def audit_section(d: Data) -> list[str]:
    out = ["## 5. ตรวจน้ำหนักจาก ledger (on-chain weighting audit)", ""]
    a = d.audit
    if not a:
        return out + ["ยังไม่ได้ตรวจ: รัน `python audit.py` (ต้องเปิด Fabric network และ gateway)", ""]
    c = a["constants"]
    out += [f"จุดประสงค์: ถ้า leader โกงน้ำหนัก ต้องจับได้ `audit.py` อ่าน update และ aggregation record ของทุกรอบของทุก run SL "
            f"กลับมาจาก ledger ({a['gateway']}) แล้วคำนวณน้ำหนักเองจากค่าที่อยู่บน chain เทียบกับที่ record บอกว่าใช้ "
            f"(ตรวจเมื่อ {a['generated'].replace('T', ' ')}, ใช้เวลา {a['seconds']:.0f} วินาที, โฟลเดอร์ `{a['runs_dir']}`)", "",
            f"**{a['runs']:,} run · {a['rounds']:,} รอบ · {a['checks']:,} การตรวจ → ไม่ผ่าน {a['failed']}**", ""]
    rows = [[name, CHECK_TEXT.get(name, a["check_names"].get(name, "")), f"{c_['passed']:,}/{c_['total']:,}"] for name, c_ in a["by_check"].items()]
    out += table(["การตรวจ", "คืออะไร", "ผ่าน"], rows, "llr")
    out += [f"สูตรที่คำนวณซ้ำ: FedAvg w ∝ n_k · Performance w ∝ val_f1 · KL α = 1/(1 + λ·KL) (λ = {c['lambda_kl']:g}) · "
            f"Trust T = αP + βC + γH (α, β, γ = {', '.join(f'{x:g}' for x in c['trust_coefficients'])}; รอบแรก H = {c['trust_neutral']:g}) · "
            "แล้วทุกแบบ normalise ให้รวมเป็น 1; median ไม่มีน้ำหนัก (ต้องเป็นลิสต์ว่าง) · C (consistency) ต้องใช้ weights ของโมเดลซึ่งไม่อยู่บน chain "
            "จึงอ่านจาก aggregation record แล้วตรวจแค่ว่าอยู่ใน [0, 1] และสอดคล้องกับ T และ w", ""]
    rows = []
    for name, s in a["per_aggregation"].items():
        rows.append([AGG_NAME.get(name, name), s["runs"], f"{s['rounds']:,}", f"{s['checks']:,}", s["failed"],
                     f"{s['weights_max_abs_diff']:.1e}", f"{s['weights_exact_rounds']:,}/{s['rounds']:,}"])
    out += table(["aggregation", "run", "รอบ", "การตรวจ", "ไม่ผ่าน", "Δ weight สูงสุด (ค่าสัมบูรณ์)", "รอบที่น้ำหนักตรงทุกบิต"], rows, "lrrrrrr")
    rows = [[ch, r["members"], r["leaders"], f"{min(r['led'].values())}-{max(r['led'].values())}"] for ch, r in a["rotation"].items() if r["led"]]
    if rows:
        out += ["leader หมุนเวียน (จำนวนรอบที่แต่ละ org ได้เป็นคนปิดรอบ):", ""]
        out += table(["channel", "org ใน swarm", "org ที่เคยเป็น leader", "รอบที่ปิด (ต่ำสุด-สูงสุด)"], rows, "lrrr")
    if a["failures"]:
        out += [f"การตรวจที่ไม่ผ่าน ({a.get('failures_total', len(a['failures']))} รายการ, แสดง {min(len(a['failures']), 20)} แรก):", ""]
        out += [f"- {x}" for x in a["failures"][:20]] + [""]
    else:
        out += ["ทุกรอบผ่านทุกข้อ: น้ำหนักที่ใช้รวมโมเดลคำนวณซ้ำได้จากสิ่งที่อยู่บน ledger อย่างเดียว", ""]
    return out


# ================================================================ 6. limitations

def limits_section(d: Data) -> list[str]:
    a, b, c = weighting.TRUST_COEFFICIENTS
    out = ["## 6. ข้อจำกัด", ""]
    conflict = [f"{DATASET_NAME[n]} {pct(d.bias[n]['vectors']['totals']['conflict_share'])}" for n in DATASETS if d.bias.get(n)]
    seen = [f"{DATASET_NAME[n]} {pct(d.bias[n]['vectors']['totals']['test_rows_with_a_seen_vector'])}" for n in DATASETS if d.bias.get(n)]
    out += [
        "- **เครื่องเดียว gateway เดียว** ทุก node อยู่ในโปรเซส Python เดียวบนเครื่องเดียว การส่ง weights แบบ peer-to-peer เป็นการส่งใน memory "
        "(นับ bytes ไว้แต่ไม่ได้วัดผ่านเครือข่าย) และ gateway ตัวเดียวถือ identity ของทุก org: ลายเซ็น, endorsement, การเลือก leader และการตรวจ hash "
        "เป็นของจริง แต่ผู้ทดลองคนเดียวควบคุมทุก org และ orderer ตัวเดียว (ไม่ทดสอบ fault tolerance ของ consensus)",
        "- **signal ที่ใช้ถ่วงน้ำหนักเป็นค่าที่ node รายงานเอง** `val_f1`, `val_acc`, `kl` เซ็นโดย org ของ node และอยู่บน ledger ตรวจย้อนได้ว่าใครบอกอะไร "
        "แต่ตรวจไม่ได้ว่าจริงหรือไม่ (node ที่โกงรายงานค่าสูงได้) การตรวจที่ทำได้จึงเป็นว่า leader รวมตามค่าที่ประกาศจริงไหม ไม่ใช่ว่าค่านั้นซื่อสัตย์ไหม · "
        "ไม่มีการทดสอบ node ที่ส่ง weights ที่ถูกวางยา",
        "- **เพดานระดับ packet ของ Edge-IIoTset** feature vector ของหลายคลาสเหมือนกันทุกตัวเลข (conflict share: " + (", ".join(conflict) or DASH) +
        ") และแถว test ที่ vector เคยอยู่ใน pool: " + (", ".join(seen) or DASH) + " ผล macro-F1 บน test ทั้งหมดจึงวัดการจำบางส่วน รายงาน `test_unseen` คู่กันไว้ "
        "ไม่มี aggregation ใดแก้เพดานนี้ได้ (มาจากข้อมูล ไม่ใช่จากการเรียนแบบกระจาย)",
        "- **การตีความสูตร weighting** เปเปอร์ให้สมการแต่ไม่ให้ทุกค่า ทุกข้อเลือกเป็นค่าคงที่ใน `weighting.py` (แก้ที่เดียว): "
        f"Performance: เปเปอร์ IoT-FKGDL-SL ไม่ให้สูตร → w ∝ macro-F1 ของโมเดล local บน validation ของ node (ไม่คูณ n_k) · "
        f"KL (BFLIDS): λ = {weighting.LAMBDA_KL:g} (เปเปอร์ไม่ระบุ), η = {weighting.SERVER_STEP:g} (Eq. 5 ที่พิมพ์ไว้อ่านเป็น Eq. 4), "
        "P_i = label distribution ของ validation ของ node, P_t = ค่าเฉลี่ย class distribution ที่โมเดลรวมของรอบทำนายบนแถวเดียวกัน, ไม่คูณ n_k, "
        "ไม่ได้ทำ adaptive learning rate (Eq. 6) เพราะเป็นกฎของ local training · "
        f"Trust (Kamran 2026): สมการเป็นรูปภาพ จึงตั้ง (α, β, γ) = ({a:g}, {b:g}, {c:g}), P = val accuracy, C = cosine ระหว่าง update ของ node กับ update เฉลี่ยของรอบ "
        f"ตัดที่ศูนย์, H = T ของรอบก่อน (รอบแรก {weighting.TRUST_NEUTRAL:g}), ตัด participation frequency เพราะทุก node ส่งทุกรอบ · "
        "median ทั้งสองแบบไม่ถ่วงน้ำหนัก (เหมือนที่ EAI รัน) ผลของ aggregation จึงขึ้นกับการตีความเหล่านี้ด้วย",
        "- **SL = FL ทุกบิต** ทั้งสองสถาปัตยกรรมเรียก `combine` เดียวกันด้วยค่าเดียวกัน ความต่างของ accuracy ในรายงานนี้จึงมาจาก aggregation เท่านั้น ไม่ใช่จากสถาปัตยกรรม "
        "สิ่งที่ SL เพิ่มคือใครเป็นผู้รวม, ร่องรอยบน ledger ที่ตรวจซ้ำได้ (หัวข้อ 5) และต้นทุนด้านเวลาและ resource (หัวข้อ 4)",
        "- **seed เดียวใน E1/E2** ไม่มีช่วงความเชื่อมั่น ความต่างเล็กๆ ระหว่าง aggregation ต้องอ่านเทียบกับความผันผวนระหว่าง seed ของ E3a · "
        "E3a มีแค่ MLP + FedAvg/Trust บน Edge",
        "- **E1/E2 ไม่ใช่ตัวเลข resource ที่สะอาด** รันหลาย lane พร้อมกันบนเครื่องเดียว (หัวข้อ 4) · cell ที่เป็นเวลา/resource ที่สะอาดคือ E3 เท่านั้น · "
        "ledger มีการเขียนจาก lane อื่นปนใน E1/E2 ด้วย",
        "- **การตั้งค่าที่เลือกเอง** ขนาดชั้นของโมเดล (เปเปอร์ BFLIDS ให้เป็นรูป), 30 รอบ × 1 local epoch, งบข้อมูล 500k แถว/ชุด และ floor 3,000 แถวต่อคลาส "
        "เป็นค่าที่ตั้งเพื่อให้ grid รันจบในเวลา ไม่ได้จูนเพื่อให้ aggregation ใดชนะ",
        ""]
    return out


# ================================================================ the report

def build(d: Data, figs: Figures, args) -> str:
    progress_lines, summary = progress(d)
    have_all, want_all = summary["total"]
    r0 = first_record(d)
    rel = lambda p: p.as_posix()
    cmd = f"python report.py --results {rel(d.results.relative_to(HERE)) if d.results.is_relative_to(HERE) else d.results}"
    head = ["# ผลการทดลอง Swarm-IDS: Edge-IIoTset และ CICIoMT2024 บน Hyperledger Fabric", "",
            f"> สร้างโดย `{cmd}` จากไฟล์ผลใน `{d.runs_dir.name}/` (ไฟล์ของ `run.py`), `bias/` (`bias.py`), `bench/` (`bench.py`) และ `audit.json` (`audit.py`) · "
            "ทุกตัวเลขอ่านจากไฟล์ ไม่ได้พิมพ์เอง · รูปใน `figures/` ใช้ป้ายภาษาอังกฤษ", "",
            f"**ความคืบหน้า: ผลที่มีตอนสร้างรายงานนี้ {have_all:,} จาก {want_all:,} หน่วย (pass ของ E1/E2 และไฟล์ของ E3) ตามแผน{'ของ `run.py`' if d.plan.source == 'run.py' else '(สำเนาใน `report.py` เพราะ import `run.py` ไม่ได้)'}** "
            "(ช่องที่ยังไม่มีผลแสดงเป็น `–` และตารางที่ไม่มีข้อมูลจะถูกข้าม)", "",
            "รายงานนี้ตอบโจทย์ 4 ข้อ: **(1)** bias ของข้อมูลและวิธีดึง sample (หัวข้อ 1) · **(2)** imbalance และ non-IID (หัวข้อ 3, E2) · "
            "**(3)** blockchain: latency, ระยะเวลา, resource (หัวข้อ 4, E3) · **(4)** weighting แทน FedAvg บน dataset และโมเดลที่ต่างกัน "
            "(หัวข้อ 2, E1) · หัวข้อ 5 ตรวจน้ำหนักจาก ledger และหัวข้อ 6 คือข้อจำกัด", ""]
    head += progress_lines
    head += setup_section(d)
    parts = [head]
    sections = [("bias", lambda: bias_section(d, figs)), ("E1", lambda: e1_section(d, figs)),
                ("E2", lambda: e2_section(d, figs)), ("cost", lambda: cost_section(d, figs)),
                ("audit", lambda: audit_section(d)), ("limits", lambda: limits_section(d))]
    for name, fn in sections:
        try:
            parts.append(fn())
        except Exception as exc:                       # one section's bug must not lose the others
            warn(f"section {name} failed: {type(exc).__name__}: {exc}")
            traceback.print_exc()
            parts.append([f"## ({name})", "", f"_สร้างส่วนนี้ไม่สำเร็จ: `{type(exc).__name__}: {exc}`_", ""])
    return "\n".join(line for part in parts for line in part).rstrip() + "\n"


def lower_priority() -> None:
    """The report may be built while a grid trains: do not compete with it for the CPU."""
    try:
        import psutil

        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=__doc__.split("\n\n", 1)[1])
    parser.add_argument("--results", type=Path, default=RESULTS, help="where REPORT.md, figures/ (and by default bias/, bench/, audit.json) are")
    parser.add_argument("--runs", type=Path, default=None, help="folder of run records (default: <results>/runs)")
    parser.add_argument("--bias", type=Path, default=None, help="bias audit folder (default: <results>/bias)")
    parser.add_argument("--bench", type=Path, default=None, help="load-curve folder (default: <results>/bench)")
    parser.add_argument("--audit", type=Path, default=None, help="audit.json (default: <results>/audit.json)")
    parser.add_argument("--no-plan-import", action="store_true", help="do not import run.py (and torch) for the expected-run counts")
    args = parser.parse_args()
    args.runs = args.runs or args.results / "runs"
    lower_priority()
    plan = get_plan(not args.no_plan_import)
    data = load_data(args, plan)
    figs = Figures(data.results / "figures")
    text = build(data, figs, args)
    out = data.results / "REPORT.md"
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out}: {len(data.ev)} grid records, {len(data.cost)} cost, {len(data.scale)} scale, {len(data.bench)} bench; "
          f"{len(figs.made)} figures in {figs.folder}")


if __name__ == "__main__":
    main()
