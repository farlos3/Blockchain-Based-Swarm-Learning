"""Theoretical Background slides v2 (proposal V13, chapter 8): visual-first, 1280x720 HTML pages.

Usage: python theory2.py <out_dir> <media_dir>
Reference numbers follow section 13 of proposal V13.
"""
import base64, math, pathlib, re, sys

OUT = pathlib.Path(sys.argv[1]); OUT.mkdir(parents=True, exist_ok=True)
MEDIA = pathlib.Path(sys.argv[2])

BLUE, BOX, GRAY, PURPLE, GREEN, RED, ORANGE, TEAL, PINK = (
    "#7b8cf0", "#94a8dc", "#d9d9d9", "#8e44ad", "#1e7d32", "#b3261e", "#f2a65a", "#4fb39a", "#e7799a")

CSS = """
body{margin:0;background:#fff;font-family:Poppins,"Segoe UI",Arial,sans-serif;color:#111}
.s{width:1280px;height:720px;box-sizing:border-box;padding:30px 56px;position:relative;overflow:hidden}
h1{margin:0;font-size:40px;font-weight:800;letter-spacing:-1.5px;color:#7b8cf0;line-height:1.05}
h2{margin:2px 0 16px;font-size:21px;font-weight:700;color:#374151}
.row{display:flex;gap:16px;align-items:stretch}
.b{background:#d9d9d9;border:2px solid #111;padding:10px 14px;font-size:15px;line-height:1.4}
.w{background:#fff;border:2px solid #111;padding:8px 10px}
.p{background:#94a8dc;border:2px solid #111;padding:6px 12px;font-weight:700;font-size:17px;text-align:center}
.t{font-weight:700;font-size:16px;margin-bottom:4px}
.n{position:absolute;right:40px;bottom:18px;font-weight:700;font-size:15px}
.ref{color:#555;font-size:12.5px;font-weight:400}
.c{text-align:center}
.cap{font-size:12px;color:#555;margin-top:4px;line-height:1.3}
.fr{position:absolute;left:56px;right:100px;bottom:12px;font-size:10px;line-height:1.28;color:#555;columns:2;column-gap:28px}
.fr.one{columns:1}
.fr div{break-inside:avoid}
svg{max-width:100%;height:auto}
.f{font-family:"Cambria Math",Cambria,serif;font-size:19px}
table.g{border-collapse:collapse;width:100%;font-size:14px}
table.g th{background:#94a8dc;border:2px solid #111;padding:5px 8px;font-size:14px}
table.g td{background:#fff;border:2px solid #111;padding:5px 8px;text-align:center}
table.g td.l{text-align:left}
table.g tr.hi td{background:#e6e9fc;font-weight:700}
.y{color:#1e7d32;font-weight:800}.x{color:#b3261e;font-weight:800}.m{color:#999}
.big{font-size:30px;font-weight:800;color:#7b8cf0;line-height:1}
.lbl{font-size:12px;color:#444}
"""

REFS = {
    1: 'H.B. McMahan et al., "Communication-efficient learning of deep networks from decentralized data," AISTATS, 2017.',
    2: 'P. Kairouz et al., "Advances and open problems in federated learning," Found. Trends ML, 2021.',
    3: 'L. Zhu, Z. Liu, and S. Han, "Deep leakage from gradients," NeurIPS, 2019.',
    4: 'S. Warnat-Herresthal et al., "Swarm learning for decentralized and confidential clinical machine learning," Nature, 2021.',
    5: 'Y. Zhao et al., "Federated learning with non-IID data," arXiv:1806.00582, 2018.',
    6: 'E.C.P. Neto et al., "CICIoT2023: A real-time dataset and benchmark for large-scale attacks in IoT environment," Sensors, 2023.',
    7: 'M.A. Ferrag et al., "Edge-IIoTset: A new comprehensive realistic cyber security dataset of IoT and IIoT applications," IEEE Access, 2022.',
    8: 'S. Dadkhah et al., "CICIoMT2024: A benchmark dataset for multi-protocol security assessment in IoMT," Internet of Things, 2024.',
    9: 'Q. Li et al., "Federated learning on non-IID data silos: An experimental study," IEEE ICDE, 2022.',
    10: 'S.P. Karimireddy et al., "SCAFFOLD: Stochastic controlled averaging for federated learning," ICML, 2020.',
    11: 'K. Wüst and A. Gervais, "Do you need a blockchain?," CVCBT, 2018.',
    12: 'M.S. Mahdavinejad et al., "Machine learning for Internet of Things data analysis: A survey," Digit. Commun. Netw., 2018.',
    13: 'N. Dong et al., "FLock: Defending malicious behaviors in federated learning with blockchain," arXiv:2211.04344, 2022.',
    14: 'D. Preuveneers et al., "Chained anomaly detection models for federated learning: An intrusion detection case study," Appl. Sci., 2018.',
    15: 'C. Beis-Penedo et al., "A blockchain solution for decentralized machine learning for IoT," arXiv:2311.14136, 2023.',
    16: 'L. Yuan et al., "Decentralized federated learning: A survey and perspective," arXiv:2306.01603, 2023.',
    17: 'G. Syros et al., "Backdoor attacks in peer-to-peer federated learning," arXiv:2301.09732, 2023.',
    18: 'D. Vu-Minh et al., "Performance evaluation of decentralized machine learning based NIDS for IoT," ACOMPA, 2024.',
    19: 'M. Nasr, R. Shokri, and A. Houmansadr, "Comprehensive privacy analysis of deep learning," IEEE S&amp;P, 2019.',
    20: 'C. Dwork et al., "Calibrating noise to sensitivity in private data analysis," TCC, 2006.',
    21: 'C. Dwork and A. Roth, "The algorithmic foundations of differential privacy," Found. Trends TCS, 2014.',
    22: 'M. Abadi et al., "Deep learning with differential privacy," ACM CCS, 2016.',
    23: 'I. Mironov, "Rényi differential privacy," IEEE CSF, 2017.',
    24: 'H.B. McMahan et al., "Learning differentially private recurrent language models," ICLR, 2018.',
    25: 'R. Shokri et al., "Membership inference attacks against machine learning models," IEEE S&amp;P, 2017.',
    26: 'S. Yeom et al., "Privacy risk in machine learning: Analyzing the connection to overfitting," IEEE CSF, 2018.',
    27: 'N. Carlini et al., "Membership inference attacks from first principles," IEEE S&amp;P, 2022.',
    28: 'M. Fredrikson, S. Jha, and T. Ristenpart, "Model inversion attacks that exploit confidence information...," ACM CCS, 2015.',
    29: 'L. Melis et al., "Exploiting unintended feature leakage in collaborative learning," IEEE S&amp;P, 2019.',
    30: 'I. Goodfellow, Y. Bengio, and A. Courville, Deep Learning, MIT Press, 2016.',
    31: 'L. Grinsztajn et al., "Why do tree-based models still outperform deep learning on typical tabular data?," NeurIPS, 2022.',
    32: 'Q. Li, Z. Wen, and B. He, "Practical federated gradient boosting decision trees," AAAI, 2020.',
    33: 'V. Borisov et al., "Deep neural networks and tabular data: A survey," IEEE TNNLS, 2024.',
    34: 'K. Begum et al., "BFLIDS: Blockchain-driven federated learning for intrusion detection in IoMT networks," Sensors, 2024.',
    35: 'F. Tramèr and D. Boneh, "Differentially private learning needs better features (or much more data)," ICLR, 2021.',
}


def img(name, style):
    data = base64.b64encode((MEDIA / name).read_bytes()).decode()
    return f'<img src="data:image/png;base64,{data}" style="{style}">'


def esc(t):
    return t.replace("&", "&amp;").replace("<", "&lt;")


# ---------- small SVG helpers ----------
def svg(w, h, body, extra="", scale=1):
    return (f'<svg width="{w * scale:.0f}" height="{h * scale:.0f}" viewBox="0 0 {w} {h}" {extra} font-family="Poppins,Segoe UI,Arial">'
            f'<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
            f'<path d="M0,0 L10,5 L0,10z" fill="#111"/></marker></defs>{body}</svg>')


def T(x, y, s, size=13, anchor="middle", weight=400, fill="#111", extra=""):
    return f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}" font-weight="{weight}" fill="{fill}" {extra}>{s}</text>'


def arrow(x1, y1, x2, y2, w=2, color="#111", dash=""):
    d = f'stroke-dasharray="{dash}"' if dash else ""
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{w}" {d} marker-end="url(#ah)"/>'


def hbars(items, w, label_w, vmax, fmt, bar_h=26, gap=12, top=6, unit=""):
    """Horizontal bar chart. items: (label, value, color)."""
    h = top + len(items) * (bar_h + gap)
    plot = w - label_w - 70
    out = []
    for i, (lab, v, col) in enumerate(items):
        y = top + i * (bar_h + gap)
        bw = max(2, plot * v / vmax)
        out.append(T(label_w - 8, y + bar_h / 2 + 5, lab, 13, "end"))
        out.append(f'<rect x="{label_w}" y="{y}" width="{bw:.1f}" height="{bar_h}" fill="{col}" stroke="#111" stroke-width="1.5"/>')
        out.append(T(label_w + bw + 6, y + bar_h / 2 + 5, fmt(v) + unit, 13, "start", 700))
    return svg(w, h, "".join(out))


# ---------- T1 topology ----------
def topo(kind):
    node = lambda x, y, fill=GRAY: f'<circle cx="{x}" cy="{y}" r="15" fill="{fill}" stroke="#111" stroke-width="2"/>'
    s = []
    if kind in ("cl", "fl"):
        s.append(f'<rect x="120" y="6" width="120" height="36" fill="{BOX}" stroke="#111" stroke-width="2"/>')
        s.append(T(180, 29, "Server", 15, weight=700))
        for x in (70, 180, 290):
            top = 180 + (x - 180) * 0.35
            if kind == "cl":
                s.append(arrow(x, 120, top, 46))
            else:
                s.append(arrow(top - 7, 46, x - 7, 120, color="#555"))
                s.append(arrow(x + 7, 120, top + 7, 46))
            s.append(node(x, 137))
        s.append(T(180, 172, "raw data → server" if kind == "cl" else "model ↓  ·  parameters ↑", 12.5, extra='font-style="italic"'))
    else:
        pts = [(90, 30), (270, 30), (90, 104), (270, 104)]
        for i, (x1, y1) in enumerate(pts):
            for x2, y2 in pts[i + 1:]:
                s.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="#555" stroke-width="2"/>')
        for i, (x, y) in enumerate(pts):
            s.append(node(x, y, BLUE if i == 1 else GRAY))
        s.append(T(312, 34, "Leader", 12.5, weight=700))
        s.append(f'<rect x="35" y="134" width="290" height="18" fill="{PURPLE}"/>')
        s.append(T(180, 148, "Permissioned blockchain", 11.5, weight=700, fill="#fff"))
        s.append(T(180, 172, "parameters ↔ peers (P2P)", 12.5, extra='font-style="italic"'))
    return svg(360, 178, "".join(s))


def yn(good, text):
    return f'<span class="{"y" if good else "x"}">{text}</span>'


T1 = f"""
<h1>Theoretical Background</h1><h2>Centralized, Federated and Swarm Learning</h2>
<div class="row" style="margin-bottom:10px">
  <div style="flex:1"><div class="p">Centralized (CL)</div><div class="w c" style="border-top:0">{topo("cl")}</div></div>
  <div style="flex:1"><div class="p">Federated (FL) <span class="ref">[1], [2]</span></div><div class="w c" style="border-top:0">{topo("fl")}</div></div>
  <div style="flex:1"><div class="p">Swarm (SL) <span class="ref">[4]</span></div><div class="w c" style="border-top:0">{topo("sl")}</div></div>
</div>
<table class="g">
<tr><th style="width:22%"></th><th>CL</th><th>FL</th><th>SL</th></tr>
<tr><td class="l"><b>Raw data leaves the node</b></td><td>{yn(0,"Yes")}</td><td>{yn(1,"No")}</td><td>{yn(1,"No")}</td></tr>
<tr><td class="l"><b>Central server / SPoF</b></td><td>{yn(0,"Yes")}</td><td>{yn(0,"Yes")}</td><td>{yn(1,"No")}</td></tr>
<tr><td class="l"><b>Who merges the model</b></td><td>Trains one model on all data</td><td>Server, FedAvg <span class="ref">[1]</span></td><td>Leader node, new leader each round <span class="ref">[4]</span></td></tr>
<tr><td class="l"><b>Who controls membership</b></td><td>Server owner</td><td>Server</td><td>Permissioned blockchain <span class="ref">[4]</span></td></tr>
<tr><td class="l"><b>Remaining risk</b></td><td>Raw-data leakage</td><td>Updates can rebuild data <span class="ref">[3]</span></td><td>Parameters still shared with every peer</td></tr>
</table>
"""

# ---------- T2 datasets ----------
def card(icon, name, ref, env, stats):
    cells = "".join(f'<div style="flex:1"><div class="big">{v}</div><div class="lbl">{k}</div></div>' for k, v in stats)
    return (f'<div class="b" style="flex:1;background:#fff;padding:10px 14px">'
            f'<div style="display:flex;align-items:center;gap:10px"><span style="font-size:34px">{icon}</span>'
            f'<div><div class="t" style="font-size:19px;margin:0">{name} <span class="ref">[{ref}]</span></div>'
            f'<div class="lbl">{env}</div></div></div>'
            f'<div style="display:flex;gap:6px;margin-top:10px;text-align:center">{cells}</div></div>')


GROUPS = ["DDoS", "DoS", "Recon / Info", "Spoofing", "MITM", "Web", "Injection", "Brute Force", "Mirai", "Malware", "MQTT"]
HAS = {"CICIoT2023": {"DDoS", "DoS", "Recon / Info", "Spoofing", "Web", "Brute Force", "Mirai"},
       "Edge-IIoTset": {"DDoS", "DoS", "Recon / Info", "MITM", "Injection", "Malware"},
       "CICIoMT2024": {"DDoS", "DoS", "Recon / Info", "Spoofing", "MQTT"}}
dot = lambda on: f'<span style="color:{BLUE};font-size:20px">●</span>' if on else '<span class="m">·</span>'
matrix = ('<table class="g" style="font-size:13px"><tr><th>Attack group</th>' + "".join(f"<th>{g}</th>" for g in GROUPS) + "</tr>"
          + "".join(f'<tr><td class="l"><b>{d}</b></td>' + "".join(f"<td>{dot(g in HAS[d])}</td>" for g in GROUPS) + "</tr>" for d in HAS)
          + "</table>")

T2 = f"""
<h1>Theoretical Background</h1><h2>IoT Intrusion Detection Datasets</h2>
<div class="row" style="margin-bottom:14px">
  {card("🏠", "CICIoT2023", 6, "Smart-home network", [("IoT devices", "105"), ("attacks", "33"), ("classes", "34"), ("features", "46")])}
  {card("🏭", "Edge-IIoTset", 7, "7-layer IoT / IIoT testbed", [("device types", "10+"), ("attacks", "14"), ("classes", "15"), ("features", "61")])}
  {card("🏥", "CICIoMT2024", 8, "Medical IoT · Wi-Fi, MQTT, Bluetooth", [("IoMT devices", "40"), ("attacks", "18"), ("classes", "19"), ("features", "45")])}
</div>
{matrix}
<div class="row" style="margin-top:14px">
  <div class="b" style="flex:1;background:#fff">{svg(560, 64, ''.join([
      f'<rect x="2" y="12" width="120" height="40" fill="{GRAY}" stroke="#111" stroke-width="2"/>', T(62, 37, "PCAP traffic", 14, weight=700),
      arrow(126, 32, 196, 32), T(161, 24, "extract", 11),
      f'<rect x="200" y="12" width="150" height="40" fill="{BOX}" stroke="#111" stroke-width="2"/>', T(275, 37, "CSV: 1 row = 1 flow", 14, weight=700),
      arrow(354, 32, 424, 32), T(389, 24, "label", 11),
      f'<rect x="428" y="12" width="128" height="40" fill="#fff" stroke="#111" stroke-width="2"/>', T(492, 37, "Benign / Attack", 14, weight=700)]))}</div>
  <div class="b" style="flex:0 0 520px;display:flex;align-items:center">Three different environments: a model trained on one source is tested on
  the others to check how well detection holds across devices and protocols.</div>
</div>
<div class="cap">Classes = attacks + benign. Edge-IIoTset: 61 features selected from 1,176. CICIoMT2024: Wi-Fi/MQTT CSV release.</div>
"""

# ---------- T3 IID / non-IID ----------
CLS = [("DDoS", BLUE), ("DoS", ORANGE), ("Recon", TEAL), ("Spoofing", PINK), ("Benign", "#bfc4cc")]


def stack_panel(title, nodes, maxh=120):
    """nodes: list of per-class counts (same order as CLS); bar height scales with total."""
    vmax = max(sum(n) for n in nodes)
    out = [T(130, 16, title, 14, weight=700)]
    for i, counts in enumerate(nodes):
        x, y = 30 + i * 75, 150
        for (name, col), c in zip(CLS, counts):
            hh = maxh * c / vmax
            if hh > 0:
                y -= hh
                out.append(f'<rect x="{x}" y="{y:.1f}" width="50" height="{hh:.1f}" fill="{col}" stroke="#111" stroke-width="1.2"/>')
        out.append(T(x + 25, 168, f"Node {'ABC'[i]}", 12))
    return svg(260, 176, "".join(out))


def feature_panel():
    def curve(mu, sd, col):
        pts = []
        for k in range(0, 101):
            xv = k / 100
            yv = math.exp(-((xv - mu) ** 2) / (2 * sd * sd))
            pts.append(f"{20 + xv * 220:.1f},{150 - yv * 105:.1f}")
        return f'<polyline points="{" ".join(pts)}" fill="none" stroke="{col}" stroke-width="3"/>'
    out = [T(130, 16, "Feature skew", 14, weight=700), f'<line x1="20" y1="150" x2="245" y2="150" stroke="#111" stroke-width="1.5"/>',
           curve(0.32, 0.09, BLUE), curve(0.66, 0.11, ORANGE),
           T(70, 40, "Node A", 12, fill=BLUE, weight=700), T(196, 40, "Node B", 12, fill=ORANGE, weight=700),
           T(132, 168, "DDoS packet size →", 12)]
    return svg(260, 176, "".join(out))


def drift_panel():
    # A and B pull away from each other; their average lands off the global optimum (non-IID drift)
    out = [f'<line x1="20" y1="40" x2="330" y2="40" stroke="#888" stroke-width="1.5" stroke-dasharray="4 4"/>',
           f'<circle cx="175" cy="165" r="7" fill="#111"/>', T(188, 169, "start", 11, "start"),
           arrow(169, 158, 27, 46, 2.5, BLUE), arrow(181, 158, 323, 46, 2.5, ORANGE),
           f'<circle cx="20" cy="40" r="8" fill="{BLUE}"/>', T(8, 22, "optimum of A", 11, "start", 700, BLUE),
           f'<circle cx="330" cy="40" r="8" fill="{ORANGE}"/>', T(342, 22, "optimum of B", 11, "end", 700, ORANGE),
           f'<circle cx="175" cy="40" r="7" fill="#111"/>', T(175, 24, "average", 11, weight=700),
           f'<line x1="175" y1="49" x2="175" y2="78" stroke="{RED}" stroke-width="2.5" stroke-dasharray="5 3"/>',
           T(183, 68, "drift", 11, "start", 700, RED),
           T(175, 97, "★", 24), T(175, 116, "global optimum", 11)]
    return svg(350, 180, "".join(out), scale=1.08)


T3 = f"""
<h1>Theoretical Background</h1><h2>IID vs Non-IID Data Across Nodes</h2>
<div class="row" style="margin-bottom:6px;font-size:15px;font-weight:700;text-align:center">
  <div class="b" style="flex:0 0 calc((100% - 48px) / 4);box-sizing:border-box;padding:4px;background:#d8f0de">IID: every node looks the same</div>
  <div class="p" style="flex:1;padding:4px;font-size:15px">Non-IID: nodes differ (3 types)</div>
</div>
<div class="row" style="margin-bottom:8px">
  <div class="w" style="flex:1">{stack_panel("IID", [[30, 20, 20, 15, 15]] * 3)}</div>
  <div class="w" style="flex:1">{stack_panel("Quantity skew", [[30, 20, 20, 15, 15], [9, 6, 6, 4, 5], [3, 2, 2, 2, 1]])}</div>
  <div class="w" style="flex:1">{stack_panel("Label skew", [[80, 0, 0, 0, 20], [0, 0, 10, 70, 20], [0, 60, 20, 0, 20]])}</div>
  <div class="w" style="flex:1">{feature_panel()}</div>
</div>
<div style="display:flex;gap:16px;font-size:13px;margin:0 0 10px 4px">{''.join(f'<span><span style="display:inline-block;width:13px;height:13px;background:{c};border:1px solid #111;vertical-align:-2px"></span> {n}</span>' for n, c in CLS)}<span class="m">illustration</span></div>
<div class="row">
  <div class="w" style="flex:1">
    <div class="t">FedAvg accuracy drop when each node holds 1 class <span class="ref">[5]</span></div>
    {hbars([("MNIST", 11.31, BOX), ("CIFAR-10", 51.31, BOX), ("Keyword spotting", 54.5, BLUE)], 700, 140, 60, lambda v: f"{v:.1f}", unit=" pp", bar_h=36, gap=18)}
    <div class="cap">Percentage points below centralized SGD, Table 1 of [5] (1-class non-IID, E = 1).</div>
  </div>
  <div class="w" style="flex:0 0 380px">
    <div class="t">Why: weight divergence / client drift <span class="ref">[5], [10]</span></div>
    {drift_panel()}
  </div>
</div>
"""

# ---------- T4 blockchain: protection ----------
grid = "".join(f'<circle cx="{22 + (i % 10) * 34}" cy="{22 + (i // 10) * 34}" r="12" fill="{RED if i == 13 else GRAY}" stroke="#111" stroke-width="1.5"/>'
               for i in range(20))
T4 = f"""
<h1>Theoretical Background</h1><h2>Blockchain with FL and SL: What It Protects</h2>
<div class="row" style="margin-bottom:12px">
  <div class="w" style="flex:0 0 560px">
    {img("image2.png", "width:556px;display:block")}
    <div class="cap">FLock: proposers submit updates, a smart contract aggregates, random voters check the result, staked tokens reward or punish. Source: Dong et al. [13]</div>
  </div>
  <div style="flex:1;display:flex;flex-direction:column;gap:12px">
    <table class="g">
      <tr><th></th><th>Blockchain adds</th><th>Still missing</th></tr>
      <tr><td><b>CL</b></td><td class="l">Nothing: a trusted server already exists <span class="ref">[11]</span></td><td class="l">Extra consensus cost</td></tr>
      <tr><td><b>FL</b></td><td class="l">No SPoF, audit trail via smart contract <span class="ref">[13]</span></td><td class="l">Checks against model poisoning <span class="ref">[2]</span></td></tr>
      <tr><td><b>SL</b></td><td class="l">Admits nodes, elects a leader each round <span class="ref">[4]</span></td><td class="l">Defence for P2P poisoning <span class="ref">[17]</span></td></tr>
    </table>
    <div class="w">
      <div class="t">P2P backdoor <span class="ref">[17]</span></div>
      <div style="display:flex;align-items:center;gap:12px">{svg(350, 78, grid)}
      <div style="font-size:14px;line-height:1.35"><span class="big" style="color:{RED}">≈5%</span><br>malicious peers plant a backdoor; clean accuracy unchanged</div></div>
      <div class="cap">Server-side FL defences (Trimmed Mean, update clipping) did not work when applied directly to P2P.</div>
    </div>
    <div class="w"><div class="t">SL on a permissioned blockchain <span class="ref">[4]</span></div>
      <div style="display:flex;align-items:center;gap:8px;font-size:14px;font-weight:700;text-align:center">
        <div class="p" style="flex:1;font-size:14px">Check &amp; admit new node</div><span>→</span>
        <div class="p" style="flex:1;font-size:14px">Elect leader of the round</div><span>→</span>
        <div class="p" style="flex:1;font-size:14px">Leader merges parameters</div></div>
      <div class="cap">Every node has equal rights; the leader changes each round.</div></div>
  </div>
</div>
"""

# ---------- T5 blockchain: cost ----------
T5 = f"""
<h1>Theoretical Background</h1><h2>Blockchain with FL: What It Costs</h2>
<div class="row" style="margin-bottom:12px">
  <div class="w" style="flex:1">
    <div class="t">Training time per epoch, IoT FL on Ethereum <span class="ref">[15]</span></div>
    {hbars([("FL (standard)", 46.74, GRAY), ("Blockchain FL, limited tx", 47.91, BOX), ("Blockchain FL, unlimited tx", 88.3, PURPLE)], 600, 210, 100, lambda v: f"{v:g}", unit=" s")}
    <table class="g" style="font-size:13px;margin-top:6px">
      <tr><th></th><th>FL</th><th>Limited</th><th>Unlimited</th></tr>
      <tr><td class="l">Transactions / node</td><td class="m">n/a</td><td>15.5</td><td>250</td></tr>
      <tr><td class="l">Overhead / epoch</td><td class="m">n/a</td><td>0.12 MB</td><td>2.06 MB</td></tr>
    </table>
  </div>
  <div class="w" style="flex:1">
    <div class="t">FL-IDS on MultiChain, CICIDS2017 <span class="ref">[14]</span></div>
    <div style="display:flex;gap:18px;align-items:center;margin:6px 0 4px">
      <div class="c"><div class="big">+5–15%</div><div class="lbl">compute, updates sent<br>straight to the server</div></div>
      <div style="flex:1">{hbars([("5 s block", 13, BOX), ("15 s block", 41, PURPLE)], 330, 90, 48, lambda v: f"+{v:g}", unit=" s")}
      <div class="lbl" style="text-align:center">extra time per model update when the server waits for block confirmation</div></div>
    </div>
    <div class="cap">Autoencoder with ~3,000 weights, at most 12 nodes, blockchain assumed not attacked.</div>
    <div style="border-top:2px solid #111;margin-top:10px;padding-top:8px">
      <div class="t">How the cost is measured</div>
      {svg(540, 70, ''.join([
          f'<line x1="20" y1="38" x2="520" y2="38" stroke="#111" stroke-width="2"/>',
          f'<circle cx="80" cy="38" r="7" fill="{BLUE}"/>', T(80, 22, "send", 13, weight=700), T(80, 62, "node sends tx", 11),
          f'<circle cx="440" cy="38" r="7" fill="{PURPLE}"/>', T(440, 22, "confirmed", 13, weight=700), T(440, 62, "in block, readable by all", 11),
          arrow(92, 38, 428, 38, 3, PURPLE), T(260, 30, "Latency: from sending to confirmed in a block", 13, weight=700)]))}
      <div class="lbl">Communication cost = bytes sent + received per node per round. Ledger storage grows every round and is never deleted.</div>
    </div>
  </div>
</div>
<div class="row">
  <div class="p" style="flex:0 0 170px;display:flex;align-items:center;justify-content:center">CL + blockchain</div>
  <div class="b" style="flex:1;background:#fff;display:flex;align-items:center"><div>A trusted server already exists, so blockchain only adds consensus and crypto overhead <span class="ref">[11]</span></div></div>
  <div class="w" style="flex:1.3"><div class="t" style="font-size:14px">Raw IoT data sent to one centre <span class="ref">[12]</span></div>
    <div style="display:flex;gap:8px"><div class="b c" style="flex:1;padding:5px;font-size:13.5px;font-weight:700">Bandwidth</div><div class="b c" style="flex:1;padding:5px;font-size:13.5px;font-weight:700">Latency</div><div class="b c" style="flex:1;padding:5px;font-size:13.5px;font-weight:700">Privacy</div><div class="b c" style="flex:1;padding:5px;font-size:13.5px;font-weight:700">SPoF</div></div></div>
</div>
"""

# ---------- T6 research gap ----------
Y, N = '<span class="y">✓</span>', '<span class="m">–</span>'
GAP = [("McMahan et al. [1]", N, Y, N, N, N, "Images, text"),
       ("Warnat-Herresthal et al. [4]", N, N, Y, "Permissioned", N, "Medical"),
       ("Dong et al., FLock [13]", N, Y, N, "Smart contract", N, "–"),
       ("Preuveneers et al. [14]", N, Y, N, "MultiChain", N, "CICIDS2017"),
       ("Beis-Penedo et al. [15]", N, Y, N, "Ethereum", N, "IoT, non-IDS"),
       ("Vu-Minh et al. [18]", Y, Y, Y, "Ethereum", N, "CICIoT2023, CICIoMT2024")]
rows = "".join(f'<tr><td class="l">{w.replace("[", "<span class=ref>[").replace("]", "]</span>")}</td>' + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for w, *r in GAP)
T6 = f"""
<h1>Theoretical Background</h1><h2>Related Work and the Gap</h2>
<table class="g" style="font-size:15px">
<tr><th style="text-align:left">Work</th><th>CL</th><th>FL</th><th>SL</th><th>Blockchain</th><th>DP</th><th>Data</th></tr>
{rows}
<tr class="hi"><td class="l">This project</td><td>{Y}</td><td>{Y}</td><td>{Y}</td><td>Hyperledger Fabric</td><td>{Y}</td><td>CICIoT2023, Edge-IIoTset, CICIoMT2024</td></tr>
</table>
<div class="row" style="margin-top:16px">
  <div class="b" style="flex:1"><div class="t">Closest work <span class="ref">[18]</span></div>SL on Ethereum with a DNN: accuracy close to CL and FL, lower training time and resource use than FL. No DP.</div>
  <div class="b" style="flex:1;background:#e6e9fc"><div class="t">Gap</div>No work found that runs CL, FL and SL on Hyperledger Fabric with DP and measures the trade-off between privacy, accuracy and training time.</div>
</div>
"""

# ---------- T7 DP definition ----------
def two_gauss(sd, title, note, col2, scale=1):
    def path(mu):
        pts = [f"{10 + k * 2.2:.1f},{120 - 95 * math.exp(-(((k / 100) - mu) ** 2) / (2 * sd * sd)):.1f}" for k in range(101)]
        return " ".join(pts)
    b = [T(120, 14, title, 13, weight=700), f'<line x1="10" y1="120" x2="232" y2="120" stroke="#111" stroke-width="1.5"/>',
         f'<polyline points="{path(0.42)}" fill="none" stroke="{BLUE}" stroke-width="3"/>',
         f'<polyline points="{path(0.58)}" fill="none" stroke="{col2}" stroke-width="3" stroke-dasharray="7 4"/>',
         T(120, 138, note, 11.5)]
    return svg(242, 144, "".join(b), scale=scale)


def table_rows(n, hl=None, x=0):
    out = []
    for i in range(n):
        fill = "#ffd9d9" if i == hl else "#fff"
        out.append(f'<rect x="{x}" y="{8 + i * 15}" width="60" height="15" fill="{fill}" stroke="#111" stroke-width="1.2"/>')
    return "".join(out)


neighbours = svg(250, 150, "".join([
    T(30, 4 + 0, "", 1), table_rows(6, 3, 0), T(30, 112, "D", 15, weight=700),
    f'<g transform="translate(110,0)">{table_rows(5)}</g>', T(140, 112, "D′", 15, weight=700),
    T(30, 134, "1 row differs", 11.5, fill=RED), arrow(176, 50, 240, 50, 2), T(208, 42, "𝓜", 16, weight=700)]), scale=1.12)

clip_svg = svg(190, 150, "".join([
    f'<circle cx="80" cy="80" r="52" fill="#eef0fd" stroke="{BLUE}" stroke-width="2" stroke-dasharray="5 3"/>',
    T(80, 145, "radius C", 12, fill=BLUE, weight=700),
    arrow(80, 80, 104, 52, 2.5), arrow(80, 80, 50, 62, 2.5),
    f'<line x1="80" y1="80" x2="170" y2="120" stroke="#bbb" stroke-width="2" stroke-dasharray="4 3"/>',
    arrow(80, 80, 127, 101, 2.5, RED), T(150, 98, "clipped", 11, fill=RED)]))

T7 = f"""
<h1>Theoretical Background</h1><h2>Differential Privacy (DP)</h2>
<div class="row" style="margin-bottom:12px">
  <div class="w" style="flex:0 0 285px">{neighbours}</div>
  <div class="w" style="flex:1;display:flex;gap:4px;justify-content:center">
    {two_gauss(0.16, "small ε: strong privacy", "outputs of D and D′ overlap", ORANGE, 1.15)}
    {two_gauss(0.05, "large ε: weak privacy", "observer can tell them apart", ORANGE, 1.15)}
  </div>
  <div class="b" style="flex:0 0 330px;background:#fff">
    <div class="t">What DP promises <span class="ref">[20], [21]</span></div>
    <div style="font-size:15px;margin:4px 0 8px">Add or remove <b>one row</b> → the result <b>barely changes</b>, so nobody can tell if that row was used.</div>
    <table class="g" style="font-size:13.5px"><tr><td><b>ε</b></td><td class="l">how much one row may change the result<br><b>small ε = more private</b></td></tr>
    <tr><td><b>δ</b></td><td class="l">tiny chance the promise does not hold</td></tr></table>
  </div>
</div>
<div class="row">
  <div class="p" style="flex:0 0 130px;display:flex;align-items:center;justify-content:center;text-align:center">How DP is added<br>to an update</div>
  <div class="w c" style="flex:0 0 200px;display:flex;align-items:center">{clip_svg}</div>
  <div style="flex:1;display:flex;align-items:stretch;gap:8px">
    <div class="b c" style="flex:1.3;background:#fff;display:flex;flex-direction:column;justify-content:center"><div class="t">① Clip</div><div style="font-size:15px">Cap the size of every update at C</div><div class="lbl">one row can no longer change it too much</div></div><span style="font-size:30px;font-weight:700;align-self:center">→</span>
    <div class="b c" style="flex:1.3;background:#fff;display:flex;flex-direction:column;justify-content:center"><div class="t">② Add random noise</div><div style="font-size:15px">Noise level set by C and ε</div><div class="lbl">more noise = more privacy, less accuracy <span class="ref">[21]</span></div></div><span style="font-size:30px;font-weight:700;align-self:center">→</span>
    <div class="p c" style="flex:0 0 100px;display:flex;align-items:center;justify-content:center">Noisy update</div>
  </div>
</div>
<div class="cap">Clipping is needed because no one knows in advance how much one row changes an update <span class="ref">[22]</span>. Curves are an illustration.</div>
"""

# ---------- T8 DP in FL / SL + accounting ----------
Z, DELTA, ROUNDS = 5.0, 1e-5, 100
eps_round = math.sqrt(2 * math.log(1.25 / DELTA)) / Z


def eps_rdp(t):
    return min(t * a / (2 * Z * Z) + math.log(1 / DELTA) / (a - 1) for a in [1 + k / 20 for k in range(1, 4000)])


assert abs(eps_round - 0.969) < 0.01 and 11 < eps_rdp(100) < 12.5, (eps_round, eps_rdp(100))


def eps_chart(w=560, h=230):
    l, r, t, b = 50, 20, 10, 36
    ymax = 100
    X = lambda k: l + (w - l - r) * k / ROUNDS
    Yv = lambda v: h - b - (h - t - b) * v / ymax
    naive = " ".join(f"{X(k):.1f},{Yv(k * eps_round):.1f}" for k in range(1, ROUNDS + 1))
    rdp = " ".join(f"{X(k):.1f},{Yv(eps_rdp(k)):.1f}" for k in range(1, ROUNDS + 1))
    g = [f'<line x1="{l}" y1="{h - b}" x2="{w - r}" y2="{h - b}" stroke="#111" stroke-width="1.5"/>',
         f'<line x1="{l}" y1="{t}" x2="{l}" y2="{h - b}" stroke="#111" stroke-width="1.5"/>']
    for v in (0, 25, 50, 75, 100):
        g.append(T(l - 6, Yv(v) + 4, v, 11, "end"))
        g.append(f'<line x1="{l}" y1="{Yv(v)}" x2="{w - r}" y2="{Yv(v)}" stroke="#e5e5e5"/>')
    for k in (0, 25, 50, 75, 100):
        g.append(T(X(k), h - b + 16, k, 11))
    g += [T((l + w - r) / 2, h - 4, "training rounds", 12), T(14, (t + h - b) / 2, "total privacy loss ε", 12, extra=f'transform="rotate(-90 14 {(t + h - b) / 2})"'),
          f'<polyline points="{naive}" fill="none" stroke="{RED}" stroke-width="3"/>',
          f'<polyline points="{rdp}" fill="none" stroke="{BLUE}" stroke-width="3.5"/>',
          T(X(55), Yv(55 * eps_round) - 14, f"simple sum: {ROUNDS * eps_round:.1f} at round {ROUNDS}", 12, "end", 700, RED),
          T(X(100) - 4, Yv(eps_rdp(ROUNDS)) - 8, f"tight count (RDP): {eps_rdp(ROUNDS):.1f}", 12, "end", 700, BLUE)]
    return svg(w, h, "".join(g))


def inject():
    boxes = [("Data", 20), ("Training", 190), ("Update", 360), ("Share", 530)]
    g = []
    for name, x in boxes:
        g.append(f'<rect x="{x}" y="40" width="120" height="40" fill="{GRAY}" stroke="#111" stroke-width="2"/>')
        g.append(T(x + 60, 65, name, 15, weight=700))
    for x in (140, 310, 480):
        g.append(arrow(x + 2, 60, x + 48, 60))
    for (lab, subs, x) in [("① Input perturbation", ["noise on raw data"], 80), ("② DP-SGD", ["noise on every", "gradient step [22]"], 250),
                           ("③ DP-FedAvg", ["noise on the update", "before sharing [24]"], 420)]:
        g.append(f'<circle cx="{x}" cy="40" r="9" fill="{BLUE}" stroke="#111" stroke-width="1.5"/>')
        g.append(T(x, 108, lab, 13, weight=700))
        for k, sub in enumerate(subs):
            g.append(T(x, 125 + 15 * k, sub, 11.5))
    g.append(T(80, 142, "big accuracy loss", 11.5, fill=RED, weight=700))
    return svg(660, 150, "".join(g), scale=1.05)


T8 = f"""
<h1>Theoretical Background</h1><h2>Adding DP to FL and SL</h2>
<div class="row" style="margin-bottom:12px">
  <div class="w" style="flex:1">{inject()}</div>
  <div style="flex:0 0 420px">
    <table class="g"><tr><th></th><th>Who adds the noise (DP-FedAvg)</th></tr>
    <tr><td><b>FL</b></td><td class="l">Central server <span class="ref">[24]</span></td></tr>
    <tr><td><b>SL</b></td><td class="l">Each node, on its own update, before sending to peers</td></tr></table>
  </div>
</div>
<div class="row">
  <div class="w" style="flex:0 0 580px">
    <div class="t">Privacy loss adds up every round</div>
    {eps_chart()}
    <div class="cap">Computed example: same noise every round, 100 rounds. The simple sum overstates the loss about {ROUNDS * eps_round / eps_rdp(ROUNDS):.0f}×.</div>
  </div>
  <div style="flex:1;display:flex;flex-direction:column;gap:12px">
    <div class="b"><div class="t">Moments Accountant <span class="ref">[22]</span></div>Adds up the privacy loss more tightly than a simple sum.</div>
    <div class="b"><div class="t">Rényi DP (RDP) <span class="ref">[23]</span></div>Another tight way to add it up; it gives the blue line.</div>
    <div class="b" style="background:#e6e9fc"><div class="t">When comparing papers</div>Check how ε was added up, and whether it is per round or for the whole training.</div>
  </div>
</div>
"""

# ---------- T9 attacks ----------
def mia_icon():
    return svg(300, 96, scale=1.2, body="".join([
        f'<rect x="6" y="34" width="70" height="26" fill="#fff" stroke="#111" stroke-width="2"/>', T(41, 52, "1 row", 12, weight=700),
        arrow(80, 47, 116, 47), f'<rect x="120" y="22" width="70" height="50" rx="8" fill="{BOX}" stroke="#111" stroke-width="2"/>',
        T(155, 52, "model", 13, weight=700), arrow(194, 47, 230, 47),
        f'<rect x="234" y="16" width="58" height="26" fill="#d8f0de" stroke="#111" stroke-width="2"/>', T(263, 34, "IN", 13, weight=800, fill=GREEN),
        f'<rect x="234" y="52" width="58" height="26" fill="#f8d9d6" stroke="#111" stroke-width="2"/>', T(263, 70, "OUT", 13, weight=800, fill=RED)]))


def rec_icon():
    pix = "".join(f'<rect x="{230 + (i % 4) * 14}" y="{22 + (i // 4) * 14}" width="14" height="14" fill="{["#555", "#999", "#ccc", "#777"][(i * 7) % 4]}"/>' for i in range(16))
    return svg(300, 96, scale=1.2, body="".join([
        f'<rect x="6" y="22" width="80" height="50" fill="#fff" stroke="#111" stroke-width="2"/>', T(46, 44, "gradient /", 12, weight=700), T(46, 60, "output", 12, weight=700),
        arrow(90, 47, 136, 47), f'<rect x="140" y="22" width="76" height="50" rx="8" fill="{GRAY}" stroke="#111" stroke-width="2"/>',
        T(178, 44, "optimise", 12, weight=700), T(178, 60, "dummy x", 12, weight=700), arrow(218, 47, 228, 47), pix,
        T(258, 92, "rebuilt data", 11)]))


def prop_icon():
    return svg(300, 96, scale=1.2, body="".join([
        f'<circle cx="40" cy="47" r="24" fill="{GRAY}" stroke="#111" stroke-width="2"/>', T(40, 52, "Org A", 12, weight=700),
        arrow(68, 47, 118, 47), T(93, 38, "params", 11),
        f'<circle cx="146" cy="47" r="24" fill="{RED}" stroke="#111" stroke-width="2"/>', T(146, 52, "peer", 12, weight=700, fill="#fff"),
        arrow(174, 47, 206, 47),
        f'<rect x="210" y="22" width="84" height="50" fill="#fff" stroke="#111" stroke-width="2"/>', T(252, 43, "“A has seen", 11), T(252, 59, "Mirai attacks”", 11)]))


def acard(title, refs, icon, lines):
    li = "".join(f'<div style="margin:3px 0">• {x}</div>' for x in lines)
    return f'<div class="b" style="flex:1;background:#fff"><div class="t">{title} <span class="ref">{refs}</span></div><div class="c">{icon}</div><div style="font-size:14px;line-height:1.35">{li}</div></div>'


T9 = f"""
<h1>Theoretical Background</h1><h2>Attacks That Extract Training Data</h2>
<div class="row" style="margin-bottom:12px">
  {acard("Membership inference (MIA)", "[25]–[27]", mia_icon(), ["Shadow models <span class='ref'>[25]</span>", "Loss below a threshold → member <span class='ref'>[26]</span>", "LiRA: compare with many reference models <span class='ref'>[27]</span>"])}
  {acard("Reconstruction", "[3], [28]", rec_icon(), ["Model inversion from outputs <span class='ref'>[28]</span>", "Gradient inversion <span class='ref'>[3]</span>: works for a few rows, hard when an update averages thousands"])}
  {acard("Property inference", "[29]", prop_icon(), ["Peers learn properties of other peers' data", "In IDS: which attack types an organisation has seen"])}
</div>
<table class="g" style="margin-bottom:12px">
<tr><th style="width:24%"></th><th>MIA</th><th>Reconstruction</th><th>Property inference</th></tr>
<tr><td class="l"><b>Attacker needs</b></td><td>Model output or loss of one row <span class="ref">[25]</span></td><td>Gradient or update of one node <span class="ref">[3]</span></td><td>Updates of other peers over rounds <span class="ref">[29]</span></td></tr>
<tr><td class="l"><b>Attacker learns</b></td><td>Was this row used in training?</td><td>The training rows</td><td>A property of a node's data</td></tr>
</table>
<table class="g">
<tr><th style="width:24%">Attacker position</th><th>FL</th><th>SL</th></tr>
<tr><td class="l"><b>Sees parameters every round</b> <span class="ref">[19]</span></td><td>Server, or any participant</td><td>Leader of the round, and every peer</td></tr>
<tr><td class="l"><b>Per-class counts on the ledger</b></td><td class="m">–</td><td>Leaked without any attack; DP on updates does not cover it</td></tr>
</table>
"""

# ---------- T10 leakage measurement ----------
def cm(rows_lab, cols_lab, cells, colors, w=336):
    g = [T(w / 2 + 40, 14, "Predicted", 13, weight=700),
         T(14, 120, "Actual", 13, weight=700, extra='transform="rotate(-90 14 120)"')]
    cw, ch, x0, y0 = 108, 62, 116, 46
    for j, c in enumerate(cols_lab):
        g.append(T(x0 + cw * j + cw / 2, 38, c, 12.5, weight=700))
    for i, r in enumerate(rows_lab):
        g.append(T(x0 - 6, y0 + ch * i + ch / 2 + 4, r, 12.5, "end", 700))
        for j in range(2):
            g.append(f'<rect x="{x0 + cw * j}" y="{y0 + ch * i}" width="{cw}" height="{ch}" fill="{colors[i][j]}" stroke="#111" stroke-width="2"/>')
            g.append(T(x0 + cw * j + cw / 2, y0 + ch * i + ch / 2 + 6, cells[i][j], 17, weight=800))
    return svg(w, y0 + 2 * ch + 6, "".join(g))


G1, R1 = "#d8f0de", "#f8d9d6"
T10 = f"""
<h1>Theoretical Background</h1><h2>Measuring Leakage from MIA</h2>
<div class="row">
  <div class="w" style="flex:0 0 340px">
    <div class="t">Equal-size member / non-member sets</div>
    {cm(["Member", "Non-member"], ["Member", "Non-member"], [["TP", "FN"], ["FP", "TN"]], [[G1, R1], [R1, G1]])}
    <table class="g" style="font-size:13.5px;margin-top:6px">
      <tr><td><b>TPR</b></td><td class="l">real members the attacker caught</td></tr>
      <tr><td><b>FPR</b></td><td class="l">non-members wrongly called members</td></tr>
      <tr><td><b>Accuracy</b></td><td class="l">all guesses that were right</td></tr></table>
    <div class="b" style="margin-top:8px;font-size:13.5px;line-height:1.45"><b>Example</b> (illustration): 1,000 members + 1,000 non-members<br>
      TP 600 · FN 400 · FP 400 · TN 600<br><b>TPR 60% · FPR 40% · Accuracy 60%</b></div>
  </div>
  <div style="flex:1;display:flex;flex-direction:column;gap:10px">
    <div class="w">{img("image6.png", "width:100%;display:block")}
      <div class="cap">ROC of the LOSS-threshold attack, (a) linear, (b) log scale. Source: Carlini et al. [27]</div></div>
    <div class="row">
      <div class="b" style="flex:1"><div class="t">AUC: one number for the whole curve</div>0.5 = coin flip · closer to 1 = more leakage</div>
      <div class="b" style="flex:1.3;background:#fff;display:flex;gap:10px;align-items:center">
        {hbars([("random", 0.1, GRAY), ("attack", 1.0, RED)], 240, 62, 1.2, lambda v: f"{v:g}%", bar_h=20, gap=8)}
        <div style="font-size:13px;line-height:1.3"><b>Look at the low false-alarm end</b><br>At 0.1% false alarms the attacker still catches 1% of members: 10× a coin flip, even when AUC ≈ 0.5 <span class="ref">[27]</span></div>
      </div>
    </div>
  </div>
</div>
"""

# ---------- T11 detection metrics ----------
EX = {"DDoS": (9000, 9000, 0), "Benign": (900, 900, 100), "Brute Force": (100, 0, 0)}  # class: (support, TP, FP)


def f1(sup, tp, fp):
    p = tp / (tp + fp) if tp + fp else 0
    r = tp / sup
    return 2 * p * r / (p + r) if p + r else 0


ex_f1 = {k: f1(*v) for k, v in EX.items()}
ex_acc = sum(v[1] for v in EX.values()) / sum(v[0] for v in EX.values())
ex_macro = sum(ex_f1.values()) / len(ex_f1)
assert abs(ex_acc - 0.99) < 1e-9 and abs(ex_macro - 0.649) < 0.001, (ex_acc, ex_macro)

# Rows per class in the release CSVs, counted in architecture/swarm-ids/results/REPORT.md (section 1.5)
EDGE_ROWS = [("Normal", 11_209_913), ("DDoS_UDP", 3_201_626), ("Password", 1_053_385), ("SQL_injection", 51_203), ("MITM", 1_229), ("OS_Fingerprinting", 1_001)]
IOMT_ROWS = [("TCP_IP-DDoS-UDP", 1_998_026), ("Benign", 230_339), ("ARP_Spoofing", 17_791), ("Recon-VulScan", 3_207), ("Recon-Ping_Sweep", 926)]
ratio_edge, ratio_iomt = EDGE_ROWS[0][1] / EDGE_ROWS[-1][1], IOMT_ROWS[0][1] / IOMT_ROWS[-1][1]
assert (round(ratio_edge), round(ratio_iomt)) == (11199, 2158), (ratio_edge, ratio_iomt)


def logbars(items, w, label_w, lo=2, hi=7.2, bar_h=15, gap=4):
    plot = w - label_w - 80
    out = []
    for i, (lab, v) in enumerate(items):
        y = 3 + i * (bar_h + gap)
        bw = plot * (math.log10(v) - lo) / (hi - lo)
        out.append(T(label_w - 8, y + bar_h / 2 + 4, lab, 12, "end"))
        out.append(f'<rect x="{label_w}" y="{y}" width="{bw:.1f}" height="{bar_h}" fill="{RED if v < 2000 else BOX}" stroke="#111" stroke-width="1.2"/>')
        out.append(T(label_w + bw + 6, y + bar_h / 2 + 4, f"{v:,}", 12, "start", 700))
    return svg(w, 6 + len(items) * (bar_h + gap), "".join(out))


T11 = f"""
<h1>Theoretical Background</h1><h2>Detection Metrics for Imbalanced Traffic</h2>
<div class="row">
  <div class="w" style="flex:0 0 340px">
    <div class="t">One class at a time</div>
    {cm(["This class", "Other"], ["This class", "Other"], [["TP", "FN"], ["FP", "TN"]], [[G1, R1], [R1, G1]])}
  </div>
  <div style="flex:0 0 330px">
    <table class="g" style="font-size:14px">
      <tr><th>Metric</th><th>The question it answers</th></tr>
      <tr><td class="l"><b>Accuracy</b></td><td class="l">How many rows were right overall?</td></tr>
      <tr><td class="l"><b>Precision</b></td><td class="l">When it raises an alarm, is it real?</td></tr>
      <tr><td class="l"><b>Recall</b></td><td class="l">Of all attacks, how many were caught?</td></tr>
      <tr><td class="l"><b>F1</b></td><td class="l">One score that balances the two above</td></tr>
      <tr><td class="l"><b>Macro F1</b></td><td class="l">Average F1 over classes: a rare class counts as much as a big one</td></tr>
    </table>
  </div>
  <div class="w" style="flex:1">
    <div class="t">Worked example</div>
    <div class="lbl" style="margin-bottom:4px">10,000 test rows. The model labels every Brute Force row as Benign.</div>
    <div style="display:flex;height:26px;border:2px solid #111;margin-bottom:2px;font-size:12px;font-weight:700;color:#fff;line-height:22px">
      <div style="flex:90;background:#7b8cf0;padding-left:6px">DDoS 9,000</div><div style="flex:9;background:#94a8dc;color:#111;text-align:center">900</div><div style="flex:1;background:#b3261e"></div></div>
    <div class="lbl" style="margin-bottom:8px">DDoS 90% · Benign 9% · <b style="color:#b3261e">Brute Force 1%</b></div>
    {hbars([("Accuracy", ex_acc * 100, BOX), ("Macro F1", ex_macro * 100, RED)], 400, 90, 110, lambda v: f"{v:.1f}", unit="%", bar_h=20, gap=7)}
    <div class="t" style="margin-top:6px;font-size:14px">F1 per class</div>
    {hbars([(k, v * 100, BLUE if v > 0 else RED) for k, v in ex_f1.items()], 400, 90, 110, lambda v: f"{v:.1f}", unit="%", bar_h=15, gap=5)}
    <div class="cap">Accuracy hides the missed class; Macro F1 drops.</div>
  </div>
</div>
<div class="w" style="margin-top:10px;padding-top:8px;padding-bottom:6px">
  <div class="t" style="margin-bottom:2px">Real imbalance: rows per class in the release CSVs (log scale, some classes)</div>
  <div style="display:flex;gap:14px;align-items:center">
    <div style="flex:1"><div class="lbl"><b>Edge-IIoTset</b> <span class="ref">[7]</span></div>{logbars(EDGE_ROWS, 460, 130)}</div>
    <div class="c" style="flex:0 0 105px"><div style="font-size:30px;font-weight:800;color:{RED}">{ratio_edge:,.0f}×</div><div class="lbl">largest / smallest</div></div>
    <div style="flex:1"><div class="lbl"><b>CICIoMT2024</b> <span class="ref">[8]</span></div>{logbars(IOMT_ROWS, 460, 130)}</div>
    <div class="c" style="flex:0 0 105px"><div style="font-size:30px;font-weight:800;color:{RED}">{ratio_iomt:,.0f}×</div><div class="lbl">largest / smallest</div></div>
  </div>
</div>
"""

# ---------- T12 model ----------
def mlp_svg():
    layers = [(40, 5, "Input", "46 features"), (150, 6, "Hidden", "ReLU"), (260, 5, "Hidden", "ReLU"), (370, 4, "Output", "Softmax")]
    g, pos = [], []
    for x, n, _, _ in layers:
        pos.append([(x, 30 + 150 * (i + 0.5) / n) for i in range(n)])
    for a, b in zip(pos, pos[1:]):
        for (x1, y1) in a:
            for (x2, y2) in b:
                g.append(f'<line x1="{x1}" y1="{y1:.1f}" x2="{x2}" y2="{y2:.1f}" stroke="#bbb" stroke-width="1"/>')
    for (x, n, name, sub), ps in zip(layers, pos):
        for (cx, cy) in ps:
            g.append(f'<circle cx="{cx}" cy="{cy:.1f}" r="10" fill="{BOX if name == "Hidden" else (BLUE if name == "Output" else GRAY)}" stroke="#111" stroke-width="1.5"/>')
        g.append(T(x, 200, name, 12.5, weight=700))
        g.append(T(x, 216, sub, 11.5))
    g.append(T(410, 70, "P(class)", 11, "start"))
    g.append(T(410, 86, "sums to 1", 11, "start"))
    return svg(470, 222, "".join(g))


def params(sizes):
    return sum(a * b + b for a, b in zip(sizes, sizes[1:]))


EXM = [("Linear (46→34)", params([46, 34]), GRAY), ("MLP 128-64", params([46, 128, 64, 34]), BOX), ("MLP 512-256", params([46, 512, 256, 34]), PURPLE)]
assert [p for _, p, _ in EXM] == [1598, 16482, 164130]

T12 = f"""
<h1>Theoretical Background</h1><h2>Model for Intrusion Detection</h2>
<div class="row" style="margin-bottom:12px">
  <div class="w" style="flex:0 0 480px">
    <div class="t">Multilayer Perceptron (MLP) <span class="ref">[30]</span></div>
    {mlp_svg()}
  </div>
  <div class="w" style="flex:1">
    <div class="t">Size of one update (float32), CICIoT2023 shape</div>
    {hbars([(n, p * 4 / 1024, c) for n, p, c in EXM], 580, 150, 800, lambda v: f"{v:,.1f}", unit=" KB")}
    <div class="lbl">{" · ".join(f"{n}: {p:,} params" for n, p, _ in EXM)}</div>
    <div class="cap">Computed examples, not a chosen model. More parameters → more bytes per round [1] and more weights hit by DP noise [35].</div>
  </div>
</div>
<table class="g" style="font-size:14px">
<tr><th style="text-align:left">Model family</th><th>Weights can be averaged (FedAvg, DP)</th><th style="text-align:left">Fit for tabular traffic data</th></tr>
<tr><td class="l"><b>Tree-based</b> (Random Forest, XGBoost)</td><td><span class="x">✗</span> needs its own protocol <span class="ref">[32]</span></td><td class="l">Often the best on medium tabular data <span class="ref">[31]</span></td></tr>
<tr><td class="l"><b>Linear</b></td><td><span class="y">✓</span></td><td class="l">Fewest parameters; beat DNNs under DP on images <span class="ref">[35]</span></td></tr>
<tr><td class="l"><b>MLP / DNN</b></td><td><span class="y">✓</span></td><td class="l">No assumption on column order; DNN used in CL and FL on Edge-IIoTset <span class="ref">[7]</span></td></tr>
<tr><td class="l"><b>CNN, LSTM / BiLSTM</b></td><td><span class="y">✓</span></td><td class="l">Built for spatial / sequence structure, which tables lack <span class="ref">[33]</span>; used with blockchain FL <span class="ref">[34]</span></td></tr>
</table>
"""

SLIDES = {
    "theory_01_architectures.html": T1, "theory_02_datasets.html": T2, "theory_03_noniid.html": T3,
    "theory_04_blockchain_protect.html": T4, "theory_05_blockchain_cost.html": T5, "theory_06_gap.html": T6,
    "theory_07_dp.html": T7, "theory_08_dp_fl_sl.html": T8, "theory_09_attacks.html": T9,
    "theory_10_leakage.html": T10, "theory_11_metrics.html": T11, "theory_12_model.html": T12,
}


def footer(body):
    text = re.sub(r"<[^>]+>", " ", body)
    used = set()
    for grp in re.findall(r"\[(\d+(?:\s*[,–-]\s*\d+)*)\]", text):
        for part in re.split(r"\s*,\s*", grp):
            ab = re.split(r"\s*[–-]\s*", part)
            used.update(range(int(ab[0]), int(ab[-1]) + 1))
    used = sorted(used)
    cls = "fr one" if len(used) <= 3 else "fr"
    return f'<div class="{cls}">' + "".join(f"<div>[{n}] {REFS[n]}</div>" for n in used) + "</div>"


for i, (name, body) in enumerate(SLIDES.items(), 1):
    (OUT / name).write_text(f'<!DOCTYPE html><html><head><meta charset="utf-8"><style>{CSS}</style></head>'
                            f'<body><div class="s">{body}{footer(body)}<div class="n">T{i}</div></div></body></html>', encoding="utf-8")
print("ok", len(SLIDES))
