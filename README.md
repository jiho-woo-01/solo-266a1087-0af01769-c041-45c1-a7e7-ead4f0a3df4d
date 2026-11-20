# 住户出行调查配权 API

基于 **FastAPI + SQLite + 原生 HiGHS 线性规划引擎** 的应答户权重校准服务，
支持 `docker compose` 一键启动。

## 业务规则

- 两份源表均可**整份换交**（历史版本保留，当前版本由指针切换）：
  - **应答名单**：唯一户号 `household_id`、区县 `district`、家庭人数档
    `size_band`、正数初始权重 `init_weight`；
  - **总体目标表**：两个维度（`district` / `size_band`）下各组的目标户数
    `target_count`。
- 配权时每户权重限制在初始权重的 **0.5～2 倍**。
- 两阶段字典序优化（均为线性规划）：
  1. **先**最小化两个维度所有组「加权户数 − 目标户数」的**绝对差之和**；
  2. **再**在保持第一阶段最优的前提下，最小化各户权重相对初始权重的
     **绝对改动之和**。
- 结果分两种：
  - **能配平**（绝对差之和为 0）：下游可领取**逐户权重**；
  - **不能配平**：不提供逐户权重，只给各组
    `difference = 加权户数 − 目标户数` 的差额，供调查员排查缺样。
- 异常均带原因：缺表、缺分组目标、求解失败分别返回明确错误码与说明。
- **配权期间允许换交**：换交失败（校验不过）保留原表与既有供数；
  换交成功后旧版结果立即停供，状态回到「待配权」，进行中的旧作业完成时
  其结果因版本过时而丢弃。
- 两表尚未齐备或当前版本尚未算完时返回「待配权 / 计算中」；
  所有结果查询都**附带两表版号**。

## 删组分析（留一抽样组）

调查员可提交**当前供数的已配平作业号**与**逐户出行记录**，评估
“去掉哪一个抽样组会明显改变公交出行分担率”。

- 出行记录**当版名单每户一行**：户号、抽样组 `sampling_group`、
  总出行次数 `total_trips`、公交次数 `transit_trips`；
  次数为非负整数，且 `transit_trips <= total_trips`。
- 抽样组数量（按记录中出现的不同取值计）须为 **2～8** 个。
- **全样本分担率**用正式权重直接计算：
  `Σ正式权重×公交次数 / Σ正式权重×总出行次数`。
- **每次只剔除一个抽样组**，对剩余户按原总体目标重新配权：
  1. 权重仍限制在各自初始权重的 0.5～2 倍；
  2. 沿用正式配权的总体目标（`district` / `size_band` 各组目标户数）；
  3. 先最小化各目标组「加权户数 − 目标户数」的绝对差之和（某个目标组
     被删空时仍按 `−目标户数` 计入）；再在保持该最优值的前提下，
     最小化剩余户权重相对**正式权重**的绝对改动之和。
- 报告内容（**只提供汇总，不返回逐户权重**）：
  - 全样本加权总次数、加权公交次数、公交分担率；
  - 每个抽样组一行：剔除后剩余户数、是否配平、各目标绝对差额之和、
    `district` / `size_band` 各目标差额（**配不平的情形才列出**）、
    加权总次数、加权公交次数、剔除后分担率、相对全样本的**百分点变化**；
  - 加权总次数为 0 时分担率标为**不可估**（`estimable: false`）；
  - 附原作业号 `job_id` 与两表版号 `respondent_version` / `target_version`。
- **快照隔离**：分析受理时即复制出行记录，并绑定当时的作业与两表版本；
  之后再换表或重新配权**无需等分析结束**，已受理的分析仍用原快照算完。
  分析不会改动正式配权结果。
- **失败不返回部分报告**：任一抽样组求解失败即整份分析标记 `failed`
  并给出 `error_reason`，不写入任何单组结果。

```bash
# 已配平后领取作业号
curl localhost:8000/weighting/status          # 记下 job_id

# 提交逐户出行记录（JSON，亦支持 CSV 上传 /analysis/jobs/csv）
curl -X POST "localhost:8000/analysis/jobs?job_id=1" \
  -H "Content-Type: application/json" \
  -d '{"records": [
        {"household_id": "H1", "sampling_group": "G1",
         "total_trips": 4, "transit_trips": 2}
      ]}'

# 查询报告（分析异步执行）
curl localhost:8000/analysis/1
curl localhost:8000/analysis/latest
```

## 启动

```bash
docker compose up -d --build
```

- 服务：`http://localhost:8000`
- 交互式文档（Swagger）：`http://localhost:8000/docs`
- 健康检查：`GET /health`
- SQLite 数据持久化在命名卷 `weighting-data`（容器内 `/data/weighting.db`）。

本地开发（Python 3.11）：

```bash
pip install -r requirements.txt
WEIGHTING_DB_PATH=./weighting.db uvicorn app.main:app --reload
```

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/tables/respondents` | 整份换交应答名单（JSON） |
| POST | `/tables/respondents/csv` | 整份换交应答名单（CSV 上传） |
| POST | `/tables/targets` | 整份换交总体目标表（JSON） |
| POST | `/tables/targets/csv` | 整份换交总体目标表（CSV 上传） |
| GET | `/tables/versions` | 查看两表当前版号与内容哈希 |
| POST | `/weighting/jobs` | 对当前两表版本发起配权（后台异步） |
| GET | `/weighting/status` | 查询状态（缺表/待配权/计算中/已配平/无法配平/失败） |
| GET | `/weighting/weights` | 配平后领取逐户权重（支持 `limit`/`offset`） |
| GET | `/weighting/differences` | 领取各组加权户数减目标户数的差额 |
| POST | `/analysis/jobs` | 提交逐户出行记录并受理删组分析（`job_id` 查询参数或请求体） |
| POST | `/analysis/jobs/csv` | 同上，CSV 上传（`job_id` 查询参数必填） |
| GET | `/analysis/latest` | 最近一次删组分析报告 |
| GET | `/analysis/{analysis_id}` | 指定删组分析报告 / 状态 |

JSON 请求体形如：

```json
{ "records": [
  {"household_id": "H0001", "district": "Dongcheng",
   "size_band": "S1", "init_weight": 1.0}
]}
```

```json
{ "records": [
  {"dimension": "district", "group_name": "Dongcheng", "target_count": 6.0},
  {"dimension": "size_band", "group_name": "S1", "target_count": 10.0}
]}
```

CSV 表头见 `examples/`：

```bash
curl -X POST http://localhost:8000/tables/respondents/csv \
  -F "file=@examples/respondents.csv"
curl -X POST http://localhost:8000/tables/targets/csv \
  -F "file=@examples/targets.csv"
```

## 典型流程

```bash
# 1. 换交两表（返回各自版号）
curl -X POST localhost:8000/tables/respondents/csv -F "file=@examples/respondents.csv"
curl -X POST localhost:8000/tables/targets/csv     -F "file=@examples/targets.csv"

# 2. 发起配权
curl -X POST localhost:8000/weighting/jobs

# 3. 轮询状态
curl localhost:8000/weighting/status

# 4a. 已配平 -> 逐户权重（响应含 respondent_version / target_version）
curl localhost:8000/weighting/weights

# 4b. 无法配平 -> 权重接口返回 409，改领差额
curl localhost:8000/weighting/differences
```

## 状态机与错误码

| HTTP / error 码 | 触发场景 |
| --- | --- |
| `409 missing_table` | 两表未齐备就发起配权或查询 |
| `409 missing_group_targets` | 名单中出现的区县/人数档在目标表中没有对应目标 |
| `409 weighting_in_progress` | 当前版本已有配权作业在跑，重复发起 |
| `409 not_ready` | 当前版本尚未算完（待配权/计算中），结果暂不可领 |
| `409 result_unavailable` | 无法配平时请求逐户权重，或作业计算失败；或正式作业未配平时发起删组分析 |
| `404 analysis_not_found` | 查询不存在的删组分析，或尚无任何分析 |
| `400 invalid_payload` | 换交 / 出行记录校验失败（空表、重复户号/分组、权重非正、目标为负、次数非整数或公交次数超过总次数、抽样组数量不在 2～8 个、作业号不是当前供数的已配平作业等） |

换交校验在写入前完成，失败时数据库指针不变，旧表与旧结果继续供数；
换交成功后版号前进，旧版权重/差额立即停供。

## 设计要点

- **不可变版本快照 + 当前版本指针**：每次换交写入新快照并在事务内翻转指针，
  历史版本保留可审计，失败回滚不影响在线数据。
- **结果与版本对绑定**：权重/差额按 `(respondent_version, target_version)`
  存储；后台作业落库前再次校验版本对仍为当前版本，换交导致的过期结果直接丢弃。
- **两阶段 LP（原生 HiGHS）**：用非负松弛对把绝对值线性化——
  组约束 `Σw − d⁺ + d⁻ = target`（差额即 `d⁺ − d⁻`），
  户改动用 `w − v ≤ ref`、`−w − v ≤ −ref`；
  第二阶段增加 `Σ(d⁺+d⁻) ≤ 第一阶段最优 + 容差` 锁定第一目标。
  正式配权取 `ref = 初始权重`，删组分析取 `ref = 正式权重`，
  两种情形都保持 0.5～2 倍初始权重边界不变。
- **分析快照独立于在线版本**：受理删组分析时复制出行记录并锁定作业号与
  两表版号，分析线程使用自己的连接按快照计算；主服务继续接受换表与配权。
- 3000 户规模端到端求解约 0.1 秒。

## 测试

```bash
pip install pytest httpx
pytest -q
```

覆盖：配平/不可配平两条结果路径、0.5～2 倍权重边界、两阶段最优性、
缺表与缺分组目标、换交失败保留供数、换交成功停供旧结果、
配权进行中换交的作业过期处理、CSV 上传与分页，以及删组分析：
正式作业前置条件与失效作业号、逐户记录与抽样组数量校验、全样本分担率、
逐组剔除重配权（沿用原目标、正式权重参照、初始权重边界）、
零分母不可估、快照跨换表完成、失败不返回部分报告等共 37 个用例。
