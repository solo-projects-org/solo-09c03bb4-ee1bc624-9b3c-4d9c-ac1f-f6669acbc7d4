# 客渡码头单泊位日占用时长盘点（FastAPI + SQLite）

按 **泊位 + UTC 日期** 收录一天的船次顺序、每班靠泊/离泊的分钟范围，以及盘点时刻
（某分钟）的在泊船次或空泊记录；据此求当天 **占泊总分钟数的可达最小值与最大值**，
并各附一份满足全部记录的靠离泊表。两类记录（船次、盘点）可在同一批中更正，整批
可解才生效；被退回时状态不变，再查仍是原结果。服务用 Docker Compose 启动。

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
- **占用语义**：一班船占用 `b..u` 全部分钟（闭区间，至少 1 分钟）；船次之间不得
  重叠，但 **前一班的离泊分钟可以给下一班靠泊用**（`u_i <= b_{i+1}`）。
- **占泊总分钟**：当天至少有一班船在泊的 **不同分钟数**（各船占用区间的并集）。
  船次之间的空档不算占用；相邻船共用的那一分钟只计一次。

约束不能满足（例如盘点说某分钟空泊，但某班船的靠泊/离泊范围要求它覆盖该分钟）
时，`/extrema` 返回 `feasible: false` 和 `reason`。单条写入若会使当天不可解，
直接以 `409` 拒绝并回滚；批量更正则以 `applied: false` 退回（见下）。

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

# 0) 建泊位日
curl -s -X POST "$BASE/berth-days" -H "$JSON" \
  -d '{"berth_id":"P7","utc_date":"2026-11-30"}'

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
| GET | `/berth-days/{berth_id}/{utc_date}/extrema` | 可达最小/最大占泊分钟及对应靠离泊表 |
| POST | `/berth-days/{berth_id}/{utc_date}/corrections` | 两类记录同批更正，整批可解才生效 |

更正请求体：`calls` 为按 `call_id` 定位的局部更正（只改给定的分钟字段，恒等字段
不可改）；`inventories` 为该分钟的盘点覆盖（`present_call_ids` 或 `empty`）。响应
`applied`、`rejected_reason`、`version`、`extrema`（生效后或退回时的当前结果）。
版本号在每次成功更正的提交里 `+1`。

## 求解方法

对每个泊位日，把每条盘点记录转成对每班船的可取 `(b, u)` 约束（在盘点分钟在泊必须
`b <= t <= u`，不在泊必须整体避开 `t`），得到每班船可取区间的矩形集合；再按 `seq`
做动态规划：状态是上一班的离泊分钟 `p`，转移选 `b >= p`，新增占用 `u-b+1`
（`b > p`）或 `u-p`（`b = p`，共用离泊分钟）。用前缀极值把每班处理降到
`O(1440)`，并对最小、最大各保留回溯指针，从而 **精确** 给出极值和各一份见证表。
`solver.py` 中的 `validate_schedule` 会独立校验每份见证表确实满足全部记录。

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
- 依赖锁定在 `requirements.txt`（FastAPI 0.115.6 / Uvicorn 0.34.0 / Pydantic
  2.10.4），本地已在仅装该文件的干净虚拟环境中跑通测试与演示。
- `docker-compose.yml` 语法校验通过；本环境无 Docker/Podman 与 `/var/run/docker.sock`，
  未能实际执行 `docker compose up`，改用与镜像内相同的 `uvicorn app.main:app`
  启动命令、同一 `BERTH_DB_PATH` 与干净依赖环境做了等价验证（健康检查、OpenAPI、
  完整演示均通过）。

## 未完成 / 已知限制

- 未在本机实际构建并运行 Docker 镜像（环境没有容器运行时），仅做了等价替代验证。
- 仅支持单个泊位日的查询；没有跨泊位或跨日汇总接口。
- 没有鉴权、审计日志和数据库迁移工具（表结构由启动时 `CREATE TABLE IF NOT EXISTS`
  建立）。
- 单条录入不提供“预检但不写入”的干跑接口；批量更正本身是原子的，若需要干跑可在
  事务内改为先校验后提交。
