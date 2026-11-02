# Swarm-IDS: Edge-IIoTset และ CICIoMT2024 — bias, non-IID/imbalance, weighting แทน FedAvg, ต้นทุนของ blockchain

ต่อจาก `architecture/centric` (Bilal et al. 2026) และ `architecture/EAI` (Nguyen-Khanh et al. 2026) ซึ่งทั้งสองเป็นการทำซ้ำเปเปอร์
โฟลเดอร์นี้**ไม่ใช่การทำซ้ำเปเปอร์** แต่เป็นการทดลองต่อยอดที่ออกแบบเอง บน Hyperledger Fabric จริงของโปรเจกต์ (`poc/sl-fabric`)
โดยรัน Federated Learning (FL, มี server กลาง) และ Swarm Learning (SL, ไม่มี server, leader หมุนเวียน, ตกลงกันบน ledger)
จากการเทรนเดียวกัน แล้วเทียบกัน

ผลอยู่ที่ [`results/REPORT.md`](results/REPORT.md) (สร้างจากไฟล์ผลโดย `report.py` ทุกตัวเลขอ่านจากไฟล์)

---

## 1. โจทย์ 4 ข้อ และสิ่งที่เลือกทำ

| ข้อ | โจทย์ | ที่นี่ทำอย่างไร |
|---|---|---|
| 1 | วิธีดึง sample ที่ผ่านมา bias มาก ให้ใช้ Edge-IIoTset และ CICIoMT2024 | ใช้ release เต็มของทั้งสองชุด ตัด column ที่เป็นตัวระบุ dedup ก่อนแบ่ง สุ่มทุกไฟล์ของแต่ละคลาส แล้ววัด bias ก่อน/หลังเป็นตัวเลข (`bias.py`) |
| 2 | ปรับเรื่อง imbalance และ non-IID | partition IID / Dirichlet 0.5 / Dirichlet 0.1 × imbalance handling ระดับ node 4 แบบ (E2) |
| 3 | ต่อ blockchain กับ SL แล้ววัด latency, ระยะเวลา, resource | trace ของทุก transaction และทุกรอบ, `monitor.py` (CPU/RAM/GPU ของเครื่อง, CPU/block/tx/ledger ของ Fabric), `bench.py` (load curve), FL-only เทียบ SL-only และขยาย 3/5/10 node (E3) |
| 4 | เปลี่ยน dataset/โมเดล แล้วใช้ weighting mechanism แทน FedAvg เทียบกัน | aggregation 6 แบบ (FedAvg, Performance, KL, Trust, Coord-median, Geo-median) × โมเดล 4 แบบ × dataset 2 ชุด (E1) |

สิ่งที่ผู้ใช้เลือกไว้:

- **แยก swarm ต่อชุดข้อมูล** (ไม่รวม Edge กับ CICIoMT ใน swarm เดียว เพราะ EAI พบว่าป้ายขัดกันข้ามชุดทำให้ผล collapse)
- **จำแนกหลายคลาส**: Edge 15 คลาส, CICIoMT 19 คลาส · macro-F1 เป็นตัวชี้วัดหลัก คู่กับ accuracy, balanced accuracy,
  weighted-F1, recall ต่อคลาส และ binary (attack เป็น positive: detection rate, FPR)
- **โมเดล 4 แบบ**: MLP, 1D-CNN, BiLSTM, Transformer
- **aggregation 6 แบบ**: `fedavg`, `perf`, `kl`, `trust`, `coordmedian`, `geomedian`
- **ไม่แก้ chaincode** (ดูหัวข้อ 5) · ไม่แตะ `centric/` และ `EAI/` (อ่านไฟล์ข้อมูลที่ดาวน์โหลดไว้แล้วเท่านั้น ไม่ดาวน์โหลดซ้ำ)

---

## 2. ข้อมูล (`data.py`, `bias.py`)

### 2.1 ที่มา

| ชุด | แหล่ง | ขนาด | features ที่โมเดลเห็น |
|---|---|---|---|
| Edge-IIoTset | CSV เต็ม 24 ไฟล์ (ตามชนิดโจมตี/เซนเซอร์) ที่แตกไว้แล้วใน `architecture/centric/data/raw/edge-full/` | 20,939,622 แถว, 15 คลาส | 54 |
| CICIoMT2024 | `WiFI_and_MQTT/attacks/csv/{train,test}` 72 ไฟล์ stream ออกจาก archive ที่ EAI ดาวน์โหลดไว้ (`EAI/data/raw/ciciomt2024-archive.zip`) | 8,775,013 แถว (window feature), 19 คลาส | 41 |

### 2.2 นโยบาย (และเหตุผล: สิ่งที่ `bias.py` ตรวจพบ)

1. **ตัด column ที่ระบุ capture ไม่ใช่พฤติกรรม**: address, port, timestamp, checksum, raw sequence/ack, stream/transaction id, payload text
   (Edge ตัด 26 รายการใน `EDGE_DROPPED` รวม label ไบนารี `Attack_label`; CICIoMT ตัด `IAT`, `Number`, `Weight` ที่ผูกกับ capture
   ใน `IOMT_DROPPED`) ทุก column มีเหตุผลหนึ่งบรรทัดในโค้ด
2. **dedup เฉพาะ record ที่ซ้ำทั้งแถวดิบ** (รวมตัวระบุและ timestamp) **ก่อนแบ่ง train/test** ไม่ dedup ตาม feature vector
3. **sample ต่อคลาสจากทุกไฟล์ของคลาส** ตามสัดส่วนจริงของ release พร้อม floor 3,000 แถวต่อคลาส (คลาสที่เล็กกว่านั้นเก็บทั้งหมด)
   งบ 500,000 แถวต่อชุดสำหรับ train+val และ 100,000 แถวสำหรับ test
4. **split**: Edge ใช้ 20% ท้ายของแต่ละไฟล์เป็น test (ไฟล์เรียงตามเวลา capture จึงเป็น temporal split) ·
   CICIoMT ใช้ train/test ทางการ (คนละ capture) แล้วลบแถวใน test ที่ซ้ำกับ train
5. **z-score ด้วยค่าสถิติรวม** จาก (n, mean, var) ที่แต่ละ node ส่งมา (ไม่มี node ไหนเปิดเผยแถว; ไม่ใช้ scaler ต่อ node ซึ่ง centric พบว่าทำร้ายผล)
6. **partition** (`PARTITIONS`): `iid`, `dir0.5`, `dir0.1` (Dirichlet label skew ของ Hsu et al. 2019) บน 5 node · แต่ละ node มีแถวขั้นต่ำ 5% ของส่วนแบ่งเท่าๆ กัน ·
   แต่ละ node แบ่ง train/val 90/10 แบบ stratified ภายใน node · test เป็นของ federation แยกต่างหาก ไม่มี node ไหนเห็น

### 2.3 ข้อค้นพบของ Edge-IIoTset: ทำไมไม่ใช้ "dedup บน feature vector แล้วทิ้ง conflict"

แผนแรกคือ dedup บน behaviour vector แล้วทิ้งแถวที่ vector เดียวกันอยู่คนละคลาส วัดจริงแล้วใช้ไม่ได้ (ตัวเลขจาก `results/bias/edge.json` และ
`data/work/previous-policy/`):

- Edge 20.9M แถวมี feature vector ต่างกันเพียง **~235,000 ชุด (1.1%)** เพราะ field ที่ทำให้แต่ละ packet ต่างกันส่วนใหญ่เป็นตัวระบุที่ถูกตัดไปแล้ว
  DDoS_TCP 2,020,120 แถวมีแค่ 14 vector (ก่อนเพิ่ม indicator ของ protocol DDoS_UDP ยังชนกับ DDoS_ICMP เพราะไม่มี field บอกว่า packet เป็น protocol ไหน)
- ใช้ features เดิมกับกฎเข้ม (dedup บน vector + ทิ้ง conflict) ได้ Edge เหลือ **6 จาก 15 คลาส**; เพิ่ม indicator ที่แปลงจากตัวระบุ
  (protocol flags `proto=tcp/udp/icmp/arp/ip` และหมวด service จาก port: `EDGE_DERIVED`) แล้วกฎเดียวกันเหลือ **9 จาก 15**
- สัดส่วนแถวที่ vector ซ้ำกับต่างคลาส (**conflict share**) ของ Edge คือ ~10% ของ release และบางคลาสเกือบ 100% (Port_Scanning, Ransomware)
  นั่นคือ**เพดานของความแม่นยำระดับ packet** ซึ่งเกิดจากข้อมูล ไม่ใช่จากโมเดลหรือ aggregation
- แถว test ของ Edge ~93% มี vector ที่ pool มีอยู่แล้ว ผล test ทั้งหมดจึงวัดการจำบางส่วน

จึงเปลี่ยนเป็น: **exact-record dedup + indicator หยาบที่แปลงจากตัวระบุ + เก็บ conflict ไว้ (แยกไม่ได้จริง รายงานเป็นเพดาน) +
temporal test split + รายงาน `test_unseen` คู่กัน** — `test_unseen` คือ macro-F1 บนแถว test ที่ **ไม่มี node ไหนเคยเทรนด้วย feature vector เดียวกัน**
(`Federation.test_seen`) วัดการวางนัยทั่วไปล้วนๆ

CICIoMT2024 ต่างกัน: window feature ซ้ำกันน้อย (vector ต่างกัน 55.6%) แถว test ที่มี vector เดียวกับ pool ~26%

### 2.4 `bias.py` วัดอะไร (ตอบโจทย์ข้อ 1 ด้วยตัวเลข)

ผลที่ `results/bias/{edge,iomt}.json` และรูปข้างกัน · "ก่อน" = ทุก column ของ release รวมตัวระบุ (`data/processed/*-candidates.parquet`), "หลัง" = features ที่ใช้จริง

1. **leakage**: decision tree ลึก 3 ชั้นที่ใช้ column เดียว macro-F1 เท่าไร (column ไหนแยกคลาสได้เกือบหมดคนเดียวคือธงแดง)
2. **capture fingerprint**: ภายในคลาสเดียวกัน feature ทายได้ไหมว่าแถวมาจากไฟล์ไหน (random forest, lift เหนือการเดาไฟล์ใหญ่สุด)
3. **duplicates**: record ซ้ำใน release, train↔test ต้องไม่ซ้ำ (0), Edge ต้องมีแถว train มาก่อนแถว test ในทุกไฟล์
4. **vectors**: ต่อคลาส จำนวนแถว/vector ที่ต่างกัน/สัดส่วน conflict, สิ่งที่กฎเข้มจะเหลือ, สัดส่วนแถว test ที่ vector เคยอยู่ใน pool
5. **representativeness**: สัดส่วนคลาสของ sample เทียบ release, KS statistic ต่อ feature ต่อคลาส เทียบ sample กับตัวอย่างอ้างอิงที่สุ่มสม่ำเสมอทุกไฟล์
   และเทียบกับ sample จากไฟล์เดียว (สิ่งที่การดึงแบบเดิมทำ)
6. **partitions**: histogram คลาสต่อ node และ Hellinger distance ต่อสัดส่วนรวม ของทุก partition

---

## 3. โมเดลและการเทรน (`models.py`, `federation.py`)

| โมเดล | โครงสร้าง | parameters (Edge / CICIoMT) | lr |
|---|---|---|---|
| `mlp` | F → 128 → 64 → classes | 16,271 / 14,867 | 1e-3 |
| `cnn` | 1D-CNN แบบ BFLIDS: Conv1D 2 ชั้น, max pooling ปรับความยาว, dropout, FC 3 ชั้น | 81,231 / 81,491 | 1e-3 |
| `bilstm` | BiLSTM + attention + residual ตาม BFLIDS Eq. 9–14 (แถว = sequence ของ F ก้าว) | 62,991 / 64,019 | 1e-3 |
| `transformer` | encoder แบบ centric: แถวถูกตัดเป็น 4 ส่วนเป็น pseudo-position, 2 block, 4 head, hidden 64 | 68,879 / 68,947 | 5e-4 |

BFLIDS ให้โมเดลเป็นรูปไม่ระบุขนาดชั้น ขนาดข้างบนเป็นค่าที่เลือกเอง (ใต้ ~100k parameters เพื่อให้ grid รันจบ)

- Hyper (`Hyper`): 30 รอบ, local epoch 1, batch 256, Adam (weight decay 1e-4), ทุก node เข้าทุกรอบ, seed 42
- **imbalance handling ระดับ node** (`IMBALANCE`): `none` (cross-entropy) · `oversample` (สุ่ม batch class-balanced ภายใน node) ·
  `weighted` (CE ถ่วงด้วย 1/n_c ของ node เอง) · `focal` (γ = 2) ทำทุกอย่างด้วยข้อมูลของ node เอง ไม่เห็นข้อมูล node อื่น
- **เทรนครั้งเดียวต่อรอบ ส่งให้ FL และ SL รวมแยกกัน** ทุกรอบ assert ว่าโมเดลรวมของทั้งสองเหมือนกัน**ทุกบิต** และ weighting `info` เหมือนกัน
  (ถ้าไม่เหมือน run หยุดทันที) ความต่างของผลระหว่าง aggregation จึงมาจากสูตรรวมเท่านั้น ไม่ใช่จากสถาปัตยกรรม FL/SL
- ทำให้ deterministic บน GPU: `torch.use_deterministic_algorithms(True)`, adaptive max pooling เขียนเอง (backward ของ torch ไม่ deterministic),
  1 training step เป็น CUDA graph (`CudaStep`) เร็วขึ้นหลายเท่าเพราะโมเดลเล็กมาก
- สัญญาณที่ node คำนวณหลังเทรนทุกรอบ (ไม่ว่า aggregation แบบไหน เพื่อให้ metadata หน้าตาเหมือนกันทุก run): `val_acc`, `val_f1`, `kl`
  บน validation ของ node เอง
- ตัวชี้วัด: macro-F1 เฉลี่ยเฉพาะคลาสที่มีใน split นั้น (คลาสที่ไม่มีไม่ถูกนับเป็นศูนย์) · ต่อรอบวัด macro-F1 ของโมเดลรวมบน validation ของทุก node รวมกัน
  และของ **node ที่แย่ที่สุด** (`worst_node_f1`: fairness)

---

## 4. Weighting mechanisms (`weighting.py`)

ทุกแบบเป็นฟังก์ชันบริสุทธิ์ `combine(method, start, metas, params, history) -> (merged, info)` FL server กับ SL leader เรียกตัวเดียวกันด้วยค่าเดียวกัน
(SL อ่านค่าจาก ledger, FL อ่านจากหน่วยความจำ) arithmetic ทั้งหมดเป็น float64 ลำดับ node คงที่ ไม่ใช้ BLAS จึงได้บิตเดียวกันทุกเครื่อง
`info` (น้ำหนัก, trust, consistency ฯลฯ) ถูกเขียนลง ledger ด้วย ใครก็คำนวณน้ำหนักซ้ำได้ (`audit.py`)

| `aggregation` | ที่มา | น้ำหนักของ node k | สัญญาณบน chain |
|---|---|---|---|
| `fedavg` | McMahan et al.; BFLIDS Eq. 1 | w_k ∝ n_k | `n_samples` |
| `perf` | IoT-FKGDL-SL (Tang et al., IoT-J 2024) Eq. 25 | w_k ∝ macro-F1 ของโมเดล local บน validation ของ node (`val_f1`) | `val_f1` |
| `kl` | BFLIDS (Sensors 2024, 24, 4591) Eq. 3–5 | α_k = 1 / (1 + λ · D_KL(P_k ‖ P_t)), w_k ∝ α_k | `kl` |
| `trust` | Kamran et al. (Sci. Rep. 16:26072, 2026) | T_k = α·P_k + β·C_k + γ·H_k, w_k ∝ T_k | `val_acc` (P); C, T, H อยู่ใน aggregation `info` |
| `coordmedian` | HPE Swarm Learning, EAI Table 2 | median รายพิกัด (ไม่มีน้ำหนัก) | — |
| `geomedian` | EAI Table 2 | geometric median ด้วย Weiszfeld (ไม่มีน้ำหนัก) | — |

**ทุกที่ที่เปเปอร์ไม่ให้ค่าหรือสมการอ่านไม่ได้ ใช้การตีความต่อไปนี้ (ค่าคงที่ใน `weighting.py` แก้ที่เดียว):**

- **Performance**: เปเปอร์ให้แค่ "α_s ตามปริมาณข้อมูลหรือประสิทธิภาพของโมเดล" ไม่มีสูตร → ใช้ macro-F1 บน validation ของ node (ไม่คูณ n_k)
- **KL**: ไม่ระบุ λ → `LAMBDA_KL = 1` · Eq. 5 ตามที่พิมพ์บวกค่าเฉลี่ยทั้งก้อนเข้าโมเดลเก่า ซึ่งเป็นไปไม่ได้ → อ่านเป็น Eq. 4
  (ω_{t+1} = ω_t + η(ω_avg − ω_t), `SERVER_STEP` η = 1) · P_k = label distribution ของ validation ของ node, P_t = class distribution เฉลี่ยที่โมเดลรวมของรอบทำนายบนแถวเดียวกัน
  (node คำนวณเองจากพารามิเตอร์เริ่มรอบ) · ไม่คูณ n_k ("คุณภาพมาก่อนปริมาณ") · adaptive learning rate (Eq. 6) เป็นกฎของ local training ไม่ใช่น้ำหนัก จึงไม่ทำ
- **Trust**: สมการเป็นรูปภาพ ไม่ระบุ α, β, γ → `TRUST_COEFFICIENTS = (0.4, 0.4, 0.2)` (รวมเป็น 1 เพื่อให้ T อยู่ใน [0, 1]) ·
  P = val accuracy ของ node · C = cosine ระหว่าง update ของ node (ω_k − start) กับ update เฉลี่ยของรอบ ตัดที่ 0 · H = T ของรอบก่อน
  อ่านกลับจาก aggregation record ของรอบก่อนบน chain; รอบแรกไม่มี → `TRUST_NEUTRAL = 0.5` · พารามิเตอร์ตัวที่สี่ของ Table 5 (participation frequency) คงที่
  เพราะทุก node ส่งทุกรอบ จึงตัดออก · ไม่คูณ n_k
- **medians**: ไม่ถ่วงน้ำหนัก เหมือนที่ EAI รัน (port จาก `EAI/swarm.py`)

---

## 5. SL บน Fabric: อะไรอยู่บน chain

```
รอบ r   ทุก node:  เทรน local แล้วคำนวณสัญญาณ (val_acc, val_f1, kl) บน validation ของตัวเอง
        ทุก node:  SubmitUpdate(round, sha256(weights), n_samples, JSON metadata)   ← เซ็นด้วย cert ของ OrgK, ส่งพร้อมกัน
        chaincode: leader = sha256("round-N:members") mod N   ← ใครก็คำนวณซ้ำได้
        leader:    อ่าน update ของรอบกลับจาก ledger รับเฉพาะที่ hash ตรงกับที่ node ลงไว้ แล้วเรียก combine จากค่าที่อ่านจาก chain
        leader:    RecordAggregation(round, sha256(โมเดลรวม), macro-F1 ของรอบ, JSON {run, info})  ← chaincode รับเฉพาะ leader และต้องครบ quorum
        ทุก node:  อ่าน aggregation กลับมาตรวจ hash ก่อนใช้โมเดลรวมเทรนต่อ
```

**ไม่แก้ chaincode** (`network.sh` commit definition ครั้งเดียว การอัปเกรดต้องทำมือทุก channel) สัญญาณของ weighting ใส่เป็น JSON ใน field `model` ที่ `SubmitUpdate`
และ `RecordAggregation` มีอยู่แล้ว (เฉพาะ channel ของงานนี้; ไม่เกิน 4,096 bytes ต่อ record):

```
update       n_samples = จำนวนแถว train จริง
             model = {"run": "<dataset>/<partition>/<model>/<imbalance>/<aggregation>",
                      "class_counts": [...], "signals": {"val_acc": .., "val_f1": .., "kl": ..}}
aggregation  accuracy = macro-F1 ของรอบบน validation
             model = {"run": "<tag>", "info": {"method": .., "weights": [...], ...}}
```

ค่าเหล่านี้เซ็นโดย org ของ node (update) และของ leader (aggregation) จึงตรวจย้อนได้ว่าใครประกาศอะไร และ **`audit.py` คำนวณน้ำหนักซ้ำจากสิ่งที่ chain
เก็บไว้เท่านั้น แล้วเทียบกับที่ record บอกว่าใช้** · monitor ของ gateway จัดกลุ่มกราฟตาม `aggregation.model` จึงแก้
`poc/sl-fabric/gateway/web/index.html` ให้อ่านชื่อ run จาก `.run` เมื่อค่าเป็น JSON (channel เดิมที่เก็บชื่อโมเดลธรรมดาไม่กระทบ) ต้อง rebuild gateway

### channel ใหม่ใน `poc/sl-fabric/network/swarms.conf`

| บรรทัด | org | ใช้กับ |
|---|---|---|
| `sedge 5 mlp cnn bilstm transformer` | Org1–5 | E1/E2 ของ Edge (channel `swarm-sedge-<model>`) |
| `siomt 5 mlp cnn bilstm transformer` | Org1–5 | E1/E2 ของ CICIoMT |
| `sedge3 3 mlp` | Org1–3 | E3b, 3 node |
| `sedge10 10 mlp` | Org1–10 | E3b, 10 node |
| `bench 10 load` | Org1–10 | E3c: `bench.py` ยิง SubmitUpdate (ไม่มีอะไรเทรนบน chain นี้) |

node k = `Org{k+1}MSP` · แต่ละ run เริ่มที่รอบว่างถัดไปของ chain (รอบไม่ถูกใช้ซ้ำ) · lane หนึ่งต่อ channel เพราะสอง run บน chain เดียวกันจะแย่งเลขรอบ

**หมายเหตุการ deploy:** `./network.sh deploy` หมดเวลา (timeout) บนเครื่องนี้ตอน commit ของ channel 10 org จึงทำขั้นที่ค้างต่อด้วยมือโดยใส่ `--connTimeout 60s`;
ถ้า deploy ซ้ำบนเครื่องอื่นแล้วค้างที่ channel `sedge10`/`bench` ให้ทำเช่นเดียวกัน (รัน `./network.sh deploy` ซ้ำได้ ขั้นที่ทำแล้วจะถูกข้าม)

---

## 6. วัดต้นทุนของ blockchain อย่างไร (โจทย์ข้อ 3)

**ต่อรอบ** (`trace` ของ `FabricSwarm` ใน `history[r].trace`):

| field | คืออะไร |
|---|---|
| `submit_latency_ms` | `latency_ms` ที่ gateway รายงานของ SubmitUpdate แต่ละ node (endorse → order → commit บน peer ของ org นั้น) |
| `submit_client_ms`, `submit_wall_s` | เวลาที่ client เห็นต่อ call และ wall time ของการส่งพร้อมกันทั้งหมด |
| `visible_wait_s`, `visible_polls` | รอให้ block ที่เพิ่ง commit ถึง peer ที่ leader อ่าน |
| `merge_s` | เวลา `combine` (numpy) |
| `record_latency_ms`, `record_wall_s` | RecordAggregation ของ leader |
| `verify_s` | อ่าน aggregation กลับมาตรวจ hash และ `info` |
| `leader_s`, `history_s` | อ่านผลเลือก leader, อ่าน aggregation รอบก่อน (trust) |
| `upload_bytes`, `download_bytes`, `meta_bytes`, `info_bytes` | traffic นอก chain (FL: 2·K·P·4 bytes ตามสูตร Table 9; SL: 2·(K−1)·P·4 เพราะ leader ไม่ส่ง update ของตัวเอง) และขนาด JSON บน chain |
| `coordination_s` | รวมทั้งหมดที่ใช้ตกลงกัน (ที่เหลือคือเวลาเทรน `train_wall` ซึ่งเป็นของ node ที่ช้าที่สุดของรอบ) |

**ต่อ run** (`resources` ใน record จาก `monitor.py`; thread 1 Hz): CPU % / RAM / GPU util / GPU memory ของเครื่อง, RSS ของ process, CUDA peak memory,
และของ Fabric จาก gateway `/resources` ก่อน-หลัง run: CPU-seconds ของ peer แต่ละตัวและ orderer, block, transaction, ledger ที่โตบนดิสก์ ·
สำหรับ E3 เก็บ `docker stats` (peer, orderer, chaincode, gateway) เพิ่ม และวัด **idle baseline** ก่อนรัน (Fabric ที่ไม่มีอะไรทำยังใช้ CPU ราว 0.65 CPU-s/s
ทั้ง peer และ orderer จากการวัดใน `results/bench`) เพื่อรายงาน **CPU net** = CPU ของ run ลบ baseline × ความยาวหน้าต่างวัด

**เหตุที่หนึ่งรอบ SL ช้ากว่า FL ~4 วินาที:** orderer ตัด block เมื่อครบ `BatchTimeout: 2s` หรือ `MaxMessageCount: 10` tx
(`poc/sl-fabric/network/configtx.yaml`) รอบหนึ่งมี 2 block (update ของทุก node, แล้ว aggregation) ที่ 5 node แต่ละ block มีไม่ถึง 10 tx จึงรอครบ timeout
→ ~4.15 วินาทีต่อรอบ (probe) ส่วนที่ 10 node ชุด update ครบ 10 tx พอดีและถูกตัดทันที E3b วัดผลนี้ · `bench.py` วัดว่าที่โหลดสูงขึ้น block เต็มเร็วขึ้นและ latency ลดลง

**ความสะอาดของตัวเลข:** E1/E2 รัน 3 lane พร้อมกันบนเครื่องเดียว (`resources.concurrent_lanes` บอกไว้ในทุกไฟล์) เวลาเทรนและ resource ของ host/Fabric จึงปนกับ lane อื่น
ใช้เทียบสัดส่วนภายในชุดเดียวกันได้ **ตัวเลขที่สะอาดมีเฉพาะ E3** ซึ่งรันคนเดียว (`run.py` ตรวจว่าเครื่องว่างก่อนเริ่ม)

---

## 7. การทดลอง (`run.py`)

| ชุด | ตอบข้อ | grid | จำนวน |
|---|---|---|---|
| **E1** | 4 | dataset 2 × model 4 × aggregation 6 ที่ dir0.5, imbalance none, 5 node | 48 pass (FL+SL ใน pass เดียว) |
| **E2** | 2 | dataset 2 × partition 3 × imbalance 4 × aggregation 6, โมเดล 1D-CNN | 144 cell (12 cell ซ้ำกับ E1: นับครั้งเดียว → รวม E1+E2 = 180 pass) |
| **E3a** | 3 | **FL-only และ SL-only แยก run** (ไม่เทรนร่วมกัน), MLP, Edge, fedavg + trust, seed 1–3 | 12 ไฟล์ |
| **E3b** | 3 | SL-only, MLP, fedavg, 3 / 5 / 10 node (`sedge3`, `sedge`, `sedge10`) | 3 ไฟล์ |
| **E3c** | 3 | `bench.py` ที่ 5 / 20 / 50 TPS นาน 60 วินาที บน `swarm-bench-load` | 3 ไฟล์ |

- ไฟล์ผล: `results/runs/<dataset>/<arch>-<model>-<partition>-<imbalance>-<aggregation>.json` (`arch` = `fl` | `sl`; หนึ่งไฟล์ต่อ coordinator),
  `results/runs/cost/<arch>-<aggregation>-seed<k>.json` (E3a), `results/runs/scale/sl-nodes<n>.json` (E3b), `results/bench/tps-<n>.json` (E3c)
- record = ผลของ `federation.train` (history ต่อรอบ, `test`, `test_unseen`, `final_hash`, `seconds`, `coordinator`) บวก `experiment(s)`, `n_nodes`, `rows`, `resources`, `elapsed_s`, `channel`
- **รันต่อได้**: run ที่มีไฟล์ครบแล้วถูกข้าม (`--force` รันซ้ำ) ไฟล์เขียนแบบ atomic (`.tmp` แล้ว rename) ไฟล์ที่ไม่ครบจึงไม่ถูกเข้าใจผิดว่าเสร็จ ·
  lane ที่ล้มติดกัน 3 run จะหยุด · run ที่ล้มจะถูกทำใหม่ในการรันครั้งถัดไป
- **lane** = หนึ่ง channel (dataset × model) รันทีละ run ต่อกัน, `--lanes` lane รันพร้อมกันเป็นคนละ process (ค่าตั้งต้น 3) · log ต่อ lane ที่ `results/logs/<dataset>-<model>.log`
- **E3 ต้องรันคนเดียว**: `run.py` ตรวจก่อนว่าไม่มี process ทดลองอื่น (run.py, bench.py, data.py, federation, train), CPU ของเครื่องต่ำกว่า 50% และ GPU ต่ำกว่า 10%
  (`--skip-quiet-check` ข้าม) แล้ววัด idle baseline 20 วินาที ก่อน E3a · `bench.py` เขียน `results/bench/.alone-run` เมื่อจบ เพื่อให้รายงานรู้ว่า
  `tps-*.json` ชุดนั้นวัดคนเดียว (ไฟล์เก่าที่วัดตอนมีงานอื่นรันอยู่ไม่มี marker นี้)

### เวลาที่ใช้ (จาก `run.py --probe`, งบข้อมูลเต็ม 500k แถว, 30 รอบ)

- วินาทีต่อรอบของ FL+SL ใน pass เดียว, 1 lane: MLP 4.7 · 1D-CNN 6.4–7.0 · BiLSTM 10.5–12.0 · Transformer 9.4 (4.15 วินาทีของนั้นคือ ledger: 2 block × BatchTimeout 2 วินาที ที่เหลือคือเทรน 5 node ทีละตัว)
- probe ชุดเดียวกันที่ 1 / 2 / 3 lane ใช้เวลา 271 / 214 / 182 วินาที GPU เป็นทรัพยากรที่แย่งกัน (peak 4.9 GB ที่ 3 lane, host RAM 17.5 GB) lane ที่ 4 ไม่พอดีการ์ด 6 GB
- E1+E2 ที่ 30 รอบ / 1 local epoch / 3 lane ประเมินไว้ ~5 ชั่วโมง (ใน `run.py`) การรันจริงใช้นานกว่านั้นเมื่อ lane ที่ช้า (BiLSTM, Transformer) ชนกัน · E3 ประเมิน ~40–60 นาที (สูตรของ `run.py --dry-run`)

---

## 8. วิธีรัน

ต้องมี Docker Desktop + เครือข่าย `poc/sl-fabric` ที่ deploy channel ใหม่แล้ว ([`poc/sl-fabric/README.md`](../../poc/sl-fabric/README.md)) และ Python ที่มี PyTorch + CUDA
(ใช้ venv เดียวกับ `architecture/centric`)

```bash
cd architecture/swarm-ids
PY=../centric/.venv/Scripts/python.exe

# 1. ข้อมูล: อ่าน release จาก centric/EAI ที่ดาวน์โหลดไว้แล้ว (Edge ~5 นาที ซึ่ง ~3.5 นาทีเป็นการสแกน release ที่เก็บไว้ใน `data/work/` ใช้ซ้ำได้, CICIoMT ~2 นาที) แล้ววัด bias
$PY data.py prepare                    # ผลที่ data/processed/ ; --dataset edge|iomt, --rescan
$PY bias.py                            # ผลที่ results/bias/ (json + รูป)

# 2. channel บน Fabric: บรรทัด sedge/siomt/sedge3/sedge10/bench อยู่ใน swarms.conf แล้ว
(cd ../../poc/sl-fabric/network && ./network.sh deploy)      # ดูหมายเหตุ 10 org ในหัวข้อ 5

# 3. ทดลอง
$PY run.py --dry-run                   # แผน: จำนวน run, lane, เวลาโดยประมาณ (ไม่เทรน)
$PY run.py --smoke                     # 5,000 แถว 2 รอบ ทุก aggregation → results/smoke (ตรวจว่าทุกทางทำงาน)
$PY run.py --experiment E1 E2          # grid 180 pass (รันต่อได้)
$PY run.py --check --experiment E1 E2  # ไม่เทรน: run ที่ขาด, FL ≠ SL, monitor ว่าง
$PY run.py --experiment E3             # E3a + E3b + E3c ต้องรันคนเดียว (ไม่มีอะไรอื่นบนเครื่องและ network)

# 4. ตรวจน้ำหนักจาก ledger แล้วสร้างรายงาน
$PY audit.py                           # → results/audit.json  (--runs results/smoke/runs สำหรับ smoke)
$PY report.py                          # → results/REPORT.md + results/figures/

# 5. ทดสอบ (ไม่ต้องมี Fabric หรือข้อมูล ยกเว้น test ที่ระบุว่า live/อ่าน data/processed)
$PY test_data.py && $PY test_federation.py && $PY test_architectures.py && $PY test_report.py
```

ตัวเลือกของ `run.py`: `--datasets`, `--models`, `--aggregations`, `--partitions`, `--imbalance` (กรอง grid) · `--rows`, `--rounds`, `--epochs`
(เปลี่ยนงบ; ผลไปอยู่ในไฟล์ชื่อเดียวกันจึงใช้ `--results <โฟลเดอร์>` แยก) · `--lanes` · `--device cpu|cuda` · `--force` · `--probe` · `--bench-tps`, `--bench-seconds`, `--idle-seconds`

ตัวอย่าง: `run.py --experiment E1 --datasets edge --models mlp --aggregations fedavg --rounds 3`

`report.py` ทำงานกับผลที่ยังไม่ครบได้ (ช่องที่ยังไม่มีผลเป็น `–` และหัวรายงานบอกว่ามีผลกี่หน่วยจากที่แผนกำหนด) · `--results`, `--runs`, `--bias`, `--bench`, `--audit`
เลือกโฟลเดอร์อื่น เช่น `report.py --results results/smoke --runs results/smoke/runs --bias results/bias --bench results/bench`
· `audit.py` ใช้ gateway ที่ `SL_GATEWAY_URL` (ค่าตั้งต้น `http://127.0.0.1:8899`) และอ่าน chain ของทุก run (ใช้ thread pool, `--workers`)

---

## 9. สิ่งที่ `audit.py` ตรวจ

ทุกรอบของทุก record ของ SL: อ่าน update และ aggregation record กลับจาก ledger แล้วตรวจ

1. hash ของโมเดลรวมบน chain = `global_hash` ของ record
2. ผู้ปิดรอบคือ leader ที่**คำนวณซ้ำเอง**จาก sha256 (ไม่ได้อ่านคำตอบจาก chain)
3. update ของทุก node อยู่บน chain และ aggregation ระบุผู้เข้าร่วมครบ
4. `n_samples`, `class_counts`, ขนาดโมเดลบน chain = ที่ node เทรนจริง
5. `info` บน chain = `info` ใน record, tag ของ run ตรงกัน, คะแนนของรอบตรงกับ macro-F1
6. **น้ำหนักที่คำนวณซ้ำจากค่าบน chain = น้ำหนักที่ record บอกว่าใช้**: fedavg จาก `n_samples` · perf จาก `val_f1` · kl จาก `kl` ·
   trust จาก P = `val_acc` ของ update, C จาก aggregation `info` (ต้องใช้ weights ของโมเดล ซึ่งไม่อยู่บน chain จึงตรวจแค่ช่วง [0, 1] และความสอดคล้องกับ T), H = T ของ aggregation รอบก่อนบน chain ·
   median ต้องไม่มีน้ำหนัก
7. FL record ใน pass เดียวกัน (หรือ FL-only ที่เทรนแยกของ E3a) มี `global_hash` และ `info` เหมือนกันทุกรอบ

ผลเป็น `results/audit.json` (จำนวน run/รอบ/การตรวจ, รายการที่ไม่ผ่าน, สรุปต่อ aggregation, การหมุนเวียน leader) และหัวข้อ 5 ของรายงาน

---

## 10. ข้อจำกัด

- **เครื่องเดียว gateway เดียว**: ทุก node อยู่ใน process เดียว การส่ง weights แบบ peer-to-peer เป็นการส่งในหน่วยความจำ (นับ bytes ไว้ ไม่ได้วัดผ่านเครือข่าย) และ gateway ตัวเดียวถือ identity ของทุก org
  ลายเซ็น, endorsement, การเลือก leader และการตรวจ hash เป็นของจริง แต่ผู้ทดลองควบคุมทุก org และ orderer ตัวเดียว (ไม่ทดสอบ fault tolerance ของ consensus)
- **สัญญาณที่ใช้ถ่วงน้ำหนักเป็นค่าที่ node รายงานเอง** (`val_f1`, `val_acc`, `kl`) เซ็นแล้วแต่**ตรวจไม่ได้ว่าจริง** ledger พิสูจน์ได้ว่า leader รวมตามค่าที่ประกาศ ไม่ใช่ว่าค่านั้นซื่อสัตย์
  ไม่มีการทดสอบ node ที่ส่ง weights วางยา
- **เพดานระดับ packet ของ Edge-IIoTset**: conflict share และสัดส่วนแถว test ที่เคยเห็น vector (หัวข้อ 2.3) ทำให้ macro-F1 บน test ทั้งหมดวัดการจำบางส่วน จึงรายงาน `test_unseen` คู่กัน
  ไม่มี aggregation ใดแก้เพดานนี้ได้
- **การตีความสูตร weighting** (หัวข้อ 4) เปเปอร์ไม่ให้ทุกค่า ผลเปรียบเทียบจึงเป็นผลของสูตรตามการตีความนี้
- **SL = FL ทุกบิต**: ความต่างของ accuracy ในรายงานมาจาก aggregation เท่านั้น ไม่ใช่จากสถาปัตยกรรม สิ่งที่ SL เพิ่มคือผู้รวม, ร่องรอยที่ตรวจซ้ำได้ และต้นทุน
- **E1/E2 seed เดียว** (ความผันผวนระหว่าง seed วัดไว้ใน E3a: MLP + FedAvg/Trust บน Edge เท่านั้น) และ resource ของ E1/E2 ปนกับ lane อื่น
- ค่าที่ตั้งเอง: ขนาดโมเดล, 30 รอบ × 1 local epoch, งบ 500k แถว, floor 3,000 แถวต่อคลาส ตั้งเพื่อให้ grid รันจบ ไม่ได้จูนให้ aggregation ใดชนะ

---

## 11. ไฟล์

| ไฟล์ | หน้าที่ |
|---|---|
| `data.py` | อ่าน release, ตัดตัวระบุ, indicator ที่แปลงมา, dedup, sample ต่อคลาส, split, partition, `load()` → `Federation`; `prepare` |
| `bias.py` | audit bias ก่อน/หลัง (leakage, fingerprint, duplicates, vectors, representativeness, partitions) → `results/bias/` |
| `models.py` | MLP, 1D-CNN, BiLSTM, Transformer; weights เป็นเวกเตอร์ float32, hash |
| `federation.py` | local training (4 imbalance mode, CUDA graph), สัญญาณของ node, `evaluate`, `train()` (เทรนครั้งเดียว ส่งให้ทุก coordinator แล้ว assert เหมือนกันทุกบิต) |
| `weighting.py` | aggregation 6 แบบ `combine()` และค่าคงที่ของการตีความ |
| `architectures.py` | `CentralServer` (FL) และ `FabricSwarm` (SL บน Fabric): leader, update/aggregation บน chain, trace ของเวลาและ latency |
| `monitor.py` | `Monitor`: CPU/RAM/GPU/RSS, `docker stats`, ตัวนับของ Fabric ก่อน-หลัง, idle baseline |
| `bench.py` | load curve ของ Fabric ผ่าน gateway จริง (open loop) → `results/bench/` |
| `run.py` | grid E1–E3, lane, resume, `--smoke`, `--probe`, `--check` → `results/runs/` |
| `audit.py` | ตรวจน้ำหนักและ leader จาก ledger → `results/audit.json` |
| `report.py` | สร้าง `results/REPORT.md` และ `results/figures/` จากไฟล์ผล |
| `test_data.py`, `test_federation.py`, `test_architectures.py`, `test_report.py` | ทดสอบ (ข้อมูล/partition, weighting + รอบเทรน, FL = SL กับ ledger ปลอม, audit + รายงาน) |
| `results/runs/`, `results/bench/`, `results/bias/`, `results/audit.json`, `results/REPORT.md`, `results/figures/` | ผล (อยู่ใน git) · `results/logs/`, `results/smoke/`, `data/` ไม่อยู่ใน git |
| `data/processed/` | sample ที่เตรียมแล้ว + `*.json` รายงานการเตรียม · `data/work/previous-policy/` คือผล bias ของนโยบายแรก (หลักฐานข้อค้นพบในหัวข้อ 2.3) |
