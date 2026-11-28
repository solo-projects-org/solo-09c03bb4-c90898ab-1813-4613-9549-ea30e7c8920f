# 轮对装车台账与机车累计公里服务

检修组拿到轮对号，可查该轮对历次装车区间、每段走行公里（只取装卸两刻机车累计公里
读数之差）、待核项（缺读数、读数倒退、区间冲突）以及冲突双方单号。
服务用 FastAPI + SQLite（WAL）实现。

## 1. 领域约定

- **时刻存储**：所有参与比较/排序/匹配的时刻（`readings.read_at`、
  `orders.loaded_at/unloaded_at`）在库内一律存**定宽 UTC 串**
  （`2026-01-01T08:00:00.000000Z`，始终 6 位微秒），字典序即实际时间序，
  SQL 可直接做区间比较与排序。API 出入参沿用紧凑格式（整秒省略小数），照旧不变。
- **机车累计公里读数**：按 `(locomotive, read_at)` 唯一。同一机车同一 UTC 时刻
  再次提交即**更正**，不存在则**补录**；只更新 `readings` 一行，不触碰任何装车单，
  无需重扫该机车全部装车单。读数列表按实际 UTC 时刻排序。
- **装车单**：单号 `order_no` 唯一，记机车、轮位、轮对、装车时刻、卸车时刻
  （未卸车可省略 `unloaded_at`，按开口区间处理）。
- **整批替换**：`PUT /orders/batch` 在一个写事务内清空旧台账并写入新批次，
  随后做**全量**重叠校验；任一冲突即回滚，改单失败时原台账继续供数，
  成功后按新台账出数。
- **重叠规则**：同一轮对、或同一机车同一轮位的任意两单，按**实际 UTC 时刻**
  （微秒精度）判定半开区间 `[loaded_at, unloaded_at)` 是否相交；
  **首尾相接允许**（一单卸车时刻等于另一单装车时刻不算重叠）。
  未卸车单以开口区间参与校验。
- **冲突识别（查询侧）**：旧库升级保留原单，其中可能混有旧版漏判放进来的
  亚秒重叠单。查询某轮对时，在同一快照内只核查**该轮对及关联机车轮位**的
  装车单，列出与该轮对有关的**冲突双方单号**（`conflicts`）；冲突单
  **暂缓计入累计里程**（记录里仍显示算得的公里，并挂 `interval_conflict`
  待核），其他装车照常计入。人工修正后整批换单即可清零冲突。
- **走行公里**：`卸车读数 - 装车读数`，只认同一机车、时刻精确匹配的读数。
  - 缺装车端读数 → 待核 `missing_loaded_reading`；
  - 缺卸车端读数 → 待核 `missing_unloaded_reading`（**缺哪端列哪端**）；
  - 两读数都在但差值为负（表值倒退）→ 待核 `km_regression`，**公里照常计入**；
  - 区间冲突 → 待核 `interval_conflict`，**该单暂缓计入累计里程**；
  - 未卸车单没有卸车端属正常状态，不列为待核、也不计公里。
- **快照一致性**：查询在单个只读事务（WAL 快照、`PRAGMA query_only`）内完成，
  一次响应里的累计公里、待核项、冲突列表、台账版本号必然来自同一已提交状态；
  更正读数期间查询不被阻塞，读到的是最近一次已提交状态。
- 所有时刻必须带时区（如 `Z`、`+08:00`），服务端统一换算为 UTC 存储。
- **旧库升级**：服务启动时自动把旧版紧凑时刻串（整秒无小数、20 字符）补齐为
  定宽存储串（27 字符），幂等；表示的 UTC 时刻不变，**原装车单、原读数全部
  保留**，旧读数升级后仍按原时刻精确匹配与更正。

## 2. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/readings` | 补录/更正一笔读数，请求体见 `examples/reading-upsert.json` |
| GET | `/locomotives/{locomotive}/readings` | 某机车全部读数（按实际时刻排序） |
| PUT | `/orders/batch` | 装车单整批替换；重叠返回 409 并附 `violations`，原台账不动 |
| GET | `/wheelsets/{wheelset_id}/history` | 轮对历次装车、走行公里合计、待核项与冲突双方单号（同一快照） |
| GET | `/health` | 健康检查、台账版本号与表行数 |

交互文档：服务启动后访问 `http://localhost:8000/docs`。

### 试跑请求（curl）

```bash
# 补读数（同一 (机车, 时刻) 再发一次即为更正）
curl -sS -X PUT localhost:8000/readings \
  -H 'Content-Type: application/json' \
  -d @examples/reading-upsert.json

# 装车单整批替换
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-batch.json

# 故意制造区间重叠（返回 409，violations 说明冲突的单号与区间）
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-overlap.json

# 亚秒精度·误拒回归：前一单整秒卸车、后一单同秒稍晚装车，
# 实际不重叠，必须 200 入账（旧版误报 409）
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-touching-subsecond.json

# 亚秒精度·漏判回归：后一单整秒装车、前一单同秒稍晚才卸车，
# 实际重叠 0.7s，必须 409（旧版会放行入账并计入里程）
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-overlap-subsecond.json

# 查轮对台账（累计公里 + 待核项 + 冲突双方单号，来自同一快照）
curl -sS localhost:8000/wheelsets/WS-777/history
```

完整端到端演示脚本：`BASE=http://localhost:8000 bash scripts/demo.sh`
（覆盖补读数、首尾相接、亚秒误拒/漏判回归、更正、缺端待核、倒退待核、
重叠回滚、原台账继续供数）。

## 3. Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f wheelset-api      # Ctrl-C 退出日志
BASE=http://localhost:8000 bash scripts/demo.sh
docker compose down                      # 保留数据卷 wheelset-data
docker compose down -v                   # 连数据卷一并清除
```

- 镜像：`python:3.11-slim` + `uvicorn`（单 worker，容器内 8000 端口）。
- 数据库：容器内 `/data/wheelset.db`，由命名卷 `wheelset-data` 持久化，
  可用环境变量 `WHEELSET_DB_PATH` 覆盖路径。

### 旧库升级演示（误拒/旧库漏判）

```bash
bash scripts/demo-legacy.sh
```

脚本会：用 `scripts/make_legacy_db.py` 生成一个**旧版库**（紧凑时刻格式，
内含旧代码漏判放进来的两对亚秒重叠单），再用
`docker-compose.yml + docker-compose.legacy.yml`（绑定挂载 `./data-legacy`，
端口 8001）启动新版服务——启动日志可见迁移行数，随后用 API 请求验证：
冲突双方单号列出、冲突单暂缓计入累计里程、正常单照常计入、
读数列表按实际时间排序、旧读数按原时刻更正、修正后换单成功冲突清零。
清理：`docker compose -p wheelset-legacy -f docker-compose.yml -f docker-compose.legacy.yml down`

## 4. 本地开发与自测（无需 Docker）

```bash
python3 -m pytest -q                      # 31 个用例
uvicorn app.main:app --reload --port 8000
```

## 5. 关键实现说明

- `app/timeutil.py`：`canon_store` 生成定宽存储串（比较/排序/匹配专用），
  `canon` 生成紧凑 API 串（整秒省略小数，与旧版一致），`api_form` 把库存串
  转回 API 串；两种格式各司其职，互不混用。
- `app/db.py`：WAL、`busy_timeout`、每请求独立连接；`read_tx` 用
  `PRAGMA query_only=ON` 保证快照事务不会升级为写事务；`write_tx` 用
  `BEGIN IMMEDIATE`，异常即回滚。`init_db` 内的 `migrate_time_format`
  负责旧库时刻格式升级（纯字符串补齐，幂等，保留原单）。
- `app/service.py`：
  - `upsert_reading` 为单行 upsert，复杂度 O(1)；
  - `_overlap_violations` 用一条自连接 SQL 做全量区间重叠检查
    （定宽串字典序即实际时间序，严格不等号，首尾相接放行；
    `unloaded_at` 为空用远期哨兵值）；
  - `_wheelset_conflicts` 在查询侧只核查该轮对及关联机车轮位的装车单，
    列出冲突双方单号；`wheelset_history` 在同一快照内逐单现算公里与待核，
    冲突单暂缓计入累计里程，未缓存任何派生物，读数更正即时反映、无需回填。
- `app/main.py`：进程内写锁串行化写事务，避免同进程多线程写竞争；
  读请求不加锁，WAL 下与写并发。
- 台账版本号 `ledger_version` 仅在装车单成功替换后递增，随每次查询返回，
  便于调用方核对所见状态。

## 6. 边界与未完成项

- 只保留最新已提交状态，`GET .../history?at_version=` 历史版本查询返回 501，
  未做版本快照表。
- 读数按时刻精确匹配，不做时刻容差或区间插值；时刻精度到微秒。
- 冲突单只标记（`interval_conflict`）并暂缓计入累计里程，不做自动消解；
  需人工核对后整批换单修正（见 `scripts/demo-legacy.sh` 第 9 步）。
- 查询侧冲突只上报"至少一侧属于被查询轮对"的冲突对；同一机车轮位上
  两个其他轮对之间的冲突不会出现在本轮对的响应里（查涉事另一方轮对时可见）。
- 未提供装车单/读数的单条删除接口（需求只要求整批替换与读数 upsert）。
- Compose 默认单 worker；水平扩容为多容器时需改用共享存储或把写操作收敛到单实例。

## 7. 本次修复说明（交付核对）

### 修了什么

1. **亚秒误拒/漏判（根因）**：旧版 `canon` 对整秒省略小数部分，库内
   20 字符紧凑串与 27 字符小数串混存，`Z`(0x5A) > `.`(0x2E) 使字典序在
   秒边界与实际时间序相反，SQL 区间比较随之出错：
   整秒卸车 + 同秒稍晚装车被误判重叠（误拒），整秒装车 + 同秒稍晚卸车
   被放过（漏判入账）。修复：比较/排序/匹配字段一律改存定宽 UTC 串
   （`canon_store`），字典序即实际时间序，重叠校验、读数精确匹配、
   读数列表排序全部按实际 UTC 时刻工作；首尾相接（含亚秒相等）仍放行。
2. **旧库升级保留原单**：`init_db` 新增幂等迁移 `migrate_time_format`，
   把旧紧凑串原地补齐为定宽串（时刻不变），原装车单/读数全部保留；
   旧读数升级后仍按原时刻匹配与更正。
3. **冲突识别与暂缓计里程**：`GET /wheelsets/{id}/history` 新增
   `conflicts`（冲突双方单号、维度、区间），在同一快照内只核查该轮对及
   关联机车轮位的装车单；冲突单挂 `interval_conflict` 待核并暂缓计入
   累计里程，其他装车照常计入。
4. **API 时间格式照旧**：响应序列化统一经 `api_form` 转回紧凑格式
   （整秒不带小数），请求/响应格式与旧版一致。

### 验了什么

- `python3 -m pytest -q`：31 个用例全部通过（原 21 个保留并适配，
  新增 10 个：亚秒误拒/漏判回归、亚秒精确相接、旧库迁移保留原单与
  冲突识别、旧读数原时刻更正、混合格式读数排序、冲突双方轮对可见性与
  核查范围、API 层旧库升级全流程）。
- 本地 uvicorn 实测（与容器内同一代码路径）：
  - `scripts/demo.sh` 全流程，含新增第 8、9 节（亚秒误拒放行 200、
    亚秒真重叠 409 且原台账不动）；
  - 旧库升级全流程（`scripts/make_legacy_db.py` 生成的旧库）：启动日志
    报迁移 15 个时刻，原 5 单 9 读数保留；WS-LEG-1 查询列出两对冲突、
    仅正常单 200 km 计入；WS-LEG-2 从另一侧看到同一冲突对；读数列表
    同秒整秒在前；旧读数按原时刻更正不新增行、更正即时反映；
    真重叠批次 409 回滚；人工修正批次换单成功、冲突清零、合计 1699.1 km。
- `bash -n` 两个演示脚本、示例 JSON 与 compose 文件 YAML 均校验通过。

### 还有哪些未完成

- 本环境没有 Docker，`docker compose up` 未实际执行；compose 配置仅做了
  YAML 校验，镜像构建与容器内演示需在有 Docker 的环境按第 3 节跑一遍
  （应用代码路径与本地 uvicorn 实测相同）。
- 见第 6 节"边界与未完成项"（历史版本查询 501、冲突不自动消解等）。
