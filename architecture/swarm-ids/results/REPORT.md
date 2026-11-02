# ผลการทดลอง Swarm-IDS: Edge-IIoTset และ CICIoMT2024 บน Hyperledger Fabric

> สร้างโดย `python report.py --results results` จากไฟล์ผลใน `runs/` (ไฟล์ของ `run.py`), `bias/` (`bias.py`), `bench/` (`bench.py`) และ `audit.json` (`audit.py`) · ทุกตัวเลขอ่านจากไฟล์ ไม่ได้พิมพ์เอง · รูปใน `figures/` ใช้ป้ายภาษาอังกฤษ

**ความคืบหน้า: ผลที่มีตอนสร้างรายงานนี้ 198 จาก 198 หน่วย (pass ของ E1/E2 และไฟล์ของ E3) ตามแผนของ `run.py`** (ช่องที่ยังไม่มีผลแสดงเป็น `–` และตารางที่ไม่มีข้อมูลจะถูกข้าม)

รายงานนี้ตอบโจทย์ 4 ข้อ: **(1)** bias ของข้อมูลและวิธีดึง sample (หัวข้อ 1) · **(2)** imbalance และ non-IID (หัวข้อ 3, E2) · **(3)** blockchain: latency, ระยะเวลา, resource (หัวข้อ 4, E3) · **(4)** weighting แทน FedAvg บน dataset และโมเดลที่ต่างกัน (หัวข้อ 2, E1) · หัวข้อ 5 ตรวจน้ำหนักจาก ledger และหัวข้อ 6 คือข้อจำกัด

| ชุด | ขอบเขต | ที่แผนกำหนด | มีผลแล้ว |
|---|---|---:|---:|
| E1 | dataset x model x aggregation, dir0.5, imbalance none (FL+SL ต่อ pass) | 48 | 48 |
| E2 | 1D-CNN, partition x imbalance x aggregation x dataset (FL+SL ต่อ pass) | 144 | 144 |
| E3a | FL-only / SL-only แยก run, MLP, fedavg + trust, 3 seed (ไฟล์) | 12 | 12 |
| E3b | SL-only 3 / 5 / 10 node (ไฟล์) | 3 | 3 |
| E3c | bench.py 5 / 20 / 50 TPS (ไฟล์) | 3 | 3 |

cell ของ E1 กับ E2 ที่เป็นอันเดียวกัน (12 pass: 1D-CNN, dir0.5, imbalance none) นับครั้งเดียวในยอดรวม รวมทั้งหมด = 180 pass ของ E1/E2 + 12 + 3 + 3 ไฟล์ของ E3

| ชุด | node | แถวเทรน+val | แถวทดสอบ | features | classes | rounds | local epoch | batch | seed |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Edge-IIoTset | 5 | 500,000 | 100,000 | 54 | 15 | 30 | 1 | 256 | 42 |
| CICIoMT2024 | 5 | 500,000 | 100,000 | 41 | 19 | 30 | 1 | 256 | 42 |

Adam (weight decay 0.0001), learning rate MLP 0.001, 1D-CNN 0.001, BiLSTM 0.001, Transformer 0.0005, focal gamma 2, validation 10% ต่อ node (stratified), ทุก node เข้าทุกรอบ · ผลทั้งหมดของ E1/E2 เป็น **seed เดียว (42)** จึงไม่มีช่วงความเชื่อมั่น ส่วนความผันผวนระหว่าง seed วัดไว้ใน E3a (หัวข้อ 4.3)

## 1. ข้อมูลและ bias (โจทย์ข้อ 1)

วิธีดึง sample เดิมมี bias สามทาง: **ตัวระบุ** (IP, port, timestamp, checksum, sequence number) บอกคลาสหรือไฟล์ capture ได้โดยไม่ต้องดูพฤติกรรมของทราฟฟิก · **การสุ่มจาก capture เดียวต่อคลาส** ทำให้ sample ไม่เป็นตัวแทนของคลาส · **กฎกรอง/dedup** ทำให้บางคลาสหายหรือสัดส่วนเพี้ยน `bias.py` วัดทั้งสามด้วยตัวเลขก่อนและหลังตัด column ("ก่อน" = ทุก column ของ release รวมตัวระบุ, "หลัง" = features ที่โมเดลได้เห็นจริง)

### 1.0 สิ่งที่ `data.py` ทำ

| ชุด | แถวใน release | classes | column ที่ตัด (ตัวระบุ) | indicator ที่สร้างแทน | features ที่ใช้ | record ซ้ำที่ลบ | การแบ่ง test |
|---|---:|---:|---:|---:|---:|---:|---|
| Edge-IIoTset | 20,939,622 | 15 | 26 | 16 | 54 | 2,622 | 20% ท้ายของทุกไฟล์ (ตามเวลา capture) |
| CICIoMT2024 | 8,775,013 | 19 | 3 | 0 | 41 | 7,379 | capture test ทางการ (คนละ capture กับ train) |

ตัด column ที่ระบุตัวตนของ capture (address, port, timestamp, checksum, raw sequence/ack, stream/transaction id, payload text) แล้วเก็บเฉพาะสิ่งที่มันบอกเกี่ยวกับพฤติกรรมเป็น indicator หยาบ (protocol flags, หมวดของ service) · dedup เฉพาะ record ที่ซ้ำ**ทั้งแถวดิบ** (รวมตัวระบุและ timestamp) ไม่ dedup ตาม feature vector · สุ่มแต่ละคลาสให้ทั่วทุกไฟล์ของคลาสนั้น ตามสัดส่วนจริงของ release พร้อม floor 3,000 แถว/คลาส · Edge: test = 20% ท้ายของทุกไฟล์ (เรียงตามเวลา capture) · CICIoMT: ใช้ train/test ทางการ (คนละ capture) แล้วลบแถวใน test ที่ซ้ำกับ train

### 1.1 column เดียวบอกคลาสได้แค่ไหน (single-feature leakage)

ทดสอบทีละ column: decision tree ลึก 3 ชั้น (8 leaf) ใช้ column นั้นคนเดียว วัด macro-F1 บนแถวที่กันไว้ ต้นไม้นี้แยก 15–19 คลาสไม่ได้ถ้า column ไม่รั่ว จึงตั้งธงเมื่อ macro-F1 ≥ 0.25, หรือ column เดียวแยกได้ ≥ 2 คลาส (F1 ≥ 0.90), หรือบอกไฟล์ capture ของแถวได้ดีกว่าเดาเสียงข้างมาก ≥ 0.25 (`file_gain`)

| ชุด |  | column | macro-F1 สูงสุดของ column เดียว | column นั้น | column ที่ถูกธง | ชื่อ |
|---|---|---:|---:|---|---:|---|
| Edge-IIoTset | ก่อนตัด | 81 | 0.208 | `tcp.seq` | 3 | `ip.src_host`, `ip.dst_host`, `frame.time` |
| Edge-IIoTset | หลังตัด | 54 | 0.134 | `tcp.len` | 0 | – |
| CICIoMT2024 | ก่อนตัด | 45 | 0.244 | `IAT` | 1 | `IAT` |
| CICIoMT2024 | หลังตัด | 41 | 0.239 | `Tot sum` | 0 | – |

Edge-IIoTset ที่ถูกธง: `ip.src_host` (macro-F1 0.119, แยกคลาสได้ 0, file_gain 0.49, ตัดแล้ว); `ip.dst_host` (macro-F1 0.094, แยกคลาสได้ 0, file_gain 0.49, ตัดแล้ว); `frame.time` (macro-F1 0.074, แยกคลาสได้ 1, file_gain 0.47, ตัดแล้ว)

CICIoMT2024 ที่ถูกธง: `IAT` (macro-F1 0.244, แยกคลาสได้ 4, file_gain 0.67, ตัดแล้ว)

![leakage edge](bias/edge-leakage.png)

![leakage iomt](bias/iomt-leakage.png)

### 1.2 โมเดลรู้ไหมว่าแถวมาจาก capture ไฟล์ไหน (capture fingerprint)

ภายในคลาสเดียวกันที่มีหลายไฟล์ random forest ทายไฟล์จาก feature ได้แค่ไหน ค่าที่รายงานคือ "lift" = ความแม่นยำที่ทายไฟล์ได้ − ความแม่นยำของการเดาไฟล์ที่ใหญ่สุด (0 = ทายไฟล์ไม่ได้เลย) เฉลี่ยต่อคลาส

| ชุด | ขอบเขต | classes ที่มีหลายไฟล์ | lift ก่อนตัด | lift หลังตัด |
|---|---|---:|---:|---:|
| Edge-IIoTset | ไฟล์ใน sample ที่เทรน | 1 | 0.79 | 0.09 |
| CICIoMT2024 | ไฟล์ใน sample ที่เทรน | 8 | 0.71 | 0.28 |
| CICIoMT2024 | ทุกไฟล์ของ release | 19 | 0.37 | 0.14 |

Edge: มีหลายไฟล์เฉพาะ Normal (10 ไฟล์) จึงวัดได้ 1 คลาส ส่วนคลาสโจมตีแต่ละคลาสมาจากไฟล์เดียว (ไฟล์ = คลาส) การรั่วของ capture ในคลาสเหล่านั้นจึงแสดงเป็นการรั่วของ column เดียวในหัวข้อ 1.1 แทน

![fingerprint edge](bias/edge-fingerprint.png)

![fingerprint iomt](bias/iomt-fingerprint.png)

### 1.3 record ซ้ำ และ train กับ test ปนกันไหม

| ชุด | แถวใน release | record ซ้ำที่ลบ | อัตรา | แถว test ที่ซ้ำกับ train (ลบแล้ว) | record ที่ train/test ใช้ร่วมกันใน sample | record ซ้ำภายใน sample |
|---|---:|---:|---:|---:|---:|---:|
| Edge-IIoTset | 20,939,622 | 2,622 | 0.013% | – | 0 | 0 |
| CICIoMT2024 | 8,775,013 | 7,379 | 0.084% | 357 | 0 | 0 |

Edge: ในทุกไฟล์ แถวที่เทรนมาก่อนแถวทดสอบในเวลา capture (ตรวจแล้ว ไม่มีไฟล์ที่ฝ่าฝืน)

### 1.4 sample เป็นตัวแทนของ release ไหม (representativeness)

(ก) สัดส่วนคลาสของ sample เทียบ release หลัง dedup (total variation, 0 = เท่ากันเป๊ะ; floor ทำให้คลาสหายากถูกยกขึ้นโดยตั้งใจ) (ข) KS statistic ต่อ feature ระหว่าง sample กับตัวอย่างอ้างอิงขนาดใหญ่ที่สุ่มสม่ำเสมอทุกไฟล์ (20,000 แถว/คลาส) แสดง median และ max ตาม feature เฉลี่ยต่อคลาส เทียบกับ sample ที่ดึงจาก**ไฟล์เดียว**ของคลาสนั้น (สิ่งที่การดึงแบบเดิมทำ) ค่าวิกฤต 95% คือระดับที่ต่ำกว่านั้นแยกจากการสุ่มไม่ได้

| ชุด | split | TV ของสัดส่วนคลาส | classes ที่เทียบได้ | sample ของเรา: KS median / max | ไฟล์เดียว: KS median / max | ค่าวิกฤต 95% |
|---|---|---:|---:|---:|---:|---:|
| Edge-IIoTset | train/val | 0.030 | 1 | 0.0001 / 0.005 | 0.0002 / 0.049 | 0.010 |
| Edge-IIoTset | test | 0.031 | 1 | 0.0001 / 0.003 | 0.0006 / 0.047 | 0.011 |
| CICIoMT2024 | train/val | 0.024 | 8 | 0.0014 / 0.009 | 0.0395 / 0.252 | 0.012 |
| CICIoMT2024 | test | 0.026 | 2 | 0.0007 / 0.011 | 0.0029 / 0.122 | 0.013 |

![representativeness edge](bias/edge-representativeness.png)

![representativeness iomt](bias/iomt-representativeness.png)

### 1.5 จำนวน feature vector ที่ต่างกัน และคลาสที่แยกกันไม่ได้ (เพดานระดับ packet/window)

แถวต่างกันแต่ feature vector เหมือนกันหมด โมเดลใดก็แยกไม่ได้ ถ้าอยู่คนละคลาสก็คือ conflict **สัดส่วน conflict คือเพดานของความแม่นยำระดับ packet**; "seen" คือสัดส่วนแถว test ที่มี vector เดียวกันอยู่ใน sample ที่เทรน (ถ้าสูง ผล test วัดการจำมากกว่าการวางนัยทั่วไป จึงรายงาน `test_unseen` แยกในหัวข้อ 2)

**Edge-IIoTset**: 20,939,622 แถว มี vector ต่างกันเพียง 235,305 ชุด (1.12%) · แถวที่ vector ซ้ำกับต่างคลาส 10.2% · แถว test ที่ vector เคยอยู่ใน pool ทั้ง release 93.0%

| class | แถวใน release | vector ต่างกัน | แถว/vector | สัดส่วน conflict | แถวที่เหลือหลังกฎเข้ม | แถว test ใน sample | seen |
|---|---:|---:|---:|---:|---:|---:|---:|
| Normal | 11,209,913 | 102,817 | 109 | 0.1% | 102,802 | 51,864 | 98.7% |
| Backdoor | 24,862 | 139 | 179 | 92.5% | 100 | 600 | 99.8% |
| DDoS_HTTP | 229,022 | 437 | 524 | 65.3% | 399 | 1,060 | 98.8% |
| DDoS_ICMP | 2,914,354 | 65,540 | 44 | 0.0% | 65,528 | 13,485 | 64.6% |
| DDoS_TCP | 2,020,120 | 14 | 144,294 | 41.7% | 8 | 9,348 | 100.0% |
| DDoS_UDP | 3,201,626 | 64,832 | 49 | 1.4% | 64,822 | 14,812 | 90.5% |
| MITM | 1,229 | 119 | 10 | 66.8% | 117 | 82 | 31.7% |
| OS_Fingerprinting | 1,001 | 10 | 100 | 99.2% | 2 | 200 | 100.0% |
| Password | 1,053,385 | 26 | 40,515 | 86.5% | 11 | 4,874 | 100.0% |
| Port_Scanning | 22,564 | 7 | 3,223 | 100.0% | 0 | 600 | 100.0% |
| Ransomware | 10,925 | 33 | 331 | 100.0% | 2 | 600 | 99.8% |
| SQL_injection | 51,203 | 181 | 283 | 82.9% | 171 | 600 | 97.5% |
| Uploading | 37,634 | 37 | 1,017 | 89.3% | 10 | 600 | 99.8% |
| Vulnerability_scanner | 145,869 | 1,061 | 137 | 16.1% | 1,031 | 675 | 94.4% |
| XSS | 15,915 | 52 | 306 | 84.1% | 29 | 600 | 99.7% |

![vectors edge](bias/edge-vectors.png)

**CICIoMT2024**: 8,775,013 แถว มี vector ต่างกันเพียง 4,874,171 ชุด (55.55%) · แถวที่ vector ซ้ำกับต่างคลาส 23.9% · แถว test ที่ vector เคยอยู่ใน pool ทั้ง release 25.6%

| class | แถวใน release | vector ต่างกัน | แถว/vector | สัดส่วน conflict | แถวที่เหลือหลังกฎเข้ม | แถว test ใน sample | seen |
|---|---:|---:|---:|---:|---:|---:|---:|
| Benign | 230,339 | 230,281 | 1 | 0.0% | 230,281 | 2,270 | 0.0% |
| ARP_Spoofing | 17,791 | 17,694 | 1 | 0.2% | 17,674 | 600 | 0.0% |
| MQTT-DDoS-Connect_Flood | 214,952 | 214,952 | 1 | 0.0% | 214,952 | 2,531 | 0.0% |
| MQTT-DDoS-Publish_Flood | 36,039 | 36,039 | 1 | 0.0% | 36,039 | 600 | 0.0% |
| MQTT-DoS-Connect_Flood | 15,904 | 15,904 | 1 | 0.0% | 15,904 | 600 | 0.0% |
| MQTT-DoS-Publish_Flood | 52,881 | 52,881 | 1 | 0.0% | 52,881 | 600 | 0.0% |
| MQTT-Malformed_Data | 6,877 | 6,877 | 1 | 0.0% | 6,877 | 600 | 0.0% |
| Recon-OS_Scan | 20,666 | 14,583 | 1 | 8.5% | 13,783 | 600 | 8.5% |
| Recon-Ping_Sweep | 926 | 723 | 1 | 5.7% | 704 | 186 | 8.6% |
| Recon-Port_Scan | 106,603 | 69,234 | 2 | 1.2% | 68,432 | 1,251 | 16.1% |
| Recon-VulScan | 3,207 | 2,899 | 1 | 0.3% | 2,894 | 600 | 0.0% |
| TCP_IP-DDoS-ICMP | 1,887,175 | 199,201 | 9 | 50.5% | 181,896 | 21,113 | 49.5% |
| TCP_IP-DDoS-SYN | 974,359 | 602,703 | 2 | 16.7% | 598,341 | 10,408 | 21.9% |
| TCP_IP-DDoS-TCP | 987,063 | 167,548 | 6 | 29.8% | 164,324 | 11,024 | 50.7% |
| TCP_IP-DDoS-UDP | 1,998,026 | 1,998,021 | 1 | 0.0% | 1,998,013 | 21,860 | 0.0% |
| TCP_IP-DoS-ICMP | 514,724 | 129,447 | 4 | 50.8% | 112,142 | 5,943 | 57.3% |
| TCP_IP-DoS-SYN | 540,498 | 340,118 | 2 | 25.8% | 335,756 | 5,953 | 0.7% |
| TCP_IP-DoS-TCP | 462,480 | 70,624 | 7 | 60.6% | 67,400 | 4,956 | 71.4% |
| TCP_IP-DoS-UDP | 704,503 | 704,442 | 1 | 0.0% | 704,434 | 8,305 | 0.0% |

![vectors iomt](bias/iomt-vectors.png)

### 1.6 กฎเดิม (dedup บน vector + ทิ้ง conflict) ทำให้คลาสหาย

กฎเข้ม: dedup บน feature vector แล้วทิ้งแถวที่ vector ซ้ำกับต่างคลาส คลาสที่เหลือน้อยกว่า 20 แถวถือว่าไม่รอด นโยบายแรกใช้ features ก่อนมี indicator ของ protocol/service จึงทำให้ Edge เหลือ 6/15 คลาส เมื่อเพิ่ม indicator กฎเดียวกันเหลือ 9/15 และเปลี่ยนเป็น dedup เฉพาะ record ซ้ำทั้งแถว (นโยบายปัจจุบัน) ได้ครบทุกคลาส

| ชุด | กฎเข้ม + features เดิม (นโยบายแรก) | กฎเข้ม + indicator protocol/service | แถวที่เหลือ (กฎเข้ม + indicator) | คลาสที่มีใน test ของนโยบายปัจจุบัน |
|---|---:|---:|---:|---:|
| Edge-IIoTset | 6/15 | 9/15 | 235,032 | 15/15 |
| CICIoMT2024 | 19/19 | 19/19 | 4,822,727 | 19/19 |

Edge-IIoTset: คลาสที่กฎเข้มทำให้หาย: DDoS_TCP (8 แถว), OS_Fingerprinting (2 แถว), Password (11 แถว), Port_Scanning (0 แถว), Ransomware (2 แถว), Uploading (10 แถว)

Edge-IIoTset: นโยบายแรกเหลือ Normal, DDoS_HTTP, DDoS_ICMP, MITM, SQL_injection, Vulnerability_scanner

### 1.7 ความเบ้ของการแบ่งข้อมูลให้ node (non-IID)

แบ่ง 5 node ด้วย Dirichlet label skew (Hsu et al. 2019) α = 0.5 และ 0.1 เทียบ IID Hellinger distance คือระยะระหว่างสัดส่วนคลาสของ node กับสัดส่วนรวม (0 = เหมือนกัน, 1 = ไม่ซ้อนกันเลย) แต่ละ node มีแถวขั้นต่ำ 5% ของส่วนแบ่งเท่าๆ กัน

| ชุด | partition | แถวต่อ node (ต่ำสุด-สูงสุด) | Hellinger เฉลี่ย | Hellinger สูงสุด | คลาสที่ขาดจาก node (รวมทุก node) |
|---|---|---:|---:|---:|---:|
| Edge-IIoTset | iid | 99,998-100,002 | 0.000 | 0.000 | 0 |
| Edge-IIoTset | dir0.5 | 67,125-167,410 | 0.279 | 0.388 | 2 |
| Edge-IIoTset | dir0.1 | 69,281-158,681 | 0.573 | 0.762 | 26 |
| CICIoMT2024 | iid | 99,997-100,002 | 0.000 | 0.000 | 0 |
| CICIoMT2024 | dir0.5 | 59,243-130,350 | 0.324 | 0.395 | 1 |
| CICIoMT2024 | dir0.1 | 54,582-207,711 | 0.598 | 0.742 | 25 |

![partition edge dir0.5](bias/edge-partition-dir0.5.png)

![partition edge dir0.1](bias/edge-partition-dir0.1.png)

![partition iomt dir0.5](bias/iomt-partition-dir0.5.png)

![partition iomt dir0.1](bias/iomt-partition-dir0.1.png)

## 2. E1: weighting เทียบกับ FedAvg (โจทย์ข้อ 4)

เทียบ aggregation 6 แบบ (FedAvg, Performance, KL, Trust, Coord-median, Geo-median) บน dataset 2 ชุด × โมเดล 4 แบบ ที่ partition dir0.5, imbalance none, 5 node (มีผล 48/48 cell) FL กับ SL เทรนครั้งเดียวต่อรอบแล้วรวมแยกกัน จึงได้โมเดลเดียวกันทุกบิต: ตัวเลขในหัวข้อนี้เป็นของทั้ง FL และ SL

**FL = SL:** 180/180 pass โมเดลสุดท้ายเหมือนกันทุกบิต (`final_hash`) · 5,400/5,400 รอบ global model เหมือนกัน · 5,400/5,400 รอบ weighting info เหมือนกัน · รอบ SL ที่ตรวจ hash กับ ledger ผ่าน 5,400/5,400 · update ที่ leader ปฏิเสธ 0

### 2.1 macro-F1 บน test (ค่าสูงสุดของแถวเป็นตัวหนา)

**Edge-IIoTset** (macro-F1 บน test กลาง 100,000 แถว)

| โมเดล | FedAvg | Performance | KL | Trust | Coord-median | Geo-median |
|---|---:|---:|---:|---:|---:|---:|
| MLP | 0.604 | 0.611 | 0.596 | 0.602 | **0.617** | 0.611 |
| 1D-CNN | 0.553 | **0.568** | 0.553 | 0.562 | 0.567 | 0.560 |
| BiLSTM | 0.534 | 0.556 | 0.550 | **0.559** | 0.553 | 0.548 |
| Transformer | 0.574 | 0.590 | 0.608 | 0.606 | 0.611 | **0.628** |

**CICIoMT2024** (macro-F1 บน test กลาง 100,000 แถว)

| โมเดล | FedAvg | Performance | KL | Trust | Coord-median | Geo-median |
|---|---:|---:|---:|---:|---:|---:|
| MLP | 0.563 | 0.565 | 0.565 | 0.566 | **0.573** | 0.566 |
| 1D-CNN | 0.585 | **0.592** | 0.583 | 0.583 | 0.587 | 0.591 |
| BiLSTM | 0.565 | 0.548 | 0.559 | 0.561 | **0.571** | 0.568 |
| Transformer | 0.562 | **0.571** | 0.566 | 0.568 | 0.571 | 0.570 |

`–` = ยังไม่มี run (FL = SL เทียบ `final_hash` ต่อ pass; ถ้าต่างจะมีหมายเหตุ `(FL != SL)` ในช่อง)

cell ที่ครบทั้ง 6 aggregation: Performance ชนะ 3, Trust ชนะ 1, Coord-median ชนะ 3, Geo-median ชนะ 1 (จาก 8 cell)

![macro-F1 ต่อ aggregation](figures/e1_macro_f1.png)

### 2.2 ต่างจาก FedAvg กี่จุด macro-F1 (aggregation − FedAvg, หน่วย: จุดเปอร์เซ็นต์)

| aggregation | Edge MLP | Edge 1D-CNN | Edge BiLSTM | Edge Transformer | IoMT MLP | IoMT 1D-CNN | IoMT BiLSTM | IoMT Transformer | เฉลี่ย |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Performance | +0.7 | +1.5 | +2.2 | +1.6 | +0.1 | +0.6 | -1.6 | +0.9 | +0.8 |
| KL | -0.8 | +0.0 | +1.6 | +3.4 | +0.2 | -0.2 | -0.6 | +0.4 | +0.5 |
| Trust | -0.2 | +0.9 | +2.6 | +3.2 | +0.3 | -0.3 | -0.4 | +0.6 | +0.8 |
| Coord-median | +1.3 | +1.5 | +1.9 | +3.7 | +0.9 | +0.1 | +0.6 | +0.9 | +1.4 |
| Geo-median | +0.7 | +0.8 | +1.4 | +5.4 | +0.3 | +0.6 | +0.3 | +0.8 | +1.3 |

ผลเป็น seed เดียว ความต่างที่เล็กกว่าความผันผวนระหว่าง seed จึงยังบอกไม่ได้ว่า aggregation ไหนดีกว่า: ใน E3a (MLP, Edge, seed 1-3) macro-F1 ของแบบเดียวกันต่างกันได้สูงสุด 8.7 จุด

### 2.3 ตัวชี้วัดอื่น เฉลี่ยทุกโมเดล

accuracy / balanced accuracy / การตรวจจับแบบ binary (ทุกคลาสที่ไม่ใช่ benign นับเป็น attack: detection rate = recall ของ attack, FPR = benign ที่ถูกเรียกว่า attack) / macro-F1 ของแถว test ที่ **ไม่มี node ไหนเคยเทรนด้วย vector เดียวกัน** (`test_unseen`) เทียบกับ macro-F1 ของ test ทั้งหมด / macro-F1 ของ node ที่แย่ที่สุดบน validation ของรอบสุดท้าย (fairness)

**Edge-IIoTset**

| aggregation | จำนวนโมเดลที่เฉลี่ย | macro-F1 | accuracy | balanced acc | detection rate | FPR | macro-F1 unseen | worst-node F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| FedAvg | 4 | 0.566 | 0.961 | 0.567 | 0.997 | 0.0009 | 0.567 | 0.510 |
| Performance | 4 | 0.581 | 0.959 | 0.584 | 0.997 | 0.0012 | 0.549 | 0.512 |
| KL | 4 | 0.577 | 0.961 | 0.575 | 0.997 | 0.0013 | 0.558 | 0.514 |
| Trust | 4 | 0.582 | 0.962 | 0.578 | 0.997 | 0.0012 | 0.573 | 0.524 |
| Coord-median | 4 | 0.587 | 0.961 | 0.588 | 0.998 | 0.0014 | 0.611 | 0.521 |
| Geo-median | 4 | 0.587 | 0.961 | 0.590 | 0.999 | 0.0014 | 0.569 | 0.512 |

**CICIoMT2024**

| aggregation | จำนวนโมเดลที่เฉลี่ย | macro-F1 | accuracy | balanced acc | detection rate | FPR | macro-F1 unseen | worst-node F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| FedAvg | 4 | 0.569 | 0.764 | 0.597 | 0.990 | 0.0926 | 0.571 | 0.530 |
| Performance | 4 | 0.569 | 0.759 | 0.595 | 0.990 | 0.0863 | 0.572 | 0.536 |
| KL | 4 | 0.568 | 0.763 | 0.595 | 0.990 | 0.0891 | 0.571 | 0.530 |
| Trust | 4 | 0.570 | 0.763 | 0.595 | 0.989 | 0.0838 | 0.573 | 0.530 |
| Coord-median | 4 | 0.575 | 0.765 | 0.600 | 0.990 | 0.0907 | 0.580 | 0.517 |
| Geo-median | 4 | 0.574 | 0.763 | 0.600 | 0.989 | 0.0869 | 0.577 | 0.528 |

<details><summary>ตารางเต็มทุก cell ของ E1</summary>

| ชุด | โมเดล | aggregation | macro-F1 | accuracy | balanced acc | detection | FPR | macro-F1 unseen | แถว unseen | worst-node F1 |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Edge-IIoTset | MLP | FedAvg | 0.604 | 0.964 | 0.588 | 0.997 | 0.0004 | 0.611 | 6,964 | 0.550 |
| Edge-IIoTset | MLP | Performance | 0.611 | 0.961 | 0.606 | 0.997 | 0.0004 | 0.554 | 6,964 | 0.539 |
| Edge-IIoTset | MLP | KL | 0.596 | 0.963 | 0.583 | 0.997 | 0.0004 | 0.557 | 6,964 | 0.517 |
| Edge-IIoTset | MLP | Trust | 0.602 | 0.964 | 0.587 | 0.997 | 0.0004 | 0.579 | 6,964 | 0.549 |
| Edge-IIoTset | MLP | Coord-median | 0.617 | 0.962 | 0.611 | 0.999 | 0.0010 | 0.682 | 6,964 | 0.540 |
| Edge-IIoTset | MLP | Geo-median | 0.611 | 0.961 | 0.606 | 0.997 | 0.0004 | 0.557 | 6,964 | 0.538 |
| Edge-IIoTset | 1D-CNN | FedAvg | 0.553 | 0.960 | 0.556 | 0.997 | 0.0011 | 0.498 | 6,964 | 0.502 |
| Edge-IIoTset | 1D-CNN | Performance | 0.568 | 0.959 | 0.579 | 0.997 | 0.0011 | 0.481 | 6,964 | 0.495 |
| Edge-IIoTset | 1D-CNN | KL | 0.553 | 0.961 | 0.560 | 0.997 | 0.0011 | 0.542 | 6,964 | 0.502 |
| Edge-IIoTset | 1D-CNN | Trust | 0.562 | 0.959 | 0.578 | 0.997 | 0.0011 | 0.542 | 6,964 | 0.491 |
| Edge-IIoTset | 1D-CNN | Coord-median | 0.567 | 0.959 | 0.578 | 0.997 | 0.0011 | 0.547 | 6,964 | 0.493 |
| Edge-IIoTset | 1D-CNN | Geo-median | 0.560 | 0.959 | 0.578 | 0.997 | 0.0011 | 0.530 | 6,964 | 0.490 |
| Edge-IIoTset | BiLSTM | FedAvg | 0.534 | 0.960 | 0.555 | 0.996 | 0.0009 | 0.520 | 6,964 | 0.469 |
| Edge-IIoTset | BiLSTM | Performance | 0.556 | 0.956 | 0.556 | 0.997 | 0.0023 | 0.505 | 6,964 | 0.505 |
| Edge-IIoTset | BiLSTM | KL | 0.550 | 0.957 | 0.568 | 0.997 | 0.0027 | 0.483 | 6,964 | 0.485 |
| Edge-IIoTset | BiLSTM | Trust | 0.559 | 0.960 | 0.563 | 0.997 | 0.0027 | 0.521 | 6,964 | 0.501 |
| Edge-IIoTset | BiLSTM | Coord-median | 0.553 | 0.958 | 0.573 | 0.997 | 0.0018 | 0.554 | 6,964 | 0.489 |
| Edge-IIoTset | BiLSTM | Geo-median | 0.548 | 0.960 | 0.559 | 1.000 | 0.0027 | 0.516 | 6,964 | 0.474 |
| Edge-IIoTset | Transformer | FedAvg | 0.574 | 0.961 | 0.569 | 0.997 | 0.0011 | 0.636 | 6,964 | 0.519 |
| Edge-IIoTset | Transformer | Performance | 0.590 | 0.960 | 0.593 | 0.998 | 0.0008 | 0.657 | 6,964 | 0.510 |
| Edge-IIoTset | Transformer | KL | 0.608 | 0.964 | 0.588 | 0.998 | 0.0008 | 0.651 | 6,964 | 0.553 |
| Edge-IIoTset | Transformer | Trust | 0.606 | 0.964 | 0.585 | 0.998 | 0.0008 | 0.652 | 6,964 | 0.555 |
| Edge-IIoTset | Transformer | Coord-median | 0.611 | 0.964 | 0.591 | 1.000 | 0.0015 | 0.659 | 6,964 | 0.561 |
| Edge-IIoTset | Transformer | Geo-median | 0.628 | 0.962 | 0.619 | 1.000 | 0.0016 | 0.674 | 6,964 | 0.547 |
| CICIoMT2024 | MLP | FedAvg | 0.563 | 0.763 | 0.589 | 0.990 | 0.1018 | 0.565 | 74,440 | 0.533 |
| CICIoMT2024 | MLP | Performance | 0.565 | 0.762 | 0.589 | 0.989 | 0.1004 | 0.567 | 74,440 | 0.535 |
| CICIoMT2024 | MLP | KL | 0.565 | 0.762 | 0.590 | 0.990 | 0.1013 | 0.568 | 74,440 | 0.538 |
| CICIoMT2024 | MLP | Trust | 0.566 | 0.762 | 0.590 | 0.989 | 0.0996 | 0.569 | 74,440 | 0.510 |
| CICIoMT2024 | MLP | Coord-median | 0.573 | 0.764 | 0.596 | 0.990 | 0.1013 | 0.576 | 74,440 | 0.530 |
| CICIoMT2024 | MLP | Geo-median | 0.566 | 0.761 | 0.590 | 0.990 | 0.1013 | 0.569 | 74,440 | 0.531 |
| CICIoMT2024 | 1D-CNN | FedAvg | 0.585 | 0.765 | 0.617 | 0.991 | 0.0736 | 0.590 | 74,440 | 0.533 |
| CICIoMT2024 | 1D-CNN | Performance | 0.592 | 0.765 | 0.622 | 0.991 | 0.0678 | 0.596 | 74,440 | 0.552 |
| CICIoMT2024 | 1D-CNN | KL | 0.583 | 0.764 | 0.612 | 0.991 | 0.0626 | 0.588 | 74,440 | 0.540 |
| CICIoMT2024 | 1D-CNN | Trust | 0.583 | 0.763 | 0.610 | 0.990 | 0.0586 | 0.587 | 74,440 | 0.557 |
| CICIoMT2024 | 1D-CNN | Coord-median | 0.587 | 0.766 | 0.614 | 0.990 | 0.0705 | 0.591 | 74,440 | 0.540 |
| CICIoMT2024 | 1D-CNN | Geo-median | 0.591 | 0.764 | 0.620 | 0.991 | 0.0643 | 0.596 | 74,440 | 0.526 |
| CICIoMT2024 | BiLSTM | FedAvg | 0.565 | 0.764 | 0.591 | 0.989 | 0.0956 | 0.566 | 74,440 | 0.516 |
| CICIoMT2024 | BiLSTM | Performance | 0.548 | 0.743 | 0.574 | 0.989 | 0.0885 | 0.552 | 74,440 | 0.519 |
| CICIoMT2024 | BiLSTM | KL | 0.559 | 0.761 | 0.585 | 0.989 | 0.0965 | 0.562 | 74,440 | 0.496 |
| CICIoMT2024 | BiLSTM | Trust | 0.561 | 0.761 | 0.585 | 0.988 | 0.0885 | 0.565 | 74,440 | 0.517 |
| CICIoMT2024 | BiLSTM | Coord-median | 0.571 | 0.764 | 0.597 | 0.989 | 0.0965 | 0.577 | 74,440 | 0.505 |
| CICIoMT2024 | BiLSTM | Geo-median | 0.568 | 0.763 | 0.592 | 0.988 | 0.0921 | 0.571 | 74,440 | 0.524 |
| CICIoMT2024 | Transformer | FedAvg | 0.562 | 0.766 | 0.591 | 0.989 | 0.0996 | 0.563 | 74,440 | 0.540 |
| CICIoMT2024 | Transformer | Performance | 0.571 | 0.765 | 0.597 | 0.989 | 0.0885 | 0.574 | 74,440 | 0.538 |
| CICIoMT2024 | Transformer | KL | 0.566 | 0.765 | 0.593 | 0.989 | 0.0960 | 0.568 | 74,440 | 0.545 |
| CICIoMT2024 | Transformer | Trust | 0.568 | 0.765 | 0.594 | 0.989 | 0.0885 | 0.571 | 74,440 | 0.537 |
| CICIoMT2024 | Transformer | Coord-median | 0.571 | 0.764 | 0.594 | 0.989 | 0.0947 | 0.574 | 74,440 | 0.493 |
| CICIoMT2024 | Transformer | Geo-median | 0.570 | 0.765 | 0.596 | 0.989 | 0.0899 | 0.573 | 74,440 | 0.531 |

</details>

สัดส่วนแถว test ที่ vector เคยอยู่ใน pool (ทั้ง release): Edge-IIoTset 93.0%, CICIoMT2024 25.6% — ยิ่งสูงยิ่งต้องดู `unseen` ประกอบ (หัวข้อ 1.5)

### 2.4 ความเป็นธรรมต่อ node (worst-node F1)

macro-F1 ของโมเดลรวมบน validation ของแต่ละ node แล้วเอา node ที่แย่ที่สุด (ภายใต้ non-IID แต่ละ node เห็นคลาสไม่ครบ โมเดลรวมที่ดีต่อ node หนึ่งอาจแย่ต่ออีก node)

![worst-node F1](figures/e1_worst_node.png)

### 2.5 recall ต่อคลาส: aggregation ที่ดีที่สุดกับแย่ที่สุด

Edge-IIoTset: โมเดลที่ macro-F1 เฉลี่ยสูงสุดคือ MLP; คอลัมน์เรียงตาม macro-F1 จาก Coord-median (สูงสุด) ถึง KL (ต่ำสุด)

![per-class recall edge](figures/e1_recall_edge.png)

CICIoMT2024: โมเดลที่ macro-F1 เฉลี่ยสูงสุดคือ 1D-CNN; คอลัมน์เรียงตาม macro-F1 จาก Performance (สูงสุด) ถึง Trust (ต่ำสุด)

![per-class recall iomt](figures/e1_recall_iomt.png)

### 2.6 การลู่เข้า

macro-F1 ของโมเดลรวมบน validation (รวมทุก node) ต่อรอบ

![convergence](figures/e1_convergence.png)

| ชุด | aggregation | รอบ 5 | รอบ 10 | รอบ 20 | รอบสุดท้าย |
|---|---|---:|---:|---:|---:|
| Edge-IIoTset | FedAvg | 0.532 | 0.549 | 0.568 | 0.580 |
| Edge-IIoTset | Performance | 0.538 | 0.545 | 0.587 | 0.593 |
| Edge-IIoTset | KL | 0.546 | 0.562 | 0.576 | 0.589 |
| Edge-IIoTset | Trust | 0.542 | 0.562 | 0.578 | 0.596 |
| Edge-IIoTset | Coord-median | 0.541 | 0.561 | 0.574 | 0.597 |
| Edge-IIoTset | Geo-median | 0.544 | 0.558 | 0.578 | 0.599 |
| CICIoMT2024 | FedAvg | 0.576 | 0.621 | 0.638 | 0.645 |
| CICIoMT2024 | Performance | 0.596 | 0.630 | 0.653 | 0.651 |
| CICIoMT2024 | KL | 0.574 | 0.620 | 0.645 | 0.646 |
| CICIoMT2024 | Trust | 0.592 | 0.628 | 0.651 | 0.649 |
| CICIoMT2024 | Coord-median | 0.598 | 0.628 | 0.654 | 0.654 |
| CICIoMT2024 | Geo-median | 0.593 | 0.629 | 0.652 | 0.650 |

### 2.7 น้ำหนักที่ใช้เปลี่ยนไปอย่างไร

น้ำหนักของแต่ละ node ต่อรอบ (Edge-IIoTset, 1D-CNN) เส้นจุดคือน้ำหนักของ FedAvg (สัดส่วน n_k) ที่ไม่เปลี่ยนตามรอบ; น้ำหนักทั้งหมดอ่านจาก `info` ของ record (ซึ่งอยู่บน ledger ด้วย) · Performance ตาม val macro-F1 ของ node, KL ลดน้ำหนักของ node ที่ label distribution ต่างจากที่โมเดลรวมทำนาย, Trust คือ T = αP + βC + γH ปรับตามรอบเพราะ H มาจาก T ของรอบก่อน

![weights](figures/e1_weights.png)

## 3. E2: non-IID และ imbalance (โจทย์ข้อ 2)

1D-CNN 5 node: partition (IID, Dirichlet 0.5, Dirichlet 0.1) × imbalance handling ระดับ node × aggregation 6 แบบ (มีผล 144/144 cell) imbalance handling ทำภายใน node ด้วยข้อมูลของ node เอง: `none` = cross-entropy · `oversample` = สุ่ม batch แบบ class-balanced · `weighted` = CE ถ่วงด้วย 1/n_c ของ node · `focal` = focal loss (γ = 2)

### 3.1 macro-F1 ของทุก cell

แต่ละ heatmap คือ aggregation หนึ่งแบบ (แถว = partition, คอลัมน์ = imbalance handling, สเกลสีร่วมกันทุกช่องของชุดเดียวกัน)

![E2 heatmap edge](figures/e2_heatmap_edge.png)

![E2 heatmap iomt](figures/e2_heatmap_iomt.png)

### 3.2 aggregation ไหนทนความเบ้ของ label ได้ดีกว่า

macro-F1 ที่ imbalance `none` เมื่อ partition เบ้ขึ้น (IID → Dirichlet 0.5 → 0.1)

![partition effect](figures/e2_partition_effect.png)

### 3.3 aggregation ที่ดีที่สุดในแต่ละ cell

**Edge-IIoTset** (macro-F1 ในวงเล็บ; `[k/6]` = มีผลแค่ k aggregation)

| partition | none | oversample | weighted | focal |
|---|---|---|---|---|
| iid | Performance (0.561) | KL (0.607) | Geo-median (0.624) | Coord-median (0.554) |
| dir0.5 | Performance (0.568) | Trust (0.644) | Performance (0.661) | Coord-median (0.549) |
| dir0.1 | FedAvg (0.391) | Performance (0.480) | FedAvg (0.411) | FedAvg (0.389) |

**CICIoMT2024** (macro-F1 ในวงเล็บ; `[k/6]` = มีผลแค่ k aggregation)

| partition | none | oversample | weighted | focal |
|---|---|---|---|---|
| iid | KL (0.614) | KL (0.615) | FedAvg (0.594) | KL (0.611) |
| dir0.5 | Performance (0.592) | KL (0.611) | FedAvg (0.596) | KL (0.580) |
| dir0.1 | KL (0.467) | Trust (0.501) | Performance (0.495) | Trust (0.419) |

### 3.4 imbalance handling ช่วยคลาสหายากไหม

คลาสหายาก = 3 คลาสที่มีแถวเทรนน้อยที่สุดและมีใน test; ตัวเลขเป็นค่าเฉลี่ยข้าม aggregation ที่มีผลใน cell นั้น (recall ของคลาสนั้นบน test กลาง)

**Edge-IIoTset**

| partition | imbalance | aggregation ที่มีผล | macro-F1 | recall MITM | recall OS_Fingerprinting | recall XSS | recall คลาสหายากเฉลี่ย |
|---|---|---:|---:|---:|---:|---:|---:|
| iid | none | 6 | 0.555 | 0.931 | 0.010 | 0.025 | 0.322 |
| iid | oversample | 6 | 0.595 | 1.000 | 0.715 | 0.192 | 0.636 |
| iid | weighted | 6 | 0.603 | 0.980 | 0.714 | 0.104 | 0.599 |
| iid | focal | 6 | 0.527 | 0.939 | 0.008 | 0.029 | 0.325 |
| dir0.5 | none | 6 | 0.560 | 0.931 | 0.001 | 0.096 | 0.342 |
| dir0.5 | oversample | 6 | 0.627 | 1.000 | 0.628 | 0.185 | 0.605 |
| dir0.5 | weighted | 6 | 0.640 | 0.943 | 0.629 | 0.199 | 0.590 |
| dir0.5 | focal | 6 | 0.541 | 0.937 | 0.002 | 0.073 | 0.337 |
| dir0.1 | none | 6 | 0.352 | 0.616 | 0.315 | 0.000 | 0.310 |
| dir0.1 | oversample | 6 | 0.422 | 0.839 | 0.625 | 0.591 | 0.685 |
| dir0.1 | weighted | 6 | 0.352 | 0.744 | 0.900 | 0.245 | 0.630 |
| dir0.1 | focal | 6 | 0.331 | 0.868 | 0.354 | 0.002 | 0.408 |

Edge-IIoTset: recall ของคลาสหายากเฉลี่ยทุก partition: none 0.325, oversample 0.642, weighted 0.606, focal 0.357 → วิธีที่ให้ค่าสูงสุดคือ `oversample` (+31.7 จุดเทียบ `none`)

**CICIoMT2024**

| partition | imbalance | aggregation ที่มีผล | macro-F1 | recall Recon-Ping_Sweep | recall Recon-VulScan | recall ARP_Spoofing | recall คลาสหายากเฉลี่ย |
|---|---|---:|---:|---:|---:|---:|---:|
| iid | none | 6 | 0.609 | 0.782 | 0.288 | 0.553 | 0.541 |
| iid | oversample | 6 | 0.610 | 0.986 | 0.344 | 0.684 | 0.671 |
| iid | weighted | 6 | 0.590 | 0.994 | 0.347 | 0.657 | 0.666 |
| iid | focal | 6 | 0.609 | 0.803 | 0.288 | 0.604 | 0.565 |
| dir0.5 | none | 6 | 0.587 | 0.725 | 0.111 | 0.502 | 0.446 |
| dir0.5 | oversample | 6 | 0.609 | 0.887 | 0.317 | 0.725 | 0.643 |
| dir0.5 | weighted | 6 | 0.583 | 0.966 | 0.351 | 0.695 | 0.671 |
| dir0.5 | focal | 6 | 0.574 | 0.659 | 0.066 | 0.547 | 0.424 |
| dir0.1 | none | 6 | 0.430 | 0.875 | 0.000 | 0.674 | 0.516 |
| dir0.1 | oversample | 6 | 0.479 | 0.925 | 0.001 | 0.819 | 0.582 |
| dir0.1 | weighted | 6 | 0.447 | 0.973 | 0.000 | 0.674 | 0.549 |
| dir0.1 | focal | 6 | 0.391 | 0.858 | 0.000 | 0.669 | 0.509 |

CICIoMT2024: recall ของคลาสหายากเฉลี่ยทุก partition: none 0.501, oversample 0.632, weighted 0.629, focal 0.499 → วิธีที่ให้ค่าสูงสุดคือ `oversample` (+13.1 จุดเทียบ `none`)

## 4. ต้นทุนของ blockchain: latency, เวลา, resource (โจทย์ข้อ 3)

**ข้อควรระวังเรื่องที่มาของตัวเลข** ผล E1/E2 รันพร้อมกัน 2 lane (236 ไฟล์), 3 lane (124 ไฟล์) บนเครื่องเดียวที่ใช้ GPU และ Fabric ร่วมกัน เวลาเทรนและ resource ของ host/Fabric ใน E1/E2 จึงปนกับงานของ lane อื่น (CPU และ ledger ที่โตของ Fabric เป็นของทั้งเครือข่าย ไม่ใช่ของ channel เดียว) ใช้เปรียบเทียบสัดส่วนภายในชุดเดียวกันได้เท่านั้น ส่วน**ตัวเลขที่สะอาดคือ E3** (หัวข้อ 4.3-4.5) ที่รันคนเดียว ด้านเวลาที่ ledger ใช้ (latency ของ transaction) ถูกกำหนดโดยการตัด block ของ orderer จึงไวต่อโหลดของเครื่องน้อยกว่า

### 4.1 เวลาต่อรอบ: เทรนเทียบกับค่าใช้จ่ายของ ledger

ค่าเฉลี่ยต่อรอบของ cell E1 ทั้ง 6 aggregation (วินาที) · "train" = node ที่ช้าที่สุดของรอบ (ใน swarm จริง node เทรนขนานกัน จึงนับเฉพาะตัวที่ช้าสุด; โปรเซสนี้เทรนทีละ node) ซึ่ง FL กับ SL เทรนเหมือนกัน ส่วนที่ต่างคือการรวมและการตกลงกัน: FL = server รวมใน memory, SL = submit (node ทุกตัวส่ง tx พร้อมกัน, เวลาของ concurrent submit ทั้งหมด) → รอให้ block ถึง peer ที่อ่าน → leader รวม → record → อ่านกลับมาตรวจ hash

ช่อง train วัดขณะหลาย lane แย่ง GPU จึงสูงกว่าที่ lane เดียวควรเป็น (และ "SL ÷ FL" ที่คำนวณจากมันก็เช่นกัน) ส่วนเวลาของ ledger (submit, record) คือเวลารอ block จึงไม่ขึ้นกับ GPU · ตัวเลขเทียบ FL กับ SL ที่สะอาดอยู่ใน E3a (หัวข้อ 4.3)

| cell | run | รอบ | train (s) | FL merge (s) | SL submit (s) | รอ block (s) | SL record (s) | verify (s) | อื่นๆ (s) | SL coordination (s) | SL รอบทั้งหมด (s) | SL ÷ FL |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Edge · MLP | 6 | 30 | 0.32 | 0.004 | 2.06 | 0.014 | 2.06 | 0.010 | 0.029 | 4.17 | 4.49 | 13.67 |
| Edge · 1D-CNN | 6 | 30 | 2.60 | 0.015 | 2.07 | 0.013 | 2.06 | 0.009 | 0.042 | 4.19 | 6.79 | 2.60 |
| Edge · BiLSTM | 6 | 30 | 5.84 | 0.012 | 2.07 | 0.013 | 2.06 | 0.013 | 0.040 | 4.19 | 10.03 | 1.71 |
| Edge · Transformer | 6 | 30 | 8.62 | 0.012 | 2.06 | 0.015 | 2.06 | 0.012 | 0.041 | 4.19 | 12.81 | 1.48 |
| IoMT · MLP | 6 | 30 | 0.30 | 0.004 | 2.06 | 0.014 | 2.06 | 0.012 | 0.030 | 4.17 | 4.48 | 14.69 |
| IoMT · 1D-CNN | 6 | 30 | 1.88 | 0.015 | 2.07 | 0.014 | 2.06 | 0.012 | 0.042 | 4.20 | 6.08 | 3.21 |
| IoMT · BiLSTM | 6 | 30 | 5.73 | 0.011 | 2.07 | 0.014 | 2.05 | 0.010 | 0.040 | 4.19 | 9.92 | 1.73 |
| IoMT · Transformer | 6 | 30 | 3.59 | 0.011 | 2.06 | 0.011 | 2.05 | 0.010 | 0.043 | 4.17 | 7.76 | 2.16 |

"อื่นๆ" = การเลือก leader, อ่าน history, merge, encode metadata ฯลฯ

![เวลาต่อรอบ](figures/cost_round_breakdown.png)

### 4.2 latency ของ transaction

`latency_ms` ที่ gateway ส่งกลับทุก transaction (เวลาที่ SubmitTransaction ใช้: endorse → order → commit บน peer ของ org ที่ส่ง) รวมจากทุกรอบของทุก run SL ใน E1/E2 · "client" คือเวลาที่ฝั่ง client เห็นสำหรับ call เดียวกัน

| transaction | n | mean (ms) | p50 | p95 | p99 | max |
|---|---:|---:|---:|---:|---:|---:|
| SubmitUpdate (gateway) | 27,000 | 2047 | 2046 | 2070 | 2082 | 2833 |
| SubmitUpdate (client) | 27,000 | 2055 | 2053 | 2078 | 2092 | 2839 |
| RecordAggregation (gateway) | 5,400 | 2041 | 2039 | 2058 | 2069 | 2122 |

p50 ของ SubmitUpdate (2,046 ms) อยู่ใกล้ BatchTimeout (2s): transaction ของรอบหนึ่งมีไม่ถึง 10 รายการ orderer จึงรอให้ครบเวลาก่อนตัด block ต้นทุนส่วนใหญ่ของ ledger คือเวลารอนี้ ไม่ใช่งานคำนวณ (รายละเอียดใน 4.4)

![latency](figures/cost_tx_latency.png)

### 4.3 E3a: FL-only เทียบ SL-only (แยก run, รันคนเดียวบนเครื่อง)

MLP, Edge-IIoTset, dir0.5, 5 node, seed 1-3 (seed = การแบ่งข้อมูล + การเทรน) ค่าในตาราง = ค่าเฉลี่ย [ต่ำสุด-สูงสุด] ข้าม seed (จำนวน seed: FL FedAvg = 3, SL FedAvg = 3, FL Trust = 3, SL Trust = 3) · จำนวน lane ที่รันพร้อมกันตามที่บันทึกไว้: 1 · idle baseline ของ Fabric: peer 0.62 + orderer 0.00 CPU-s/s (วัด 20 วินาทีก่อนรัน) "net" = CPU ของ run ลบ baseline × ความยาวหน้าต่างวัด

| ตัวชี้วัด | FL FedAvg | SL FedAvg | FL Trust | SL Trust |
|---|---:|---:|---:|---:|
| เวลาทั้ง run (เทรน + รวม + ledger), วินาที | 20.0 [19.3-20.7] | 150.3 [150.2-150.4] | 20.3 [19.4-21.3] | 150.5 [150.3-150.8] |
| วินาทีต่อรอบ | 0.67 [0.64-0.69] | 5.01 [5.01-5.01] | 0.68 [0.65-0.71] | 5.02 [5.01-5.03] |
| ในนั้น: เวลา coordinate ของสถาปัตยกรรมนั้น (วินาที/run) | 0.04 [0.03-0.04] | 124.99 [124.77-125.29] | 0.06 [0.06-0.07] | 125.06 [124.82-125.23] |
| macro-F1 บน test | 0.5292 [0.4721-0.5591] | 0.5292 [0.4721-0.5591] | 0.5528 [0.5221-0.5871] | 0.5528 [0.5221-0.5871] |
| Fabric CPU net ของ idle (CPU-s/run) | 0.1 [0.0-0.3] | 9.6 [8.3-11.3] | 0.0 [0.0-0.0] | 9.5 [8.2-10.5] |
| Fabric CPU ดิบ peer + orderer (CPU-s/run) | 13.4 [12.7-14.4] | 104.4 [103.2-106.0] | 12.4 [11.9-13.1] | 104.5 [103.3-105.6] |
| block ที่เพิ่ม | 0 [0-0] | 60 [60-60] | 0 [0-0] | 60 [60-60] |
| transaction | 0 [0-0] | 180 [180-180] | 0 [0-0] | 180 [180-180] |
| ledger โตบนดิสก์ (KB, ทุกสำเนา) | 0 [0-0] | 7129 [7092-7172] | 0 [0-0] | 7309 [7272-7332] |
| traffic นอก chain (MB/รอบ) | 0.65 [0.65-0.65] | 0.52 [0.52-0.52] | 0.65 [0.65-0.65] | 0.52 [0.52-0.52] |
| host CPU เฉลี่ย (%) | 33.8 [30.1-40.5] | 22.5 [22.1-23.0] | 34.0 [31.3-36.2] | 22.5 [21.9-23.1] |
| host RAM peak (MB) | 20572 [20447-20680] | 20622 [20499-20708] | 20588 [20505-20695] | 20722 [20559-20843] |
| GPU util เฉลี่ย (%) | 57.2 [52.0-64.9] | 16.4 [14.7-18.3] | 63.7 [62.3-66.2] | 14.5 [12.4-16.0] |
| GPU memory peak (MB) | 1811 [1795-1841] | 1814 [1800-1840] | 1808 [1779-1848] | 1813 [1796-1842] |
| process RSS peak (MB) | 1645 [1642-1646] | 1645 [1644-1646] | 1644 [1643-1644] | 1644 [1643-1644] |
| CUDA memory peak ของ process (MB) | 335 [335-336] | 335 [335-336] | 335 [335-336] | 335 [335-336] |

FL-only ไม่เขียนอะไรลง chain เลย ค่า Fabric CPU net ของมัน (0.1 CPU-s/run) จึงเป็นตัวควบคุมว่าวิธีวัดไม่ได้นับ CPU ของ network ที่ว่างอยู่เข้าไปด้วย เทียบกับ SL-only 9.6 CPU-s/run: ส่วนต่างคือต้นทุน CPU ของ Fabric ที่เกิดจากการ ทำ swarm (+9.5 CPU-s/run)

`docker stats` (เฉลี่ยของ CPU % ของ 1 core / หน่วยความจำ peak MB รวมทุก container ของกลุ่ม; peers = peer ทั้ง 10 ตัวของเครือข่าย, chaincode และ gateway ไม่ได้อยู่ในตัวนับ CPU ของ peer จึงวัดแยก):

| กลุ่ม | FL FedAvg | SL FedAvg | FL Trust | SL Trust |
|---|---:|---:|---:|---:|
| peers | 63 [49-72] / 1244 [1243-1245] | 71 [67-76] / 1246 [1245-1247] | 57 [34-82] / 1245 [1243-1246] | 67 [65-70] / 1245 [1244-1246] |
| orderer | 0 [0-0] / 440 [439-440] | 1 [1-1] / 441 [440-441] | 0 [0-0] / 439 [439-440] | 1 [1-1] / 441 [440-441] |
| chaincode | 0 [0-0] / 76 [75-76] | 1 [1-1] / 76 [76-76] | 0 [0-0] / 76 [75-76] | 1 [1-1] / 76 [76-76] |
| gateway | 0 [0-0] / 21 [19-22] | 0 [0-0] / 22 [21-23] | 0 [0-0] / 22 [22-22] | 0 [0-0] / 23 [22-25] |

![E3a](figures/cost_e3a.png)

### 4.4 E3b: ขยายจำนวน node 3 / 5 / 10

SL-only, MLP, fedavg, Edge-IIoTset, ต่อรอบ (rounds = 30) · "CPU net" = CPU ของ Fabric ลบ idle baseline

| node | channel | รอบ | coordination (s/รอบ) | รอบทั้งหมด = train + coordination (s) | submit latency p50 (ms) | p95 (ms) | record latency p50 (ms) | tx/รอบ | block/รอบ | Fabric CPU net (CPU-s/รอบ) | ledger โต (KB/รอบ) | traffic นอก chain (MB/รอบ) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 3 | swarm-sedge3-mlp | 30 | 4.16 | 4.54 | 2035 | 2053 | 2033 | 4.0 | 2.0 | 0.13 | 94 | 0.26 |
| 5 | swarm-sedge-mlp | 30 | 4.18 | 4.47 | 2049 | 2069 | 2044 | 6.0 | 2.0 | 0.35 | 239 | 0.52 |
| 10 | swarm-sedge10-mlp | 30 | 2.36 | 2.56 | 179 | 226 | 2068 | 11.0 | 2.0 | 1.57 | 735 | 1.17 |

**ทำไมจำนวน node ถึงมีผลต่อเวลารอ** orderer ตัด block เมื่อครบ **BatchTimeout 2s** หรือครบ **MaxMessageCount 10** tx แล้วแต่อย่างใดมาก่อน (`poc/sl-fabric/network/configtx.yaml`) ในหนึ่งรอบ node ทุกตัวส่ง SubmitUpdate พร้อมกัน แล้ว leader ส่ง RecordAggregation ตามหลัง: ที่ 3, 5 node ชุด update มีไม่ถึง 10 tx จึงต้องรอครบ timeout ก่อนตัด block และ aggregation รอ timeout อีกครั้ง (2 block ต่อรอบ ≈ 2 × 2s) ส่วนที่ 10 node ชุด update มี 10 tx ครบ MaxMessageCount พอดี orderer จึงตัด block ทันทีโดยไม่ต้องรอ timeout

ที่วัดได้ submit latency p50: 3 node = 2035 ms, 5 node = 2049 ms, 10 node = 179 ms → ตรงกับที่คาด: ชุดที่ใหญ่ที่สุดไม่ต้องรอ timeout

![E3b](figures/cost_e3b_scaling.png)

### 4.5 E3c: load curve ของ Fabric (`bench.py`)

วัด**คนเดียว**บนเครื่อง (มี `.alone-run`: ไม่มี process ของการทดลองอื่นรันอยู่ แต่ข้ามการตรวจความว่างของเครื่อง (`--skip-quiet-check`) เพราะแอปเดสก์ท็อปทั่วไปที่เปิดอยู่ทำให้ GPU เกินเกณฑ์ 10% เล็กน้อย ตัวเลข host CPU และ GPU จึงปนกับแอปเหล่านั้น ส่วน CPU ของ Fabric นับจาก Prometheus ของเครือข่ายเอง และเสร็จเมื่อ 2026-10-29T23:35:58) ไฟล์: tps-5: 2026-10-29 23:33, tps-20: 2026-10-29 23:34, tps-50: 2026-10-29 23:35

SubmitUpdate จาก 10 org สลับกัน ยิงแบบ open loop (transaction i ส่งที่เวลา i/TPS ไม่รอตัวก่อนหน้า) นาน 60 วินาทีต่อระดับ บน channel `swarm-bench-load` latency = ตั้งแต่ส่งจนได้คำตอบหลัง commit (client) และที่ gateway รายงาน (`latency_ms`)

| TPS ที่ยิง | tx | สำเร็จ | TPS ที่ได้ (ถึงคำตอบสุดท้าย) | TPS ใน window | latency p50 (ms) | p95 | p99 | max | gateway p50 (ms) | block | tx ต่อ block | CPU peer (CPU-s) | CPU net (CPU-s) | CPU orderer (CPU-s) | host CPU (%) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 5 | 300 | 100.0% | 5.0 | 5.0 | 1091 | 1952 | 1988 | 2061 | 1076 | 30 | 10.0 | 73 | 36 | 1.3 | 25 |
| 20 | 1200 | 100.0% | 20.0 | 19.8 | 386 | 609 | 632 | 654 | 370 | 120 | 10.0 | 159 | 125 | 4.7 | 37 |
| 50 | 3000 | 100.0% | 49.9 | 49.8 | 255 | 375 | 440 | 527 | 247 | 300 | 10.0 | 301 | 270 | 7.5 | 52 |

latency p50 **ลดลง**เมื่อโหลดสูงขึ้น (1,091 ms ที่ 5 TPS → 255 ms ที่ 50 TPS) เพราะ orderer ตัด block เมื่อครบ 10 tx หรือครบ BatchTimeout 2s แล้วแต่อย่างใดมาก่อน: เวลาที่ tx มาครบ 10 รายการ = 2 s ที่ 5 TPS, 0.5 s ที่ 20 TPS, 0.2 s ที่ 50 TPS เทียบกับ BatchTimeout 2s ยิ่งโหลดสูง block ยิ่งเต็มเร็ว tx จึงรอสั้นลง (คอลัมน์ tx ต่อ block คือค่าเฉลี่ยที่วัดได้) ที่โหลดต่ำค่า latency จึงชนเพดาน BatchTimeout ซึ่งเป็นพารามิเตอร์ของเครือข่าย ไม่ใช่ความสามารถของ peer

![E3c](figures/cost_e3c_load.png)

### 4.6 traffic ต่อรอบ: FL เทียบ SL

FL ตามสูตร Table 9 ของ Bilal et al.: ทุก client อัปโหลดและดาวน์โหลดโมเดลเต็ม = 2 · K · P · 4 bytes · SL ส่งระหว่าง node ตรงๆ leader ไม่ต้องส่ง update ของตัวเอง = 2 · (K − 1) · P · 4 bytes บน chain มีเฉพาะ hash กับ JSON metadata (ไม่มี weights) · ตัวเลขนับจาก record (ไม่ใช่ค่าที่วัดจากเครือข่าย เพราะทุก node อยู่ในโปรเซสเดียว)

| โมเดล | parameters | ขนาดโมเดล (KB) | FL (MB/รอบ) | SL นอก chain (MB/รอบ) | SL ÷ FL | SL บน chain: JSON metadata (bytes/รอบ) |
|---|---:|---:|---:|---:|---:|---:|
| MLP | 16,271 | 65 | 0.65 | 0.52 | 80% | 1,177 |
| 1D-CNN | 81,231 | 325 | 3.25 | 2.60 | 80% | 1,177 |
| BiLSTM | 62,991 | 252 | 2.52 | 2.02 | 80% | 1,195 |
| Transformer | 68,879 | 276 | 2.76 | 2.20 | 80% | 1,226 |

## 5. ตรวจน้ำหนักจาก ledger (on-chain weighting audit)

จุดประสงค์: ถ้า leader โกงน้ำหนัก ต้องจับได้ `audit.py` อ่าน update และ aggregation record ของทุกรอบของทุก run SL กลับมาจาก ledger (http://127.0.0.1:8899) แล้วคำนวณน้ำหนักเองจากค่าที่อยู่บน chain เทียบกับที่ record บอกว่าใช้ (ตรวจเมื่อ 2026-10-29 23:36:35, ใช้เวลา 13 วินาที, โฟลเดอร์ `results/runs`)

**189 run · 5,670 รอบ · 39,786 การตรวจ → ไม่ผ่าน 0**

| การตรวจ | คืออะไร | ผ่าน |
|---|---|---:|
| hash | hash ของโมเดลรวมบน chain = `global_hash` ของ record | 5,670/5,670 |
| leader | ผู้ปิดรอบคือ leader ที่คำนวณซ้ำเองจาก sha256("round-N:members") mod จำนวนสมาชิก | 5,670/5,670 |
| participants | update ของทุก node และรายชื่อผู้เข้าร่วมของ aggregation อยู่บน chain ครบ | 5,670/5,670 |
| samples | n_samples, class_counts, ขนาดโมเดลบน chain = ที่ node เทรนจริง | 5,670/5,670 |
| info | `info` ของ aggregation บน chain = `info` ใน record, tag ของ run และคะแนนของรอบตรงกัน | 5,670/5,670 |
| weights | น้ำหนักที่คำนวณซ้ำจากค่าบน chain = น้ำหนักที่ record บอกว่าใช้ | 5,670/5,670 |
| fl_equal_independent | FL-only ที่เทรนแยก (E3a) มี global_hash และ info เหมือน SL-only ทุกรอบ | 186/186 |
| fl_equal | record ของ FL ใน pass เดียวกันมี global_hash และ info เหมือนกันทุกรอบ | 5,580/5,580 |

สูตรที่คำนวณซ้ำ: FedAvg w ∝ n_k · Performance w ∝ val_f1 · KL α = 1/(1 + λ·KL) (λ = 1) · Trust T = αP + βC + γH (α, β, γ = 0.4, 0.4, 0.2; รอบแรก H = 0.5) · แล้วทุกแบบ normalise ให้รวมเป็น 1; median ไม่มีน้ำหนัก (ต้องเป็นลิสต์ว่าง) · C (consistency) ต้องใช้ weights ของโมเดลซึ่งไม่อยู่บน chain จึงอ่านจาก aggregation record แล้วตรวจแค่ว่าอยู่ใน [0, 1] และสอดคล้องกับ T และ w

| aggregation | run | รอบ | การตรวจ | ไม่ผ่าน | Δ weight สูงสุด (ค่าสัมบูรณ์) | รอบที่น้ำหนักตรงทุกบิต |
|---|---:|---:|---:|---:|---:|---:|
| FedAvg | 36 | 1,080 | 7,503 | 0 | 0.0e+00 | 1,080/1,080 |
| Performance | 30 | 900 | 6,330 | 0 | 0.0e+00 | 900/900 |
| KL | 30 | 900 | 6,330 | 0 | 0.0e+00 | 900/900 |
| Trust | 33 | 990 | 6,963 | 0 | 0.0e+00 | 990/990 |
| Coord-median | 30 | 900 | 6,330 | 0 | 0.0e+00 | 900/900 |
| Geo-median | 30 | 900 | 6,330 | 0 | 0.0e+00 | 900/900 |

leader หมุนเวียน (จำนวนรอบที่แต่ละ org ได้เป็นคนปิดรอบ):

| channel | org ใน swarm | org ที่เคยเป็น leader | รอบที่ปิด (ต่ำสุด-สูงสุด) |
|---|---:|---:|---:|
| swarm-sedge-bilstm | 5 | 5 | 30-45 |
| swarm-sedge-cnn | 5 | 5 | 405-459 |
| swarm-sedge-mlp | 5 | 5 | 64-85 |
| swarm-sedge-transformer | 5 | 5 | 29-48 |
| swarm-sedge10-mlp | 10 | 10 | 1-8 |
| swarm-sedge3-mlp | 3 | 3 | 7-14 |
| swarm-siomt-bilstm | 5 | 5 | 29-48 |
| swarm-siomt-cnn | 5 | 5 | 406-454 |
| swarm-siomt-mlp | 5 | 5 | 29-48 |
| swarm-siomt-transformer | 5 | 5 | 29-48 |

ทุกรอบผ่านทุกข้อ: น้ำหนักที่ใช้รวมโมเดลคำนวณซ้ำได้จากสิ่งที่อยู่บน ledger อย่างเดียว

## 6. ข้อจำกัด

- **เครื่องเดียว gateway เดียว** ทุก node อยู่ในโปรเซส Python เดียวบนเครื่องเดียว การส่ง weights แบบ peer-to-peer เป็นการส่งใน memory (นับ bytes ไว้แต่ไม่ได้วัดผ่านเครือข่าย) และ gateway ตัวเดียวถือ identity ของทุก org: ลายเซ็น, endorsement, การเลือก leader และการตรวจ hash เป็นของจริง แต่ผู้ทดลองคนเดียวควบคุมทุก org และ orderer ตัวเดียว (ไม่ทดสอบ fault tolerance ของ consensus)
- **signal ที่ใช้ถ่วงน้ำหนักเป็นค่าที่ node รายงานเอง** `val_f1`, `val_acc`, `kl` เซ็นโดย org ของ node และอยู่บน ledger ตรวจย้อนได้ว่าใครบอกอะไร แต่ตรวจไม่ได้ว่าจริงหรือไม่ (node ที่โกงรายงานค่าสูงได้) การตรวจที่ทำได้จึงเป็นว่า leader รวมตามค่าที่ประกาศจริงไหม ไม่ใช่ว่าค่านั้นซื่อสัตย์ไหม · ไม่มีการทดสอบ node ที่ส่ง weights ที่ถูกวางยา
- **เพดานระดับ packet ของ Edge-IIoTset** feature vector ของหลายคลาสเหมือนกันทุกตัวเลข (conflict share: Edge-IIoTset 10.2%, CICIoMT2024 23.9%) และแถว test ที่ vector เคยอยู่ใน pool: Edge-IIoTset 93.0%, CICIoMT2024 25.6% ผล macro-F1 บน test ทั้งหมดจึงวัดการจำบางส่วน รายงาน `test_unseen` คู่กันไว้ ไม่มี aggregation ใดแก้เพดานนี้ได้ (มาจากข้อมูล ไม่ใช่จากการเรียนแบบกระจาย)
- **การตีความสูตร weighting** เปเปอร์ให้สมการแต่ไม่ให้ทุกค่า ทุกข้อเลือกเป็นค่าคงที่ใน `weighting.py` (แก้ที่เดียว): Performance: เปเปอร์ IoT-FKGDL-SL ไม่ให้สูตร → w ∝ macro-F1 ของโมเดล local บน validation ของ node (ไม่คูณ n_k) · KL (BFLIDS): λ = 1 (เปเปอร์ไม่ระบุ), η = 1 (Eq. 5 ที่พิมพ์ไว้อ่านเป็น Eq. 4), P_i = label distribution ของ validation ของ node, P_t = ค่าเฉลี่ย class distribution ที่โมเดลรวมของรอบทำนายบนแถวเดียวกัน, ไม่คูณ n_k, ไม่ได้ทำ adaptive learning rate (Eq. 6) เพราะเป็นกฎของ local training · Trust (Kamran 2026): สมการเป็นรูปภาพ จึงตั้ง (α, β, γ) = (0.4, 0.4, 0.2), P = val accuracy, C = cosine ระหว่าง update ของ node กับ update เฉลี่ยของรอบ ตัดที่ศูนย์, H = T ของรอบก่อน (รอบแรก 0.5), ตัด participation frequency เพราะทุก node ส่งทุกรอบ · median ทั้งสองแบบไม่ถ่วงน้ำหนัก (เหมือนที่ EAI รัน) ผลของ aggregation จึงขึ้นกับการตีความเหล่านี้ด้วย
- **SL = FL ทุกบิต** ทั้งสองสถาปัตยกรรมเรียก `combine` เดียวกันด้วยค่าเดียวกัน ความต่างของ accuracy ในรายงานนี้จึงมาจาก aggregation เท่านั้น ไม่ใช่จากสถาปัตยกรรม สิ่งที่ SL เพิ่มคือใครเป็นผู้รวม, ร่องรอยบน ledger ที่ตรวจซ้ำได้ (หัวข้อ 5) และต้นทุนด้านเวลาและ resource (หัวข้อ 4)
- **seed เดียวใน E1/E2** ไม่มีช่วงความเชื่อมั่น ความต่างเล็กๆ ระหว่าง aggregation ต้องอ่านเทียบกับความผันผวนระหว่าง seed ของ E3a · E3a มีแค่ MLP + FedAvg/Trust บน Edge
- **E1/E2 ไม่ใช่ตัวเลข resource ที่สะอาด** รันหลาย lane พร้อมกันบนเครื่องเดียว (หัวข้อ 4) · cell ที่เป็นเวลา/resource ที่สะอาดคือ E3 เท่านั้น · ledger มีการเขียนจาก lane อื่นปนใน E1/E2 ด้วย
- **การตั้งค่าที่เลือกเอง** ขนาดชั้นของโมเดล (เปเปอร์ BFLIDS ให้เป็นรูป), 30 รอบ × 1 local epoch, งบข้อมูล 500k แถว/ชุด และ floor 3,000 แถวต่อคลาส เป็นค่าที่ตั้งเพื่อให้ grid รันจบในเวลา ไม่ได้จูนเพื่อให้ aggregation ใดชนะ
