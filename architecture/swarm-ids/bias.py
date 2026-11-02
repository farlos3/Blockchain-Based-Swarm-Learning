"""The bias audit of the samples data.py builds: what "the way samples were drawn
is biased" comes to in numbers, before and after the cleaning.

    python bias.py                    # both datasets
    python bias.py --dataset iomt

Writes results/bias/{edge,iomt}.json and the figures next to it. Six questions:

1. leakage      does ONE column alone tell the classes apart (depth-3 tree, macro-F1 on a
                held-out part)? Asked of every column before the identifier columns were
                dropped (data/processed/*-candidates.parquet holds them) and after.
2. fingerprint  inside one class, can the features say which FILE (capture) a row came from?
                A model that can has learnt the capture, not the traffic.
3. duplicates   exact duplicate records removed from the release, train-test record overlap
                (must be 0), and for Edge that every test row is later than its file's pool rows.
4. vectors      per class: rows, distinct feature vectors, and the share of rows whose vector also
                occurs under another class (the packet-level Bayes-error indicator); how many rows
                and classes the earlier strict rule (dedup on vectors, drop conflicts) would have
                left; how many test rows have a vector the pool has.
5. representativeness  class shares of the sample against the release, and a KS statistic per
                feature and class against a large uniform reference sample; the same KS for a
                naive "one file per class" sample shows what a biased draw looks like.
6. partitions   class histogram per node and Hellinger distance to the global class mix for
                every partition of data.PARTITIONS.

Everything is seeded; rerunning gives the same file. Needs data.py prepare to have run.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from scipy.stats import ks_2samp  # noqa: E402
from sklearn.ensemble import RandomForestClassifier  # noqa: E402
from sklearn.metrics import f1_score  # noqa: E402
from sklearn.model_selection import train_test_split  # noqa: E402
from sklearn.tree import DecisionTreeClassifier  # noqa: E402

import data  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = HERE / "results" / "bias"

SEED = 42
LEAK_ROWS = 200_000        # stratified subsample for the single-feature trees
LEAK_FLOOR = 1_000         # rows a class keeps in that subsample (rare classes stay present)
LEAK_DEPTH = 3
HELD_OUT = 0.30
FLAG_F1 = 0.25             # a depth-3 tree has 8 leaves, so no single column can separate 15-19
                           # classes; a macro-F1 above this means it recovers several of them
CLASS_F1 = 0.90            # a class counts as identified by a column if its F1 reaches this
FLAG_CLASSES = 2           # ... or if it alone identifies this many classes
FLAG_FILE_GAIN = 0.25      # ... or if it alone names the capture of a row this much better than a guess
FINGERPRINT_ROWS = 12_000  # per class
FINGERPRINT_TREES = 60
MIN_FILE_ROWS = 20         # a file with fewer rows in the sample is left out of the fingerprint
KS_MIN_ROWS = 30

# colours: one categorical pair (slot 1 blue = after / kept, slot 2 orange = before / dropped),
# the blue ramp for magnitude, ink and surface as in the reference palette
BLUE, ORANGE, AQUA, VIOLET = "#2a78d6", "#eb6834", "#1baf7a", "#6250d6"
RAMP = ["#fcfcfb", "#cde2fb", "#9ec5f4", "#6da7ec", "#3987e5", "#256abf", "#184f95", "#0d366b"]
INK, INK2, GRID, SURFACE = "#0b0b0b", "#52514e", "#e3e2de", "#fcfcfb"


def style() -> None:
    plt.rcParams.update({
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
        "axes.edgecolor": GRID, "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
        "text.color": INK, "axes.titlecolor": INK, "axes.titleweight": "bold", "axes.titlesize": 11,
        "axes.titlelocation": "left", "axes.spines.top": False, "axes.spines.right": False,
        "axes.grid": False, "font.size": 9, "legend.frameon": False, "legend.fontsize": 8.5})


def value_grid(ax, axis: str = "x") -> None:
    """Recessive grid on the value axis only."""
    ax.grid(axis=axis, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)


# ================================================================ loading

def read(dataset: str) -> dict:
    report = json.loads((data.PROCESSED / f"{dataset}.json").read_text())
    main = pd.read_parquet(data.PROCESSED / f"{dataset}.parquet")
    cands = pd.read_parquet(data.PROCESSED / f"{dataset}-candidates.parquet")
    ref = pd.read_parquet(data.PROCESSED / f"{dataset}-reference.parquet")
    classes = report["classes"]
    codes = pd.Categorical(main["label"], categories=classes).codes.astype(np.int64)
    return {"dataset": dataset, "report": report, "main": main, "cands": cands, "ref": ref,
            "classes": classes, "features": report["features"], "y": codes,
            "pool": (main["split"] == "pool").to_numpy()}


def _json(obj):
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError(type(obj))


# ================================================================ 1. single-feature leakage

def _fit_single(x: np.ndarray, y: np.ndarray, train: np.ndarray, test: np.ndarray, present: np.ndarray) -> dict:
    tree = DecisionTreeClassifier(max_depth=LEAK_DEPTH, class_weight="balanced", random_state=0)
    tree.fit(x[train], y[train])
    pred = tree.predict(x[test])
    per_class = f1_score(y[test], pred, labels=present, average=None, zero_division=0)
    return {"macro_f1": float(per_class.mean()), "accuracy": float((pred == y[test]).mean()),
            "classes_identified": int((per_class >= CLASS_F1).sum())}


def _file_gain(x: np.ndarray, files: np.ndarray, rng: np.random.Generator) -> float:
    """Mean over the classes' file-prediction tasks of (single-column tree accuracy - majority guess)."""
    gains = []
    for f in files:
        if f is None:
            continue
        idx, y = f
        if len(idx) < 4 * MIN_FILE_ROWS:
            continue
        tr, te = train_test_split(np.arange(len(idx)), test_size=HELD_OUT, stratify=y, random_state=0)
        tree = DecisionTreeClassifier(max_depth=LEAK_DEPTH, random_state=0).fit(x[idx][tr], y[tr])
        majority = (y[te] == np.bincount(y[tr]).argmax()).mean()
        gains.append((tree.predict(x[idx][te]) == y[te]).mean() - majority)
    return float(np.mean(gains)) if gains else float("nan")


def _file_tasks(d: dict, rng: np.random.Generator, pool_only: bool = True) -> list:
    """For each class with >= 2 files: (row indices of the sample, file code per row)."""
    main, tasks = d["main"], []
    for c in range(len(d["classes"])):
        rows = np.flatnonzero((d["y"] == c) & (d["pool"] if pool_only else True))
        files = main["file"].to_numpy()[rows]
        names, counts = np.unique(files, return_counts=True)
        names = names[counts >= MIN_FILE_ROWS]
        if len(names) < 2:
            continue
        rows = rows[np.isin(files, names)]
        if len(rows) > FINGERPRINT_ROWS:
            rows = np.sort(rng.choice(rows, FINGERPRINT_ROWS, replace=False))
        tasks.append((c, rows, pd.Categorical(main["file"].to_numpy()[rows]).codes.astype(np.int64)))
    return tasks


def leakage(d: dict) -> dict:
    rng = np.random.default_rng([SEED, 1])
    y_all, pool = d["y"], d["pool"]
    pool_idx = np.flatnonzero(pool)
    take = data.allocate(np.bincount(y_all[pool_idx], minlength=len(d["classes"])), LEAK_ROWS, LEAK_FLOOR)
    chosen = np.sort(np.concatenate([
        data._draw(rng, pool_idx[y_all[pool_idx] == c], int(take[c])) for c in range(len(d["classes"]))]))
    y = y_all[chosen]
    train, test = train_test_split(np.arange(len(chosen)), test_size=HELD_OUT, stratify=y, random_state=0)
    present = np.unique(y[test])
    columns = {**{f: ("kept", d["main"][f].to_numpy()) for f in d["features"]},
               **{c: ("dropped" if c in d["report"]["dropped"] else "constant", d["cands"][c].to_numpy())
                  for c in d["cands"].columns}}
    tasks = [(rows, codes) for _, rows, codes in _file_tasks(d, rng)]
    rows_out = []
    for name, (kind, col) in columns.items():
        res = _fit_single(col[chosen][:, None], y, train, test, present)
        res.update({"feature": name, "kind": kind,
                    "file_gain": _file_gain(col.reshape(-1, 1), tasks, rng)})
        rows_out.append(res)
    rows_out.sort(key=lambda r: -r["macro_f1"])
    kept = [r for r in rows_out if r["kind"] == "kept"]

    def is_flagged(r: dict) -> bool:
        return (r["macro_f1"] >= FLAG_F1 or r["classes_identified"] >= FLAG_CLASSES
                or (r["file_gain"] == r["file_gain"] and r["file_gain"] >= FLAG_FILE_GAIN))

    def summary(rows: list[dict]) -> dict:
        top = rows[0]
        return {"columns": len(rows), "max_macro_f1": top["macro_f1"], "max_feature": top["feature"],
                "flagged": [r["feature"] for r in rows if is_flagged(r)],
                "top5": [(r["feature"], round(r["macro_f1"], 3)) for r in rows[:5]]}

    for r in rows_out:
        r["flagged"] = bool(is_flagged(r))
    return {"rows": int(len(chosen)), "depth": LEAK_DEPTH, "flag_macro_f1": FLAG_F1, "class_f1": CLASS_F1,
            "flag_rule": f"macro_f1 >= {FLAG_F1} or classes_identified >= {FLAG_CLASSES} or file_gain >= {FLAG_FILE_GAIN}",
            "before": summary(rows_out), "after": summary(kept), "columns": rows_out}


def plot_leakage(d: dict, res: dict) -> None:
    rows = res["columns"]
    kept = [r for r in rows if r["kind"] == "kept"]
    fig, axes = plt.subplots(1, 2, figsize=(11, 5.2), sharex=True)
    top = max(r["macro_f1"] for r in rows) * 1.12 or 1
    for ax, shown, title in ((axes[0], rows[:14], "Before: every column"), (axes[1], kept[:14], "After: kept features")):
        names = [r["feature"] for r in shown][::-1]
        vals = [r["macro_f1"] for r in shown][::-1]
        colours = [BLUE if r["kind"] == "kept" else ORANGE for r in shown][::-1]
        ax.barh(names, vals, color=colours, height=0.62)
        ax.set_title(title)
        ax.set_xlim(0, top)
        value_grid(ax)
        ax.axvline(FLAG_F1, color=INK2, linewidth=0.8, linestyle=(0, (4, 3)))
    axes[0].text(FLAG_F1, -0.9, " flag", color=INK2, fontsize=8, va="top")
    axes[0].set_xlabel("macro-F1 of a depth-3 tree on this column alone (held-out rows)")
    axes[1].set_xlabel("macro-F1 of a depth-3 tree on this column alone (held-out rows)")
    handles = [plt.Rectangle((0, 0), 1, 1, color=BLUE), plt.Rectangle((0, 0), 1, 1, color=ORANGE)]
    axes[1].legend(handles, ["kept feature", "dropped column"], loc="upper center",
                   bbox_to_anchor=(0.5, -0.14), ncol=2)
    fig.suptitle(f"{d['dataset']}: what one column alone gives away", x=0.01, ha="left", fontweight="bold")
    fig.tight_layout()
    fig.savefig(OUT / f"{d['dataset']}-leakage.png", dpi=140, bbox_inches="tight")
    plt.close(fig)


# ================================================================ 2. capture fingerprint

def _forest_accuracy(X: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    tr, te = train_test_split(np.arange(len(y)), test_size=HELD_OUT, stratify=y, random_state=0)
    forest = RandomForestClassifier(FINGERPRINT_TREES, max_depth=14, min_samples_leaf=2, n_jobs=4,
                                    random_state=0).fit(X[tr], y[tr])
    majority = float((y[te] == np.bincount(y[tr]).argmax()).mean())
    return float((forest.predict(X[te]) == y[te]).mean()), majority


def fingerprint(d: dict) -> dict:
    rng = np.random.default_rng([SEED, 2])
    kept = d["main"][d["features"]].to_numpy()
    everything = np.column_stack([kept, d["cands"].to_numpy()])
    scopes = {"pool_files": True} if d["dataset"] == "edge" else {"pool_files": True, "all_files": False}
    out = {}
    for scope, pool_only in scopes.items():
        per_class = {}
        for c, rows, codes in _file_tasks(d, rng, pool_only):
            before, base = _forest_accuracy(everything[rows], codes)
            after, _ = _forest_accuracy(kept[rows], codes)
            per_class[d["classes"][c]] = {"files": int(codes.max() + 1), "rows": int(len(rows)),
                                          "majority": base, "before": before, "after": after}
        lift = lambda k: float(np.mean([v[k] - v["majority"] for v in per_class.values()])) if per_class else None
        out[scope] = {"classes": per_class, "mean_lift_before": lift("before"), "mean_lift_after": lift("after")}
    return out


def plot_fingerprint(d: dict, res: dict) -> None:
    scopes = list(res)
    fig, axes = plt.subplots(1, len(scopes), figsize=(5.8 * len(scopes), 5.2), squeeze=False)
    for ax, scope in zip(axes[0], scopes):
        items = res[scope]["classes"]
        if not items:
            ax.axis("off")
            continue
        names = list(items)[::-1]
        y = np.arange(len(names))
        ax.barh(y + 0.19, [items[n]["before"] for n in names], height=0.34, color=ORANGE, label="all columns")
        ax.barh(y - 0.19, [items[n]["after"] for n in names], height=0.34, color=BLUE, label="kept features")
        ax.scatter([items[n]["majority"] for n in names], y, marker="|", s=90, color=INK, zorder=3,
                   label="majority guess")
        ax.set_yticks(y, names)
        ax.set_xlim(0, 1)
        value_grid(ax)
        ax.set_xlabel("accuracy predicting the file a row came from")
        ax.set_title("files of the training captures" if scope == "pool_files" else "training and test captures")
    axes[0][0].legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=3)
    fig.suptitle(f"{d['dataset']}: can the features tell which capture a row is from?", x=0.01, ha="left",
                 fontweight="bold")
    fig.tight_layout()
    fig.savefig(OUT / f"{d['dataset']}-fingerprint.png", dpi=140, bbox_inches="tight")
    plt.close(fig)


# ================================================================ 3. duplicates

def duplicates(d: dict) -> dict:
    """Exact duplicate RECORDS (the whole raw row), which are what prepare removes."""
    report, main = d["report"], d["main"]
    removed = report["duplicate_records_removed"]
    rec = main["record"].to_numpy()
    pool_rec, test_rec = rec[d["pool"]], rec[~d["pool"]]
    out = {"policy": report["dedup_policy"], "test_split": report["test_split"],
           "release_rows": report["release_rows"],
           "duplicate_records_removed": int(sum(removed.values())),
           "duplicate_record_rate": float(sum(removed.values()) / report["release_rows"]),
           "duplicate_records_removed_per_class": removed,
           "train_test_record_overlap_in_sample": int(np.intersect1d(pool_rec, test_rec).size),
           "duplicate_records_inside_sample": int(len(rec) - len(np.unique(rec)))}
    if "test_records_also_in_train" in report:
        out["test_records_also_in_train_removed"] = int(sum(report["test_records_also_in_train"].values()))
    if d["dataset"] == "edge":
        # the split is temporal: within every file the pool rows come before the test rows
        files, row = main["file"].astype(str).to_numpy(), main["row"].to_numpy()
        late = [f for f in np.unique(files)
                if (d["pool"] & (files == f)).any() and ((~d["pool"]) & (files == f)).any()
                and row[d["pool"] & (files == f)].max() >= row[(~d["pool"]) & (files == f)].min()]
        out["files_where_a_pool_row_is_later_than_a_test_row"] = late
    return out


# ================================================================ 3b. behaviour vectors

def vectors(d: dict) -> dict:
    """What the features can and cannot tell apart. Per class: distinct feature vectors, rows, and
    the share of rows whose vector also occurs under another class (the packet-level Bayes-error
    indicator); what the earlier strict rule (dedup on vectors, drop conflicts) would have left;
    and how much of the test split has a vector the pool has."""
    v = d["report"]["vectors"]
    p = data.processed(d["dataset"])
    seen = np.isin(p.vec[p.is_test], p.vec[~p.is_test])
    classes = d["classes"]
    sample = {c: {"test_rows": int(((p.y[p.is_test]) == i).sum()),
                  "seen_any_class": float(seen[p.y[p.is_test] == i].mean()) if (p.y[p.is_test] == i).any() else None}
              for i, c in enumerate(classes)}
    rows = sum(x["rows"] for x in v["release"].values())
    distinct = sum(x["distinct_vectors"] for x in v["release"].values())
    in_conflict = sum(x["rows"] * x["conflict_share"] for x in v["release"].values())
    return {"release": v["release"], "strict_rule": v["strict_rule"],
            "split_overlap_release": v["split_overlap"], "split_overlap_sample": sample,
            "totals": {"rows": rows, "distinct_vectors": distinct, "conflict_share": in_conflict / rows,
                       "strict_rule_classes_surviving": v["strict_rule"]["classes_surviving"],
                       "strict_rule_rows_surviving": v["strict_rule"]["rows_surviving"],
                       "test_rows_with_a_seen_vector": float(seen.mean())}}


def plot_vectors(d: dict, res: dict) -> None:
    classes = d["classes"]
    y = np.arange(len(classes))[::-1]
    rel, strict = res["release"], res["strict_rule"]["per_class"]
    over = res["split_overlap_release"]
    fig, axes = plt.subplots(1, 2, figsize=(12, 0.4 * len(classes) + 2.4), sharey=True)
    ax = axes[0]
    h = 0.27
    ax.barh(y + h, [max(rel[c]["rows"], 1) for c in classes], height=h, color=ORANGE, label="rows in the release")
    ax.barh(y, [max(rel[c]["distinct_vectors"], 1) for c in classes], height=h, color=BLUE, label="distinct feature vectors")
    ax.barh(y - h, [max(strict[c]["rows_surviving"], 1) for c in classes], height=h, color=AQUA,
            label="left by the strict rule")
    ax.set_xscale("log")
    ax.set_yticks(y, classes)
    ax.set_xlabel("count (log scale)")
    ax.set_title("Rows against what the features can tell apart")
    value_grid(ax)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=3)
    ax = axes[1]
    ax.barh(y + 0.19, [rel[c]["conflict_share"] for c in classes], height=0.34, color=BLUE,
            label="rows whose vector also occurs under another class")
    ax.barh(y - 0.19, [over[c]["seen_any_class"] or 0 for c in classes], height=0.34, color=VIOLET,
            label="test rows whose vector occurs in the pool")
    ax.set_xlim(0, 1)
    ax.set_xlabel("share of the class's rows")
    ax.set_title("Ambiguity and train-test overlap")
    value_grid(ax)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=1)
    fig.suptitle(f"{d['dataset']}: how much can a model learn from the feature vectors?", x=0.01, ha="left",
                 fontweight="bold")
    fig.tight_layout()
    fig.savefig(OUT / f"{d['dataset']}-vectors.png", dpi=140, bbox_inches="tight")
    plt.close(fig)


# ================================================================ 4. representativeness

def representativeness(d: dict) -> dict:
    report, classes = d["report"], d["classes"]
    shares = {}
    for split in ("pool", "test"):
        avail = np.array([report["rows_dedup_by_split"][split][c] for c in classes], dtype=float)
        drawn = np.array([report["rows_sampled"][split][c] for c in classes], dtype=float)
        raw = np.array([report["rows_raw"][c] for c in classes], dtype=float)
        shares[split] = {
            "raw_share": dict(zip(classes, (raw / raw.sum()).round(5))),
            "dedup_share": dict(zip(classes, (avail / avail.sum()).round(5))),
            "sample_share": dict(zip(classes, (drawn / drawn.sum()).round(5))),
            "total_variation_dedup_vs_sample": float(0.5 * np.abs(avail / avail.sum() - drawn / drawn.sum()).sum()),
            "total_variation_raw_vs_sample": float(0.5 * np.abs(raw / raw.sum() - drawn / drawn.sum()).sum()),
            "floor_honoured": bool(np.all(drawn >= np.minimum(avail, report["floor"][split]))),
        }
    main, ref, features = d["main"], d["ref"], d["features"]
    ks = {}
    naive = {}
    for split in ("pool", "test"):
        per_class, per_naive = {}, {}
        for c in classes:
            s = main[(main["split"] == split) & (main["label"] == c)]
            r = ref[(ref["split"] == split) & (ref["label"] == c)]
            if len(s) < KS_MIN_ROWS or len(r) < KS_MIN_ROWS:
                continue
            stat = np.array([ks_2samp(s[f].to_numpy(), r[f].to_numpy()).statistic for f in features])
            crit = 1.36 * np.sqrt((len(s) + len(r)) / (len(s) * len(r)))
            per_class[c] = {"rows": int(len(s)), "reference": int(len(r)), "median": float(np.median(stat)),
                            "max": float(stat.max()), "max_feature": features[int(stat.argmax())],
                            "critical_95": float(crit)}
            # what a draw from a single file would have looked like
            files = r["file"].astype(str)
            first = sorted(files.unique())[0]
            one = r[files == first]
            if files.nunique() >= 2 and len(one) >= KS_MIN_ROWS:
                stat1 = np.array([ks_2samp(one[f].to_numpy(), r[f].to_numpy()).statistic for f in features])
                per_naive[c] = {"file": first, "rows": int(len(one)), "median": float(np.median(stat1)),
                                "max": float(stat1.max())}
        ks[split], naive[split] = per_class, per_naive
    return {"class_shares": shares, "ks_sample_vs_reference": ks, "ks_single_file_vs_reference": naive,
            "reference_rows_per_class": data.REFERENCE_ROWS}


def plot_representativeness(d: dict, res: dict) -> None:
    classes = d["classes"]
    fig, axes = plt.subplots(1, 3, figsize=(15, 5.4))
    y = np.arange(len(classes))[::-1]
    sh = res["class_shares"]["pool"]
    ax = axes[0]
    ax.barh(y + 0.19, [max(sh["raw_share"][c], 1e-5) for c in classes], height=0.34, color=ORANGE, label="raw release")
    ax.barh(y - 0.19, [max(sh["sample_share"][c], 1e-5) for c in classes], height=0.34, color=BLUE, label="sample (pool)")
    ax.set_xscale("log")
    ax.set_yticks(y, classes)
    ax.set_xlabel("share of rows (log scale)")
    ax.set_title("Class shares")
    value_grid(ax)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=2)
    for ax, split in zip(axes[1:], ("pool", "test")):
        mine, naive = res["ks_sample_vs_reference"][split], res["ks_single_file_vs_reference"][split]
        names = [c for c in classes if c in mine]
        yy = np.arange(len(names))[::-1]
        ax.scatter([mine[c]["max"] for c in names], yy, color=BLUE, s=28, zorder=3, label="this sample (max over features)")
        ax.scatter([naive[c]["max"] if c in naive else np.nan for c in names], yy, color=ORANGE, s=28,
                   marker="D", zorder=3, label="one file only (max over features)")
        ax.scatter([mine[c]["median"] for c in names], yy, color=BLUE, s=14, facecolor="none", zorder=3,
                   label="this sample (median)")
        ax.set_yticks(yy, names)
        ax.set_xlim(0, 1)
        ax.set_xlabel("KS statistic against the reference sample")
        ax.set_title(f"Per-feature KS, {split} split")
        value_grid(ax)
    axes[1].legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=1)
    fig.suptitle(f"{d['dataset']}: does the sample look like the release?", x=0.01, ha="left", fontweight="bold")
    fig.tight_layout()
    fig.savefig(OUT / f"{d['dataset']}-representativeness.png", dpi=140, bbox_inches="tight")
    plt.close(fig)


# ================================================================ 5. partitions

def hellinger(p: np.ndarray, q: np.ndarray) -> float:
    return float(np.sqrt(0.5 * np.sum((np.sqrt(p) - np.sqrt(q)) ** 2)))


def partitions(d: dict) -> dict:
    out = {}
    for partition in data.PARTITIONS:
        fed = data.load(d["dataset"], partition)
        counts = np.stack([np.bincount(np.r_[n.y_train, n.y_val], minlength=fed.n_classes) for n in fed.nodes])
        overall = counts.sum(0) / counts.sum()
        dist = [hellinger(row / row.sum(), overall) for row in counts]
        out[partition] = {
            "node_rows": counts.sum(1).tolist(),
            "min_rows_required": data.min_node_rows(int(counts.sum()), len(fed.nodes)),
            "class_counts": {n.name: dict(zip(fed.classes, map(int, row))) for n, row in zip(fed.nodes, counts)},
            "hellinger_to_global": dict(zip([n.name for n in fed.nodes], dist)),
            "hellinger_mean": float(np.mean(dist)), "hellinger_max": float(np.max(dist)),
            "classes_absent_per_node": (counts == 0).sum(1).tolist(),
        }
        plot_partition(d["dataset"], partition, fed.classes, [n.name for n in fed.nodes], counts, dist)
    return out


def plot_partition(dataset: str, partition: str, classes: list[str], nodes: list[str], counts: np.ndarray,
                   dist: list[float]) -> None:
    """Nodes x classes: the colour is the share of the NODE's rows, the number its row count."""
    share = counts / counts.sum(1, keepdims=True)
    from matplotlib.colors import LinearSegmentedColormap
    cmap = LinearSegmentedColormap.from_list("ramp", RAMP)
    fig, ax = plt.subplots(figsize=(1.0 + 0.62 * len(classes), 1.4 + 0.6 * len(nodes)))
    ax.imshow(share, cmap=cmap, vmin=0, vmax=max(0.5, float(share.max())), aspect="auto")
    for i in range(share.shape[0]):
        for j in range(share.shape[1]):
            n = counts[i, j]
            text = "" if n == 0 else (f"{n / 1000:.0f}k" if n >= 10_000 else f"{n / 1000:.1f}k" if n >= 1_000 else str(n))
            ax.text(j, i, text, ha="center", va="center", fontsize=7.5,
                    color="#ffffff" if share[i, j] > 0.3 else INK)
    ax.set_xticks(range(len(classes)), classes, rotation=55, ha="right")
    ax.set_yticks(range(len(nodes)), [f"{n}  (H={h:.2f})" for n, h in zip(nodes, dist)])
    ax.set_title(f"{dataset}, {partition}: rows of each class at each node (colour = share of the node)")
    for s in ax.spines.values():
        s.set_visible(False)
    fig.tight_layout()
    fig.savefig(OUT / f"{dataset}-partition-{partition}.png", dpi=140, bbox_inches="tight")
    plt.close(fig)


# ================================================================ driver

def audit(dataset: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    style()
    t0 = time.time()
    d = read(dataset)
    result: dict = {"dataset": dataset, "classes": d["classes"], "seed": SEED, "seconds": {}}
    for name, fn, plot in (("leakage", leakage, plot_leakage), ("fingerprint", fingerprint, plot_fingerprint),
                           ("duplicates", duplicates, None), ("vectors", vectors, plot_vectors),
                           ("representativeness", representativeness,
                                                              plot_representativeness),
                           ("partitions", partitions, None)):
        t = time.time()
        result[name] = fn(d)
        if plot is not None:
            plot(d, result[name])
        result["seconds"][name] = round(time.time() - t, 1)
        print(f"[{dataset}] {name} done in {time.time() - t:.0f}s", flush=True)
    result["seconds"]["total"] = round(time.time() - t0, 1)
    (OUT / f"{dataset}.json").write_text(json.dumps(result, indent=1, default=_json))
    b, a = result["leakage"]["before"], result["leakage"]["after"]
    print(f"[{dataset}] single-column macro-F1: best before {b['max_macro_f1']:.3f} ({b['max_feature']}), "
          f"after {a['max_macro_f1']:.3f} ({a['max_feature']}); "
          f"train-test record overlap {result['duplicates']['train_test_record_overlap_in_sample']}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Bias audit of the processed samples.")
    parser.add_argument("--dataset", choices=data.DATASETS, help="default: both")
    args = parser.parse_args()
    for dataset in ([args.dataset] if args.dataset else data.DATASETS):
        audit(dataset)


if __name__ == "__main__":
    main()
