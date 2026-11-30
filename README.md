# 运单箱号迁移服务

把旧库里"逗号分隔字符串"形式的运单箱号，迁移成 SQLite 明细表，并通过 FastAPI 同时对外提供：

- **旧端**：整单读取 / 凭修订号整单换箱（乐观锁，过期提交退回并保留当前箱号）
- **扫描端**：逐箱增删
- **回填管理端**：分批把旧库运单物化为明细行，支持暂停、重启续跑、与在线改箱交错
- **换库管理端**：回填途中可切换到数据目录内"已关闭、不再改写"的补发 SQLite 副本，
  只读使用；校验不通过拒绝切换并报原因、列单号；重启沿用最近一次成功切换的副本

## 目录

```
app/                  FastAPI 应用
  config.py           环境变量配置（数据目录、初始旧库、新库）
  database.py         SQLite 连接、建表、旧库只读 ATTACH、运行时换库状态与代际
  models.py           Pydantic 报文模型
  services.py         运单读视图、整单换箱、逐箱增删、物化
  backfill.py         分批回填与后台回填线程（遇换库自动回滚重试）
  source_switch.py    换库：候选校验、两段式切换、拒绝原因、重启恢复
  main.py             路由与应用工厂
scripts/
  seed_legacy.py      生成初始旧库样例（已存在则不动）
  seed_replica.py     生成补发副本样例 legacy_replica.db（含改箱与新单，已存在则不动）
  entrypoint.sh       容器入口：先播种两份库再启动服务
  smoke_test.py       端到端自测脚本（回填×改箱交错、过期提交、重启续跑、换库）
tests/                pytest 用例（含 test_source_switch.py 换库专项）
data/                 SQLite 数据目录（compose 挂载卷，换库只在此目录选副本）
Dockerfile / docker-compose.yml
```

## 一键启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

首次启动会在 `./data/legacy.db` 播种旧库样例（10 张运单，含空箱串、重复箱号等边界数据），
同时在 `./data/legacy_replica.db` 播种**补发副本样例**（12 张：含 3 张高修订改箱单与 2 张新单）。
新库 `./data/boxes.db` 自动建表。停止后再启动，回填进度从 `backfill_state` 表恢复，
生效旧库从 `source_switch` 表恢复到最近一次成功切换的副本。

## 本地直接运行（无 Docker 时）

```bash
export PYTHONPATH=.pydeps
python3 scripts/seed_legacy.py
python3 scripts/seed_replica.py
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 演示流程（/docs 或 curl）

1. 先看旧端读到的旧库数据（此时以旧字符串为准，`backfilled=false`）：
   `GET /api/legacy/waybills/WB0001`
2. 跑一批回填：`POST /api/admin/backfill/run?batch_size=3`，查看进度 `GET /api/admin/backfill/status`
3. 对**还没回填**的运单先在扫描端删一个箱（触发即时物化），再继续回填，确认被删箱号不会被写回
4. 旧端整单换箱：先 `GET` 拿 `revision`，`PUT` 时带上 `expected_revision`；
   期间若扫描端改过箱子，修订号变大，旧提交收到 `409` 且当前箱号原样保留，重新读最新修订号再提交即可
5. `POST /api/admin/backfill/start` 可让后台线程自动跑完剩余批次，`stop` 停止

## 换库（回填途中切换补发副本）

数据目录里准备好"已关闭、不再改写"的 SQLite 副本（compose 已自带 `legacy_replica.db` 样例），
全程在 `/docs` 的「换库管理」分组操作：

1. 看候选：`GET /api/admin/source/candidates`（只列数据目录内的 `.db`，标注结构是否合法）
2. 看当前来源与历史：`GET /api/admin/source`
3. 发起切换：`POST /api/admin/source/switch`，报文 `{"filename": "legacy_replica.db", "reason": "值班补发"}`
4. 切换成功后用新副本继续回填：`POST /api/admin/backfill/run`，补发的新单也能 `GET` 查到并被回填

### 切换校验规则（以切换时尚无明细的运单为准）

- 候选必须在数据目录内、是带 `legacy_waybills(code, boxes_csv, revision)` 表的合法 SQLite，
  且不带 `-wal/-shm` 旁挂文件（保证确已关闭）；
- **不能漏单**：每个无明细运单都要能在候选中查到；
- **不能降低修订号**：候选 `revision` 不低于当前副本；
- **同一修订号**下，候选查到的箱号与顺序必须与当前副本完全一致
  （修订号更高时允许箱号变化，补发修订本就该升修订号）；
- 已有明细的运单一律以明细为准，不参与比对、不被候选覆盖。

校验分两段：先无锁全量扫描（期间扫描改箱照常提交），再在写锁事务内以"切换瞬间仍无明细"的
集合复核。任一规则不过都返回 `409`，body 含 `reason`、`waybill_codes`（涉及单号）、
`active_unchanged=true`，当前副本保持生效。

### 切换与回填交错的安全性

- 切换事务会把认领于切换之前、尚未物化的 `processing` 运单回收为 `pending`，后续批次以新副本回填；
- 每个连接记录打开时的旧库代际，物化提交前做新鲜度检查：连接若打开于换库之前，
  整个事务回滚（`LegacySourceChanged`），回填层换新副本重连重试，**旧副本箱号绝不落库**；
- 切换成功后新连接一律只读挂新副本；新单自动补登 `pending`，可查、可回填；
- 切换记录（文件名、路径、sha256、代际、时间、备注）落盘 `source_switch`，
  重启时沿用最近一次成功切换的副本；若该文件已缺失则启动快速失败，不静默回退。

## 自测

```bash
PYTHONPATH=.pydeps python3 -m pytest tests/ -v
PYTHONPATH=.pydeps python3 scripts/smoke_test.py
```

## 设计与一致性说明

- **物化是唯一的迁移动作**：回填批次和在线接口走同一个 `materialize_locked()`。新库已有该运单时，
  回填只补登状态、绝不重写明细，因此"回填把已移除箱号写回来"不可能发生。
- **同一修订、同一组箱号**：两端共用同一个读视图，物化前读旧库字符串拆分结果，物化后读明细表；
  任何成功写操作（整单换箱 / 增箱 / 删箱）都让 `revision + 1`；幂等增删不推进修订号。
- **过期提交**：旧端 `PUT` 在事务内比对修订号，不一致直接回滚并返回 `409 + 当前修订号 + 当前箱号`；
  若该运单尚未物化，连物化动作也随事务一起回滚，不留副作用。
- **重启续跑**：回填状态落盘；启动时把残留 `processing` 回收为 `pending`，物化本身幂等可重试。
- **换库一致性**：生效旧库路径与代际由进程内状态原子维护，连接按代际判定新鲜度；
  切换在写锁事务内复核并落盘 `source_switch`，提交成功后才翻转生效路径，
  因此要么整体生效、要么完全不动；候选副本全程 `mode=ro` 只读 ATTACH。
- **存储**：WAL 模式、写操作串行化（进程内写锁 + `BEGIN IMMEDIATE`），旧库以只读 URI 方式 ATTACH，
  对旧库的 INSERT/UPDATE/DELETE/DDL 实测均被 SQLite 拒绝。

## 实测记录（本仓库交付前）

- `pytest tests/`：33/33 通过。原 16 个迁移用例全绿；新增 `test_source_switch.py` 17 个，
  覆盖路径穿越/非 SQLite/表结构不符/WAL 旁挂/漏单/修订号降级/同修订箱号与顺序不一致等拒绝面、
  高修订改箱+新单的成功切换、两次切换、候选列举、重启恢复与副本缺失快速失败、
  以及切换×回填×扫描三类交错。
- `scripts/smoke_test.py`：32/32 通过，端到端覆盖 A 回填 / B 回填×改箱交错 / C 过期提交 /
  D 重启续跑 / E 后台线程并发 / F 换库（三类拒绝、成功切换、交错回填、重启沿用）。
- 真实 uvicorn 进程走 HTTP 验证：换库三个端点与 `/docs`、`/openapi.json`（17 条路径）；
  切换被拒返回 409 + 原因 + 单号 + `active_unchanged`，原副本视图不变；
  合格副本切换后改箱单按新副本读、新单可查，回填后直接核对新库明细行确认旧箱号未落库。
- 交错实测：回填先 `claim_batch` 置 processing → 切换（3 单被回收为 pending、新单补登）→
  续跑批次全部按新副本物化；另用"切换前打开、切换后提交"的连接验证代际检查抛
  `LegacySourceChanged` 并整体回滚、明细行数为 0，新连接重连后正常回填。
- 重启实测（真实停进程再起）：启动日志打印沿用副本，`/api/admin/source` 代际与文件名保持，
  新单仍可从切换副本读到。
- 只读实测：对生效副本的 INSERT/UPDATE/DELETE/DDL 均被 `mode=ro` 拒绝，数据与表结构不变。

## 已知余项

- 写锁是**单进程内**串行化；若未来要多副本部署，需改用单写节点或引入外部锁/队列（当前 compose 单实例足够）。
- 回填状态只跟踪旧库运单；旧库在服务运行期间新增运单时，下次调用任意回填接口会自动补登 pending（`seed_pending` 每次先跑）；换库时新副本带来的新单同样自动补登。
- 未接入认证鉴权，管理端接口（含换库）默认仅在内网演示使用，上生产需补网关/鉴权。
- 换库候选只认数据目录内的 `.db` 文件名，不接受路径分隔符，避免目录穿越；副本需值班员自行放入该目录。
- 本环境无 docker 二进制，compose 配置已按标准语法编写并做 YAML 校验，未在本机实际 `docker compose up`；本地以真实 uvicorn 进程等价方式实测通过。

