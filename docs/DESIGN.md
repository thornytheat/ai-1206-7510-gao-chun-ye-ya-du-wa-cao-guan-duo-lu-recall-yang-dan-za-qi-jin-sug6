# 高纯液氩杜瓦槽罐多路召回与氧氮杂气禁发联动设计文档

## 1. 项目定位与核心目标

- **应用领域**：AI/ML - 搜索与推荐
- **工程定位**：面向光伏单晶硅拉晶车间的高纯液氩杜瓦槽罐多路召回、合规门禁拦截、IPS 曝光去偏重排、炉区槽位分配及策略版本联动引擎，采用 Python 3.11 纯标准库与 SQLite WAL 持久化实现。
- **目标场景**：单晶拉晶工艺员与液氩充装调度员提交杂气 ppm 与工作压力需求，系统在多路分数校准融合后剔除年检失效与杂气超标槽罐，消除历史排位曝光偏差并完成单批/混批一致打分，最终按拉晶炉区权重守恒配额生成供氩槽池与 SHA-256 哈希链禁发隔离单。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `argon_req_lexer` | 请求归一化、BOM/零宽清洗、O2/N2/H2O ppm 与 MPa 压力提取 | `POST /api/lexer/parse` / `CLI recall` | `src/cryo_argon_recall/argon_req_lexer/service.py` | `tests/test_argon_req_lexer.py` |
| `cryo_tank_recall` | 纯度真空夹层、路径运距容积、历史日蒸发率三路召回与 Z-Score+RRF 融合 | `POST /api/recall/fuse` | `src/cryo_argon_recall/cryo_tank_recall/service.py` | `tests/test_cryo_tank_recall.py` |
| `impurity_permit_gate` | 压力容器年检 UTC 半开区间 `[start, end)` 校验、重叠检测与杂气超标拦截 | `POST /api/gate/check` | `src/cryo_argon_recall/impurity_permit_gate/service.py` | `tests/test_impurity_permit_gate.py` |
| `vapor_ips_ranker` | IPS 曝光倾向去偏、平移 LogSumExp/Softmax 与批不变性评分 | `POST /api/ranker/score` | `src/cryo_argon_recall/vapor_ips_ranker/service.py` | `tests/test_vapor_ips_ranker.py` |
| `tank_quota_alloc` | 拉晶炉区槽位与液氩供气量最大余额法（Hamilton）分配 | `POST /api/alloc/assign` | `src/cryo_argon_recall/tank_quota_alloc/service.py` | `tests/test_tank_quota_alloc.py` |
| `argon_policy_vault` | SQLite WAL 乐观版本锁策略发布/回滚、`config_hash` 计算与失效广播 | `POST /api/policy/publish` / `CLI policy` | `src/cryo_argon_recall/argon_policy_vault/service.py` | `tests/test_argon_policy_vault.py` |
| `cryo_audit_ledger` | SHA-256 哈希链供氩/禁发台账、篡改核验与原子文件导出 | `GET /api/ledger/entries` / `POST /api/ledger/export` | `src/cryo_argon_recall/cryo_audit_ledger/service.py` | `tests/test_cryo_audit_ledger.py` |
| `argon_eval_suite` | 离线 MRR、NDCG@k、Recall@k 与空集/全负分桶安全统计 | `POST /api/eval/run` / `CLI eval` | `src/cryo_argon_recall/argon_eval_suite/service.py` | `tests/test_argon_eval_suite.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 异构三路召回量纲悬殊 | 运距或容积高尺度通道垄断总分，放大单路常数导致排序反转 | 对各通道先执行 Welford 均值/方差 Z-Score 校准，再与 RRF 秩融合组合 | `src/cryo_argon_recall/cryo_tank_recall/service.py` | `tests/test_cryo_tank_recall.py::TestCryoTankRecall::test_channel_scaling_invariance` |
| 槽罐年检有效期与跨时区边界 | `Z` 与 `+08:00` 混用及闭区间端点重复命中，或重叠年检证覆盖 | 统一转换至 UTC 并将有效期定义为半开区间 `[start, end)`，重叠证书显式拦截 | `src/cryo_argon_recall/impurity_permit_gate/service.py` | `tests/test_impurity_permit_gate.py::TestImpurityPermitGate::test_half_open_utc_and_overlap_conflict` |
| 极端打分 logits `±500` 上下溢 | 直接求 `exp(x)` 出现 `inf`/`nan` 导致权重崩溃 | 采用局部最大值平移 `max(x)` 归约，并与 50 位 `Decimal` 参考核对 | `src/cryo_argon_recall/vapor_ips_ranker/service.py` | `tests/test_vapor_ips_ranker.py::TestVaporIpsRanker::test_shifted_logsumexp_matches_decimal` |
| 动态补齐混批推理结果漂移 | `batch=8` 长短拼批时，短序列受 padding 或跨样本方差影响改变单条分值 | 推理期严格锁死逐样本统计量并在每一步透传显式掩码，pad 位不参与归一化 | `src/cryo_argon_recall/vapor_ips_ranker/service.py` | `tests/test_vapor_ips_ranker.py::TestVaporIpsRanker::test_batch_invariance_single_vs_padded_batch8` |
| 拉晶炉区配额舍入尾差 | 比例分配后各自四舍五入导致总槽位/总液量不守恒 | 使用 `Decimal` 精确配额计算与最大余额法分配余数，强制校验分配和守恒 | `src/cryo_argon_recall/tank_quota_alloc/service.py` | `tests/test_tank_quota_alloc.py::TestTankQuotaAlloc::test_hamilton_exact_conservation` |
| 并发换版与下游陈旧缓存复用 | 陈旧请求覆盖新策略，或规则更新后下游门禁/排序/台账仍返回旧结果 | `BEGIN IMMEDIATE` 校验 `expected_version` 单调递增，更新 `config_hash` 后向三模块广播失效 | `src/cryo_argon_recall/argon_policy_vault/service.py` | `tests/test_argon_policy_vault.py::TestArgonPolicyVault::test_stale_version_rejected_and_cache_invalidated` |
| 离线评测空相关集与全负分桶 | 无相关槽罐、空预测列表或全负例切片引发除零中断或指标失真 | 分离 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS`、`ALL_NEGATIVE_BUCKET` 计数与安全均值 | `src/cryo_argon_recall/argon_eval_suite/service.py` | `tests/test_argon_eval_suite.py::TestArgonEvalSuite::test_empty_and_all_negative_buckets` |

## 4. 核心一致性与工程不变式

- **依赖方向一致性**：8 个核心子包相互独立，仅经由公开 `contracts.py` / `service.py` 被顶层 `pipeline.py` 串联调度，无环依赖、无私有文件穿透。
- **版本单调与缓存联动**：SQLite WAL 下策略版本 `version_seq` 严格单调递增，任意发布或回滚变更均重算 SHA-256 `config_hash` 并同步清理 `impurity_permit_gate`、`vapor_ips_ranker` 与 `cryo_audit_ledger` 缓存槽位。
- **配额守恒与账链不可篡改**：拉晶炉区槽罐与体积配额严格满足 `sum(allocated) == total_supply`；哈希链台账每条记录均满足 `prev_hash[i] == entry_hash[i-1]`，导出采用临时文件写入 + `fsync` + `os.replace`。
- **只读与异常路径兜底**：当持久化 SQLite 路径位于不可写父节点或普通文件阻断路径时，存储层自动退化为内存模式并附带明确 `storage_mode="memory_fallback"` 与原因说明。

## 5. 当前范围与运行边界

- 全部算法、持久化、CLI 与 HTTP 服务基于 Python 3.11 标准库实现，零外部运行时依赖，支持在 `linux/arm64` 与 `linux/amd64` 容器离线运行。
- 当前版本针对单机单厂区调度规模设计，跨厂区多副本分布式协调不在单机 SQLite WAL 范围之内。
