# 技术规格与数据契约 (`SPEC.md`)

## 1. 数据类型与单位规范

| 字段 | 类型 | 标准单位 | 精度与边界约定 |
|---|---|---|---|
| `o2_ppm`, `n2_ppm`, `h2o_ppm` | `float` / `Decimal` | ppm (体积百万分比) | 非负；`ppb` 输入按 `× 0.001` 换算，`%` 输入按 `× 10000` 换算 |
| `pressure_mpa` | `float` | MPa (表压) | `bar` 按 `× 0.1`、`kPa` 按 `× 0.001`、`psi` 按 `× 0.00689476` 换算 |
| `jacket_vacuum_pa` | `float` | Pa (绝压) | 真空绝热夹层封口真空度；越小绝热性能越优 |
| `boiloff_rate_pct_day` | `float` | %/day | 日静态蒸发率，取值范围 `[0.0, 100.0)` |
| `volume_m3` | `Decimal` | m³ | 液氩有效装液量，默认量化步长 `0.1` m³ |
| `valid_from_utc`, `valid_until_utc` | `datetime` (UTC) | ISO-8601 UTC | 半开区间 `[valid_from_utc, valid_until_utc)` |

## 2. 核心算法数学定义

### 2.1 三路异构召回融合 (`cryo_tank_recall`)

对候选槽罐集合 $\{t_1, \dots, t_n\}$，分别计算三个异构通道原始分：
1. **纯度与真空夹层通道** $s_{\text{purity}}(t)$：结合纯度余量 $\Delta_{\text{imp}}$ 与真空夹层保持度 $-\log_{10}(\max(p_{\text{vac}}, 10^{-4}))$。
2. **运距与液量匹配通道** $s_{\text{route}}(t)$：结合槽罐至目标拉晶炉区路程衰减、压力适配与有效液量充裕度。
3. **历史蒸发率稳定通道** $s_{\text{boiloff}}(t)$：结合历史日蒸发率与热漂移稳定性指标。

每个通道 $c \in \{1, 2, 3\}$ 使用 Welford 单趟归约计算均值 $\mu_c$ 与标准差 $\sigma_c$，执行 Z-Score 校准（$\sigma_c < \epsilon$ 时校准分为 $0.0$）：

$$z_c(t) = \frac{s_c(t) - \mu_c}{\max(\sigma_c, \epsilon)} \cdot \mathbb{I}[\sigma_c \ge \epsilon]$$

同时按通道内部降序位次 $r_c(t) \in \{1, \dots, n\}$ 计算 RRF 分数：

$$\text{RRF}(t) = \sum_{c=1}^{3} \frac{w_c}{k_{\text{rrf}} + r_c(t)}, \quad k_{\text{rrf}} = 60$$

融合总分结合校准 Z-Score 均值与 RRF 秩分：对任意单通道施加正常数缩放 $\alpha \cdot s_c(t)$（$\alpha > 0$），$z_c(t)$ 与 $r_c(t)$ 均保持不变，排序严格不变。

### 2.2 平移 LogSumExp、IPS 去偏与批不变性 (`vapor_ips_ranker`)

- **平移稳定 LogSumExp / Softmax**：对任意向量 $x = (x_1, \dots, x_m)$ 与温度 $T > 0$，令 $x' = x / T$，$m^* = \max_j x'_j$：
  $$\text{LogSumExp}(x') = m^* + \ln \sum_{j=1}^{m} \exp(x'_j - m^*)$$
  在极端输入 $x'_j \in [-500, +500]$ 下，相对 50 位精度 `Decimal` Oracle 最大绝对误差 $< 10^{-6}$。
- **IPS 曝光倾向去偏**：对历史展示位 $p_j$ 与位置倾向函数 $e(p_j) \in [e_{\min}, 1.0]$，逆倾向权重为 $w_j = 1 / \max(e(p_j), e_{\min})$，可选自归一化（SNIPS）以抑制长尾方差膨胀。
- **批不变性约束**：批处理接口 `score_batch(items, masks)` 对每个样本独立执行逐样本特征归一化与有效位掩码 Softmax；填充位（`mask == 0`）赋 $-\infty$ 并在求和前屏蔽，确保 `batch=1` 单条推理与 `batch=8` 混长短补齐批推理逐元素误差 $< 10^{-6}$。

### 2.3 Hamilton 最大余额配额分配 (`tank_quota_alloc`)

给定可用总槽位数 $Q \in \mathbb{Z}_{\ge 0}$（或量化体积单位总份数）及各拉晶炉区需求权重 $w_b > 0$：
1. 计算精确配额 $q_b = Q \cdot \frac{w_b}{\sum_j w_j}$（使用 `Decimal` 运算）。
2. 向下取整初分配 $a_b^{(0)} = \lfloor q_b \rfloor$，计算余额 $r_b = q_b - a_b^{(0)}$ 与待分余数 $R = Q - \sum_b a_b^{(0)}$。
3. 按 $(r_b \text{ 降序}, w_b \text{ 降序}, \text{bay\_id 升序})$ 将 $R$ 个单位逐一补齐，保证：
   $$\sum_b a_b = Q$$

### 2.4 离线评测指标与空集语义 (`argon_eval_suite`)

- `EMPTY_RELEVANT_SET`：标准相关集合为空时不计入可命中分母，单独计入 `empty_relevant_count`，返回安全状态码 `EMPTY_RELEVANT_SET`。
- `EMPTY_PREDICTIONS`：预测列表为空时 MRR=0.0、NDCG@k=0.0、Recall@k=0.0，计入 `empty_predictions_count`。
- `ALL_NEGATIVE_BUCKET`：切片内所有查询相关集全空或零命中时单独标注 `ALL_NEGATIVE_BUCKET`，避免 `ZeroDivisionError` 或虚高汇总。

## 3. 退化与异常原因码

| 原因码 | 触发模块 | 语义 |
|---|---|---|
| `INSPECTION_WINDOW_EXPIRED` | `impurity_permit_gate` | 评估时刻不在半开年检区间 `[valid_from_utc, valid_until_utc)` 内 |
| `OVERLAP_INSPECTION_CONFLICT` | `impurity_permit_gate` | 同一槽罐存在多张时间重叠的有效年检凭证 |
| `IMPURITY_O2_EXCEEDED` | `impurity_permit_gate` | 氧含量 ppm 超出当前激活策略上限 |
| `IMPURITY_N2_EXCEEDED` | `impurity_permit_gate` | 氮含量 ppm 超出当前激活策略上限 |
| `IMPURITY_H2O_EXCEEDED` | `impurity_permit_gate` | 水分含量 ppm 超出当前激活策略上限 |
| `VACUUM_JACKET_DEGRADED` | `impurity_permit_gate` | 真空绝热夹层压力超出策略允许上限 |
| `STALE_VERSION_CONFLICT` | `argon_policy_vault` | 发布/回滚携带的 `expected_version` 与库内当前版本号不一致 |
| `LEDGER_HASH_MISMATCH` | `cryo_audit_ledger` | 台账链式 SHA-256 校验失败 |
| `STORAGE_MEMORY_FALLBACK` | `permit_wal_db` | SQLite 路径不可写或被阻断时自动回退内存模式 |
| `ORDER_GRADE_REQUIREMENT_NOT_MET` | `transfer_desk` | 工艺单显式要求的品级序数低于槽罐品级（硬门槛，先于评分） |
| `ORDER_MIN_VOLUME_NOT_MET` | `transfer_desk` | 工艺单显式要求的最小有效容积大于槽罐装液量（硬门槛，先于评分） |
| `WORKSTATION_PRESSURE_NOT_CONNECTABLE` | `transfer_desk` | 槽罐压力落在目标工位登记的接入压力闭区间之外（工位接入依据，而非工艺目标紧带或政策安全带） |
| `CERTIFICATE_REVOKED` | `transfer_desk` | 本单资料包中已生效的证书撤回记录命中该罐年检证；当前裁定与原验收时点复查均禁发（溯及效力） |
| `REVOCATION_NOT_YET_EFFECTIVE` | `transfer_desk` | 撤回记录生效时间晚于裁定时点，仅作提示不拦截 |
| `WORKSTATION_BASIS_NOT_FOUND` | `transfer_desk` | 调拨单目标工位/炉区缺少可用的接入压力依据，拒绝放宽裁定 |

## 4. 调拨裁定入口的按单隔离契约 (`transfer_desk`)

- 每张调拨单 `TransferOrder` 持有独立资料包（工艺要求、槽罐台账快照、撤回记录、验收/裁定时点），结果携带 `order_id` 与资料指纹 `fingerprint = SHA-256(canonical(order materials + workstation basis))[:16]`。
- 压力准入以工位窗口 `[inlet_pressure_min_mpa, inlet_pressure_max_mpa]` 闭区间为准；工艺目标压力仅用于通道打分与排序贴近度。
- 品级/最小容积为显式硬门槛，在三路融合与 IPS 重排之前剔除。
- 撤回语义：`adjudication_time >= effective_from_utc` 时撤回生效；对 `acceptance_time_utc` 的复查在门禁基线之上叠加 `CERTIFICATE_REVOKED`，终态为禁发。
- 并发：`adjudicate_order` 使用订单私有的 lexer/gate/ranker；共享门禁缓存键包含槽罐材料指纹（遥测与证书三元组），同一 `tank_id` 的不同订单资料不会复用彼此裁定。
