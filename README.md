# 档案馆简版检索页取件率试算服务

用档案馆随机试投日志，估算“网络慢时切换简版检索页”策略的取件率。
统计员可反复修改延迟阈值，服务以 **IPW（逆概率加权）** 给出加权取件率。

## 1. 业务规则与口径

### 策略选版（阈值可反复修改）

- `latency_ms >= threshold_ms`（延迟**达到**阈值）→ 选 **简版 `simple`**
- `latency_ms <  threshold_ms` → 选 **标准版 `standard`**

### 加权取件率

只使用 **实际展示版式与策略选版一致** 的会话；每个入选会话的权重为
“当时该版展示概率的倒数”：

```
rate = Σ (picked_up_i / p_i) / Σ (1 / p_i)
       i ∈ 实际版式 == 策略选版
p_i = 该会话所属馆、所属时段内“策略选版”的展示概率
```

### 暂不报率（两种情形，HTTP 200 + 状态字段区分）

1. `no_matching_sessions`：全批没有匹配会话；
2. `zero_probability`：任一入选会话的策略选版在其馆/时段的展示概率为 0，
   响应中列出对应 **馆号与时段（含起时、不含止时的 UTC 区间）**。

### 概率表整份更正（PUT 为全量替换）

校验全部通过才提交，否则 **整体回退、沿用原表**（HTTP 422）：

- 时段格式合法、起时 < 止时（止时允许 `24:00` 表示日终）；
- 同一馆内 **时段不得重叠**（按半开区间 `[start, end)` 判定，相邻时段允许）；
- 每个会话都能在新表中找到所属馆的对应时段；
- 每个会话 **实际展示版式** 的概率 > 0。

### 时段与一致性

- 时段按 **UTC 日内分钟** 存储，区间 `[起时, 止时)`，含起不含止；
- 每次试算在一个只读事务快照内完成，多次读取看到同一已提交版本；
  更正进行中仍可试算，结果只可能来自更正前或更正后的完整版本（版本号随响应返回）；
- 更正在单个写事务内“先校验、后整表替换并递增版本号”，失败即回滚。

## 2. 数据模型（SQLite）

| 表 | 字段 |
|---|---|
| `sessions` | `session_id`(PK)、`branch_id`、`displayed_at_utc`(ISO8601 UTC)、`latency_ms`、`layout`(simple/standard)、`picked_up`(0/1) |
| `probabilities` | `branch_id`、`slot_start`、`slot_end`（UTC 分钟，0..1440）、`p_simple`、`p_standard`，PK=(branch_id, slot_start) |
| `meta` | `probability_revision`：概率表当前已提交版本号 |

仓库未附带真实日志，`tools/seed_data.py` 以固定随机种子生成 **480 条可复现合成日志**
（两馆 B01/B02、14 天）并写入初始概率表；真实日志可用 `tools/ingest_jsonl.py` 导入。

## 3. 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build -d
docker compose logs -f          # 首次启动自动建库并播种
curl http://localhost:8000/health
```

数据保存在命名卷 `trial-data` 的 `/data/archive.db`。停止：`docker compose down`
（加 `-v` 会连数据卷一并删除）。

### 本地直接运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m tools.seed_data --db data/archive.db --jsonl data/sample_trials.jsonl
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

交互式文档：http://localhost:8000/docs ，OpenAPI：http://localhost:8000/openapi.json

## 4. 可直接调用的 API 请求

### 4.1 健康检查 / 当前概率表版本

```bash
curl http://localhost:8000/health
curl http://localhost:8000/api/v1/probabilities
```

### 4.2 按阈值试算（可反复改阈值）

```bash
curl -X POST http://localhost:8000/api/v1/trials \
  -H 'Content-Type: application/json' \
  -d '{"threshold_ms": 500}'
```

正常报率响应（节选）：

```json
{
  "status": "ok",
  "threshold_ms": 500,
  "matched_count": 244,
  "weighted_pickup_rate": 0.66248,
  "weighted_pickups": 320.17,
  "weight_sum": 483.29,
  "probability_revision": 1,
  "sessions": [
    {"session_id": "B01-S00001", "branch_id": "B01", "policy_layout": "simple",
     "actual_layout": "simple", "probability_used": 0.4, "weight": 2.5, "picked_up": true}
  ]
}
```

改阈值再算：

```bash
curl -X POST http://localhost:8000/api/v1/trials \
  -H 'Content-Type: application/json' -d '{"threshold_ms": 800}'
```

零概率暂不报率（列出馆与时段）：

```json
{
  "status": "zero_probability",
  "threshold_ms": 500,
  "matched_count": 1,
  "zero_probability_slots": [
    {"branch_id": "B1", "slot_start": "00:00", "slot_end": "12:00",
     "policy_layout": "simple", "probability": 0.0}
  ],
  "message": "存在策略选版展示概率为零（或缺时段）的入选会话，暂不报率。"
}
```

无匹配暂不报率：

```json
{"status": "no_matching_sessions", "threshold_ms": 500, "matched_count": 0,
 "message": "全批没有实际展示与策略选版一致的会话，暂不报率。"}
```

### 4.3 整份更正概率表（全量替换）

```bash
curl -X PUT http://localhost:8000/api/v1/probabilities \
  -H 'Content-Type: application/json' \
  -d '{"entries": [
    {"branch_id": "B01", "slot_start": "00:00", "slot_end": "08:00",
     "p_simple": 0.30, "p_standard": 0.70},
    {"branch_id": "B01", "slot_start": "08:00", "slot_end": "16:00",
     "p_simple": 0.45, "p_standard": 0.55},
    {"branch_id": "B01", "slot_start": "16:00", "slot_end": "24:00",
     "p_simple": 0.60, "p_standard": 0.40},
    {"branch_id": "B02", "slot_start": "00:00", "slot_end": "12:00",
     "p_simple": 0.35, "p_standard": 0.65},
    {"branch_id": "B02", "slot_start": "12:00", "slot_end": "20:00",
     "p_simple": 0.55, "p_standard": 0.45},
    {"branch_id": "B02", "slot_start": "20:00", "slot_end": "24:00",
     "p_simple": 0.75, "p_standard": 0.25}
  ]}'
```

成功：`{"status":"replaced","probability_revision":2,"entry_count":6}`
失败（时段重叠/缺时段/实际版式概率为 0）：HTTP 422，原表与版本号不变。

### 4.4 会话查询与外部日志导入

```bash
curl 'http://localhost:8000/api/v1/sessions?limit=100&offset=0'

curl -X POST http://localhost:8000/api/v1/sessions/ingest \
  -H 'Content-Type: application/json' \
  -d '{"sessions": [
    {"session_id": "X1", "branch_id": "B01",
     "displayed_at_utc": "2026-12-01T08:23:45Z",
     "latency_ms": 720, "layout": "simple", "picked_up": true}
  ]}'

# JSONL 文件批量导入（每行一条会话）
python -m tools.ingest_jsonl --db data/archive.db --file data/sample_trials.jsonl
```

## 5. 自测

```bash
python -m unittest discover -s tests -v
```

## 6. 目录结构

```
app/            FastAPI 应用、SQLite 持久层、IPW 试算核心
tools/          合成日志播种、JSONL 导入
tests/          14 个单元/API 测试（标准库 unittest）
docker/         容器入口脚本
Dockerfile, docker-compose.yml, requirements.txt
data/           本地运行的 SQLite 库与 JSONL 副本（git 忽略）
```
