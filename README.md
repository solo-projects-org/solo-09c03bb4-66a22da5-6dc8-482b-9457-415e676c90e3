# 共享单车骑行耗时对比 · FastAPI 供数 / 试算 / 签发服务

研究组需要比较共享单车**从不同地点出发**的骑行耗时。本项目提供一个 FastAPI 数据服务，覆盖：

1. 按 **UTC 日**导入或**整份替换**行程 CSV（每趟含骑行者号、出发站、所属片区、出发时刻、耗时）；
2. 试算：地点口径选 **出发站或所属片区**，时段粒度选 **15 分钟或整小时**；按 `(地点, 时段)` 分组，
   **不同骑行者少于 5 名的组整组剔除**，返回每组统计以及**保留 / 剔除行数**；
3. 选定一次试算**签发** CSV，包内每趟**只有 `location,time_slot,duration_seconds` 三列**；
4. 制包在后台进行，**制包期间仍可换表**；同日换表若**先于签发生效**，旧试算自动作废、必须重做，
   旧签发失败且**不产生可下载包**；
5. **每个数据日只签发一份成功包**，凭包号可反复**重取原件**；
6. 提供 **Docker Compose** 启动方式与三套随附请求/演示（自动断言脚本、REST Client 请求集、curl 脚本）。

---

## 一、快速开始

### 方式 A：Docker Compose（推荐交付方式）

```bash
docker compose up --build        # 启动 API，监听 http://localhost:8000
# 交互式文档：http://localhost:8000/docs
# 健康检查：  curl http://localhost:8000/health
```

数据（SQLite、原始 CSV、签发包）保存在 Compose 命名卷 `bike-data:/data` 中，重建容器不丢。
制包窗口默认 `PACKAGING_DELAY_SECONDS=2.0`，以便稳定复现“制包期间换表”的竞态。

容器内一键跑完整演示（含 52 项断言与换表竞态）：

```bash
docker compose --profile demo run --rm demo
```

宿主机上也可以直接跑（仅用 Python 标准库）：

```bash
python3 demo/demo.py                 # 默认 http://127.0.0.1:8000
BASE_URL=http://localhost:8000 python3 demo/demo.py
```

### 方式 B：本地虚拟环境（本仓库自测所用方式）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt        # 或 uv pip install -r requirements.txt
PACKAGING_DELAY_SECONDS=2.0 DATA_DIR=./data \
  .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

运行自动化测试：

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -v
```

> 说明：本次交付所在的沙箱**没有安装 Docker / 没有 Docker 守护进程**（`docker: command not found`），
> 因此 Compose 配置未能在本机实际 `up`；但已用与 Dockerfile 相同的 Python 3.11 和同一套依赖，
> 以完全相同的 `uvicorn app.main:app` 命令在本地实测通过（见“六、实测结果”）。

---

## 二、输入 CSV 约定

规范表头（英文）：

```csv
rider_id,station,district,departure_at,duration_seconds
R001,东湖站,东湖片区,2026-11-15T08:02:10Z,420
```

| 列 | 含义 | 规则 |
|---|---|---|
| `rider_id` | 骑行者号 | 非空；组内按去重计数 |
| `station` | 出发站 | 非空，地点口径 `station` |
| `district` | 所属片区 | 非空，地点口径 `district` |
| `departure_at` | 出发时刻 | ISO 8601；`Z`/`+00:00` 或 naive（按 UTC）均可；支持 `2026-11-15 08:02:10`、`2026/11/15 08:02` 等；其 **UTC 日期必须等于 URL 中的日期** |
| `duration_seconds` | 耗时 | 非负数字（秒）；也接受 `mm:ss`、`hh:mm:ss`、`12分30秒`/`45s` 等写法 |

- 表头同时接受中文别名：`骑行者号`、`出发站`（`出发站点/站点`）、`所属片区`（`片区`）、
  `出发时刻`（`出发时间`）、`耗时(秒)`（`骑行耗时/时长`）；
- 编码支持 UTF-8（含 BOM）与 GB18030（Excel 导出的中文 CSV）；
- **整份校验、原子替换**：任一行出错（缺列、日期不属于该 UTC 日、耗时非法等）返回 `400 CSV_INVALID`
  并附行号与原因，**现有表与文件保持不变**；全部通过后才在一个 SQLite 事务内覆盖当日数据，
  `revision` 加 1，并把该日所有旧试算标记为 `stale`。

仓库自带可直接使用的样例（由 `demo/sample_data.py` 生成到 `demo/data/`）：

- `day_happy_2026-11-15.csv`：27 行，设计为站×15m 试算 **保留 20 / 剔除 7**；
- `day_race_v1_2026-11-16.csv`：7 行，**保留 5 / 剔除 2**；
- `day_race_v2_2026-11-16.csv`：换表后的 13 行，**保留 11 / 剔除 2**；
- `day_bad_2026-11-17.csv`：含日期越界行，用于演示 `400`。

---

## 三、核心业务规则与签发状态机

### 试算

`POST /api/trials`：

```json
{"date": "2026-11-15", "location_type": "station", "bucket_minutes": 15}
```

- `location_type`：`station`（出发站）或 `district`（所属片区）；
- `bucket_minutes`：`15`（对齐到 `00/15/30/45`）或 `60`（对齐到整点）；时段标签为 UTC 起点，
  如 `2026-11-15T08:15:00Z`；
- 分组键 = `(地点, 时段起点)`；组内统计 `row_count`、`distinct_riders`、
  耗时 `sum/avg/median/min/max`；
- **`distinct_riders < 5` 的组整组剔除**（该组所有行都不进签发包）；
- 返回 `total_rows / retained_rows / removed_rows`（三者满足
  `retained + removed = total`）、每组明细与 `stale` 标记；
- 试算创建时快照当时的 `dataset.revision` 与保留行明细（`rows_json`），之后换表不影响已存试算，
  但会令其 `stale=true`。

### 签发与制包（重点竞态语义）

```
POST /api/trials/{trial_id}/issue
   │  校验：试算存在、未 stale、revision == 当前表 revision
   │  校验：该日无 packaging 中的包、无 succeeded 包
   ▼
202 { package_id: "PKG-YYYYMMDD-XXXXXXXX", status: "packaging", poll_url }
   │  后台任务 run_packaging（延迟 PACKAGING_DELAY_SECONDS 模拟制包窗口）
   │  ┌──────────────────────────────────────────────┐
   │  │ 制包期间：PUT /api/days/{date}/dataset 可随时换表（不持锁、不阻塞）│
   │  └──────────────────────────────────────────────┘
   ▼
提交前再次比对 revision：
  ├─ 一致 → 生成三列 CSV → 临时文件 + os.replace 原子发布 → issue=succeeded
  │         GET /api/packages/{id}/download 可下载（凭包号重取原件）
  └─ 不一致（换表先于签发生效）→ issue=failed /
        DATASET_CHANGED_DURING_PACKAGING，旧试算置 stale，不写包文件
        GET 下载 → 404 ISSUE_FAILED_NO_PACKAGE（签发失败没有新包可下载）
        客户端必须基于新表重新 POST /api/trials，再签发新包
```

其他保证：

- **每个数据日至多一份成功包**：SQLite 部分唯一索引
  `UNIQUE(date) WHERE status='succeeded'` + 签发前检查，重复签发返回
  `409 DAY_ALREADY_ISSUED` 并在 `details.package_id` 给出已有包号；
  同一日同时只允许一个 `packaging` 包（部分唯一索引兜底并发）；
- 失败包不占用当日名额：竞态失败后，用新试算签发可成功，成为该日唯一成功包；
- 下载接口对 `packaging` 返回 `409 PACKAGE_NOT_READY`，对 `failed/不存在` 返回 `404`；
- 包文件为 UTF-8（带 BOM，Excel 可直接打开中文），表头固定
  `location,time_slot,duration_seconds`，并记录 SHA-256 与字节数。

---

## 四、API 一览（前缀 `/api`，交互式文档 `/docs`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/` | 服务与端点清单 |
| PUT | `/api/days/{date}/dataset` | 导入/整份替换当日 CSV（请求体即 CSV 文本，`Content-Type: text/csv`） |
| POST | `/api/days/{date}/dataset/upload` | 同上，multipart 上传（字段 `file`） |
| GET | `/api/days/{date}` | 数据日元数据（revision、行数、sha、试算/包数量、当日成功包） |
| GET | `/api/days/{date}/dataset` | 取回当前生效的原始 CSV |
| DELETE | `/api/days/{date}` | **演示/维护用**：清除该日表、试算、签发记录与文件（脚本幂等重置用） |
| POST | `/api/trials` | 创建试算（body：`date/location_type/bucket_minutes`） |
| GET | `/api/trials/{trial_id}` | 试算详情（含分组统计、`stale`） |
| GET | `/api/days/{date}/trials` | 某日全部试算 |
| POST | `/api/trials/{trial_id}/issue` | 选定试算签发（`202` + 包号，后台制包） |
| POST | `/api/issues` | 等价签发，body `{"trial_id": ...}` |
| GET | `/api/issues/{package_id}` | 轮询签发状态 |
| GET | `/api/packages/{package_id}` | 包元数据（同状态接口） |
| GET | `/api/packages/{package_id}/download` | **凭包号重取原件 CSV**（仅 succeeded） |
| GET | `/api/days/{date}/issues` | 某日全部签发记录 |

错误响应统一为 `{"error": {"code": ..., "message": ..., "details": ...}}`，
常见码：`CSV_INVALID(400)`、`INVALID_DATE(400)`、`DATASET_NOT_FOUND(404)`、
`TRIAL_NOT_FOUND(404)`、`PACKAGE_NOT_FOUND(404)`、`ISSUE_FAILED_NO_PACKAGE(404)`、
`PACKAGE_NOT_READY(409)`、`TRIAL_STALE(409)`、`ISSUE_IN_PROGRESS(409)`、
`DAY_ALREADY_ISSUED(409)`、`REQUEST_VALIDATION_FAILED(422)`。

### 手动调用示例

```bash
# 1) 导入
curl -X PUT http://localhost:8000/api/days/2026-11-15/dataset \
  -H 'Content-Type: text/csv; charset=utf-8' \
  --data-binary @demo/data/day_happy_2026-11-15.csv

# 2) 试算（站 × 15 分钟）
curl -X POST http://localhost:8000/api/trials -H 'Content-Type: application/json' \
  -d '{"date":"2026-11-15","location_type":"station","bucket_minutes":15}'

# 3) 签发（把 <trial_id> 换成上一步返回值）
curl -X POST http://localhost:8000/api/trials/<trial_id>/issue

# 4) 轮询 + 凭包号下载
curl http://localhost:8000/api/issues/<package_id>
curl -OJ http://localhost:8000/api/packages/<package_id>/download
```

---

## 五、随附演示材料

| 文件 | 用途 |
|---|---|
| `demo/demo.py` | **主演示**：纯标准库端到端脚本，52 项断言；覆盖正常流、两种口径、三列校验、单日一份、**制包中换表竞态**、失败无包、旧试算 stale/拒绝签发、重做签发成功、非法 CSV/参数。退出码非 0 即有检查失败 |
| `demo/requests.http` | VS Code REST Client / JetBrains HTTP Client 请求集，含内联样例 CSV 与完整竞态手动步骤 |
| `demo/curl_demo.sh` | 可直接 `bash demo/curl_demo.sh` 的 curl 走查（自动生成样例、提取 ID、轮询、校验 404 与新包内容） |
| `demo/sample_data.py` | 确定性样例数据与期望计数的唯一来源，可生成 `demo/data/*.csv` |
| `tests/test_api.py` + `tests/conftest.py` | pytest 套件（8 个用例，TestClient + 真实后台 worker） |

`demo/demo.py` 的竞态步骤时序：签发请求返回包号后**立即** PUT v2 换表（实测换表请求约 6–14 ms，
而制包窗口 2 s），随后轮询旧包至 `failed/DATASET_CHANGED_DURING_PACKAGING`，
验证下载 404、旧试算 `stale=true`、直接重签旧试算 `409 TRIAL_STALE`，
再用 v2 新建试算（保留 11/剔除 2）签发成功并核对包内容。

---

## 六、交付前核对与实测结果

### 静态/构建核对

- 全部 Python 代码通过 `python -m compileall app demo tests`；
- `docker-compose.yml` 通过 YAML 解析，服务 `bike-api`（端口 8000、`DATA_DIR=/data`、
  `PACKAGING_DELAY_SECONDS=2.0`、命名卷 `bike-data`、健康检查）与可选 `demo` profile 服务结构正确；
- 依赖固定于 `requirements.txt`：`fastapi==0.115.6`、`uvicorn==0.34.0`、`python-multipart==0.0.20`
  （实测解析到 pydantic 2.14.4，兼容）。

### 自动化测试（本地 venv，Python 3.11.2）

```
$ .venv/bin/python -m pytest tests/
........                                                                 [100%]
8 passed in 0.56s
```

覆盖：健康/文档；非法 CSV（日期越界、缺列、坏日期路径）400 且原表不动；
happy 样例 27 行 → 站/15m 保留 20 剔除 7、分组与统计正确；片区/小时合并桶正确；
换表 revision+1 且旧试算 stale；正常签发→下载三列 20 行→重复重取字节一致→同日重签 409；
**直接构造 packaging 记录后换表再执行 worker**：旧包 failed/`DATASET_CHANGED...`、
磁盘无包文件、下载 404、旧试算 stale、重签 409、基于 v2 重做签发成功且当日仅一份成功包；
multipart 上传 + 中文表头 + `12:30`→750 秒解析；DELETE 清库删文件。

### 真实 HTTP 端到端（uvicorn 实进程，`PACKAGING_DELAY_SECONDS=2.0`，全新 `./data`）

```
$ .venv/bin/python demo/demo.py
共 52 项检查：通过 52，失败 0
演示包号：HAPPY=PKG-20261115-7DB7FA48 | RACE_OLD(failed)=PKG-20261116-67492B3B | RACE_NEW=PKG-20261116-7AA4A4CA
```

关键实测现象（与需求逐条对应）：

- 导入 happy CSV：`201 revision=1 row_count=27`；试算输出
  `total=27 retained=20 removed=7`，被剔除组恰为
  南湖站 08:00（3 人 3 行）与老街站 10:30（4 人 4 行）；
- happy 包 `PKG-20261115-7DB7FA48` 终态 `succeeded rows=20 sha256=32ad9aee…`，
  下载表头恰为 `location,time_slot,duration_seconds`，20 条明细均三列，
  重复下载字节一致；同日对两个试算再签发均 `409 DAY_ALREADY_ISSUED` 且指向该包号；
- 竞态日：v1 试算保留 5/剔除 2；旧包 `PKG-20261116-67492B3B` 受理后立即换 v2
  （`PUT .../dataset` 201 `revision=2`，耗时 14 ms，制包未被阻塞）；
  旧包约 2 s 后终态 `failed`，`failure_code=DATASET_CHANGED_DURING_PACKAGING`，
  下载旧包 `404 ISSUE_FAILED_NO_PACKAGE`，磁盘 `data/packages/` 中**不存在**旧包文件；
  旧试算 `stale=true/current_revision=2`，直接重签 `409 TRIAL_STALE`；
- v2 新试算 `revision=2 retained=11 removed=2`，新包 `PKG-20261116-7AA4A4CA` 成功，
  11 行明细仅含甲站（08:00，310–610 秒）与丙站（09:00，280–440 秒），
  乙站/丁站（不足 5 人组）不入包；再签发 `409` 指向新包；
- `bash demo/curl_demo.sh` 同样 exit 0 走完全程（含旧包 HTTP 404 与新包内容打印）；
- 额外用 `curl -F` 验证 multipart 上传真实 uvicorn 栈：7 行入库、试算保留 5/剔除 2、DELETE 清理正常；
- 落盘核对：`data/packages/` 最终只有两个日期各一份成功包 CSV，失败包无残留；
  `data/datasets/{date}.csv` 为当前最新原始表；SQLite（WAL）记录完整状态。

### 改动核对

- 交付文件全部位于 `/workspace`：`app/`（config/db/csv_io/analytics/packaging/schemas/main）、
  `demo/`（demo.py、requests.http、curl_demo.sh、sample_data.py、data/ 样例）、
  `tests/`、`Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.gitignore`、
  `requirements.txt`、`requirements-dev.txt`、`pytest.ini`、本 README；
- `.venv/` 与运行期 `data/` 已被 `.gitignore` 忽略；`demo/data/*.csv` 样例保留；
- 未做 git commit（按约定等待用户明确要求）。

---

## 七、剩余事项与已知局限

1. **Docker Compose 未在本沙箱实跑**：环境内无 docker 二进制/守护进程；已用同版本 Python 与
   相同依赖、相同启动命令完成实测。在装有 Docker 的机器上执行
   `docker compose up --build` 即可；若基础镜像拉取或 PyPI 网络受限，需配置镜像源。
2. **无鉴权/多租户**：定位为研究组内网工具，CORS 全开；上生产前应加认证、授权与审计，
   并按需要限制 `DELETE /api/days/{date}`（当前为演示/重置用途）。
3. **制包延迟是可配置的演示窗口**（`PACKAGING_DELAY_SECONDS`，默认 0.5，Compose 设 2.0）：
   真实大批量 CSV 的制包本身耗时即可构成窗口；如需更严格的两阶段提交/任务队列
   （Celery/RQ + 持久化队列、worker 多副本），可在现有 `issues` 状态机上平滑替换后台任务。
4. **存储为单机 SQLite + 本地文件**：适合单研究组、单日单表规模（已设 100 MB 上传上限）；
   多实例部署需换成 PostgreSQL + 对象存储，并把包文件发布改为对象存储原子上传。
5. **CSV 口径假设**：耗时按秒数值解析、时刻按 UTC 且必须属于路径日期；
   若后续要支持跨 UTC 日的夜间骑行或其他时间单位/表头，可在 `csv_io` 的别名与解析器中扩展。
6. 试算响应目前内联全部分组统计与（试算）快照；超大日期可加分页或只返回摘要、明细另端点获取。
