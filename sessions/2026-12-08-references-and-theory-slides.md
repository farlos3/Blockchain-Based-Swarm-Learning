# Session 2026-12-08: reference check and Theory slides v2

## 1. Reference check (V13 docx)
- Checked refs [1]-[35] of `แบบเสนอหัวข้อโครงงาน+491-V13.docx` against the KMUTT template at the end of the docx.
- Journal: `Surname, I.I., A.B. and C.D., Year, "Title", Journal, Vol., No., pp.`
- Conference: name, date, city, country, pp.
- Online: `[Online], Available: URL [Year, Month Day]`. The date in brackets is the access date (in the template's electronic-source examples).
- Open items for the author:
  - [18] ACOMPA date, city and pages; pages for [3] and [31]
  - real access dates for arXiv refs [5], [13], [15], [16], [17]
  - "et al." form for [2] and [4]; order of [23]/[24]
  - [11] is cited for the confusion matrix but is Wüst & Gervais; suggested Sokolova & Lapalme (2009)

## 2. Citation numbers in V13 chapter 8 that look wrong
- P94 [15], [19] -> [4], [18]
- P114 [3] (about C) -> [22]
- P115 [2], [5] -> [21], [23]
- P141 Carlini ROC caption [10] -> [27]
- P147 confusion matrix [11] -> not this source

## 3. Theory slides v2 (`slides_theory_v2/`)
12 slides, 1280x720 HTML + PNG, English, built by `build_slides.py`:

    python slides_theory_v2/build_slides.py slides_theory_v2 <dir with image2.png, image6.png from the docx media>
    msedge --headless --force-device-scale-factor=2 --window-size=1280,720 --screenshot=<png> file:///<html>

| Slide | Topic | Main visual |
|---|---|---|
| T1 | CL / FL / SL | topology diagrams + comparison table |
| T2 | Datasets | stat cards + attack-group matrix |
| T3 | IID vs Non-IID | 4 distribution panels (IID / 3 non-IID types), Zhao [5] accuracy drop, client drift |
| T4 | What blockchain protects | FLock figure [13], adds/missing table, P2P backdoor ~5% [17] |
| T5 | What blockchain costs | Beis-Penedo [15] epoch time, Preuveneers [14] +13 s/+41 s, latency timeline |
| T6 | Related work and gap | comparison table |
| T7 | DP | D vs D', small/large epsilon curves, plain-language promise, clip -> noise |
| T8 | DP in FL/SL | 3 noise points, simple sum 96.9 vs RDP 11.6 over 100 rounds |
| T9 | Attacks | MIA / reconstruction / property inference + needs/learns table |
| T10 | MIA leakage | confusion matrix, Carlini ROC [27], AUC, low-FPR point |
| T11 | Metrics | plain-language metric table, Accuracy 99% vs Macro F1 64.9%, real class imbalance |
| T12 | Model | MLP diagram, update size, model-family table |

Design decisions from the user:
- Pictures, tables and data over text.
- No formula-heavy math; every formula replaced by a plain sentence (T5, T7, T8, T10, T11).
- T3 has an explicit "IID" / "Non-IID (3 types)" header.

Data provenance:
- Computed: epsilon curves (Gaussian, noise/C = 5, delta = 1e-5, no subsampling), worked examples in T10/T11, parameter counts in T12.
- Project data: rows per class from `architecture/swarm-ids/results/REPORT.md` (Edge-IIoTset 11,199x, CICIoMT2024 2,158x largest/smallest class).
- Papers: Zhao [5] Table 1 (arXiv 1806.00582), Beis-Penedo [15], Preuveneers [14], Syros [17], Carlini [27] (10x figure from V13 P143).

## 4. Other changes in this commit
- `dataset/` added to `.gitignore`; data loaders of centric, EAI, swarm-dp and swarm-ids now read the shared raw releases from `dataset/`.
- `system_block_diagram.html/.png`, proposal `แบบเสนอหัวข้อโครงงาน+491-V13.docx`.
