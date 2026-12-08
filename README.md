> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# CryoArgon Recall (`cryo_argon_recall`)

光伏单晶硅厂高纯液氩杜瓦槽罐多路召回与氧氮杂气禁发联动引擎（Python 3.11 纯标准库后端服务）。

## 适用场景

在单晶拉晶炉区（CZ-Bay）连续投料与复投拉晶作业中，调度人员需要从高纯液氩杜瓦槽罐池中召回满足纯度（O2 / N2 / H2O ppm）、工作压力（MPa）、真空绝热夹层保持度及拉晶炉区配额约束的可用槽罐，同时自动拦截压力容器年检超期、年检区间重叠冲突、或 O2/N2/H2O 杂气超标的槽罐并出具可验证的禁发隔离单与供氩槽池。

## 目录结构

```text
├── configs/                  # 初始杂气/年检策略配置与液氩杜瓦槽罐台账种子
├── docs/                     # 工程设计文档 (DESIGN.md) 与数学/契约规格 (SPEC.md)
├── sample_data/              # 含脏请求、异常槽罐与评测分片的离线验证数据
├── src/cryo_argon_recall/    # 核心包（8 个独立领域子包 + WAL 持久层 + 编排/CLI/HTTP 服务）
└── tests/                    # unittest 单元测试与端到端集成测试
```

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 子命令

```bash
# 完整供氩召回与禁发联动演示
PYTHONPATH=src python3 -m cryo_argon_recall.cli demo

# 脏输入、超期重叠、杂气超标、只读回退与空集评测退化场景
PYTHONPATH=src python3 -m cryo_argon_recall.cli degraded

# 指定工艺需求召回供氩槽池
PYTHONPATH=src python3 -m cryo_argon_recall.cli recall --query "6N液氩 O2<=0.5ppm N2<=1.2ppm H2O<=0.8ppm 1.6MPa" --bay CZ-Bay-A --top-k 5

# 策略版本状态、发布与回滚
PYTHONPATH=src python3 -m cryo_argon_recall.cli policy status
PYTHONPATH=src python3 -m cryo_argon_recall.cli policy publish --expected-version 1 --max-o2-ppm 0.45 --version-label "2026.12-strict-o2"

# 离线召回排序评测
PYTHONPATH=src python3 -m cryo_argon_recall.cli eval --k 5
```

### 液氩调拨入口：出具炉区可发运槽罐名单（精排裁定）

```bash
# 按调拨单分片裁定：工艺单品级/最小容积硬门槛 + 工位接入压力窗口 +
# 晚到证书撤回溯及原验收时点禁发 + 多单并发按资料隔离；
# 产物写入 output/（bundle JSON、主单 JSON、中文 Markdown 名单与禁发明细、CSV）
PYTHONPATH=src python3 -m cryo_argon_recall.cli transfer-roster \
  --manifest sample_data/transfer_dispatch_20261208.json --out-dir output

# 单张调拨单 + 内联/指定工位接入依据
PYTHONPATH=src python3 -m cryo_argon_recall.cli transfer-roster \
  --order my_transfer_order.json --workstations configs/transfer_workstations.json \
  --output output/my_roster.json
```

裁定口径与场景分片见 [docs/TRANSFER_DESK.md](docs/TRANSFER_DESK.md)；HTTP 等价入口为 `POST /api/transfer/roster`。
2026-12-08 分片的主单 `TR-20261208-CZA-01` 裁定结果：可发运精排名单为 `DEWAR-AR-103`、`DEWAR-TR-201`、`DEWAR-AR-106`；`DEWAR-AR-101` 因晚到且已生效的证书撤回记录，在当前裁定与原验收时点（2026-12-01）复查中均禁发；并发单 `TR-20261208-CZA-02` 凭本单干净资料将同一槽罐排入精排，两单结果按各自资料指纹隔离。

### 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m cryo_argon_recall.server --host 0.0.0.0 --port 8000
```

或通过 Docker Compose 启动（容器内 8000 映射宿主机 20010）：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:20010/healthz
curl -s http://127.0.0.1:20010/routes
```
