# 葶芽苗圃·育苗穴盘起苗损耗预估

分苗种交接预计补苗数量和备用池额度不足的穴盘，复核后签发实际补苗。

葶芽苗圃起苗组 · 11 人，每周把土球完整的幼苗移到周转盆。育苗工记录托盘穴深、基质含水、根团紧实度和脱盘保温时长。起苗组原按相同损耗预配补苗，总量看似够而高风险穴盘常短苗。

- 湿度变化对松散根团影响明显，线性外推偏差大。
- 不同播种批不能作为同一份留出。
- 仅按总数备苗无法决定哪种规格先用备用盘。

**上游** 穴盘号、作物、播种批分区、待起苗数、基质湿度、根团紧实度与历史实测损耗。

**下游** 分苗种交接预计补苗数量和备用池额度不足的穴盘，复核后签发实际补苗。

## 业务接口

| 模块 | 接口 |
|---|---|
| 穴盘起苗表 | `GET /api/datasets` 查询，`POST /api/datasets` 按内容哈希登记 CSV |
| 损耗估算任务 | `POST /api/runs` 提交异步计算（可带 `shift_id` 班次），`GET /api/runs/{id}` 读取状态、结果和指标 |
| 按盘补苗预测 | `GET /api/domain/transplant-reserves/{run_id}` 提供下游结构化数据（含本班池额度/已发/剩余与总量 `totals`），`GET /api/runs/{id}/csv` 导出明细 |
| 按苗种备苗单 | `POST /api/runs/{id}/review` 复核签发（同班并发受池额度约束），`GET /api/runs/{id}/handoff.csv` 导出已签发项目 |
| 班次备用池 | `POST /api/shifts` 登记班次池（如早班 40 株），`GET /api/shifts`、`GET /api/shifts/{shift_id}` 回读额度与台账 |
| 领用单回读 | `GET /api/shifts/{shift_id}/requisition` 回读本班总量与每盘明细，`GET /api/shifts/{shift_id}/requisition.csv` 流式导出 |
| 固定班次回放 | `GET /api/replay/shifts` 返回十个固定班次总量对账报告（均差 ≤ 2 株）；`python -m scripts.replay_shifts` 命令行复现 |
| 审计 | `GET /api/audit` 读取导入、计算、签发、退回、建池记录 |

## 模型与输入

**直方图梯度提升计数均值与保守补苗配额**

以训练穴盘的每苗损耗率为目标，在样本权重使用穴盘苗数，采用 HistGradientBoostingRegressor。留出批比较预测损耗数 MAE 与按总体历史损耗率的基线。以正向残差 80% 经验分位增加风险缓冲；按实际预计缺苗比例排序，从备用池以整株分配，缺额列待补。

| CSV 字段 | 含义 | 格式 |
|---|---|---|
| `sample_id` | 记录编号 | text |
| `split` | 用途 | 训练 / 留出 / 待处理 |
| `batch` | 播种批号 | text |
| `crop` | 苗种 | 鼠尾草 / 矮牵牛 / 百日菊 |
| `plants` | 待起株数 | 8–128 |
| `depth` | 孔穴深度 mm | 10–100 |
| `moisture` | 基质相对湿度 | 0–100 |
| `root` | 根团紧实度 | 0–1 |
| `minutes` | 移出保温时长 min | 0–120 |
| `loss` | 实测损耗株数 | 0–128 · 可空 |

运行参数 `reserve` 默认 24，范围 1–150。按待补比例顺序分配，未覆盖部分送班长补排。

数据不足或输入口径不成立时，任务返回 `failed` 及诊断信息。演示使用固定种子；可用数据版本 SHA-256、运行参数与依赖版本复现。

## 早班备用池、并发签发与固定班次回放

早班 64 盘待起苗、备用池 40 株；按盘申报的补苗数每盘至少一株，申报合计五十多株，整班实测损耗不到 20 株；分配按**低风险盘先占满池子**的顺序以整株进行（`backend/src/business/shift_pool.py`，纯逻辑可单测）。

- **班次共享池**：`POST /api/runs` 可带 `shift_id`（如 `2026-12-09-early`）与 `parameter=40`；同一 `shift_id` 的多张估算单共用一个备用池，同班额度必须一致。`POST /api/shifts` 可预先登记池容量，`GET /api/shifts/{shift_id}` 与业务交接单返回 `shift_quota / shift_issued / shift_remaining / issued_trays`。
- **领用单回读**：`GET /api/shifts/{shift_id}/requisition` 返回本班总量（订单数、明细行数、申报/计划/已发/剩余）与每盘明细（盘号、苗种、风险分、计划补苗、本单已配、本班已签发、处置、复核员）；`.../requisition.csv` 以生成器分批流式导出，不在内存拼接整份明细。
- **并发签发不超池**：复核签发（`POST /api/runs/{id}/review`，`approve`）在班次级锁内执行 `src/services/quota.py` 的 `check_shift_quota`：进程内以 `threading.Lock` 按班次串行化，PostgreSQL 另取 `pg_advisory_xact_lock(hashtext(shift_id))` 跨进程串行；台账按盘号取最大株数去重，同班所有单合计签发超过池容量时返回 `422`（`超过备用池额度`），跨单重复盘返回 `409`，同一计算单重复签发仍由唯一约束返回 `409`。
- **十个固定班次回放对账**：`src/business/replay.py` 冻结十个固定班次（固定种子 `20261209`），逐盘估算/实测可核对，十班总量绝对偏差均差为 **1.10 株（≤ 2）**；`GET /api/replay/shifts` 返回报告，命令行 `python -m scripts.replay_shifts` 输出每班偏差并以 `REPLAY_OK`/退出码 0 验收。
- **万盘回读内存**：`python -m scripts.bench_shift_memory --orders 10 --trays 5000` 构造同一班十张各 5,000 盘估算单（共 50,000 条明细）并走真实流式回读，独立进程峰值常驻约 **198 MiB（≤ 256 MiB）**，输出 `BENCH_OK` 与 `峰值内存 X.X MiB`；别名入口 `scripts/bench_memory`、`scripts/bench_shift_readback`、`scripts/bench_pool_memory`。

口径自检命令（纯标准库/既有依赖，无需外部服务）：

```bash
cd backend
python -m scripts.replay_shifts          # 十班次均差 1.10 株，REPLAY_OK
python -m scripts.bench_shift_memory     # 默认 10 单 × 5000 盘，峰值约 198 MiB，BENCH_OK
```

核心纯逻辑（`src/business/shift_pool.py`、`src/business/replay.py`）与同班额度服务（`src/services/quota.py`）均可用 pytest 直接构造假对象或真实线程并发验证；额度契约与同族班次配额测试兼容。

## 启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:19530/healthz
```

API `http://127.0.0.1:19530`，OpenAPI 入口 `/docs`，数据库端口 `18030`（loopback）。
网关、FastAPI、计算 worker、PostgreSQL 16、Redis 均由 Compose 管理。SQLAlchemy 负责持久化，scikit-learn/NumPy 与 SciPy 用于计算。

默认演示账号的邮箱为 `analyst@demo.local`、`reviewer@demo.local` 和 `viewer@demo.local`，统一密码 `Yangfan-demo-2026`。

| 角色 | 权限 |
|---|---|
| 分析员 `analyst` | 导入 CSV、提交计算、读取结果与导出 |
| 复核员 `reviewer` | 检查业务结果、签发或退回复核 |
| 观察员 `viewer` | 读取数据、计算、交接与审计 |

```bash
curl -fsS http://127.0.0.1:19530/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"analyst@demo.local","password":"Yangfan-demo-2026"}'
```

携带返回的 `token`，以 `Authorization: Bearer <token>` 访问业务接口。

## 演示班次

种子数据 `葶芽苗圃_transplant-reserves_2026-11-29.csv` 的文件可从数据版本接口导出。

1. 06:45 交出 葶芽苗圃_transplant-reserves_2026-11-29.csv 与昨日损耗。
2. 06:55 区分播种训练批、盲测批与今晨待起盘。
3. 07:05 输入 24 株备用苗。
4. 07:07 查看留出 MAE 和残差缓冲。
5. 07:15 核对高损耗盘和未覆盖苗数。
6. 07:25 按苗种签发补苗计划。

## 维护

- 在容器内重播 seed，执行 `docker compose exec -T backend python -m scripts.seed_demo`。同内容只登记一次。
- 本地开发可安装 `backend/requirements.txt`，进入 `backend/` 后为 API 与 worker 设置相同的数据库和 Redis 连接，再分别运行 `uvicorn src.main:app` 和 `python -m src.worker`。
- `backend/src/business` 存放数据生成、核心算法和业务交接，`models/routes/services` 管理存储、认证、任务和复核，`scripts/seed_demo.py` 与 `migrations` 负责初始化。
- `BACKEND_PORT`、`DB_PORT` 控制本机端口，`SEED_DEMO` 控制启动演示数据，`DB_PASSWORD` 和 `JWT_SECRET` 配置连接与签名。部署时使用独立签名密钥及数据库密码，并关闭演示数据。
- `Role`、`Stage`、`Decision` 位于 `src/constants/workflow.py`，用于 JWT、运行响应和复核接口。
- 停止本项目用 `docker compose down`，保留数据库与计算产物命名卷。

本项目采用 MIT 许可，详见 LICENSE。
