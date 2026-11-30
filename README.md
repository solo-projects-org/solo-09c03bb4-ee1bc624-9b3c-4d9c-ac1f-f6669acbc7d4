# 客渡码头单泊位日占用时长盘点（FastAPI + SQLite）

按 **泊位 + UTC 日期** 收录一天的船次顺序、每班靠泊/离泊的分钟范围，以及盘点时刻
（某分钟）的在泊船次或空泊记录；据此求当天 **占泊总分钟数的可达最小值与最大值**，
并各附一份满足全部记录的靠离泊表。两类记录（船次、盘点）可在同一批中更正，整批
可解才生效；被退回时状态不变，再查仍是原结果。服务用 Docker Compose 启动。

此外提供 **闸机日志对账**：闸机日志只有记录号和关闸分钟，按泊位 + UTC 日期提交这
两项即可查询可能对应的船次；确认后该关联成为当日在泊证据，参与取界、最小/最大
见证表，并约束后续的录入、更正与清空。

## 记录模型

- 时间以 UTC 当日分钟 `0..1439` 表示。一个泊位日 `(berth_id, utc_date)` 默认占用
  窗口 `[0, 1440)`。
- **船次**：`call_id`、当日记录顺序 `seq`（正序靠泊），靠泊分钟范围
  `[berth_min_from, berth_min_to]`，离泊分钟范围
  `[unberth_min_from, unberth_min_to]`。只接受当日靠离：范围都在 `0..1439` 内，
  且靠泊范围起点不晚于离泊范围终点。
- **盘点**：`berth_min` 这一分钟的在泊状态。`present_call_ids`（非空、去重）表示
  该分钟这些船次在泊；`empty: true` 表示确认空泊。空数组被拒绝，必须显式写
  `empty: true`，避免“空记录”含义含糊。同一泊位日同一分钟重复提交会覆盖该分钟。
- **闸机日志关联**：一条闸机日志只有 `record_no`（记录号）和 `gate_min`（关闸分钟）。
  关闸只证明“这班船当时在泊”，因此同一分钟交接的两班船都可能符合。确认后
  `(berth_id, utc_date, record_no) → call_id` 的绑定成为当日在泊证据：该船次当日
  靠泊区间必须覆盖 `gate_min`。同一泊位日内每条闸机记录、每班船都最多绑定一次。
- **占用语义**：一班船占用 `b..u` 全部分钟（闭区间，至少 1 分钟）；船次之间不得
  重叠，但 **前一班的离泊分钟可以给下一班靠泊用**（`u_i <= b_{i+1}`）。
- **占泊总分钟**：当天至少有一班船在泊的 **不同分钟数**（各船占用区间的并集）。
  船次之间的空档不算占用；相邻船共用的那一分钟只计一次。

约束不能满足（例如盘点说某分钟空泊，但某班船的靠泊/离泊范围要求它覆盖该分钟）或
已确认关联无法被覆盖时，`/extrema` 返回 `feasible: false` 和 `reason`。单条写入
若会使当天不可解，直接以 `409` 拒绝并回滚；批量更正则以 `applied: false` 退回
（见下）。

## 启动

```bash
docker compose up --build -d
curl -s localhost:8000/health          # {"status":"ok"}
# OpenAPI 文档: http://localhost:8000/docs
```

SQLite 数据落在命名卷 `berth-data` 的 `/data/berth.sqlite3`。

## 可试跑的 API 请求

下面这一组请求可以直接依次执行，覆盖录入、盘点、取界与更正（含一次被退回）。
示例数据为 `2026-11-30` 的泊位 `P7`。

```bash
BASE=http://localhost:8000
DAY=/berth-days/P7/2026-11-30
JSON='Content-Type: application/json'

# 0) 建泊位日；先清空（可重复执行，也会清掉旧的闸机关联）
curl -s -X POST "$BASE/berth-days" -H "$JSON" \
  -d '{"berth_id":"P7","utc_date":"2026-11-30"}'
curl -s -X DELETE "$BASE$DAY/records"

# 1) 按顺序录入三班当日靠离的船次（分钟范围）
curl -s -X POST "$BASE/calls" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30","call_id":"MV-LIANYUN","seq":1,
  "berth_min_from":420,"berth_min_to":430,
  "unberth_min_from":700,"unberth_min_to":715}'
curl -s -X POST "$BASE/calls" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30","call_id":"MV-HAIFENG","seq":2,
  "berth_min_from":700,"berth_min_to":710,
  "unberth_min_from":900,"unberth_min_to":910}'
curl -s -X POST "$BASE/calls" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30","call_id":"MV-QINGDAO","seq":3,
  "berth_min_from":1200,"berth_min_to":1205,
  "unberth_min_from":1300,"unberth_min_to":1310}'

# 2) 盘点：425 分钟 MV-LIANYUN 在泊；950 分钟空泊
curl -s -X POST "$BASE/inventory" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30","berth_min":425,
  "present_call_ids":["MV-LIANYUN"]}'
curl -s -X POST "$BASE/inventory" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30","berth_min":950,"empty":true}'

# 3) 查可达最小/最大占泊分钟，各附靠离泊表
curl -s "$BASE$DAY/extrema"

# 4) 同批更正两类记录（整批可解 -> 生效，version+1）
curl -s -X POST "$BASE$DAY/corrections" -H "$JSON" -d '{
  "calls":[
    {"call_id":"MV-LIANYUN","berth_min_from":421,"berth_min_to":430},
    {"call_id":"MV-HAIFENG","unberth_min_from":900,"unberth_min_to":905}
  ],
  "inventories":[
    {"berth_min":880,"present_call_ids":["MV-HAIFENG"]},
    {"berth_min":1150,"empty":true}
  ]}'

# 5) 同批更正但整批不可解（-> applied=false，version 不变，结果回显原值）
curl -s -X POST "$BASE$DAY/corrections" -H "$JSON" -d '{
  "calls":[{"call_id":"MV-QINGDAO","unberth_min_from":1300,"unberth_min_to":1300}],
  "inventories":[{"berth_min":1300,"empty":true}]}'

# 6) 退回后再查，仍是原结果
curl -s "$BASE$DAY/extrema"
curl -s "$BASE$DAY/calls"
curl -s "$BASE$DAY/inventory"

# 7) 闸机日志：705 分钟关闸，交接分钟 -> MV-LIANYUN 与 MV-HAIFENG 都可能
curl -s -X POST "$BASE/gate-log/query" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30",
  "record_no":"G-705","gate_min":705}'
# 8) 确认 G-705 属于 MV-LIANYUN（created=true，版本号为确认时所依据的已提交版本）
curl -s -X POST "$BASE/gate-log/confirm" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30",
  "record_no":"G-705","gate_min":705,"call_id":"MV-LIANYUN"}'

# 9) 原样重送 -> created=false，返回与首次相同的关联与版本，不写库、不升版本
curl -s -X POST "$BASE/gate-log/confirm" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30",
  "record_no":"G-705","gate_min":705,"call_id":"MV-LIANYUN"}'

# 10) 换绑或改分钟 -> 409（关联不可改；同一泊位日内每条记录/每班船只能关联一次）
curl -s -X POST "$BASE/gate-log/confirm" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30",
  "record_no":"G-705","gate_min":705,"call_id":"MV-HAIFENG"}'

# 11) 取界计入这份在泊证据；再查 705 的候选（已关联船次标为不可再确认）
curl -s "$BASE$DAY/extrema"
curl -s -X POST "$BASE/gate-log/query" -H "$JSON" -d '{
  "berth_id":"P7","utc_date":"2026-11-30","record_no":"G-705","gate_min":705}'

# 12) 按船次查关闸记录
curl -s "$BASE$DAY/calls/MV-LIANYUN/gate-log"

# 13) 与已确认关联无法同时成立的更正 -> applied=false，原数据与版本不变
curl -s -X POST "$BASE$DAY/corrections" -H "$JSON" -d '{
  "calls":[{"call_id":"MV-LIANYUN","unberth_min_from":700,"unberth_min_to":704}]}'

# 14) 清空泊位日时一并清除关联
curl -s -X DELETE "$BASE$DAY/records"
curl -s "$BASE$DAY/gate-log"
```

也可以一条命令跑完整演示（可重复执行，演示会先清空自己的泊位日）：

```bash
python3 demo/demo.py http://localhost:8000
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/berth-days` | 建/取泊位日 |
| GET | `/berth-days/{berth_id}/{utc_date}` | 读泊位日与版本号 |
| DELETE | `/berth-days/{berth_id}/{utc_date}/records` | 清空该泊位日的船次与盘点（供演示/重置） |
| POST | `/calls` | 录入当日靠离的船次（`seq` 为顺序，范围内含端点） |
| GET | `/berth-days/{berth_id}/{utc_date}/calls` | 按顺序列出船次 |
| POST | `/inventory` | 录入/覆盖某分钟的在泊船次或空泊记录 |
| GET | `/berth-days/{berth_id}/{utc_date}/inventory` | 列出盘点记录 |
| GET | `/berth-days/{berth_id}/{utc_date}/extrema` | 可达最小/最大占泊分钟及对应靠离泊表（含已确认闸机关联） |
| POST | `/berth-days/{berth_id}/{utc_date}/corrections` | 两类记录同批更正，整批可解才生效 |
| POST | `/gate-log/query` | 按泊位、UTC 日期、记录号、关闸分钟查可能对应的船次（也可用路径携带泊位与日期，见下） |
| POST | `/berth-days/{berth_id}/{utc_date}/gate-log/query` | 同上，泊位与 UTC 日期写在路径里，请求体只含 `record_no`、`gate_min` |
| POST | `/gate-log/confirm` | 确认某条闸机记录归属某船次（原样重送幂等） |
| GET | `/berth-days/{berth_id}/{utc_date}/gate-log` | 列出该泊位日已确认的闸机关联 |
| GET | `/berth-days/{berth_id}/{utc_date}/calls/{call_id}/gate-log` | 按船次查其关闸记录 |

更正请求体：`calls` 为按 `call_id` 定位的局部更正（只改给定的分钟字段，恒等字段
不可改）；`inventories` 为该分钟的盘点覆盖（`present_call_ids` 或 `empty`）。响应
`applied`、`rejected_reason`、`version`、`extrema`（生效后或退回时的当前结果）。
版本号在每次成功更正的提交里 `+1`。若更正会破坏已确认的闸机关联（某班船无法再覆盖
其关闸分钟），整批退回，原数据与版本不变。

### 闸机日志对账

查询请求体 `{"berth_id", "utc_date", "record_no", "gate_min"}`（也可改用路径形式
`POST /berth-days/{berth_id}/{utc_date}/gate-log/query`，此时请求体只写
`{"record_no", "gate_min"}`）。语义是：关闸只证明
“某班船当时在泊”，所以 **交接同一分钟的两班都可能符合**——候选是该泊位日里，存
在至少一张同时满足全部船次、盘点与已确认关联、且让这班船覆盖 `gate_min` 的时刻表
的船次。每个候选都带一份完整的 `plan`（整日靠离泊表），可直接核对。响应里的
`version` 是本次查询实际读到的已提交版本；记录、关联与版本在同一个读事务内读取，
一次查询只用同一份已提交数据（试查期间仍可提交更正，之后的查询自然读到新版本）。
`confirmable` / `blocked_reason` 标出已绑定到另一条闸机记录的船次（仍可能物理上
是那班船，但不能再确认）。`feasible: false` 表示当前存储的数据本身不可解，候选为空
并给出 `reason`。

确认请求体 `{"berth_id", "utc_date", "record_no", "gate_min", "call_id"}`：

- 按 **当时生效的数据** 在同一个 `BEGIN IMMEDIATE` 事务里复核，候选不可行则 `409`，
  不写任何数据；并发确认不会插队到这中间。
- 同一泊位日内每条闸机记录、每班船都只能关联一次；换绑、改分钟、给已绑定的船次再
  绑第二条记录都返回 `409`。
- **原样重送**（四个字段完全相同）返回 `created: false`，以及首次确认时保存的关联
  列表与版本号，不写库、不升版本（即使期间有别的新更正或新确认）。

确认后的影响：

- `/extrema` 把每条关联当作“该船次必须覆盖该分钟”的证据，最小/最大占泊分钟与两份
  见证表都据此计算，并在响应中回显 `gate_associations`。
- 单条录入（`/calls`、`/inventory`）若与关联无法同时成立，`409` 回滚；批量更正
  `applied: false` 退回；都保留原数据。
- `DELETE .../records` 清空泊位日时一并删除该日的闸机关联。

## 求解方法

对每个泊位日，把每条盘点记录转成对每班船的可取 `(b, u)` 约束（在盘点分钟在泊必须
`b <= t <= u`，不在泊必须整体避开 `t`），得到每班船可取区间的矩形集合；再按 `seq`
做动态规划：状态是上一班的离泊分钟 `p`，转移选 `b >= p`，新增占用 `u-b+1`
（`b > p`）或 `u-p`（`b = p`，共用离泊分钟）。用前缀极值把每班处理降到
`O(1440)`，并对最小、最大各保留回溯指针，从而 **精确** 给出极值和各一份见证表。
`solver.py` 中的 `validate_schedule` 会独立校验每份见证表确实满足全部记录。

已确认的闸机关联通过 **区间收窄** 并入同一求解器：关联分钟 `t` 要求
`b <= t <= u`，等价于 `berth_hi = min(berth_hi, t)` 且
`unberth_lo = max(unberth_lo, t)`，因此把关联转成对船次范围的收窄后仍是精确求解，
不需要新增约束类型。候选查询对每班船做同样的收窄后再解一次：可解即说明存在一张
让该船覆盖 `t` 的整日时刻表，不可解则排除；随机对拍（`tests/test_gate_properties.py`）
在 30 个泊位日、每个 30 个分钟上把候选集合与穷举逐一对照。

## 测试与验证

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

- `tests/test_solver.py`：求解器与独立穷举在 300 个随机小实例上逐一对拍，覆盖
  共用离泊分钟、盘点约束、顺序冲突不可解等边界。
- `tests/test_properties.py`：40 个随机泊位日走完整 HTTP 链路，验证返回的极值与
  穷举一致，且两份靠离泊表都满足全部记录并确实达到对应总分钟。
- `tests/test_api.py`：录入/盘点/取界、单条写入可行性保护、批量更正生效与退回
  （退回后版本、记录、取界均不变）、参数校验等。
- `tests/test_gate.py`：闸机查询（交接分钟两个候选、无候选、盘点收窄）、确认幂等
  （原样重送返回首次结果且不升版本）、换绑/改分钟/重复绑定一律 `409`、取界计入
  关联、按船次查询、更正与单条写入被关联退回、清空泊位日清除关联、查询版本一致性。
- `tests/test_gate_properties.py`：30 个随机泊位日 × 30 个闸机分钟，候选集合与
  `confirmable` 标记逐一对穷举，且每个候选的整日时刻表都被独立校验。
- 依赖锁定在 `requirements.txt`（FastAPI 0.115.6 / Uvicorn 0.34.0 / Pydantic
  2.10.4），本地已在仅装该文件的干净虚拟环境中跑通测试与演示。
- `docker-compose.yml` 语法校验通过；本环境无 Docker/Podman 与 `/var/run/docker.sock`，
  未能实际执行 `docker compose up`，改用与镜像内相同的 `uvicorn app.main:app`
  启动命令、同一 `BERTH_DB_PATH` 与干净依赖环境做了等价验证（健康检查、OpenAPI、
  完整演示均通过）。

## 未完成 / 已知限制

- 未在本机实际构建并运行 Docker 镜像（容器环境没有 Docker/Podman 与
  `/var/run/docker.sock`），仅用同一 `uvicorn app.main:app` 启动命令、同一
  `BERTH_DB_PATH` 做等价验证；`docker-compose.yml` 只做了静态校验。
- 仅支持单个泊位日的查询；没有跨泊位或跨日汇总接口。
- 没有鉴权、审计日志和数据库迁移工具（表结构由启动时 `CREATE TABLE IF NOT EXISTS`
  建立）。闸机确认会把当时复核所用数据的快照存进 `snapshot_json`，但不会把每次
  确认写进独立审计表。
- 同一泊位日内“一条闸机记录 / 一班船各最多关联一次”是按题面实现的；因此一条记录
  不能重复确认给同一班船之外的任何船次，也不支持一船多记录。若实际业务需要
  “一船多次过闸”，需要放宽这个唯一约束。
- 单条录入不提供“预检但不写入”的干跑接口；闸机查询本身是只读的，可以直接当试查用。
  批量更正本身是原子的，若需要干跑可在事务内改为先校验后提交。
- 闸机查询是逐船各解一次（每班最多 O(1440·船数)），单个泊位日规模下够用；没有做
  批量闸机记录一次求解的优化。
