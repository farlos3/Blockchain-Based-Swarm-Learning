"""Data layer of the swarm-dp experiments: IoT-23, CICIoT2023 and CICIoMT2024, each its own swarm.

    python dpdata.py prepare                      # ciciot23 and iot23 into data/processed/
    python dpdata.py prepare --dataset ciciot23   # ~10 min, reads centric's copy of the release
    python dpdata.py prepare --dataset iot23      # streams the conn logs out of the IoT-23 archive first
    python dpdata.py describe --dataset iot23     # class counts of the pool and test split
    python test_dpdata.py

    import dpdata
    fed = dpdata.load("ciciot23", partition="dir0.5", nodes=5, rows=200_000, seed=42)

`load()` returns the swarm-ids `Federation` (same contract: z-scored float32 features, int64
class indices, a test split no node sees). ciciomt is not rebuilt: it delegates to
swarm-ids/data.py's "iomt" (CICIoMT2024, 19 classes, official split, its own 100k test rows).

Policy (the one swarm-ids uses, applied to the two new releases)
----------------------------------------------------------------
* De-identification: addresses, ports, timestamps, uids and free text are dropped; coarse
  behaviour derived from them stays (IoT-23: port category, protocol, service, connection state,
  history flag counts).
* Dedup removes only exact duplicate RECORDS (hash of every raw column plus the label). Rows that
  merely look alike stay, and so do the same features under two labels (never a conflict drop).
* The budget (`rows` train+val, `rows/5` test) is dealt per class in proportion to the
  deduplicated release with a floor (3,000 pool rows per class, a fifth of that in test; a smaller
  class is kept whole), drawn uniformly over all files of the class.
* Splits. CICIoT2023: the release's own train and test files, minus test records that also occur
  in train. IoT-23: the last 20% of every scenario file's rows (file order is capture order).
* Classes with fewer than 20 deduplicated pool rows are dropped and listed in the summary.
* z-scoring uses the nodes' pooled statistics, at load time (swdata.pooled_scaler).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tarfile
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

HERE = Path(__file__).resolve().parent
SWARM_IDS = HERE.parent / "swarm-ids"
sys.path.insert(0, str(SWARM_IDS))
import data as swdata  # noqa: E402  (swarm-ids/data.py; this module cannot itself be called data.py)

DATASETS = ("iot23", "ciciot23", "ciciomt")
PARTITIONS = swdata.PARTITIONS
BENIGN_CLASS = {"iot23": "Benign", "ciciot23": "BenignTraffic", "ciciomt": "Benign"}
NODES = swdata.NODES
ROWS = 200_000
SEED = 42
FLOOR = swdata.FLOOR                 # pool rows per class at the 500k budget swarm-ids uses
TEST_FRACTION = 0.20                 # test rows = rows * this
TEMPORAL_SHARE = 0.20                # IoT-23: the last share of every file's rows is the test split
MIN_CLASS_ROWS = 20                  # fewer deduplicated pool rows: the class is dropped
CLIP_PERCENTILE = 99.9               # IoT-23: numeric features are clipped here (pool statistic)
DEDUP_POLICY = "exact-records"

RAW = HERE / "data" / "raw"
DATASET = HERE.parent.parent / "dataset"      # the shared raw releases
PROCESSED = HERE / "data" / "processed"
CICIOT_DIR = DATASET / "CICIoT2023" / "neto"
IOT_ARCHIVE = RAW / "iot_23_datasets_small.tar.gz"
IOT_DIR = RAW / "iot23"
IOT_ARCHIVE_BYTES = 9_373_916_249

# ---------------------------------------------------------------- CICIoT2023

CICIOT_LABEL = "Label_orig"
CICIOT_NON_FEATURES = ("Label", "Label_orig", "attack_class", "label")
# Audited on a 10% sample of the release (single-feature depth-10 tree, pool -> test macro-F1):
# IAT alone scores 0.68 (the next feature 0.23): it names the capture, as in CICIoMT, so it goes.
# Number and Weight score 0.03 (chance) here: Number is 9.5 for 96% of the rows in both files, so
# unlike in CICIoMT they do not tell captures apart and stay. prepare stores its own audit of
# every column in the summary ("audit").
CICIOT_LEAKY = {
    "IAT": "inter-arrival time of the window: a per-capture constant that names the file "
           "(audit: single-feature macro-F1 0.68 against 0.23 for the next best column)",
}
CICIOT_BATCH = 500_000

# ---------------------------------------------------------------- IoT-23

IOT_MEMBER = re.compile(r"(CTU-[^/]+|[^/]*Capture[^/]*)/bro/conn\.log\.labeled$")
IOT_NUMERIC = ("duration", "orig_bytes", "resp_bytes", "missed_bytes", "orig_pkts", "orig_ip_bytes",
               "resp_pkts", "resp_ip_bytes")
IOT_COLUMNS = ("ts", "uid", "id.orig_h", "id.orig_p", "id.resp_h", "id.resp_p", "proto", "service",
               "duration", "orig_bytes", "resp_bytes", "conn_state", "local_orig", "local_resp",
               "missed_bytes", "history", "orig_pkts", "orig_ip_bytes", "resp_pkts", "resp_ip_bytes", "tail")
IOT_STATES = ("S0", "S1", "SF", "REJ", "S2", "S3", "RSTO", "RSTR", "RSTOS0", "RSTRH", "SH", "SHR", "OTH")
IOT_PROTOCOLS = ("tcp", "udp", "icmp")
IOT_HISTORY = "SHADFRCGTWIQ"         # Zeek history letters; upper case = originator, lower = responder
IOT_TOP_SERVICES = 8
IOT_CHUNK = 250_000
IOT_DROPPED = {
    "ts": "timestamp: which capture and which minute",
    "uid": "connection id: unique per flow",
    "id.orig_h": "address of the sender: names the infected device",
    "id.resp_h": "address of the receiver",
    "id.orig_p": "ephemeral source port: names the host and tool",
    "id.resp_p": "port: replaced by its category (well-known / registered / dynamic)",
    "local_orig": "empty in the release", "local_resp": "empty in the release",
    "history": "raw string: replaced by a letter count per TCP flag and its length",
    "tunnel_parents": "empty; the label columns are the target, not features",
}
IOT_DERIVED = {
    "port_wellknown/registered/dynamic": "id.resp_p below 1024 / 1024-49151 / 49152 and above",
    "hist_o_X / hist_r_X": "how often letter X occurs in Zeek's history string, originator (upper case) and responder (lower case)",
    "history_len": "length of the history string",
}


# ================================================================ small helpers

def _canon(text: str) -> str:
    return re.sub(r"[^a-z0-9&]", "", text.lower())


def _chunks(path: Path):
    return pd.read_csv(path, sep="\t", header=None, names=IOT_COLUMNS, comment="#", dtype=str,
                       keep_default_na=False, chunksize=IOT_CHUNK, quoting=3, on_bad_lines="skip",
                       engine="c")


def _num(col: pd.Series) -> np.ndarray:
    return pd.to_numeric(col, errors="coerce").fillna(0.0).to_numpy(np.float64)


def iot_label(tail: pd.Series) -> pd.Series:
    """'(empty)   Malicious   Okiru' -> 'Okiru'; Benign rows -> 'Benign'; unlabeled detail -> the label."""
    parts = tail.str.strip().str.split(r"\s+", n=2, expand=True)
    for k in range(3):
        if k not in parts:
            parts[k] = "-"
    label, detail = parts[1].fillna("-"), parts[2].fillna("-")
    out = detail.where(~detail.isin(["-", "(empty)", ""]), label)
    return out.where(label.str.lower() != "benign", "Benign")


def iot_feature_names(services: tuple[str, ...]) -> list[str]:
    hist = [f"hist_{'o' if upper else 'r'}_{ch}" for ch in IOT_HISTORY for upper in (True, False)]
    return (list(IOT_NUMERIC) + ["history_len"] + hist + ["port_wellknown", "port_registered", "port_dynamic"]
            + [f"state_{s}" for s in IOT_STATES] + [f"proto_{p}" for p in IOT_PROTOCOLS]
            + [f"service_{'none' if s == '-' else s}" for s in services] + ["service_other"])


def iot_features(df: pd.DataFrame, services: tuple[str, ...]) -> np.ndarray:
    """Feature matrix (float32, iot_feature_names order) of a chunk of raw rows (all str)."""
    cols = [_num(df[c]) for c in IOT_NUMERIC]
    hist = df["history"].where(~df["history"].isin(["-", "(empty)"]), "")
    cols.append(hist.str.len().to_numpy(np.float64))
    for ch in IOT_HISTORY:
        cols.append(hist.str.count(ch).to_numpy(np.float64))
        cols.append(hist.str.count(ch.lower()).to_numpy(np.float64))
    port = _num(df["id.resp_p"])
    cols += [port < 1024, (port >= 1024) & (port < 49152), port >= 49152]
    cols += [df["conn_state"] == s for s in IOT_STATES]
    cols += [df["proto"] == p for p in IOT_PROTOCOLS]
    cols += [df["service"] == s for s in services]
    cols.append(~df["service"].isin(services))
    return np.column_stack([np.asarray(c, dtype=np.float64) for c in cols]).astype(np.float32)


# ================================================================ pass 1: scan the release

@dataclass
class RawScan:
    rec: np.ndarray         # (N,) uint64 hash of the whole raw record plus its label
    cls: np.ndarray         # (N,) uint8 index into `labels`
    rows: np.ndarray        # rows per file; the global row id is the offset of the file plus its position
    labels: list[str]       # raw class names, by code
    lo: np.ndarray | None = None    # per-feature range over the release (ciciot23)
    hi: np.ndarray | None = None
    extra: dict | None = None


def _ciciot_features() -> list[str]:
    names = pq.ParquetFile(CICIOT_DIR / "train.parquet").schema_arrow.names
    return [c for c in names if c not in CICIOT_NON_FEATURES]


def _ciciot_batches(path: Path, columns: list[str]):
    f = pq.ParquetFile(path, read_dictionary=[CICIOT_LABEL])
    for batch in f.iter_batches(batch_size=CICIOT_BATCH, columns=columns + [CICIOT_LABEL]):
        arr = batch.column(CICIOT_LABEL)
        if not pa.types.is_dictionary(arr.type):
            arr = arr.dictionary_encode()
        if isinstance(arr, pa.ChunkedArray):
            arr = arr.combine_chunks()
        X = np.column_stack([np.nan_to_num(batch.column(c).to_numpy(zero_copy_only=False).astype(np.float32),
                                           nan=0.0, posinf=0.0, neginf=0.0) for c in columns])
        yield X, arr.dictionary.to_pylist(), arr.indices.to_numpy(zero_copy_only=False)


def scan_ciciot23() -> tuple[RawScan, list[Path]]:
    files = [CICIOT_DIR / "train.parquet", CICIOT_DIR / "test.parquet"]
    for f in files:
        if not f.exists():
            raise FileNotFoundError(f"{f} is missing; centric's data step provides it")
    features = _ciciot_features()
    labels: list[str] = []
    rec, cls, rows, lo, hi = [], [], [], None, None
    t0 = time.time()
    for path in files:
        n = 0
        for X, names, idx in _ciciot_batches(path, features):
            code = np.array([labels.index(s) if s in labels else (labels.append(s) or len(labels) - 1)
                             for s in names], dtype=np.int64)[idx]
            rec.append(swdata.row_hash(np.column_stack([X, code.astype(np.float32)])))
            cls.append(code.astype(np.uint8))
            lo = X.min(0) if lo is None else np.minimum(lo, X.min(0))
            hi = X.max(0) if hi is None else np.maximum(hi, X.max(0))
            n += len(X)
        rows.append(n)
        print(f"  scanned {path.name}: {n:,} rows ({time.time() - t0:.0f}s)", flush=True)
    return RawScan(np.concatenate(rec), np.concatenate(cls), np.array(rows, dtype=np.int64), labels, lo, hi), files


def _scan_iot_file(job: tuple[int, Path]):
    file_id, path = job
    labels: list[str] = []
    rec, cls, n = [], [], 0
    services: dict[str, int] = {}
    for chunk in _chunks(path):
        rec.append(pd.util.hash_pandas_object(chunk, index=False).to_numpy(np.uint64))
        label = iot_label(chunk["tail"])
        code = pd.Categorical(label).codes.astype(np.int64)
        names = list(pd.Categorical(label).categories)
        local = np.array([labels.index(s) if s in labels else (labels.append(s) or len(labels) - 1)
                          for s in names], dtype=np.int64)
        cls.append(local[code].astype(np.uint16))
        for k, v in chunk["service"].value_counts().items():
            services[k] = services.get(k, 0) + int(v)
        n += len(chunk)
    return file_id, np.concatenate(rec), np.concatenate(cls), labels, services, n


def iot_files() -> list[Path]:
    files = sorted(IOT_DIR.glob("*.conn.log.labeled"))
    if not files:
        raise FileNotFoundError(f"{IOT_DIR} is empty; run: python dpdata.py prepare --dataset iot23")
    return files


def extract_iot23() -> None:
    """The conn.log.labeled members out of the archive, streamed once (mode r|gz); a marker is
    written last so a rerun skips. Pcaps and everything else are read past, not written."""
    marker = IOT_DIR / "COMPLETE"
    if marker.exists():
        return
    if not IOT_ARCHIVE.exists() or IOT_ARCHIVE.stat().st_size != IOT_ARCHIVE_BYTES:
        raise FileNotFoundError(f"{IOT_ARCHIVE} is missing or incomplete (want {IOT_ARCHIVE_BYTES:,} bytes)")
    IOT_DIR.mkdir(parents=True, exist_ok=True)
    t0, found, size = time.time(), 0, 0
    with tarfile.open(IOT_ARCHIVE, mode="r|gz") as tar:
        for member in tar:
            hit = IOT_MEMBER.search(member.name) if member.isfile() else None
            if hit is None:
                continue
            dest = IOT_DIR / f"{hit.group(1)}.conn.log.labeled"
            partial = dest.with_name(dest.name + ".part")
            with tar.extractfile(member) as src, partial.open("wb") as out:
                while block := src.read(1 << 22):
                    out.write(block)
            partial.replace(dest)
            found, size = found + 1, size + member.size
            print(f"  {time.time() - t0:5.0f}s {found:3d} {dest.name} ({member.size:,} bytes)", flush=True)
    if not found:
        raise RuntimeError("no */bro/conn.log.labeled members in the archive")
    marker.write_text(f"{found} files, {size:,} bytes\n")


def scan_iot23(workers: int) -> tuple[RawScan, list[Path]]:
    extract_iot23()
    files = iot_files()
    jobs = sorted(enumerate(files), key=lambda j: -j[1].stat().st_size)
    done, t0 = {}, time.time()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for file_id, rec, cls, labels, services, n in pool.map(_scan_iot_file, jobs):
            done[file_id] = (rec, cls, labels, services, n)
            print(f"  scanned {files[file_id].name}: {n:,} rows ({time.time() - t0:.0f}s)", flush=True)
    # raw label spellings merge by their alphanumeric lower-case key; the commonest spelling names the class
    spell: dict[str, dict[str, int]] = {}
    for i in done:
        rec, cls, labels, _, _ = done[i]
        for code, s in enumerate(labels):
            spell.setdefault(_canon(s), {})[s] = spell.get(_canon(s), {}).get(s, 0) + int((cls == code).sum())
    names = {k: max(v, key=v.get) for k, v in spell.items()}
    index = {k: j for j, k in enumerate(sorted(names))}
    labels_all = [names[k] for k in sorted(names)]
    cls_all, services = [], {}
    for i in range(len(files)):
        rec, cls, labels, svc, n = done[i]
        remap = np.array([index[_canon(s)] for s in labels], dtype=np.uint8)
        cls_all.append(remap[cls])
        for k, v in svc.items():
            services[k] = services.get(k, 0) + v
    rows = np.array([done[i][4] for i in range(len(files))], dtype=np.int64)
    scan = RawScan(np.concatenate([done[i][0] for i in range(len(files))]), np.concatenate(cls_all), rows,
                   labels_all, extra={"services": services, "spellings": {k: v for k, v in spell.items() if len(v) > 1}})
    return scan, files


# ================================================================ dedup and selection

def select(dataset: str, scan: RawScan, files: list[Path], rows: int, seed: int) -> dict:
    """Pass-1 arrays -> which rows are the sample. Returns the global ids of the sampled rows,
    their part (0 pool, 1 test), the class list and the report."""
    n_raw = len(scan.cls)
    offsets = np.concatenate([[0], np.cumsum(scan.rows)])
    rng = np.random.default_rng([seed, 21 + DATASETS.index(dataset)])
    keep = swdata.first_occurrence(scan.rec)
    report: dict = {"rows_raw": _count(scan.cls, scan.labels)}
    removed = np.ones(n_raw, dtype=bool)
    removed[keep] = False
    report["duplicate_records_removed"] = _count(scan.cls[removed], scan.labels)
    kf = np.searchsorted(offsets, keep, side="right") - 1
    if dataset == "ciciot23":
        part = (kf == 1).astype(np.int8)
        gone = np.flatnonzero(removed)
        in_train = np.isin(scan.rec[gone], scan.rec[keep[part == 0]])
        in_test = gone >= offsets[1]
        report["test_records_also_in_train"] = _count(scan.cls[gone[in_test & in_train]], scan.labels)
        report["test_split"] = "the release's own test file (records also in train are already gone)"
    else:
        part = np.zeros(len(keep), dtype=np.int8)
        for i in range(len(files)):
            idx = np.flatnonzero(kf == i)
            part[idx[len(idx) - int(round(TEMPORAL_SHARE * len(idx))):]] = 1
        report["test_split"] = f"the last {TEMPORAL_SHARE:.0%} of every file's rows after dedup (file order is capture order)"
    kc = scan.cls[keep]
    pool_dedup = np.bincount(kc[part == 0], minlength=len(scan.labels))
    kept_codes = [c for c in range(len(scan.labels)) if pool_dedup[c] >= MIN_CLASS_ROWS]
    benign = BENIGN_CLASS[dataset]
    order = sorted(kept_codes, key=lambda c: (scan.labels[c] != benign, scan.labels[c]))
    classes = [scan.labels[c] for c in order]
    if benign not in classes:
        raise RuntimeError(f"{dataset}: benign class {benign!r} not among {classes}")
    dropped = {scan.labels[c]: {"pool_rows": int(pool_dedup[c]),
                                "test_rows": int(((kc == c) & (part == 1)).sum())}
               for c in range(len(scan.labels)) if c not in kept_codes}
    report["classes_dropped"] = dropped
    report["rows_dedup"] = {"pool": _count(kc[part == 0], scan.labels), "test": _count(kc[part == 1], scan.labels)}
    new = np.full(len(scan.labels), -1, dtype=np.int64)
    new[order] = np.arange(len(order))
    kn = new[kc]                                  # class index in `classes`, -1 for a dropped class

    test_rows = int(rows * TEST_FRACTION)
    budgets = ((rows, FLOOR), (test_rows, int(FLOOR * TEST_FRACTION)))
    chosen_id, chosen_part = [], []
    for p, (budget, floor) in enumerate(budgets):
        avail = np.bincount(kn[(part == p) & (kn >= 0)], minlength=len(classes))
        take = swdata.allocate(avail, budget, floor)
        for c in range(len(classes)):
            idx = np.flatnonzero((kn == c) & (part == p))
            pick = swdata._draw(rng, idx, int(take[c]))
            chosen_id.append(keep[pick])
            chosen_part.append(np.full(len(pick), p, dtype=np.int8))
    ids, parts = np.concatenate(chosen_id), np.concatenate(chosen_part)
    srt = np.argsort(ids, kind="stable")
    ids, parts = ids[srt], parts[srt]
    report["floor"] = {"pool": budgets[0][1], "test": budgets[1][1]}
    report["rows_budget"] = {"pool": rows, "test": test_rows}
    return {"ids": ids, "part": parts, "classes": classes, "code": new, "report": report,
            "offsets": offsets, "benign": classes.index(benign)}


def _count(codes: np.ndarray, names: list[str]) -> dict[str, int]:
    return {n: int(c) for n, c in zip(names, np.bincount(codes, minlength=len(names)))}


# ================================================================ pass 2: read the chosen rows

def read_ciciot23(ids: np.ndarray, offsets: np.ndarray, files: list[Path]) -> np.ndarray:
    features = _ciciot_features()
    out = []
    for f, path in enumerate(files):
        want = ids[(ids >= offsets[f]) & (ids < offsets[f + 1])] - offsets[f]
        start = 0
        for X, _, _ in _ciciot_batches(path, features):
            lo, hi = np.searchsorted(want, [start, start + len(X)])
            if hi > lo:
                out.append(X[want[lo:hi] - start])
            start += len(X)
        if start != scan_rows(offsets, f):
            raise RuntimeError(f"{path.name}: {start} rows now, {scan_rows(offsets, f)} when scanned")
    return np.concatenate(out)


def scan_rows(offsets: np.ndarray, f: int) -> int:
    return int(offsets[f + 1] - offsets[f])


def _read_iot_file(job: tuple[int, Path, np.ndarray, tuple[str, ...]]):
    file_id, path, want, services = job
    xs, start = [], 0
    for chunk in _chunks(path):
        lo, hi = np.searchsorted(want, [start, start + len(chunk)])
        if hi > lo:
            xs.append(iot_features(chunk.iloc[want[lo:hi] - start], services))
        start += len(chunk)
    n = len(iot_feature_names(services))
    return file_id, start, (np.concatenate(xs) if xs else np.empty((0, n), np.float32))


def read_iot23(ids: np.ndarray, offsets: np.ndarray, files: list[Path], services: tuple[str, ...],
               workers: int) -> np.ndarray:
    jobs = []
    for f, path in enumerate(files):
        want = ids[(ids >= offsets[f]) & (ids < offsets[f + 1])] - offsets[f]
        if len(want):
            jobs.append((f, path, want, services))
    jobs.sort(key=lambda j: -len(j[2]))
    got, t0 = {}, time.time()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for f, n_rows, X in pool.map(_read_iot_file, jobs):
            if n_rows != scan_rows(offsets, f):
                raise RuntimeError(f"{files[f].name}: {n_rows} rows now, {scan_rows(offsets, f)} when scanned")
            got[f] = X
            print(f"  read {files[f].name}: {len(X):,} rows ({time.time() - t0:.0f}s)", flush=True)
    return np.concatenate([got[f] for f in sorted(got)])


# ================================================================ audit and prepare

def audit_columns(X: np.ndarray, y: np.ndarray, is_test: np.ndarray, names: list[str], columns) -> dict:
    """Single-feature decision tree (depth 10) fitted on the pool, macro-F1 on the test split."""
    from sklearn.metrics import f1_score
    from sklearn.tree import DecisionTreeClassifier
    out = {}
    for c in columns:
        j = names.index(c)
        tree = DecisionTreeClassifier(max_depth=10, random_state=0).fit(X[~is_test][:, [j]], y[~is_test])
        out[c] = round(float(f1_score(y[is_test], tree.predict(X[is_test][:, [j]]), average="macro")), 4)
    return out


def prepare(dataset: str, workers: int = 2) -> Path:
    if dataset == "ciciomt":
        print("ciciomt is swarm-ids' iomt; nothing to build")
        return swdata.PROCESSED / "iomt.parquet"
    PROCESSED.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    seconds: dict[str, float] = {}
    print(f"[{dataset}] pass 1: scanning the release", flush=True)
    scan, files = scan_ciciot23() if dataset == "ciciot23" else scan_iot23(workers)
    seconds["scan"] = time.time() - t0
    print(f"[{dataset}] {len(scan.rec):,} rows in {len(files)} files", flush=True)

    t1 = time.time()
    sel = select(dataset, scan, files, ROWS, SEED)
    seconds["dedup_and_select"] = time.time() - t1
    ids, part, classes, offsets = sel["ids"], sel["part"], sel["classes"], sel["offsets"]
    print(f"[{dataset}] pass 2: reading {len(ids):,} chosen rows", flush=True)

    t2 = time.time()
    extra: dict = {}
    if dataset == "ciciot23":
        names = _ciciot_features()
        X = read_ciciot23(ids, offsets, files)
    else:
        top = sorted(scan.extra["services"].items(), key=lambda kv: -kv[1])
        services = tuple(k for k, _ in top if k not in ("(empty)", ""))[:IOT_TOP_SERVICES]
        names = iot_feature_names(services)
        X = read_iot23(ids, offsets, files, services, workers)
        extra["services_kept"] = list(services)
        extra["label_spellings_merged"] = scan.extra["spellings"]
    seconds["read_selected"] = time.time() - t2
    y = sel["code"][scan.cls[ids]]
    is_test = part == 1
    fi = np.searchsorted(offsets, ids, side="right") - 1
    pos = (ids - offsets[fi]).astype(np.uint32)

    constant = [n for n, a, b in zip(names, X.min(0), X.max(0)) if a == b]
    dropped: dict[str, str] = {}
    audit: dict = {}
    if dataset == "ciciot23":
        audit = audit_columns(X, y, is_test, names, [n for n in names if n not in constant])
        dropped = dict(CICIOT_LEAKY)
    else:
        dropped = dict(IOT_DROPPED)
    keep_names = [n for n in names if n not in constant and n not in dropped]
    X = X[:, [names.index(n) for n in keep_names]]
    clip: dict[str, float] = {}
    if dataset == "iot23":
        for j, n in enumerate(keep_names):
            if X[:, j].max() <= 1:
                continue
            hi = float(np.percentile(X[~is_test][:, j], CLIP_PERCENTILE))
            if hi > X[:, j].min():
                clip[n] = hi
                X[:, j] = np.minimum(X[:, j], np.float32(hi))
    # the audit's own verdict is on record next to the decision
    record = np.empty(len(ids), dtype=np.uint64)
    record[:] = scan.rec[ids]

    rng = np.random.default_rng([SEED, 9])
    perm = rng.permutation(len(ids))
    fnames = np.array([f.name.replace(".conn.log.labeled", "").replace(".parquet", "") for f in files])
    frame = pd.DataFrame(X[perm], columns=keep_names)
    frame["label"] = pd.Categorical(np.array(classes)[y[perm]], categories=classes)
    frame["file"] = pd.Categorical(fnames[fi[perm]])
    frame["split"] = pd.Categorical(np.where(is_test[perm], "test", "pool"), categories=["pool", "test"])
    frame["row"] = pos[perm]
    frame["record"] = record[perm]
    frame.to_parquet(PROCESSED / f"{dataset}.parquet", index=False, compression="zstd")

    pool_X = X[~is_test].astype(np.float64)
    mean, std = pool_X.mean(0), pool_X.std(0)
    rep = sel["report"]
    sampled = {p: _count(y[part == i], classes) for i, p in enumerate(("pool", "test"))}
    report = {
        "dataset": dataset, "dedup_policy": DEDUP_POLICY, "seed": SEED, "rows": ROWS,
        "test_rows": int(ROWS * TEST_FRACTION), "classes": classes, "benign": sel["benign"],
        "features": keep_names, "dropped": dropped, "constant_dropped": constant, "audit": audit,
        "derived": IOT_DERIVED if dataset == "iot23" else {}, "clip_p999": clip,
        "n_files": len(files), "release_rows": int(len(scan.rec)),
        "dedup_scale": {"mean": mean.tolist(), "scale": np.where(std > 1e-12, std, 1.0).tolist()},
        **{k: v for k, v in rep.items()}, "rows_sampled": sampled, **extra,
        "by_file": {fnames[i]: {"raw": int(scan.rows[i]),
                                "sampled": int((fi == i).sum()), "sampled_test": int(((fi == i) & is_test).sum())}
                    for i in range(len(files))},
        "seconds": {k: round(v, 1) for k, v in seconds.items()},
    }
    report["seconds"]["total"] = round(time.time() - t0, 1)
    (PROCESSED / f"{dataset}.json").write_text(json.dumps(report, indent=1))
    print(f"[{dataset}] done in {time.time() - t0:.0f}s: {len(ids):,} sampled rows", flush=True)
    return PROCESSED / f"{dataset}.parquet"


# ================================================================ loading

_CACHE: dict[str, swdata.Processed] = {}


def summary(dataset: str) -> dict:
    path = (swdata.PROCESSED / "iomt.json") if dataset == "ciciomt" else PROCESSED / f"{dataset}.json"
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing; run: python dpdata.py prepare --dataset {dataset}")
    return json.loads(path.read_text())


def is_prepared(dataset: str) -> bool:
    if dataset == "ciciomt":
        return (swdata.PROCESSED / "iomt.parquet").exists()
    return (PROCESSED / f"{dataset}.parquet").exists() and (PROCESSED / f"{dataset}.json").exists()


def describe(dataset: str) -> dict:
    """Classes, feature names and the class counts of the sampled pool and test split."""
    r = summary(dataset)
    sampled = r["rows_sampled"]
    return {"dataset": dataset, "classes": r["classes"], "features": r["features"], "benign": r["benign"],
            "pool": sampled["pool"], "test": sampled["test"], "dedup_policy": r["dedup_policy"]}


def processed(dataset: str) -> swdata.Processed:
    if dataset not in _CACHE:
        path = PROCESSED / f"{dataset}.parquet"
        if not path.exists():
            raise FileNotFoundError(f"{path} is missing; run: python dpdata.py prepare --dataset {dataset}")
        report = json.loads(path.with_suffix(".json").read_text())
        table = pq.read_table(path)
        features, classes = report["features"], report["classes"]
        X = np.column_stack([table[c].to_numpy() for c in features]).astype(np.float32, copy=False)
        y = pd.Categorical(table["label"].to_pandas(), categories=classes).codes.astype(np.int64)
        _CACHE[dataset] = swdata.Processed(
            dataset, classes, features, report["benign"], X, y,
            table["file"].to_pandas().astype(str).to_numpy(), table["row"].to_numpy(), table["record"].to_numpy(),
            swdata.row_hash(swdata.release_scaled(report, X)),
            (table["split"].to_pandas().astype(str) == "test").to_numpy(), report)
    return _CACHE[dataset]


def load(dataset: str, partition: str = "dir0.5", nodes: int = NODES, rows: int = ROWS,
         seed: int = SEED) -> swdata.Federation:
    """The federation of one dataset: `rows` sampled rows dealt to `nodes` nodes by `partition`,
    each node split 90/10 into train and val, plus the shared test split."""
    if dataset not in DATASETS:
        raise ValueError(f"dataset must be one of {DATASETS}, not {dataset!r}")
    if dataset == "ciciomt":
        fed = swdata.load("iomt", partition, nodes, rows, seed)
        fed.dataset = "ciciomt"
        return fed
    p = processed(dataset)
    pool = np.flatnonzero(~p.is_test)
    pick = pool[swdata.subsample(p.y[pool], rows, seed)]
    y_pool = p.y[pick]
    dealt = swdata.partition_rows(y_pool, partition, nodes, seed, swdata.min_node_rows(len(pick), nodes))
    splits, moments = [], []
    for k, idx in enumerate(dealt):
        rng = np.random.default_rng([seed, PARTITIONS.index(partition), 100 + k])
        train, val = swdata._split_node(y_pool, idx, rng)
        train, val = pick[train], pick[val]
        splits.append((train, val))
        X = p.X[train].astype(np.float64)
        moments.append((len(train), X.mean(0), X.var(0)))
    mean, scale = swdata.pooled_scaler(moments)
    mean32, scale32 = mean.astype(np.float32), scale.astype(np.float32)
    z = lambda r: ((p.X[r] - mean32) / scale32).astype(np.float32)
    node_list = [swdata.Node(f"node{k + 1}", z(tr), p.y[tr].copy(), z(va), p.y[va].copy())
                 for k, (tr, va) in enumerate(splits)]
    test = np.flatnonzero(p.is_test)
    seen = np.isin(p.vec[test], p.vec[pick])
    return swdata.Federation(dataset, partition, seed, list(p.classes), list(p.features), node_list,
                             z(test), p.y[test].copy(), p.benign, seen)


# ================================================================ command line

def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare the swarm-dp datasets.")
    parser.add_argument("command", choices=["prepare", "describe"])
    parser.add_argument("--dataset", choices=DATASETS, help="default: ciciot23 and iot23")
    parser.add_argument("--workers", type=int, default=2, help="parser processes for IoT-23")
    args = parser.parse_args()
    todo = [args.dataset] if args.dataset else ["ciciot23", "iot23"]
    for dataset in todo:
        if args.command == "prepare":
            prepare(dataset, args.workers)
        else:
            d = describe(dataset)
            print(json.dumps({k: d[k] for k in ("dataset", "pool", "test")}, indent=1))


if __name__ == "__main__":
    main()
