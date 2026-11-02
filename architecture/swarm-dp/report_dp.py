"""Turn results/runs/*.json into results/REPORT.md (Thai) and figures, and compare with the papers.

    python report_dp.py [--results results]

Every number is read from the run files; the papers' numbers come from reference_papers.json
(SwarmSense-DNN, arXiv 2606.11803, Tables III and V). A paper reports ACCURACY; this study's headline
is macro-F1 over 11-34 classes, so both are shown, plus binary (attack vs benign) accuracy, which is
the closest thing to what a detection paper calls accuracy.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
DATASETS = ("iot23", "ciciot23", "ciciomt")
NAMES = {"iot23": "IoT-23", "ciciot23": "CICIoT2023", "ciciomt": "CICIoMT2024"}
PAPER = json.loads((HERE / "reference_papers.json").read_text(encoding="utf-8"))
PAPER_IOT23 = PAPER["table_III_dataset_accuracy_pct"]["rows"]["IoT-23"]      # swarm, dist gnn, ensemble, fedavg
PAPER_DP = PAPER["table_V_privacy_budget"]["rows"]
BLUE, ORANGE, GREEN, GREY = "#2a78d6", "#eb6834", "#1baf7a", "#7a7a7a"


def pct(x, d=1):
    return "–" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{100 * x:.{d}f}"


def binary_accuracy(record: dict) -> float:
    """Attack-vs-benign accuracy from the test confusion matrix (any non-benign class is an attack)."""
    m = np.array(record["test"]["confusion"], dtype=np.int64)
    b = record["benign"]
    tn = m[b, b]
    tp = m.sum() - m[b].sum() - (m[:, b].sum() - m[b, b])
    return float((tn + tp) / m.sum())


def load(runs: Path) -> dict:
    out = {}
    for p in sorted(runs.glob("*/*.json")):
        r = json.loads(p.read_text(encoding="utf-8"))
        out[(r["dataset"], r["architecture"], r["name"])] = r
    return out


def get(runs, ds, name):
    return runs.get((ds, "fl", name))


def cell(r) -> str:
    return "–" if r is None else f"{pct(r['test']['macro_f1'])} / {pct(r['test']['accuracy'])} / {pct(binary_accuracy(r))}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", type=Path, default=HERE / "results")
    args = ap.parse_args()
    res = args.results
    runs = load(res / "runs")
    figs = res / "figures"
    figs.mkdir(parents=True, exist_ok=True)
    pairs = [(k, r) for k, r in runs.items() if k[1] == "fl" and (k[0], "sl", k[2]) in runs]
    same = sum(r["final_hash"] == runs[(k[0], "sl", k[2])]["final_hash"] for k, r in pairs)
    meta = next(iter(runs.values()), None)
    out = [
        "# ผลการทดลอง swarm-dp: IoT-23, CICIoT2023, CICIoMT2024 บน Hyperledger Fabric", "",
        "> สร้างโดย `python report_dp.py` จากไฟล์ใน `runs/` ทุกตัวเลขอ่านจากไฟล์ผล · ตัวเลขของเปเปอร์อยู่ใน `reference_papers.json`", "",
        f"ผลที่มี {len(pairs)} run (FL+SL ต่อ pass) · FL กับ SL ได้โมเดลสุดท้ายเหมือนกันทุกบิต **{same}/{len(pairs)}** run"
        + (f" · ข้อมูล {meta['rows_budget']:,} แถวต่อชุด (train+val), {meta['rounds']} รอบ, 5 node" if meta else ""), "",
        "ค่าในตารางผลเป็น **macro-F1 / accuracy / binary accuracy (โจมตี vs ปกติ)** เป็น % บน test กลาง", "",
    ]

    # ---- T2
    out += ["## 1. T2: baseline บนชุดข้อมูลใหม่ (Dirichlet 0.5, ไม่จัดการ imbalance, ไม่มี DP)", "",
            "| ชุด | โมเดล | FedAvg | Trust |", "|---|---|---|---|"]
    for ds in DATASETS:
        for model in ("mlp", "cnn"):
            row = [cell(get(runs, ds, f"{model}-{a}-dir0.5-none-none")) for a in ("fedavg", "trust")]
            out.append(f"| {NAMES[ds]} | {model} | {row[0]} | {row[1]} |")
    iot = [get(runs, "iot23", f"{m}-{a}-dir0.5-none-none") for m in ("mlp", "cnn") for a in ("fedavg", "trust")]
    iot = [r for r in iot if r]
    out += ["", "**เทียบกับ SwarmSense-DNN บน IoT-23** (เปเปอร์รายงาน accuracy: swarm "
            f"{PAPER_IOT23[0]}%, Distributed GNN {PAPER_IOT23[1]}%, Ensemble {PAPER_IOT23[2]}%, FedAvg {PAPER_IOT23[3]}%)", ""]
    if iot:
        best = max(iot, key=lambda r: r["test"]["accuracy"])
        out += [f"- งานนี้ IoT-23: accuracy ({len(iot)} การตั้งค่า) {pct(min(r['test']['accuracy'] for r in iot))}–{pct(best['test']['accuracy'])}% "
                f"· binary accuracy {pct(min(binary_accuracy(r) for r in iot))}–{pct(max(binary_accuracy(r) for r in iot))}% "
                f"· macro-F1 {pct(min(r['test']['macro_f1'] for r in iot))}–{pct(max(r['test']['macro_f1'] for r in iot))}%",
                "- เปเปอร์ใช้ 100 node, split 70/15/15, ไม่ระบุคลาสและวิธีสุ่ม จึงเทียบได้เฉพาะระดับความใกล้เคียง ไม่ใช่การทำซ้ำ", ""]
    else:
        out += ["_ยังไม่มีผล_", ""]

    # ---- T3a
    out += ["## 2. T3a: เตรียมข้อมูล imbalance และ non-IID (1D-CNN + FedAvg)", "",
            "macro-F1 / accuracy / binary accuracy · แถว = ความเบ้ของข้อมูลที่สร้าง (IID = ไม่เบ้) คอลัมน์ = วิธีจัดการ imbalance ใน node", ""]
    for ds in DATASETS:
        out += [f"**{NAMES[ds]}**", "", "| partition | none | oversample | weighted |", "|---|---|---|---|"]
        for part in ("iid", "dir0.5", "dir0.1"):
            out.append(f"| {part} | " + " | ".join(cell(get(runs, ds, f"cnn-fedavg-{part}-{imb}-none"))
                                                      for imb in ("none", "oversample", "weighted")) + " |")
        out.append("")

    # ---- T3b
    out += ["## 3. T3b: Differential Privacy (1D-CNN + FedAvg, Dirichlet 0.5)", "",
            "ตามเปเปอร์ SwarmSense-DNN: feature ถูก clip ที่ L2 = Δ แล้วเติม Gaussian noise σ = Δ·√(2ln(1.25/δ))/ε (δ = 1e-5) · "
            "update ถูก clip แล้วเติม noise แบบ DP-FedAvg · ε ของเปเปอร์เป็นค่าต่อการใช้ครั้งเดียว ส่วน **ε รวมตลอด run** คำนวณด้วย RDP", ""]
    series = {}
    for ds in DATASETS:
        base = get(runs, ds, "cnn-fedavg-dir0.5-none-none")
        out += [f"### {NAMES[ds]}", "",
                f"ไม่มี DP: {cell(base)}", "",
                "| วิธี | ε / z | clip | ε รวมตลอด run (RDP) | macro-F1 / accuracy / binary acc |", "|---|---|---|---|---|"]
        rows = []
        for r in (v for k, v in runs.items() if k[0] == ds and k[1] == "fl" and v.get("experiment") == "T3b"):
            rows.append((r["dp_mode"], r["dp_epsilon"], str(r["dp_clip"]), r))
        order = {"feat": 0, "upd": 1, "updz": 2}
        rows.sort(key=lambda t: (order[t[0]], str(t[2]), -t[1]))
        for mode, v, clip, r in rows:
            label = {"feat": "feature DP", "upd": "update DP (ε ของเปเปอร์)", "updz": "update DP (z)"}[mode]
            tot = r.get("dp_total_epsilon")
            tot_s = "–" if tot is None else ("∞" if math.isinf(tot) else f"{tot:,.1f}")
            out.append(f"| {label} | {v:g} | {clip} | {tot_s} | {cell(r)} |")
            series.setdefault((ds, mode, clip), []).append((v, r["test"]["accuracy"], r["test"]["macro_f1"]))
        out.append("")

    # figure: accuracy and macro-F1 vs epsilon, feature DP
    fig, axes = plt.subplots(1, 3, figsize=(13, 3.8), sharey=True)
    for ax, ds in zip(axes, DATASETS):
        base = get(runs, ds, "cnn-fedavg-dir0.5-none-none")
        for clip, colour in (("1.0", GREY), ("median", BLUE)):
            pts = sorted(series.get((ds, "feat", clip), []))
            if pts:
                ax.plot([p[0] for p in pts], [100 * p[2] for p in pts], "o-", color=colour, label=f"feature DP, clip {clip}")
        if base:
            ax.axhline(100 * base["test"]["macro_f1"], color=GREEN, ls="--", label="no DP")
        ax.set_xscale("log")
        ax.set_title(NAMES[ds])
        ax.set_xlabel("epsilon (per application)")
    axes[0].set_ylabel("macro-F1 (%)")
    axes[0].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(figs / "dp_feature.png", dpi=140)
    plt.close(fig)
    out += ["![feature DP](figures/dp_feature.png)", ""]

    # paper comparison for DP
    out += ["### เทียบกับ Table V ของ SwarmSense-DNN (accuracy ที่แต่ละ ε)", "",
            "| ε | เปเปอร์ accuracy | " + " | ".join(f"{NAMES[d]} feature DP (clip 1.0)" for d in DATASETS) + " |",
            "|---|---:|" + "---:|" * len(DATASETS)]
    for key, label in (("no_privacy", "ไม่มี DP"), ("eps_10", "10"), ("eps_5", "5"), ("eps_1", "1"), ("eps_0.1", "0.1")):
        eps = None if key == "no_privacy" else float(key.split("_")[1])
        cols = []
        for ds in DATASETS:
            name = "cnn-fedavg-dir0.5-none-none" if eps is None else f"cnn-fedavg-dir0.5-none-feat-eps{eps:g}-clip1.0"
            r = get(runs, ds, name)
            cols.append("–" if r is None else pct(r["test"]["accuracy"]))
        out.append(f"| {label} | {PAPER_DP[key][0]} | " + " | ".join(cols) + " |")
    out += ["", "เปเปอร์ใช้ Δ = 1 (clip L2 ของ feature vector ที่ 1) ซึ่งกับ feature ที่ z-score แล้ว (ขนาดแถวราว √d) บีบข้อมูลลงมาก แล้วเติม noise ต่อ feature "
            "ที่ใหญ่กว่าสัญญาณเอง ผลของงานนี้ที่ ε ตามเปเปอร์จึงต่ำกว่ามาก การ clip ตามข้อมูลของ node (median) และ ε ที่สูงขึ้นแสดงช่วงที่ยังเหลือสัญญาณ", ""]

    # ledger cost
    sl = [v for k, v in runs.items() if k[1] == "sl"]
    if sl:
        co = [h["coordination_seconds"] for r in sl for h in r["history"]]
        out += ["## 4. ต้นทุนบน Fabric", "",
                f"SL {len(sl)} run: เวลา ledger ต่อรอบ เฉลี่ย {statistics.fmean(co):.2f} วินาที (ต่ำสุด {min(co):.2f}, สูงสุด {max(co):.2f}) "
                "ค่านี้ถูกกำหนดโดยการตัด block ของ orderer (BatchTimeout 2 วินาที) ไม่ขึ้นกับชุดข้อมูลหรือ DP", ""]

    out += ["## 5. ข้อจำกัด", "",
            "- ผลทุกตัวเป็น seed เดียว (42) และ 20 รอบ ความต่างเล็กๆ อยู่ในช่วงความแปรผันของ seed (ผลก่อนหน้าวัดได้ 3–5 จุด)",
            "- signal ที่ใช้ถ่วงน้ำหนัก (`val_f1`, `val_acc`, `kl`) คำนวณก่อนใส่ noise และไม่ถูก privatize",
            "- ε ของเปเปอร์เป็นค่าต่อการใช้ครั้งเดียว ไม่ใช่งบรวม; ε รวมที่รายงานคิดจาก RDP แบบ Gaussian ไม่มี subsampling",
            "- DP ตามเปเปอร์ไม่ได้พิสูจน์ความเป็นส่วนตัวต่อการโจมตีย้อนกลับ งานนี้วัดแค่ผลต่อความแม่นยำ ไม่ได้ทดสอบการโจมตี (membership inference ฯลฯ)",
            "- IoT-23 เป็นการสุ่ม 200,000 แถวจาก 325 ล้านแถว ตามสัดส่วนคลาสและขั้นต่ำ 3,000 แถวต่อคลาส"]
    (res / "REPORT.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"wrote {res / 'REPORT.md'} from {len(pairs)} runs")


if __name__ == "__main__":
    main()
