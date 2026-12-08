# 液氩调拨裁定入口（Transfer Desk）契约说明

> 入口模块：`src/cryo_argon_recall/transfer_desk.py`
> CLI：`python -m cryo_argon_recall.cli transfer-roster --manifest sample_data/transfer_dispatch_20261208.json --out-dir output`
> HTTP：`POST /api/transfer/roster`
> 场景数据：`configs/transfer_workstations.json`（工位接入依据）、`sample_data/transfer_dispatch_20261208.json`（调拨单分片）
> 测试：`tests/test_transfer_desk.py`（18 个用例，覆盖四条裁定规则与并发隔离）

## 1. 业务问题与裁定原则

从液氩调拨入口向单晶拉晶炉区（CZ-Bay 工位）出具可发运槽罐名单时，存在四类必须同时满足的裁定约束：

1. **压力贴近工艺目标的准入两难**：工艺单给出目标压力（如 1.60 MPa），但槽罐实际压力允许围绕目标波动。若把目标值当成精确卡点（或用过紧的 ±ε 带），会漏掉实际可接驳的罐；若放宽到全厂政策安全带（`argon_policy.json` 的 `[0.6, 2.8] MPa`），又可能把工位入口调压阀/快速接头无法接收的罐放进名单，导致炉区接不上。
   - **裁定依据**：目标工位登记的「接入依据」`WorkstationBasis.inlet_pressure_min_mpa / max_mpa`（闭区间，来自 `configs/transfer_workstations.json`，含接头/阀组规格与依据编号）。
   - **裁定规则**：`inlet_min ≤ tank.pressure_mpa ≤ inlet_max` 才具备接入资格（原因码 `WORKSTATION_PRESSURE_NOT_CONNECTABLE`）；工艺目标压力只进入三路召回的压力适配通道与精排贴近度，**不做等值/紧带硬过滤**。
2. **工艺单硬门槛优先于分数**：工艺单显式要求的品级（如 `6N`，按 `6N > 5.5N > 5N` 序数比较）与最小有效容积（如 `VOL>=10m3`，Decimal 比较）是硬门槛，在融合排序之前裁定；不达标直接出局（`ORDER_GRADE_REQUIREMENT_NOT_MET` / `ORDER_MIN_VOLUME_NOT_MET`），无论召回融合分/IPS 去偏分多高。是否「显式要求」以结构化字段或词法 token（`PURITY_GRADE` / `VOLUME`）为准，词法器默认值不构成硬门槛。
3. **晚到证书撤回的溯及禁发**：调拨单资料包可携带 `CertificateRevocation`（撤回记录，含 `cert_id`/`tank_id`、`effective_from_utc`、`received_at_utc`）。撤回在裁定时点已生效（`adjudication_time ≥ effective_from`）且命中该罐任一年检证时，当前裁定与**原验收时点复查**都叠加 `CERTIFICATE_REVOKED` 并判禁发——即使原验收时点的半开年检区间与杂气门禁基线本为放行。尚未生效的撤回仅作提示（`REVOCATION_NOT_YET_EFFECTIVE`），不拦截。
4. **并发核验的按单资料隔离**：同一槽罐可能被多张调拨单并发核验，各单资料包不同（例如 A 单携带撤回记录、B 单为干净资料）。每条裁定结果都带 `order_id` 与本单资料指纹（订单要求 + 工位依据 + 全部罐资料 + 撤回记录的 SHA-256 前 16 位）；`adjudicate_order` 每次创建订单私有的词法器/门禁/排序器实例，不共享按 `tank_id` 的裁定缓存。共享的 `ImpurityPermitGateService` 缓存键也已扩展为包含槽罐全部裁决相关材料指纹（遥测 + 证书三元组），同一 `tank_id` 不同资料包不会命中彼此的旧裁定。

## 2. 处理流水线（单订单）

```text
TransferOrder（本单资料包：requirement + tanks + revocations + 时点）
  │  ① 资料指纹 fingerprint = SHA256(canonical(order materials + workstation basis))[:16]
  │  ② 词法归一（订单私有 Lexer，解析 raw_query 补全限值/目标；显式硬门槛以结构化字段为准）
  │  ③ 工位接入依据解析（workstation_id 优先，否则按 target_bay；缺失即 WORKSTATION_BASIS_NOT_FOUND 失败）
  │  ④ 逐罐裁定（收集全部原因，不短路）：
  │     a. 品级硬门槛 / 最小容积硬门槛
  │     b. 工位压力窗口（闭区间）
  │     c. 复用 impurity_permit_gate：年检半开区间、重叠冲突、O2/N2/H2O 订单收紧限、
  │        夹层真空、全厂政策压力带（订单私有 Gate 实例 + 材料指纹缓存键）
  │     d. 撤回记录匹配与生效判定；对 acceptance_time 再跑一次门禁基线并叠加撤回溯及结论
  │  ⑤ 幸存者集合 → CryoTankRecall 三路 Z-Score+RRF 融合 → VaporIpsRanker SNIPS 去偏重排
  │  ⑥ top_k 截断为 issued roster；全部罐裁定（含落选原因/验收复查证据）随结果返回
  │  ⑦ 产物：bundle JSON、主单 JSON、Markdown 名单+禁发明细、UTF-8-BOM CSV
```

`adjudicate_bundle` 对多订单使用 `ThreadPoolExecutor` 并发裁定（`--sequential` 可关）；`TransferDeskService` 自身无订单级可变状态，共享的召回器只读权重，可安全并发。

## 3. 2026-12-08 分片裁定结果（随仓库数据复算）

主调拨单 `TR-20261208-CZA-01`（目标工位 `WS-CZA-A1`，窗口 `[1.45, 1.80] MPa`，目标 1.60；硬门槛 6N / ≥10 m³；原验收 `2026-12-01T08:00Z`，裁定 `2026-12-08T08:00Z`）：

**可发运精排名单（3 罐，按 IPS 去偏分）**

| 名次 | 槽罐 | 品级 | 容积 | 压力(偏差) | 说明 |
|---:|---|---|---:|---:|---|
| 1 | `DEWAR-AR-103` | 6N | 15.0 | 1.80 (+0.20，窗口上界闭区间) | 台账 CZ-Bay-B，跨区调拨入 A；低曝光倾向经 IPS 去偏后居首 |
| 2 | `DEWAR-TR-201` | 6N | 12.0 | 1.66 (+0.06) | 贴近目标；±0.05 卡死目标会漏，工位窗口确认可接入 |
| 3 | `DEWAR-AR-106` | 6N | 11.0 | 1.72 (+0.12) | 台账 CZ-Bay-C，跨区调拨入 A |

**关键禁发/落选**

- `DEWAR-AR-101`（6N/12.5/1.65，本为 Bay-A 最优罐之一）：本单携带晚到撤回 `REV-20261207-INSP101A`（`INSP-101-A`，2026-12-05 生效、2026-12-07 14:20 补录）。当前门禁与原验收时点基线均放行，但撤回叠加后两处复查均判 `CERTIFICATE_REVOKED` → 禁发。
- `DEWAR-TR-203`：全通道评分最高但品级 5.5N < 6N → `ORDER_GRADE_REQUIREMENT_NOT_MET`。
- `DEWAR-TR-204`：6N 但容积 8.6 < 10 → `ORDER_MIN_VOLUME_NOT_MET`。
- `DEWAR-TR-202`：压力 2.05 在政策带内但超出工位窗口 → `WORKSTATION_PRESSURE_NOT_CONNECTABLE`。
- `DEWAR-AR-102`（5.5N）、`DEWAR-AR-104`（5N/8m³/杂气超标）、`DEWAR-AR-105`（5.5N/9.5m³/年检过期）、`DEWAR-AR-107`（5.5N/N2 超标）、`DEWAR-AR-108`（年检区间重叠）按既有门禁与硬门槛拦截。

并发核验单 `TR-20261208-CZA-02`（同一批台账、无撤回资料）：同一 `DEWAR-AR-101` 依本单干净资料进入精排第 2 名——与主单的禁发结论互不串用，两单指纹分别为 `23d166a9686c2c19` 与 `8c544ffb80f340b4`。

## 4. 扩展方式

- 新增工位：在 `configs/transfer_workstations.json` 的 `workstations` 追加窗口即可；HTTP 调用也可在请求体 `workstations` 内联。
- 新调拨场景：复制 `sample_data/transfer_dispatch_20261208.json` 结构，`orders[].tank_source="seed"` 复用台账，`extra_tanks` 放本单补充候选，`revocations` 放本单撤回记录。
- 程序化调用：`TransferDeskService().adjudicate_order(order, registry)` / `adjudicate_bundle(bundle)`，返回 `TransferRosterResult` / `TransferBundleResult`（均带 `to_dict()`）。
