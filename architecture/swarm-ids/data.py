"""Edge-IIoTset and CICIoMT2024, each as its own swarm: de-identified, exact duplicate records
removed before splitting, sampled per class from every file, split across nodes.

    python data.py prepare                   # edge and iomt into data/processed/ (~10 + 2 min)
    python data.py prepare --dataset iomt
    python bias.py                           # the bias audit of what prepare built

CONTRACT (fixed; federation.py, architectures.py and run.py are written against it):
`load()` returns a `Federation` whose nodes hold z-scored float32 features and int64 class
indices into `Federation.classes`; the test split is the federation's own, never seen by a node.

What is done about the sampling bias, and what is deliberately not done
-----------------------------------------------------------------------
* De-identification. Columns that name a capture rather than describe behaviour (addresses,
  ports, timestamps, checksums, raw sequence numbers, stream and transaction indices, payload
  text) are dropped; each keeps a one-line reason in EDGE_DROPPED / IOMT_DROPPED. What they
  implied about behaviour survives as coarse indicators derived from them (EDGE_DERIVED): which
  protocol a packet is, and which service its port belongs to. Without those, 15 Edge classes
  collapse into a handful of identical-looking vectors (see bias.py, "vectors").
* Dedup removes only exact duplicate RECORDS: the hash is taken of the whole raw row (every
  CSV column, identifiers and timestamps included, plus the label), so a flood's repeated
  packets are not collapsed by their behaviour. Packets that look alike under different labels
  are real traffic and stay, at their natural frequency.
* Splits. Edge: the last 20% of every file's rows are the test split (file order is capture
  order), so test traffic is later than training traffic. CICIoMT: its official train and test
  captures, minus test records that also occur in training.
* The budget (ROWS train+val, TEST_ROWS test) is shared out per class in proportion to the
  deduplicated release, with a floor, and each class is drawn uniformly over *all* its files,
  not from the head of one capture.

Edge-IIoTset: the 24 per-attack / per-sensor CSVs of the release (20.9M packets, read from
centric's copy). CICIoMT2024: the WiFi/MQTT window-feature CSVs UNB ships (8.8M windows, 72
files, streamed out of the archive EAI downloaded).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tarfile
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

DATASETS = ("edge", "iomt")
PARTITIONS = ("iid", "dir0.5", "dir0.1")
NODES = 5
ROWS = 500_000          # train + val rows per dataset, before they are dealt to the nodes
TEST_ROWS = 100_000
SEED = 42

HERE = Path(__file__).resolve().parent
RAW = HERE / "data" / "raw"
DATASET = HERE.parent.parent / "dataset"      # the shared raw releases: CICIoT2023, Edge-IIoTset, CICIoMT2024
WORK = HERE / "data" / "work"                  # scans of the releases, reused if prepare is rerun
PROCESSED = HERE / "data" / "processed"

# the releases are read where earlier experiments already put them; nothing is downloaded
EDGE_FULL = DATASET / "Edge-IIoTset" / "edge-full"
CICIOMT_ZIP = DATASET / "CICIoMT2024" / "CICIoMT2024.zip"
CICIOMT_CSV = DATASET / "CICIoMT2024" / "csv"

# ---------------------------------------------------------------- sampling

DEDUP_POLICY = "exact-records"
FLOOR = 3_000           # a class with fewer rows is kept whole, any other gets at least this many
TEST_SHARE = 0.20       # Edge: the last share of every file's rows is the test split
VAL_SHARE = 0.10        # per node, stratified
REFERENCE_ROWS = 20_000  # per class and split: the reference sample the audit compares against
MIN_NODE_SHARE = 0.05   # a node gets at least this share of an even split (see min_node_rows)
MAX_REDRAWS = 2_000
MIN_CLASS_ROWS = 20     # bias.py: a class with fewer rows than this "does not survive" a rule
BENIGN_CLASS = {"edge": "Normal", "iomt": "Benign"}

# ---------------------------------------------------------------- Edge-IIoTset columns

EDGE_CLASSES = ("Normal", "Backdoor", "DDoS_HTTP", "DDoS_ICMP", "DDoS_TCP", "DDoS_UDP", "MITM",
                "OS_Fingerprinting", "Password", "Port_Scanning", "Ransomware", "SQL_injection",
                "Uploading", "Vulnerability_scanner", "XSS")
EDGE_CATEGORY = {   # Ferrag et al.'s families, for reports
    "Normal": "Benign", "DDoS_HTTP": "DoS/DDoS", "DDoS_ICMP": "DoS/DDoS", "DDoS_TCP": "DoS/DDoS",
    "DDoS_UDP": "DoS/DDoS", "Port_Scanning": "InfoGather", "Vulnerability_scanner": "InfoGather",
    "OS_Fingerprinting": "InfoGather", "SQL_injection": "Injection", "XSS": "Injection",
    "Uploading": "Injection", "MITM": "MITM", "Backdoor": "Malware", "Ransomware": "Malware",
    "Password": "Malware"}

# kept as numbers (Wireshark wrote flags as hex "0x00000018"; anything non-numeric is 0, which is
# how centric reads the same files). The release has a few misaligned rows (a comma inside a DNS
# name shifts the fields after it; the UDP flood's rows carry the source address in frame.time and
# the UDP port in tcp.srcport); they are part of the release and are left as they are.
EDGE_NUMERIC = (
    "arp.opcode", "arp.hw.size", "icmp.seq_le", "icmp.unused", "http.content_length",
    "http.response", "tcp.connection.fin", "tcp.connection.rst", "tcp.connection.syn",
    "tcp.connection.synack", "tcp.flags", "tcp.flags.ack", "tcp.len", "udp.time_delta",
    "dns.qry.name.len", "dns.qry.qu", "dns.qry.type", "dns.retransmission",
    "dns.retransmit_request", "dns.retransmit_request_in", "mqtt.conack.flags",
    "mqtt.conflag.cleansess", "mqtt.conflags", "mqtt.hdrflags", "mqtt.len", "mqtt.msg_decoded_as",
    "mqtt.msgtype", "mqtt.proto_len", "mqtt.topic_len", "mqtt.ver", "mbtcp.len", "mbtcp.unit_id")
# Behavioural text fields become 0/1 columns instead of dummy-coding every string: the release
# holds 14 distinct HTTP versions only because attack payloads were glued onto the field, and a
# referer or protocol name is information only as present / absent. The vocabularies below are
# the whole release's (counted over all 20.9M rows).
EDGE_BINARY = (
    "http.request.method=GET", "http.request.method=POST", "http.request.method=other",
    "http.request.version=1.0", "http.request.version=1.1", "http.referer.present",
    "mqtt.protoname=MQTT")
EDGE_RECODED = ("http.request.method", "http.referer", "http.request.version", "mqtt.protoname")
EDGE_EMPTY = ("", "0", "0.0")      # how the release writes "field absent"

# Coarse behaviour derived from fields that are themselves dropped: the packet's protocol, and
# the service its port belongs to. Raw ports, addresses, checksums and stream ids never reach a model.
SERVICES = ("http", "https", "mqtt", "modbus", "dns", "ftp", "ssh", "telnet", "smtp",
            "other_wellknown", "ephemeral_or_none")
SERVICE_PORTS = {"http": (80, 8080), "https": (443,), "mqtt": (1883, 8883), "modbus": (502,),
                 "dns": (53,), "ftp": (20, 21), "ssh": (22,), "telnet": (23,), "smtp": (25,)}
EDGE_PROTOCOL = ("proto=tcp", "proto=udp", "proto=icmp", "proto=arp", "proto=ip")
EDGE_SERVICE = tuple(f"service={s}" for s in SERVICES)
EDGE_DERIVED = {
    "proto=tcp": "tcp.flags != 0, a valid tcp.dstport (or hex flags written into it), or a valid tcp.srcport on a row that is not UDP",
    "proto=udp": "udp.port, udp.stream or udp.time_delta non-zero",
    "proto=icmp": "icmp.checksum, icmp.seq_le or icmp.transmit_timestamp non-zero",
    "proto=arp": "arp.opcode non-zero",
    "proto=ip": "ip.src_host or ip.dst_host holds an IPv4 address (the address itself is dropped)",
    **{f"service={s}": f"the first of tcp.dstport, tcp.srcport, udp.port that is a named service port of "
                       f"{s}: {SERVICE_PORTS[s]}" for s in SERVICES[:9]},
    "service=other_wellknown": "none of them is a named service but one is a port below 1024",
    "service=ephemeral_or_none": "no valid port, or only ports of 1024 and above that name no service",
}
EDGE_FEATURES = EDGE_NUMERIC + EDGE_BINARY + EDGE_PROTOCOL + EDGE_SERVICE
# the columns edge_features() reads
EDGE_SOURCES = tuple(dict.fromkeys(
    EDGE_NUMERIC + EDGE_RECODED + ("tcp.dstport", "tcp.srcport", "udp.port", "udp.stream", "icmp.checksum",
                                   "icmp.transmit_timestamp", "ip.src_host", "ip.dst_host", "Attack_type")))

# Every column the release has that is not a feature. kind says how its numeric stand-in is
# built for the audit (candidates parquet): number (hex decoded), ipv4 (as an integer), time
# (seconds of day), text (length). The text of an address or a payload never reaches a model.
EDGE_DROPPED = {
    "frame.time": ("time", "timestamp: when the packet was captured, i.e. which capture and which minute"),
    "ip.src_host": ("ipv4", "address of the sender: names the attacker or the device, not the behaviour"),
    "ip.dst_host": ("ipv4", "address of the receiver: names the victim or the device"),
    "arp.src.proto_ipv4": ("ipv4", "address inside ARP"),
    "arp.dst.proto_ipv4": ("ipv4", "address inside ARP"),
    "icmp.checksum": ("number", "checksum: pseudo-random per packet, carries no behaviour"),
    "tcp.checksum": ("number", "checksum: pseudo-random per packet, carries no behaviour"),
    "icmp.transmit_timestamp": ("number", "timestamp written into the ICMP payload"),
    "tcp.srcport": ("number", "port: ephemeral source ports name the tool and host (service category kept)"),
    "tcp.dstport": ("number", "port: names the service attacked (service category kept)"),
    "udp.port": ("number", "port (service category kept)"),
    "http.tls_port": ("number", "port (and a different value on almost every row of a misaligned file)"),
    "tcp.seq": ("number", "sequence number: a counter that grows along one connection / capture"),
    "tcp.ack_raw": ("number", "raw acknowledgement number: a random per-connection offset"),
    "tcp.ack": ("number", "acknowledgement number: a random 32-bit value on 99.95% of DDoS_TCP and Port_Scanning "
                          "rows (462,777 distinct values in 462,777 DDoS_TCP rows), i.e. a per-packet identifier; "
                          "the flag tcp.flags.ack stays"),
    "udp.stream": ("number", "Wireshark stream index: position of the conversation in the capture"),
    "mbtcp.trans_id": ("number", "Modbus transaction id: a counter"),
    "http.file_data": ("text", "payload text"),
    "http.request.full_uri": ("text", "URL text: names the target and the attack tool"),
    "http.request.uri.query": ("text", "query string: attack payload text"),
    "tcp.payload": ("text", "raw payload bytes"),
    "tcp.options": ("text", "option bytes: fingerprint of the sender's TCP stack"),
    "mqtt.msg": ("text", "message payload"),
    "mqtt.topic": ("text", "topic string: names the sensor (its length stays as mqtt.topic_len)"),
    "dns.qry.name": ("text", "queried name (its length stays as dns.qry.name.len)"),
    "Attack_label": ("number", "the binary label, not a feature"),
}

# ---------------------------------------------------------------- CICIoMT2024 columns

IOMT_MEMBER = re.compile(r"WiFI_and_MQTT/attacks/csv/(train|test)/([^/]+\.pcap\.csv)$")
IOMT_CATEGORY = {   # six categories, for reports; the task itself is the 19 classes
    "Benign": "Benign",
    "ARP_Spoofing": "Spoofing",
    "Recon-OS_Scan": "Recon", "Recon-Ping_Sweep": "Recon", "Recon-Port_Scan": "Recon",
    "Recon-VulScan": "Recon",
    "MQTT-DDoS-Connect_Flood": "MQTT", "MQTT-DDoS-Publish_Flood": "MQTT",
    "MQTT-DoS-Connect_Flood": "MQTT", "MQTT-DoS-Publish_Flood": "MQTT", "MQTT-Malformed_Data": "MQTT",
    "TCP_IP-DoS-ICMP": "DoS", "TCP_IP-DoS-SYN": "DoS", "TCP_IP-DoS-TCP": "DoS", "TCP_IP-DoS-UDP": "DoS",
    "TCP_IP-DDoS-ICMP": "DDoS", "TCP_IP-DDoS-SYN": "DDoS", "TCP_IP-DDoS-TCP": "DDoS",
    "TCP_IP-DDoS-UDP": "DDoS"}
IOMT_CLASSES = ("Benign",) + tuple(sorted(c for c in IOMT_CATEGORY if c != "Benign"))
IOMT_COLUMNS = (
    "Header_Length", "Protocol Type", "Duration", "Rate", "Srate", "Drate", "fin_flag_number",
    "syn_flag_number", "rst_flag_number", "psh_flag_number", "ack_flag_number", "ece_flag_number",
    "cwr_flag_number", "ack_count", "syn_count", "fin_count", "rst_count", "HTTP", "HTTPS", "DNS",
    "Telnet", "SMTP", "SSH", "IRC", "TCP", "UDP", "DHCP", "ARP", "ICMP", "IGMP", "IPv", "LLC",
    "Tot sum", "Min", "Max", "AVG", "Std", "Tot size", "IAT", "Number", "Magnitue", "Radius",
    "Covariance", "Variance", "Weight")
# Decided with the audit (results/bias/iomt.json, and the preliminary run behind it): IAT is
# ~1.69e8 (about the Unix time / 10) in some captures, ~8.5e7 or ~1.0e8 in others, so it alone
# tells files of one class apart (+0.68 accuracy over the majority guess on the training floods).
# Number takes three values (5.5, 9.5, 13.5) set by how a capture was windowed, not by traffic:
# Benign is 13.5 in the training capture and 5.5 in the test capture. Weight is a function of Number.
IOMT_DROPPED = {
    "IAT": ("number", "inter-arrival time of the window: a per-capture constant (about epoch/10) that names the file"),
    "Number": ("number", "packets per window: 5.5 / 9.5 / 13.5 by capture, Benign differs between train and test"),
    "Weight": ("number", "a function of Number: carries the same capture artefact"),
}
IOMT_FEATURES = tuple(c for c in IOMT_COLUMNS if c not in IOMT_DROPPED)

SCAN_CHUNK = {"edge": 50_000, "iomt": 500_000}      # rows parsed at a time (memory, not speed)
# Two views of a row are hashed while the release is scanned:
#   record   every raw column (and the label): identical records are the duplicates that are removed
#   vector   the model's features, scaled by one fixed mean and scale per dataset (the moments of
#            the first rows of every file): rows with the same vector look the same to a model.
#            Only the audit reads it (bias.py) and load() flags test rows whose vector the pool has.
# The scale only fixes the resolution of "the same"; prepare's output stays raw and load()
# z-scores with the nodes' own pooled statistics.
MOMENT_ROWS = {"edge": 400_000, "iomt": None}      # rows per file the moments are taken over


# ================================================================ the dataset contract

@dataclass
class Node:
    name: str               # "node1", "node2", ...
    X_train: np.ndarray     # (n, F) float32, z-scored with the federation's pooled statistics
    y_train: np.ndarray     # (n,) int64, index into Federation.classes
    X_val: np.ndarray
    y_val: np.ndarray


@dataclass
class Federation:
    dataset: str            # "edge" | "iomt"
    partition: str          # one of PARTITIONS
    seed: int
    classes: list[str]      # fine-grained labels: Edge 15, CICIoMT 19
    features: list[str]
    nodes: list[Node]
    X_test: np.ndarray
    y_test: np.ndarray
    benign: int             # index of the benign class in `classes`
    test_seen: np.ndarray | None = None   # (n_test,) bool: this test row's feature vector also occurs
                                          # among the rows dealt to the nodes (score unseen ones apart)

    @property
    def n_features(self) -> int:
        return len(self.features)

    @property
    def n_classes(self) -> int:
        return len(self.classes)

    def class_counts(self, k: int) -> np.ndarray:
        """Training rows of each class at node k."""
        return np.bincount(self.nodes[k].y_train, minlength=self.n_classes)


# ================================================================ small numeric helpers

def allocate(avail: np.ndarray, budget: int, floor: int) -> np.ndarray:
    """Rows to draw per class: proportional to `avail`, never above it, at least min(avail,
    floor), summing to `budget` (or to everything there is, if that is less).

    A class that has `floor` rows or fewer is kept whole. The rest share what is left in
    proportion to their size; a class whose share falls below the floor is held at the floor
    and the others are recomputed, and one whose share would exceed what it has is held at
    all of it. Rounding hands out the remainder by largest fractional part.
    """
    avail = np.asarray(avail, dtype=np.int64)
    if avail.sum() <= budget:
        return avail.copy()
    take = np.zeros(len(avail), dtype=np.int64)
    fixed = avail <= floor
    take[fixed] = avail[fixed]
    while True:
        free = ~fixed
        if not free.any():
            break
        rest = budget - take[fixed].sum()
        share = rest * avail[free] / avail[free].sum()
        low = share < floor
        high = share > avail[free]
        if not (low | high).any():
            whole = np.floor(share).astype(np.int64)
            # the remainder goes to the classes with the largest fractional part
            order = np.argsort(-(share - whole), kind="stable")
            whole[order[:int(rest - whole.sum())]] += 1
            take[free] = np.minimum(whole, avail[free])
            break
        which = np.flatnonzero(free)
        # fix the violators of one kind per pass: the floor first (it takes budget from the others)
        pick = which[low] if low.any() else which[high]
        take[pick] = floor if low.any() else avail[pick]
        fixed[pick] = True
    return take


def _mix(h: np.ndarray, bits: np.ndarray) -> np.ndarray:
    """One splitmix64 round: fold a column's bit patterns into the running row hash."""
    z = h + bits + np.uint64(0x9E3779B97F4A7C15)
    z = (z ^ (z >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
    z = (z ^ (z >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
    return z ^ (z >> np.uint64(31))


def row_hash(X: np.ndarray) -> np.ndarray:
    """64-bit hash of every row of a float32 or float64 matrix: two rows are the same row if
    every value is (-0.0 counts as 0.0)."""
    X = np.ascontiguousarray(X)
    if X.dtype != np.float64:
        X = X.astype(np.float32, copy=False)
    X = X + X.dtype.type(0.0)
    bits = X.view(np.uint64 if X.dtype == np.float64 else np.uint32).astype(np.uint64)
    h = np.full(len(X), 0x243F6A8885A308D3, dtype=np.uint64)
    for j in range(X.shape[1]):
        h = _mix(h, bits[:, j])
    return h


def _number(text: pd.Series) -> np.ndarray:
    """Wireshark's text for one numeric field as float64: hex decoded, anything else 0."""
    value = pd.to_numeric(text, errors="coerce").to_numpy(np.float64, copy=True)
    odd = np.isnan(value)
    if odd.any():
        words = text[odd]
        table = {u: float(int(u, 16)) if u.startswith("0x") and _is_hex(u) else 0.0 for u in words.unique()}
        value[odd] = words.map(table).to_numpy(np.float64)
    value[~np.isfinite(value)] = 0.0
    return value


def _is_hex(text: str) -> bool:
    try:
        int(text, 16)
        return True
    except ValueError:
        return False


def _port(text: pd.Series) -> np.ndarray:
    """A TCP/UDP port as an integer, 0 where the field holds no port (hex flags and text that
    misaligned rows carry in a port field are not ports)."""
    v = pd.to_numeric(text, errors="coerce").to_numpy(np.float64)
    ok = np.isfinite(v) & (v >= 1) & (v <= 65535) & (v == np.floor(v))
    return np.where(ok, v, 0).astype(np.int64)


def _ipv4(text: pd.Series) -> np.ndarray:
    parts = text.str.extract(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$").astype(float)
    value = parts[0] * 2**24 + parts[1] * 2**16 + parts[2] * 2**8 + parts[3]
    return value.fillna(0.0).to_numpy(np.float64)


def _time_of_day(text: pd.Series) -> np.ndarray:
    """'2021 11:44:10.123456789' (the date was lost to a comma in the release) -> seconds of day."""
    t = text.str.extract(r"^\s*\d{4} (\d\d):(\d\d):(\d\d)\.(\d+)\s*$")
    fraction = t[3].str[:6].str.ljust(6, "0").astype(float) / 1e6
    seconds = t[0].astype(float) * 3600 + t[1].astype(float) * 60 + t[2].astype(float) + fraction
    return seconds.fillna(0.0).to_numpy(np.float64)


def _text_length(text: pd.Series) -> np.ndarray:
    length = text.str.len().to_numpy(np.float64)
    length[text.isin(EDGE_EMPTY).to_numpy()] = 0.0
    return length


_DROPPED_KIND = {"number": _number, "ipv4": _ipv4, "time": _time_of_day, "text": _text_length}

# service of a port: index into SERVICES; ports below 1024 that name nothing are other_wellknown
_SERVICE_OF = np.full(65536, SERVICES.index("ephemeral_or_none"), dtype=np.int64)
_SERVICE_OF[1:1024] = SERVICES.index("other_wellknown")
for _name, _ports in SERVICE_PORTS.items():
    _SERVICE_OF[list(_ports)] = SERVICES.index(_name)
_NAMED = SERVICES.index("other_wellknown")      # indices below this are named services


# ================================================================ Edge-IIoTset cleaning

def edge_files() -> list[Path]:
    files = sorted(p for folder in ("Attack traffic", "Normal traffic") for p in (EDGE_FULL / folder).rglob("*.csv"))
    if not files:
        raise FileNotFoundError(f"{EDGE_FULL} has no CSVs; run centric's `python data.py download`")
    return files


def edge_features(df: pd.DataFrame) -> np.ndarray:
    """The feature matrix (float32, EDGE_FEATURES order) of a chunk of raw rows (all str)."""
    num = {c: _number(df[c]) for c in EDGE_NUMERIC}
    method, version = df["http.request.method"], df["http.request.version"]
    binary = [method == "GET", method == "POST", ~method.isin(EDGE_EMPTY + ("GET", "POST")),
              version == "HTTP/1.0", version.str.endswith("HTTP/1.1"),
              ~df["http.referer"].isin(EDGE_EMPTY + ("1.0",)), df["mqtt.protoname"] == "MQTT"]

    dst, src, udp_port = _port(df["tcp.dstport"]), _port(df["tcp.srcport"]), _port(df["udp.port"])
    is_udp = (udp_port > 0) | (_number(df["udp.stream"]) > 0) | (num["udp.time_delta"] > 0)
    is_tcp = (num["tcp.flags"] != 0) | (dst > 0) | df["tcp.dstport"].str.startswith("0x").to_numpy() \
        | ((src > 0) & ~is_udp)
    is_icmp = (_number(df["icmp.checksum"]) != 0) | (num["icmp.seq_le"] != 0) | (_number(df["icmp.transmit_timestamp"]) != 0)
    is_arp = num["arp.opcode"] != 0
    is_ip = (_ipv4(df["ip.src_host"]) > 0) | (_ipv4(df["ip.dst_host"]) > 0)
    protocol = [is_tcp, is_udp, is_icmp, is_arp, is_ip]

    s_dst, s_src, s_udp = _SERVICE_OF[dst], _SERVICE_OF[src], _SERVICE_OF[udp_port]
    service = np.select([s_dst < _NAMED, s_src < _NAMED, s_udp < _NAMED], [s_dst, s_src, s_udp],
                        default=np.minimum(np.minimum(s_dst, s_src), s_udp))
    one_hot = [service == i for i in range(len(SERVICES))]

    columns = [num[c] for c in EDGE_NUMERIC] + [np.asarray(c, dtype=np.float64) for c in binary + protocol + one_hot]
    return np.column_stack(columns).astype(np.float32)


def edge_candidates(df: pd.DataFrame) -> np.ndarray:
    """Numeric stand-ins for the columns that were dropped, one per EDGE_DROPPED entry."""
    return np.column_stack([_DROPPED_KIND[kind](df[c]) for c, (kind, _) in EDGE_DROPPED.items()]
                           ).astype(np.float32)


# ================================================================ CICIoMT2024 cleaning

def extract_ciciomt() -> None:
    """The window-feature CSVs out of the archive's tar.xz, streamed once (mode r|xz), into
    CICIOMT_CSV/{train,test}/. The archive lists them before everything else it holds, so the
    stream stops at the first member after them. A marker is written last: a rerun skips."""
    marker = CICIOMT_CSV / "COMPLETE"
    if marker.exists():
        return
    if not CICIOMT_ZIP.exists():
        raise FileNotFoundError(f"{CICIOMT_ZIP} is missing; EAI's `python data.py download` fetches it")
    found = size = 0
    t0 = time.time()
    with zipfile.ZipFile(CICIOMT_ZIP) as z:
        inner = [n for n in z.namelist() if n.endswith(".tar.xz")]
        if len(inner) != 1:
            raise RuntimeError(f"{CICIOMT_ZIP.name}: expected one .tar.xz, found {z.namelist()[:5]}")
        with z.open(inner[0]) as stream, tarfile.open(fileobj=stream, mode="r|xz") as tar:
            for member in tar:
                name = member.name.replace("\\", "/")
                hit = IOMT_MEMBER.search(name) if member.isfile() else None
                if hit is None:
                    if found and name.startswith("WiFI_and_MQTT/attacks/") and "/csv" not in name:
                        break           # past the CSVs
                    continue
                dest = CICIOMT_CSV / hit.group(1) / hit.group(2)
                dest.parent.mkdir(parents=True, exist_ok=True)
                partial = dest.with_name(dest.name + ".part")
                with tar.extractfile(member) as source, partial.open("wb") as out:
                    shutil.copyfileobj(source, out, 1 << 22)
                partial.replace(dest)
                found, size = found + 1, size + member.size
                print(f"  {time.time() - t0:5.0f}s {found:3d} {name}", flush=True)
    if not found:
        raise RuntimeError("no WiFI_and_MQTT/attacks/csv members in the archive")
    marker.write_text(f"{found} files, {size:,} bytes\n")


def iomt_files() -> list[Path]:
    files = sorted((CICIOMT_CSV / "train").glob("*.csv")) + sorted((CICIOMT_CSV / "test").glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"{CICIOMT_CSV} is empty; run `python data.py prepare` (it extracts them)")
    return files


def iomt_class(path: Path) -> str:
    """'TCP_IP-DDoS-ICMP1_train.pcap.csv' -> 'TCP_IP-DDoS-ICMP': the file name is the label."""
    stem = re.sub(r"_(train|test)\.pcap\.csv$", "", path.name)
    label = re.sub(r"\d+$", "", stem)
    if label not in IOMT_CATEGORY:
        raise ValueError(f"{path.name}: unknown class {label!r}")
    return label


def iomt_features(df: pd.DataFrame) -> np.ndarray:
    return np.nan_to_num(df[list(IOMT_FEATURES)].to_numpy(np.float64), nan=0.0, posinf=0.0,
                         neginf=0.0).astype(np.float32)


def iomt_candidates(df: pd.DataFrame) -> np.ndarray:
    return np.nan_to_num(df[list(IOMT_DROPPED)].to_numpy(np.float64), nan=0.0, posinf=0.0,
                         neginf=0.0).astype(np.float32)


# ================================================================ pass 0 and 1: scan the whole release

def _features_of(dataset: str, chunk: pd.DataFrame) -> np.ndarray:
    return edge_features(chunk) if dataset == "edge" else iomt_features(chunk)


def _read_chunks(dataset: str, path: Path, rows: int | None = None, usecols=None):
    if dataset == "edge":
        return pd.read_csv(path, usecols=usecols, dtype=str, keep_default_na=False, nrows=rows,
                           chunksize=SCAN_CHUNK["edge"])
    return pd.read_csv(path, usecols=usecols, nrows=rows, chunksize=SCAN_CHUNK["iomt"])


def _moments_file(job: tuple[str, Path]) -> tuple[int, np.ndarray, np.ndarray]:
    """(n, mean, sum of squared deviations) of one file's features, chunks combined exactly."""
    dataset, path = job
    n, mean, m2 = 0, 0.0, 0.0
    for chunk in _read_chunks(dataset, path, MOMENT_ROWS[dataset], list(EDGE_SOURCES) if dataset == "edge" else None):
        X = _features_of(dataset, chunk).astype(np.float64)
        k, mu = len(X), X.mean(0)
        delta = mu - mean
        total = n + k
        m2 = m2 + ((X - mu) ** 2).sum(0) + delta ** 2 * n * k / total
        mean = mean + delta * k / total
        n = total
    return n, np.asarray(mean), np.asarray(m2)


def release_moments(dataset: str, files: list[Path], workers: int) -> tuple[np.ndarray, np.ndarray]:
    """The fixed (mean, scale) of the vector hash, float32; a column with no spread has scale 1."""
    n, mean, m2 = 0, 0.0, 0.0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for k, mu, ss in pool.map(_moments_file, [(dataset, f) for f in files]):
            delta, total = mu - mean, n + k
            m2 = m2 + ss + delta ** 2 * n * k / total
            mean = mean + delta * k / total
            n = total
    std = np.sqrt(m2 / n)
    scale = np.where(std > 1e-12 * np.maximum(1.0, np.abs(mean)), std, 1.0)
    return mean.astype(np.float32), scale.astype(np.float32)


def _scan_file(job: tuple[str, int, Path, np.ndarray, np.ndarray]):
    """One file: the record hash, vector hash and class of every row, the range of every
    feature. Rows are identified later by (file, position), so nothing else is kept."""
    dataset, file_id, path, mean, scale = job
    records, vectors, classes, lo, hi, n = [], [], [], None, None, 0
    for chunk in _read_chunks(dataset, path):
        X = _features_of(dataset, chunk)
        if dataset == "edge":
            code = pd.Categorical(chunk["Attack_type"], categories=EDGE_CLASSES).codes
            if (code < 0).any():
                raise ValueError(f"{path.name}: labels {sorted(set(chunk['Attack_type']) - set(EDGE_CLASSES))}")
            records.append(pd.util.hash_pandas_object(chunk, index=False).to_numpy(np.uint64))
        else:
            code = np.full(len(X), IOMT_CLASSES.index(iomt_class(path)))
            raw = np.column_stack([chunk[list(IOMT_COLUMNS)].to_numpy(np.float64), code])
            records.append(row_hash(raw))
        vectors.append(row_hash((X - mean) / scale))
        classes.append(code.astype(np.uint8))
        lo = X.min(0) if lo is None else np.minimum(lo, X.min(0))
        hi = X.max(0) if hi is None else np.maximum(hi, X.max(0))
        n += len(X)
    return file_id, np.concatenate(records), np.concatenate(vectors), np.concatenate(classes), lo, hi, n


@dataclass
class Scan:
    rec: np.ndarray         # (N,) uint64 hash of the whole raw record (every column and the label)
    vec: np.ndarray         # (N,) uint64 hash of the feature vector at the release's resolution
    cls: np.ndarray         # (N,) uint8 index into the dataset's class tuple
    file: np.ndarray        # (N,) uint16 index into the file list
    pos: np.ndarray         # (N,) uint32 row position within its file
    lo: np.ndarray          # per-feature minimum over the release
    hi: np.ndarray
    rows: np.ndarray        # rows per file
    mean: np.ndarray        # the vector hash's fixed scaling (release_moments)
    scale: np.ndarray


def _signature(dataset: str, files: list[Path]) -> str:
    cols = EDGE_FEATURES if dataset == "edge" else IOMT_FEATURES
    text = json.dumps([cols, [(f.name, f.stat().st_size) for f in files], "v3", MOMENT_ROWS])
    return hashlib.sha1(text.encode()).hexdigest()


def scan_release(dataset: str, workers: int, rescan: bool = False) -> tuple[Scan, list[Path]]:
    files = edge_files() if dataset == "edge" else iomt_files()
    cache = WORK / f"{dataset}-scan.npz"
    sig = _signature(dataset, files)
    if cache.exists() and not rescan:
        z = np.load(cache)
        if str(z["signature"]) == sig:
            print(f"scan of {dataset} read from {cache.name}", flush=True)
            return Scan(z["rec"], z["vec"], z["cls"], z["file_id"], z["pos"], z["lo"], z["hi"], z["rows"],
                        z["mean"], z["scale"]), files
    t0 = time.time()
    mean, scale = release_moments(dataset, files, workers)
    print(f"  moments for the vector scale: {time.time() - t0:.0f}s", flush=True)
    jobs = sorted(((dataset, i, f, mean, scale) for i, f in enumerate(files)), key=lambda j: -j[2].stat().st_size)
    done: dict[int, tuple] = {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for file_id, rec, vec, c, lo, hi, n in pool.map(_scan_file, jobs):
            done[file_id] = (rec, vec, c, lo, hi, n)
            print(f"  scanned {files[file_id].name}: {n:,} rows  ({time.time() - t0:.0f}s)", flush=True)
    order = range(len(files))
    rows = np.array([done[i][5] for i in order], dtype=np.int64)
    scan = Scan(
        rec=np.concatenate([done[i][0] for i in order]), vec=np.concatenate([done[i][1] for i in order]),
        cls=np.concatenate([done[i][2] for i in order]),
        file=np.repeat(np.arange(len(files), dtype=np.uint16), rows),
        pos=np.concatenate([np.arange(n, dtype=np.uint32) for n in rows]),
        lo=np.min([done[i][3] for i in order], axis=0), hi=np.max([done[i][4] for i in order], axis=0),
        rows=rows, mean=mean, scale=scale)
    WORK.mkdir(parents=True, exist_ok=True)
    np.savez(cache, signature=sig, rec=scan.rec, vec=scan.vec, cls=scan.cls, file_id=scan.file, pos=scan.pos,
             lo=scan.lo, hi=scan.hi, rows=scan.rows, mean=scan.mean, scale=scan.scale)
    return scan, files


# ================================================================ dedup and selection

def first_occurrence(hash_: np.ndarray) -> np.ndarray:
    """Sorted indices of the first row of every distinct hash (first in scan order)."""
    return np.sort(np.unique(hash_, return_index=True)[1])


def dedup(hash_: np.ndarray, cls: np.ndarray, n_classes: int) -> tuple[np.ndarray, dict]:
    """The strict rule bias.py measures: keep the first row of every hash that never appears
    under a second class. Returns the kept indices and, per class, the rows lost as duplicates
    (same hash, same class) and as conflicts (same hash under two classes: every copy goes)."""
    order = np.argsort(hash_, kind="stable")        # stable: the first copy in file order stays first
    h, c = hash_[order], cls[order]
    start = np.flatnonzero(np.r_[True, h[1:] != h[:-1]])
    size = np.diff(np.append(start, len(h)))
    low, high = np.minimum.reduceat(c, start), np.maximum.reduceat(c, start)
    clash = low != high
    keep = np.sort(order[start[~clash]])
    conflict_rows = np.bincount(c[np.repeat(clash, size)], minlength=n_classes)
    duplicate_rows = np.bincount(low[~clash], weights=size[~clash] - 1, minlength=n_classes).astype(np.int64)
    return keep, {"conflict_groups": int(clash.sum()), "conflict_rows": conflict_rows,
                  "duplicate_rows": duplicate_rows, "unique_rows": np.bincount(low[~clash], minlength=n_classes)}


def vector_stats(scan: Scan, keep: np.ndarray, part: np.ndarray, classes: tuple[str, ...]) -> dict:
    """What a packet-level model can and cannot tell apart, per class (the Bayes-error indicator).

    release: over every raw row, distinct feature vectors and the share of the class's rows whose
             vector also occurs under another class.
    strict_rule: what the earlier rule (dedup on vectors, drop every conflict group) would leave.
    split_overlap: over the kept rows, the share of each class's test rows whose vector occurs
             among the pool rows (any class / the same class).
    """
    n = len(classes)
    cls, vec = scan.cls, scan.vec
    rows = np.bincount(cls, minlength=n)
    order = np.lexsort((vec, cls))                              # group by (class, vector)
    c, v = cls[order], vec[order]
    first = np.r_[True, (c[1:] != c[:-1]) | (v[1:] != v[:-1])]
    distinct = np.bincount(c[first], minlength=n)
    _, strict = dedup(vec, cls, n)
    # a row is in conflict if its vector is also under another class: count rows whose vector's
    # group holds more than one class
    by_vec = np.argsort(vec, kind="stable")
    sv, sc = vec[by_vec], cls[by_vec]
    start = np.flatnonzero(np.r_[True, sv[1:] != sv[:-1]])
    size = np.diff(np.append(start, len(sv)))
    mixed = np.minimum.reduceat(sc, start) != np.maximum.reduceat(sc, start)
    in_conflict = np.bincount(sc[np.repeat(mixed, size)], minlength=n)
    survive = strict["unique_rows"]
    out = {
        "release": {c_: {"rows": int(rows[i]), "distinct_vectors": int(distinct[i]),
                         "conflict_share": float(in_conflict[i] / rows[i]) if rows[i] else 0.0}
                    for i, c_ in enumerate(classes)},
        "strict_rule": {"classes_surviving": int((survive >= MIN_CLASS_ROWS).sum()), "rows_surviving": int(survive.sum()),
                        "conflict_groups": strict["conflict_groups"],
                        "per_class": {c_: {"rows_surviving": int(survive[i]), "conflict_rows": int(strict["conflict_rows"][i]),
                                           "duplicate_rows": int(strict["duplicate_rows"][i])}
                                      for i, c_ in enumerate(classes)}},
    }
    kc, kv = cls[keep], vec[keep]
    pool_vec = np.unique(kv[part == 0])
    pool_same = {i: np.unique(kv[(part == 0) & (kc == i)]) for i in range(n)}
    overlap = {}
    for i, c_ in enumerate(classes):
        t = kv[(part == 1) & (kc == i)]
        overlap[c_] = {"test_rows": int(len(t)),
                       "seen_any_class": float(np.isin(t, pool_vec).mean()) if len(t) else None,
                       "seen_same_class": float(np.isin(t, pool_same[i]).mean()) if len(t) else None}
    out["split_overlap"] = overlap
    return out


def _stem(path: Path) -> str:
    return re.sub(r"(\.pcap)?\.csv$", "", path.name)


def _counts(values: np.ndarray, names: tuple[str, ...]) -> dict[str, int]:
    return {n: int(c) for n, c in zip(names, np.bincount(values, minlength=len(names)))}


def _draw(rng: np.random.Generator, pool: np.ndarray, n: int) -> np.ndarray:
    return rng.choice(pool, size=n, replace=False) if n < len(pool) else pool.copy()


def select_rows(dataset: str, scan: Scan, files: list[Path], classes: tuple[str, ...], seed: int) -> dict:
    """Pass-1 arrays -> which rows the sample, the test split and the reference hold.

    Returns arrays over the *kept* (record-deduplicated) rows plus the report. part: 0 = pool
    (train+val), 1 = test."""
    n_cls = len(classes)
    report: dict = {"rows_raw": _counts(scan.cls, classes)}
    rng = np.random.default_rng([seed, 7 if dataset == "edge" else 8])
    keep = first_occurrence(scan.rec)
    dropped = np.setdiff1d(np.arange(len(scan.rec)), keep, assume_unique=True)
    report["duplicate_records_removed"] = _counts(scan.cls[dropped], classes)
    fk = scan.file[keep]
    if dataset == "edge":
        # the last TEST_SHARE of every file's kept rows: later traffic than any training row of that file
        part = np.zeros(len(keep), dtype=np.int8)
        for i in range(len(files)):
            idx = np.flatnonzero(fk == i)
            part[idx[len(idx) - int(round(TEST_SHARE * len(idx))):]] = 1
        report["test_split"] = f"the last {TEST_SHARE:.0%} of every file's rows after dedup (file order is capture order)"
    else:
        is_test = np.array([f.parent.name == "test" for f in files])[fk]
        part = is_test.astype(np.int8)
        in_train = np.isin(scan.rec[dropped], scan.rec[keep[~is_test]])
        test_dropped = np.array([f.parent.name == "test" for f in files])[scan.file[dropped]]
        report["test_records_also_in_train"] = _counts(scan.cls[dropped[test_dropped & in_train]], classes)
        report["test_split"] = "the official test captures (records also in training are already gone)"
    kc = scan.cls[keep]
    report["rows_dedup"] = _counts(kc, classes)
    report["rows_dedup_by_split"] = {p: _counts(kc[part == i], classes) for i, p in enumerate(("pool", "test"))}

    budgets = ((ROWS, FLOOR), (TEST_ROWS, FLOOR * TEST_ROWS // ROWS))
    sample = np.full(len(keep), -1, dtype=np.int8)       # -1 not drawn, 0 pool, 1 test
    ref = np.full(len(keep), -1, dtype=np.int8)
    for p, (budget, floor) in enumerate(budgets):
        avail = np.bincount(kc[part == p], minlength=n_cls)
        take = allocate(avail, budget, floor)
        for c in range(n_cls):
            idx = np.flatnonzero((kc == c) & (part == p))
            sample[_draw(rng, idx, int(take[c]))] = p
            ref[_draw(rng, idx, REFERENCE_ROWS)] = p
    report["floor"] = {"pool": FLOOR, "test": FLOOR * TEST_ROWS // ROWS}
    report["rows_sampled"] = {p: _counts(kc[sample == i], classes) for i, p in enumerate(("pool", "test"))}
    # per file: what it holds, what survives deduplication, what the sample took from it
    report["by_file"] = {}
    for i, f in enumerate(files):
        m = fk == i
        report["by_file"][_stem(f)] = {
            "class": classes[int(scan.cls[scan.file == i][0])], "raw": int(scan.rows[i]),
            "dedup_pool": int((m & (part == 0)).sum()), "dedup_test": int((m & (part == 1)).sum()),
            "sampled_pool": int((m & (sample == 0)).sum()), "sampled_test": int((m & (sample == 1)).sum())}
    report["vectors"] = vector_stats(scan, keep, part, classes)
    return {"keep": keep, "part": part, "sample": sample, "ref": ref, "report": report}


# ================================================================ pass 2: read the chosen rows

def _read_rows(job: tuple[str, int, Path, np.ndarray]) -> tuple[int, int, np.ndarray, np.ndarray]:
    """The chosen positions of one file as (features, dropped-column stand-ins)."""
    dataset, file_id, path, wanted = job
    xs, cs, start = [], [], 0
    for chunk in _read_chunks(dataset, path):
        lo, hi = np.searchsorted(wanted, [start, start + len(chunk)])
        if hi > lo:
            sub = chunk.iloc[wanted[lo:hi] - start]
            xs.append(_features_of(dataset, sub))
            cs.append(edge_candidates(sub) if dataset == "edge" else iomt_candidates(sub))
        start += len(chunk)
    n_feat = len(EDGE_FEATURES if dataset == "edge" else IOMT_FEATURES)
    n_cand = len(EDGE_DROPPED if dataset == "edge" else IOMT_DROPPED)
    X = np.concatenate(xs) if xs else np.empty((0, n_feat), np.float32)
    C = np.concatenate(cs) if cs else np.empty((0, n_cand), np.float32)
    return file_id, start, X, C


def read_selected(dataset: str, files: list[Path], scan: Scan, rows: np.ndarray, workers: int):
    """Features and stand-ins of the scan rows `rows`, in the order of `rows`."""
    key = (scan.file[rows].astype(np.uint64) << np.uint64(32)) | scan.pos[rows].astype(np.uint64)
    unique = np.unique(key)
    file_of = (unique >> np.uint64(32)).astype(np.int64)
    pos_of = (unique & np.uint64(0xFFFFFFFF)).astype(np.int64)
    jobs = [(dataset, f, files[f], pos_of[file_of == f]) for f in np.unique(file_of)]
    jobs.sort(key=lambda j: -len(j[3]))
    t0, got = time.time(), {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for file_id, n_rows, x, c in pool.map(_read_rows, jobs):
            if n_rows != scan.rows[file_id]:
                raise RuntimeError(f"{files[file_id].name}: {n_rows} rows now, {scan.rows[file_id]} when scanned")
            got[file_id] = (x, c)
            print(f"  read {files[file_id].name}: {len(x):,} rows  ({time.time() - t0:.0f}s)", flush=True)
    X = np.concatenate([got[f][0] for f in sorted(got)])
    C = np.concatenate([got[f][1] for f in sorted(got)])
    where = np.searchsorted(unique, key)
    return X[where], C[where]


# ================================================================ prepare

def prepare(dataset: str, workers: int = 3, rescan: bool = False) -> Path:
    """Build data/processed/{dataset}.parquet (+ .json report, candidates and reference files)."""
    PROCESSED.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    seconds: dict[str, float] = {}
    if dataset == "iomt":
        extract_ciciomt()
    classes = EDGE_CLASSES if dataset == "edge" else IOMT_CLASSES
    names = EDGE_FEATURES if dataset == "edge" else IOMT_FEATURES
    dropped = EDGE_DROPPED if dataset == "edge" else IOMT_DROPPED

    print(f"[{dataset}] pass 1: scanning the release", flush=True)
    scan, files = scan_release(dataset, workers, rescan)
    seconds["scan"] = time.time() - t0
    constant = [n for n, a, b in zip(names, scan.lo, scan.hi) if a == b]
    features = [n for n in names if n not in constant]
    keep_col = [i for i, n in enumerate(names) if n in features]
    print(f"[{dataset}] {len(scan.rec):,} rows in {len(files)} files; constant columns dropped: {constant}", flush=True)

    t1 = time.time()
    sel = select_rows(dataset, scan, files, classes, SEED)
    seconds["dedup_and_select"] = time.time() - t1
    keep, part, sample, ref = sel["keep"], sel["part"], sel["sample"], sel["ref"]
    chosen = np.flatnonzero((sample >= 0) | (ref >= 0))
    print(f"[{dataset}] pass 2: reading {len(chosen):,} chosen rows", flush=True)

    t2 = time.time()
    X_all, C = read_selected(dataset, files, scan, keep[chosen], workers)
    seconds["read_selected"] = time.time() - t2
    X = X_all[:, keep_col]
    # the audit's "before" view: the dropped columns, and the constant ones too
    C = np.column_stack([C, X_all[:, [i for i, n in enumerate(names) if n in constant]]])
    cand_names = list(dropped) + constant
    rows = keep[chosen]
    cls, file_name = scan.cls[rows], np.array([_stem(f) for f in files])[scan.file[rows]]
    label, record, position = np.array(classes)[cls], scan.rec[rows], scan.pos[rows]
    smp, rf = sample[chosen], ref[chosen]
    order_rng = np.random.default_rng([SEED, 9])

    def frame(mask: np.ndarray, matrix: np.ndarray, cols: list[str]) -> tuple[pd.DataFrame, np.ndarray]:
        """The chosen rows under `mask`, shuffled once so that no file or class comes in a block."""
        i = np.flatnonzero(mask)
        i = i[order_rng.permutation(len(i))]
        out = pd.DataFrame(matrix[i], columns=cols)
        out["label"] = pd.Categorical(label[i], categories=list(classes))
        out["file"] = pd.Categorical(file_name[i])
        return out, i

    main, idx = frame(smp >= 0, X, features)
    main["split"] = pd.Categorical(np.where(smp[idx] == 0, "pool", "test"), categories=["pool", "test"])
    main["row"] = position[idx].astype(np.uint32)        # position in the file: capture order
    main["record"] = record[idx]                         # hash of the whole raw record
    cands = pd.DataFrame(C[idx], columns=cand_names)
    reference, ridx = frame(rf >= 0, X, features)
    reference["split"] = pd.Categorical(np.where(rf[ridx] == 0, "pool", "test"), categories=["pool", "test"])
    for df, suffix in ((main, ""), (cands, "-candidates"), (reference, "-reference")):
        df.to_parquet(PROCESSED / f"{dataset}{suffix}.parquet", index=False, compression="zstd")

    report = {
        "dataset": dataset, "dedup_policy": DEDUP_POLICY, "seed": SEED, "rows": ROWS, "test_rows": TEST_ROWS,
        "classes": list(classes), "benign": classes.index(BENIGN_CLASS[dataset]), "features": features,
        "dropped": {c: reason for c, (_, reason) in dropped.items()},
        "derived": EDGE_DERIVED if dataset == "edge" else {},
        "constant_dropped": constant, "n_files": len(files), "release_rows": int(len(scan.rec)),
        "dedup_scale": {"mean": scan.mean[keep_col].tolist(), "scale": scan.scale[keep_col].tolist()},
        **sel["report"],
        "files_in_sample": {c: int(main.loc[main["label"] == c, "file"].nunique()) for c in classes},
        "seconds": {k: round(v, 1) for k, v in seconds.items()},
    }
    report["seconds"]["total"] = round(time.time() - t0, 1)
    (PROCESSED / f"{dataset}.json").write_text(json.dumps(report, indent=1))
    print(f"[{dataset}] done in {time.time() - t0:.0f}s: {int((smp >= 0).sum()):,} sampled rows", flush=True)
    return PROCESSED / f"{dataset}.parquet"


# ================================================================ loading

@dataclass
class Processed:
    """What prepare wrote, as arrays."""
    dataset: str
    classes: list[str]
    features: list[str]
    benign: int
    X: np.ndarray           # (n, F) float32, unscaled
    y: np.ndarray           # (n,) int64
    file: np.ndarray        # (n,) str
    row: np.ndarray         # (n,) position of the row in its file (capture order)
    record: np.ndarray      # (n,) uint64 hash of the whole raw record
    vec: np.ndarray         # (n,) uint64 hash of the feature vector at the release's resolution
    is_test: np.ndarray     # (n,) bool
    report: dict


_CACHE: dict[str, Processed] = {}


def release_scaled(report: dict, X: np.ndarray) -> np.ndarray:
    """Rows of `X` (raw, in the report's feature order) at the resolution the vector hash uses."""
    d = report["dedup_scale"]
    return ((X - np.asarray(d["mean"], np.float32)) / np.asarray(d["scale"], np.float32)).astype(np.float32)


def processed(dataset: str) -> Processed:
    if dataset not in DATASETS:
        raise ValueError(f"dataset must be one of {DATASETS}, not {dataset!r}")
    if dataset not in _CACHE:
        path = PROCESSED / f"{dataset}.parquet"
        if not path.exists():
            raise FileNotFoundError(f"{path} is missing; run: python data.py prepare --dataset {dataset}")
        report = json.loads(path.with_suffix(".json").read_text())
        table = pq.read_table(path)
        features, classes = report["features"], report["classes"]
        X = np.column_stack([table[c].to_numpy() for c in features]).astype(np.float32, copy=False)
        y = pd.Categorical(table["label"].to_pandas(), categories=classes).codes.astype(np.int64)
        _CACHE[dataset] = Processed(
            dataset, classes, features, report["benign"], X, y,
            table["file"].to_pandas().astype(str).to_numpy(), table["row"].to_numpy(), table["record"].to_numpy(),
            row_hash(release_scaled(report, X)),
            (table["split"].to_pandas().astype(str) == "test").to_numpy(), report)
    return _CACHE[dataset]


def min_node_rows(rows: int, nodes: int) -> int:
    """Fewest rows a node may be dealt: 5% of an even split, and never fewer than 100. Below
    that a node cannot be split 90/10 over its classes or give a validation score worth reading."""
    return max(100, int(MIN_NODE_SHARE * rows / nodes))


def subsample(y: np.ndarray, rows: int, seed: int) -> np.ndarray:
    """Indices of `rows` of the pool's rows, per class in proportion, floor scaled to the
    budget; every row if the pool is no bigger. Deterministic in (y, rows, seed)."""
    if rows >= len(y):
        return np.arange(len(y))
    n_cls = int(y.max()) + 1
    take = allocate(np.bincount(y, minlength=n_cls), rows, max(1, FLOOR * rows // ROWS))
    rng = np.random.default_rng([seed, 11, rows])
    return np.sort(np.concatenate([_draw(rng, np.flatnonzero(y == c), int(take[c])) for c in range(n_cls)]))


def partition_rows(y: np.ndarray, partition: str, nodes: int, seed: int, min_rows: int) -> list[np.ndarray]:
    """Row indices (into y) of every node.

    iid      every class dealt evenly (sizes differ by at most one row)
    dir<a>   label skew of Hsu et al. (2019): for every class a share vector over the nodes is
             drawn from Dirichlet(a * 1) and the class's rows are cut accordingly. All class
             draws are repeated until every node holds at least `min_rows` rows.
    Seeded by (seed, partition), so a run and its rerun deal the same rows.
    """
    if partition not in PARTITIONS:
        raise ValueError(f"partition must be one of {PARTITIONS}, not {partition!r}")
    rng = np.random.default_rng([seed, PARTITIONS.index(partition)])
    by_class = [rng.permutation(np.flatnonzero(y == c)) for c in range(int(y.max()) + 1)]
    by_class = [idx for idx in by_class if len(idx)]
    if partition == "iid":
        # the extra row of an uneven class goes to a different node for every class
        parts = [np.array_split(idx, nodes) for idx in by_class]
        parts = [p[-(k % nodes):] + p[:-(k % nodes)] if k % nodes else p for k, p in enumerate(parts)]
        dealt = [np.concatenate([p[k] for p in parts]) for k in range(nodes)]
        if min(len(d) for d in dealt) < min_rows:
            raise ValueError(f"iid partition of {len(y)} rows into {nodes} nodes gives fewer than {min_rows} rows")
        return dealt
    alpha = float(partition[3:])
    for _ in range(MAX_REDRAWS):
        share = rng.dirichlet(np.full(nodes, alpha), size=len(by_class))
        cuts = [np.round(np.cumsum(s)[:-1] * len(idx)).astype(np.int64) for s, idx in zip(share, by_class)]
        parts = [np.split(idx, cut) for idx, cut in zip(by_class, cuts)]
        dealt = [np.concatenate([p[k] for p in parts]) for k in range(nodes)]
        if min(len(d) for d in dealt) >= min_rows:
            return dealt
    raise RuntimeError(f"{partition}: no draw gave every node {min_rows} rows in {MAX_REDRAWS} tries")


def _split_node(y: np.ndarray, idx: np.ndarray, rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """Stratified 90/10 of one node's rows (indices into the pool). A class with a single row
    goes to train; a class with two or more puts at least one row in val."""
    train, val = [], []
    for c in np.unique(y[idx]):
        rows = rng.permutation(idx[y[idx] == c])
        n_val = 0 if len(rows) < 2 else max(1, int(round(VAL_SHARE * len(rows))))
        val.append(rows[:n_val])
        train.append(rows[n_val:])
    train, val = np.concatenate(train), np.concatenate(val)
    return rng.permutation(train), rng.permutation(val)


def pooled_scaler(moments: list[tuple[int, np.ndarray, np.ndarray]]) -> tuple[np.ndarray, np.ndarray]:
    """Mean and scale from every node's (n, mean, variance): the statistics of all the nodes'
    training rows together, computed without any node revealing a row. A column with no
    spread keeps scale 1 (as sklearn's StandardScaler does)."""
    n = np.array([m[0] for m in moments], dtype=np.float64)
    means = np.stack([m[1] for m in moments])
    var = np.stack([m[2] for m in moments])
    mean = (n[:, None] * means).sum(0) / n.sum()
    total = (n[:, None] * (var + (means - mean) ** 2)).sum(0) / n.sum()
    std = np.sqrt(total)
    scale = np.where(std > 1e-12 * np.maximum(1.0, np.abs(mean)), std, 1.0)
    return mean, scale


def load(dataset: str, partition: str = "dir0.5", nodes: int = NODES, rows: int = ROWS,
         seed: int = SEED) -> Federation:
    """The federation of one dataset: `rows` sampled rows dealt to `nodes` nodes by
    `partition`, each node split 90/10 into train and val, plus the shared test split."""
    p = processed(dataset)
    pool = np.flatnonzero(~p.is_test)
    pick = pool[subsample(p.y[pool], rows, seed)]
    y_pool = p.y[pick]
    dealt = partition_rows(y_pool, partition, nodes, seed, min_node_rows(len(pick), nodes))

    splits, moments = [], []
    for k, idx in enumerate(dealt):
        rng = np.random.default_rng([seed, PARTITIONS.index(partition), 100 + k])
        train, val = _split_node(y_pool, idx, rng)
        train, val = pick[train], pick[val]
        splits.append((train, val))
        X = p.X[train].astype(np.float64)
        moments.append((len(train), X.mean(0), X.var(0)))
    mean, scale = pooled_scaler(moments)
    mean32, scale32 = mean.astype(np.float32), scale.astype(np.float32)
    z = lambda rows_: ((p.X[rows_] - mean32) / scale32).astype(np.float32)

    node_list = [Node(f"node{k + 1}", z(tr), p.y[tr].copy(), z(va), p.y[va].copy())
                 for k, (tr, va) in enumerate(splits)]
    test = np.flatnonzero(p.is_test)
    seen = np.isin(p.vec[test], p.vec[pick])      # does any node hold a row that looks the same?
    return Federation(dataset, partition, seed, list(p.classes), list(p.features), node_list,
                      z(test), p.y[test].copy(), p.benign, seen)


# ================================================================ command line

def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare the Edge-IIoTset and CICIoMT2024 swarms.")
    parser.add_argument("command", choices=["prepare"])
    parser.add_argument("--dataset", choices=DATASETS, help="default: both")
    parser.add_argument("--workers", type=int, default=3, help="parser processes (each holds a chunk in memory)")
    parser.add_argument("--rescan", action="store_true", help="ignore the cached scan of the release")
    args = parser.parse_args()
    for dataset in ([args.dataset] if args.dataset else DATASETS):
        prepare(dataset, args.workers, args.rescan)


if __name__ == "__main__":
    main()
