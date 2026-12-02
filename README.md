# 分批申赎 · 份额转让 · 高水位业绩费回测台账（FastAPI + SQLite + Docker Compose）

回测**同一量化策略**上的分批申购 / 赎回 / **持有人之间份额转让**，按高水位规则计提 20% 业绩费，
并给出扣费前后的损益对比。FastAPI 接单、SQLite 留账，Docker Compose 一键启动，
在 `/docs` 中可直接演示「低位申购 → 期末结费 → 部分赎回」与
「**低于高水位转让 → 接续水位继续结费 → 买方按新批赎回**」两条动线。

> 本次新增**份额转让 API**（`POST /api/transfers`）：转让单号、卖方批号、买方新批号、
> 正整数转让份额、正整数分每份成交价；受让份额按成交价记成本并接续原批转让时高水位；
> 转出份额在卖方持有期已计业绩费仍归卖方，回执列出该费与卖方扣费后转让损益；
> 同号同内容取原回执、改报/超量/新批号占用整笔退回；旧 SQLite 账启动自动迁移续用。
> 交付核对详见文末 **§8「转让功能交付说明（改动 / 实测 / 未完成）」**。

---

## 1. 业务语义（与题目逐条对齐）

| 规则 | 实现 |
|---|---|
| 每批录正整数份额 + 申购净值 | `POST /api/subscriptions`，Pydantic 校验 `shares≥1`、`nav≥1` 的整数；批次号可传或自动生成 `B-000001` |
| 以申购净值为初始高水位 | `batches.hwm = sub_nav`，同时写入水位聚合账 `water_levels[sub_nav] += shares` |
| 净值均用费前每份整数分 | 所有 `nav` 字段为整数「分/份」（100 = 1.00 元/份），接口与文档明确单位；不接受小数净值 |
| 费额用精确分数 | 全程 `fractions.Fraction`；SQLite 存分子/分母；回执给 `{numerator, denominator}` + 文本 + 精确十进制 + 元换算 |
| 申赎和结费按入账顺序生效 | 全局 `events.seq` 自增；所有生效判定按 `seq` 比较，写事务 `BEGIN IMMEDIATE` + 进程写锁串行化 |
| 期末录期号和净值，超水位按差额 20% 对剩余份额计费并抬高水位 | `POST /api/settlements`：`fee_per_share = (nav-hwm)/5`，`fee = shares×diff/5`，随后水位抬到 `nav` |
| 回执给本期总费 | 结费回执 `total_fee`（精确分数）+ 每个水位的明细 |
| 同期同值重报取原回执 | `periods.receipt_json` 保存首次回执；重放返回**逐字相同**的 JSON，响应头 `X-Idempotent-Replay: true` |
| 改报退回、原账照旧 | 同期异值 → `409 period_value_conflict`，事务回滚，不写任何事件/账目 |
| 按批赎回填份额和退出净值，超余量整笔退回 | `POST /api/redemptions`；`shares > remaining` → `409 insufficient_remaining_shares`，不写事件、不改账 |
| 回执给退出份额累计费和扣费损益 | 累计费 = 赎回份额 × 该批经历的各期每份费之和；`net_pnl = shares×(exit_nav-sub_nav) − cumulative_fee` |
| 退出份额此后不再计费 | 赎回立即扣减批次余量与水位聚合份额；赎回扫描期号区间为 `sub_seq < period.seq < redeem_seq` |
| **转让录入五要素** | `POST /api/transfers`：`transfer_id`（转让单号）、`seller_batch_id`（卖方批号）、`buyer_batch_id`（买方新批号）、`shares`（`StrictInt≥1` 正整数）、`price_nav`（`StrictInt≥1` 正整数分成交价）；布尔/小数字符串一律 422 |
| **受让份额按成交价记成本、接续原批高水位** | 买方新批 `sub_nav=cost_nav=price_nav`（赎回损益成本基准），`hwm=hwm_start=卖方转让时当前水位`；`source='transfer_in'` 并记录 `transfer_id/parent_batch_id` |
| **转让前已计业绩费仍归卖方** | 转让事务内按 `sub_seq < period.seq < transfer_seq` 线性重放卖方轨迹，`seller_accrued_fee = shares × Σ每份费`；回执同时给 `seller_gross_transfer_pnl = shares×(price−卖方sub_nav)` 与 `seller_net_transfer_pnl` |
| **买方只承担转让后新费** | 买方批 `sub_seq=转让事件 seq`、重放起点 `hwm_start=接续水位`；赎回时只扫描转让之后的期，转让前的费不进入买方回执 |
| **转让守恒** | 卖方余量 −T、买方新批 +T 且二者同一水位：`Σ batches.remaining` 与 `Σ water_levels.shares` 转让前后不变；回执给四个守恒快照与 `conservation_ok`，`/api/summary.share_conservation` 持续核对 |
| **转让幂等与整笔退回** | 同 `transfer_id` 且四内容字段相同 → 返回 `transfers.receipt_json` 原回执 + `X-Idempotent-Replay: true`；同号异内容 → `409 transfer_value_conflict`；`shares>卖方余量` → `409 insufficient_remaining_shares`（详情给余量）；买方批号已占用 → `409 batch_exists`；卖方不存在 → `404 batch_not_found`；所有拒绝均在写事件前/事务回滚，账面照旧 |
| **费账三桶勾稽** | `GET /api/summary` 精确分数核对：`结费总额 = 已赎回回执费 + 转让回执卖方归费 + 在持批次剩余份额×当前每份累计费`，差额必须 0 |
| **旧 SQLite 账续用** | `init_db()` 幂等建表 + 在线迁移：`batches` 补 `cost_nav/hwm_start/source/transfer_id/parent_batch_id` 并回填；`events.kind` CHECK 经表重建扩展 `transfer`（复制全部事件、保持 seq/sqlite_sequence 连续）；新增 `transfers` 表；旧账数据与勾稽不变，迁移后可直接转让 |
| 结费读写账目数与同水位批数无关 | 见 §3 的水位聚合账设计与 SQL trace 实证 |
| 出赎回/转让回执计算量随已结期数次线性增长 | 赎回/转让时按 `seq` 顺序线性重放该批已结期（O(P)），回执带 `periods_scanned`；150 期实测约 17 ms |

## 2. 快速开始

### Docker Compose（题目指定方式）

```bash
docker compose up --build        # 首次构建并启动
# 浏览器打开 http://localhost:8000/docs
docker compose logs -f           # 看日志
docker compose down              # 停止（命名卷 batch-fee-ledger-data 保留账本）
```

- 容器内服务监听 `0.0.0.0:8000`，宿主映射 `8000:8000`；
- SQLite 账本落在命名卷 `/data/ledger.db`（环境变量 `LEDGER_DB` 可改路径）；
- 内置 `HEALTHCHECK` 与 Compose healthcheck，`GET /healthz` 检查数据库连通性；
- 根路径 `/` 302 跳转到 `/docs`。

### 本地直接运行（无 Docker 时的等价验证方式）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或带独立测试账本：LEDGER_DB=/tmp/ledger.db uvicorn app.main:app --port 8000
```

### 演示

- 手动：按 [`DEMO.md`](DEMO.md) 在 `/docs` 点选示例执行（含 §7 转让动线：
  低于高水位 105 转让 → P2 nav=120 继续结费 → 买方 @125 赎回）；
- 脚本：`bash scripts/demo.sh`（可用 `BASE`、`TAG` 环境变量；带时间戳/TAG ID，可反复运行；
  脚本第 12 段为完整转让动线与三类退回演示）。
  本次实测完整输出存档于 [`DEMO_OUTPUT.txt`](DEMO_OUTPUT.txt)（`TAG=FINAL`，对本地
  uvicorn 执行，退出码 0；转让段 `FINAL-TR-*`）。

## 3. 数据模型与两条复杂度约束的落实

### 表（`app/db.py`）

- `events(seq PK AUTOINCREMENT, kind, ref, payload_json)`：全局入账顺序；
  `kind ∈ {subscribe, settle, redeem, transfer}`（旧库由迁移表重建扩展 CHECK）；
- `batches(batch_id PK, sub_nav, initial_shares, remaining_shares, hwm, sub_seq,
  cost_nav, hwm_start, source, transfer_id, parent_batch_id)`：批次账。
  `sub_nav` 是损益成本基准（申购=申购净值；受让=成交价）；`hwm` 是当前水位；
  `hwm_start` 是费用重放起点（申购=`sub_nav`；受让=接续的卖方水位）；
  `source` 区分 `subscription/transfer_in`；
- `water_levels(hwm PK, shares)`：**同水位聚合账**——一行 = 一个当前高水位值，
  `shares` = 处于该水位的所有批次剩余份额之和；转让在同一水位内过户，聚合行不变；
- `periods(period_no PK, nav, seq UNIQUE, total_fee_num/den, receipt_json)`：期账与原回执；
- `period_levels(period_no, seq, hwm_before, nav, diff, shares_at_level,
  fee_per_share_*, fee_*)`：每期每水位的精确费明细；
- `redemptions(redemption_id PK, batch_id, seq, shares, exit_nav, ...,
  cum_fee_*, gross_pnl_*, net_pnl_*, periods_scanned, receipt_json)`：赎回回执留账；
- `transfers(transfer_id PK, seq UNIQUE, seller_batch_id, buyer_batch_id UNIQUE,
  shares, price_nav, seller_sub_nav, inherited_hwm,
  seller_fee_ps_*, seller_fee_*, seller_gross_*, seller_net_*, seller_remaining,
  periods_scanned, fee_period_count, receipt_json)`：转让单与卖方归费/转让损益留账，
  `transfer_id` 幂等键。

### 结费：水位账 O(不同水位数)，与同水位批数无关

结费事务只：

1. 一次 `SELECT hwm, shares FROM water_levels`（读取全部**不同水位**账户）；
2. 对每个被跨越的旧水位执行一条 `DELETE`；
3. 一条 `INSERT ... ON CONFLICT DO UPDATE` 把所有被跨越水位的份额合并抬升到本期 `nav`
   （`excluded` 只带迁入份额，已存在的目标行靠 `ON CONFLICT` 累加，不重复计数）；
4. 一条集合式 `UPDATE batches SET hwm=nav WHERE hwm<nav` 同步批次水位（语句数与批数无关）；
5. 写 `periods` 主表与 `period_levels` 明细。

因此结费读写的「账目」是水位账户，数量只取决于不同高水位值的个数；
同一水位下挂 1 个批还是 50 个批，水位账的 SQL 操作模板完全相同
（自测用 `set_trace_callback` 对 k=1 与 k=50 做了计数与语句序列比对，均为
`SELECT×1 / DELETE×1 / INSERT-UPSERT×1`，见 `SELFTEST_OUTPUT.txt` 第 [1] 节）。

> 开发中随机差分曾抓到一个真实缺陷：当本期净值恰好等于一个**已存在**的水位账户时，
> 旧 UPSERT 把目标行既有份额又放进 `excluded` 导致重复累计、后续期多计费。
> 已修复并加入确定性回归 `collision_regression`（COL-A/COL-B/COL-P1..P3）。

### 赎回：O(已结期数) 线性重放

赎回回执不依赖任何缓存的批次累计费，而是按 `seq` 顺序扫描
`sub_seq < period.seq < redeem_seq` 的已结期，用批次初始水位 `sub_nav` 逐期推演：
`nav > hwm` 时累加 `Fraction(nav-hwm, 5)` 并抬 `hwm`。
退出份额累计费 = `redeemed_shares × Σ 每份费`。
计算量与已结期数 P 成线性；回执返回 `periods_scanned`（扫描期数）与
`fee_period_count`（实际触发费的期数）及逐期分摊明细。
150 期单调抬升场景下，赎回 HTTP+重放耗时约 **21 ms**，且数值精确
（每期差额 1 分 → 每份每期 1/5 分 → 150 期每份累计 30 分）。

### 费账勾稽（`GET /api/summary`）

恒等式（精确分数，差额必须为 0；转让加入后为三个归属桶）：

```
各期结费总额 = Σ 每笔赎回回执的退出份额累计费
            + Σ 每笔转让回执的转出份额卖方持有期已计费（仍归卖方）
            + Σ 仍持有批次的剩余份额 × 该批（按 hwm_start 轨迹）当前每份累计费
```

份额守恒（每次转让回执内有快照，`/api/summary` 持续核对）：

```
Σ batches.remaining_shares（基金总份额） = Σ water_levels.shares（水位汇总份额）
申购新增份额 Σ(source='subscription').initial − Σ redemptions.shares = 在持总份额
```

转让只在批次间过户：卖方减 T、买方新批增 T 且同水位，故两个合计都不变；
随机差分与全部脚本场景结束后 `fee_ledger.reconciled=true`、`reconciliation_diff=0`、
`share_conservation.equal=true`。

> 转让归费的一个关键细节：卖方批次的重放起点仍是其原申购净值，转让回执用
> `before_seq=转让seq` 截到转让前；买方新批的重放起点改为接续水位 `hwm_start`、
> 且只扫描 `sub_seq(=转让seq) < period.seq` 的期。于是同一期 P1 的费只会落在
> 卖方（含已转出 T 份的转让归费与卖方剩余份额），不会重复或遗漏。

## 4. HTTP 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 302 → `/docs` |
| GET | `/healthz` | 健康检查 + SQLite `SELECT 1` |
| POST | `/api/subscriptions` | 申购接单（批次号可选） |
| POST | `/api/settlements` | 期末结费 / 同期重放 / 改报 409 |
| POST | `/api/redemptions` | 按批赎回（超余量 409 整笔退回） |
| POST | `/api/transfers` | 份额转让（五要素；同号重放/改报 409；超量/批号占用 409） |
| GET | `/api/batches` | 批次台账（来源、成本/起始水位、余量、当前水位、每份累计费、已实现费/损益、转出归费） |
| GET | `/api/periods` | 各期原回执列表 |
| GET | `/api/redemptions` | 赎回回执列表 |
| GET | `/api/transfers` | 转让回执列表（按入账顺序） |
| GET | `/api/events?limit=` | 全局入账事件流（seq 顺序，含 `transfer`） |
| GET | `/api/summary` | 扣费前后损益对比 + 转让对比 + 三桶费账勾稽 + 份额守恒 + 水位账 + 最近净值盯市 |

错误响应统一为 `{"error":{"code","message","details"}}`：
`404 batch_not_found`、`409 batch_exists / period_value_conflict /
transfer_value_conflict / insufficient_remaining_shares`、`422` 参数校验
（转让份额/成交价为 `StrictInt`，拒绝 0、负数、布尔与字符串）。

## 5. 实测结果（交付前已实际执行）

| 验证 | 命令 | 结果 |
|---|---|---|
| 端到端自测（真实 uvicorn + SQLite + HTTP，含转让/迁移） | `python3 scripts/selftest.py` | **1177 项断言全部通过，退出码 0**；输出存档 `SELFTEST_OUTPUT.txt` |
| pytest 回归集（TestClient） | `python3 -m pytest tests/ -q` | **9 passed**（`test_ledger.py` 5 + `test_transfers.py` 4） |
| 转让随机差分（朴素逐批参考模型含转让语义） | 内置于 `selftest.py [4]`，种子 20261201、320 事件（含 ~16% 转让动作） | RND 命名空间每期总费、每笔转让归费/损益/接续水位/守恒、每笔赎回、在持费、**三桶恒等式**全部一致；全局勾稽差额 0 |
| 转让确定性场景 | `selftest.py [3b]`（TRF-T1/T2 + TRF-P1..P3） | 56 项断言全过：低于高水位归费 80/120、卖方净损益 120/420、买方赎回费 88/6、卖方清批费 126、三桶 420=220+200+0 |
| 旧 SQLite 账迁移续用 | `selftest.py [6]` + `tests/test_transfers.py::test_old_sqlite_ledger_migration_and_continuation` | 旧 schema 建账 → 迁移 → 旧动线勾稽 200=80+120 → 旧账上转让 20 份（归费 40、净 60）→ 200=80+40+80；seq 续接、重复 init 幂等 |
| 演示动线脚本（对运行中的 :8000 服务） | `BASE=http://127.0.0.1:8000 TAG=FINAL bash scripts/demo.sh` | **退出码 0**；输出 `DEMO_OUTPUT.txt`（含新增第 12 段转让动线） |
| Compose 清单校验 | PyYAML 解析 `docker-compose.yml` | YAML 合法，服务 `ledger-api` + 命名卷 `ledger-data` |
| /docs 与 OpenAPI | `curl /docs`、`/openapi.json` | 均 200，`/api/transfers` 路径与预填示例齐全 |

原演示动线实测数值（`DEMO_OUTPUT.txt` 前半段，`TAG=FINAL`）：

- `DEMO-FINAL-B1`：100 份 @100 分；`DEMO-FINAL-B2`：50 份 @100 分；
- P1 `nav=110`：水位 100 聚合 150 份 → **本期总费 300 分**；同值重放返回同一回执（响应头 `true`）；改报 112 → **409**；
- B1 部分赎回 40 份 @115：**累计费 80、费前损益 600、扣费损益 520 分**，余量 60；
  超量赎回 99999 → **409** 且详情余量 60、账目不变；
- P2 `nav=120`：仅余 110 水位聚合 110 份（B1 60 + B2 50）→ **总费 220 分**；
- B1 赎回剩余 60 份 @125：重放两期 → **累计费 240、费前 1500、扣费损益 1260**，余量 0；
- 精确分数批 3 份 @100，P3 `nav=101`：**总费 3/5 分**；赎回回执累计费 `3/5`、扣费损益 `12/5`。

**新增转让动线实测数值**（`DEMO_OUTPUT.txt` 转让段，服务以与 Dockerfile 相同的
`uvicorn app.main:app` 启动、独立临时账本）：

- `FINAL-TR-S` 100 份 @100 → `FINAL-TR-P1 nav=110` 总费 **200**，卖方水位 110；
- 转让单 `FINAL-TR-T1`：`FINAL-TR-S → FINAL-TR-B` 40 份 @**105**（低于水位 110）：
  卖方持有期归费 **80**（40×2）、费前转让损益 **200**、扣费后 **120**、卖方余 60；
  买方成本 **105**、接续高水位 **110**；`conservation_ok=true`，总份额/水位汇总前后均 150
  （全局口径含前半段留存的 `DEMO-FINAL-B2` 50 份；转让所在 110 水位账户前后均 100）；
- 同号重放响应头 `x-idempotent-replay: true` 且回执逐字相同；改份额 41 / 改价 →
  **409 transfer_value_conflict**；超量 99999 → **409 insufficient_remaining_shares**
  （余量 60）；复用买方批号 `FINAL-TR-B` → **409 batch_exists**；
- `FINAL-TR-P2 nav=120`：110 水位聚合 100（卖方 60+买方 40）→ 总费 **200**；
- 买方 `FINAL-TR-B` 赎回 40 @125：`periods_scanned=1`（只含转让后 P2）→
  累计费 **80**、费前 **800**（40×(125−105)）、扣费 **720**；
  卖方赎回余 60 @125：扫描两期 → 累计费 **240**、净 **1260**；
- 该次完整 demo 结束时 `GET /api/summary`：
  已计总费 `4603/5=920.6` = 已赎回 `3203/5=640.6` + 已转出归卖方 `80` +
  在持（`DEMO-FINAL-B2` 50 份 × 每份 4）`200`；`reconciled=true`、`diff=0`；
  `share_conservation={fund_total:50, water_aggregate:50, subscribed_minus_redeemed:50, equal:true}`。

自测覆盖还包括：入账顺序（结费前赎回/转让的份额不计费、晚于某期入账的批次不受该期影响）、
整数/字符串期号归一化与跨类型重放、未知批次/卖方 404、非法份额/净值/成交价 422
（含布尔与字符串的 StrictInt 拒绝）、根路径跳转、150 期线性扫描性能与数值
（本次实测赎回 HTTP+重放约 **17 ms**）。

## 6. 交付文件清单（本次新增，git 基线为空提交）

```
app/
  __init__.py        包说明与版本
  config.py          环境配置、单位与费率常量（LEDGER_DB 等）
  units.py           Fraction 序列化（分数对象/文本/十进制/元）
  errors.py          LedgerError 业务退回异常
  db.py              SQLite schema、连接、写事务、旧账迁移（events 表重建/batches 补列）
  schemas.py         Pydantic 请求/回执模型（含 TransferIn/TransferReceipt，StrictInt）与 OpenAPI 示例
  ledger.py          申购/结费/赎回/转让/查询/三桶汇总核心记账
  main.py            FastAPI 路由（含 /api/transfers）、异常处理、lifespan 建表、/docs 文案
tests/test_ledger.py    pytest 回归（5 用例：原申赎/结费/勾稽动线）
tests/test_transfers.py pytest 转让回归（4 用例：低于高水位全动线、幂等/退回、校验、旧账迁移）
scripts/selftest.py  1177 项端到端+转让差分+迁移+结构+性能自测
scripts/demo.sh      /docs 同动线命令行演示（含第 12 段转让动线）
Dockerfile           python:3.12-slim + uvicorn + HEALTHCHECK
docker-compose.yml   单服务 + 8000 端口 + 命名卷 + healthcheck
requirements.txt      运行依赖（fastapi/uvicorn/pydantic）
requirements-dev.txt  pytest/httpx
.dockerignore .gitignore conftest.py
DEMO.md              /docs 分步演示与预期数值（含 §7 转让动线）
DEMO_OUTPUT.txt      演示脚本实测输出（证据，含转让段）
SELFTEST_OUTPUT.txt  1177 项自测完整输出（证据）
```

## 7. 余项与限制（如实说明）

1. **本沙箱仍没有 Docker CLI / 守护进程**（本次交付前再次确认：`which docker/docker-compose/podman`
   均无结果、无 `/var/run/docker.sock`、`/usr/bin` 无 docker 二进制），因此**未能在本机实际执行
   `docker compose up --build`**。沙箱系统 Python 3.11 原本也没有 pip/fastapi，已用 get-pip
   引导并以 `--user` 安装 `requirements.txt`/`requirements-dev.txt`（fastapi 0.165 / pydantic 2.14 /
   uvicorn 0.55 / pytest 9）后完成全部验证。等价验证：用与 Dockerfile `CMD` 完全相同的
   `uvicorn app.main:app`（含 `--proxy-headers`）在 `127.0.0.1:8000` 启动服务，跑通
   `scripts/demo.sh`（退出码 0，输出存档 `DEMO_OUTPUT.txt`）与 `scripts/selftest.py`
   （1177 项全过，输出存档 `SELFTEST_OUTPUT.txt`）；`docker-compose.yml` 通过 PyYAML 解析；
   Dockerfile 为标准 python:3.12-slim 流程。在带 Docker 的环境执行
   `docker compose up --build` 即可复现（容器内 Python 3.12 与本地 3.11 的差异不影响
   所用语法与依赖）。
2. 服务按**单 worker** 部署；写路径有进程锁 + SQLite `BEGIN IMMEDIATE`/WAL/`busy_timeout`
   保证串行与一致性。若要多 worker 水平扩展，需把进程锁去掉并依赖 SQLite 写锁
   （或换 Postgres），当前回测台账场景单 worker 足够。
3. 单位采用题目明确的「费前每份整数分」；若上游净值实际是元的小数，需要先在录入层
   换算为整数分（当前接口拒绝小数净值）。费额是台账口径的**应计业绩费**（精确分数分），
   不模拟真实资金划转、税费或管理费；`/api/summary` 的盯市损益以最近一期净值标记。
4. 未加鉴权与多租户；这是本地回测/演示台账。生产化时应加认证、审计与备份。
5. 自测中的随机差分参考模型是独立的朴素逐批实现，与水位聚合实现互为对照；
   它验证了数值等价性，但不替代真实行情数据下的策略回测——本系统提供的是
   「分批申赎 + 高水位结费 + 扣费损益」的记账与回执能力，策略净值序列由期号录入驱动。
6. 转让语义按题目字面实现：买方高水位**无条件接续转让时卖方水位**（不与成交价取 max），
   因此「成交价高于水位」时买方费用轨迹仍从原水位起算；这正是题目要求的
   「按成交价记成本、接续原批高水位」。转让不产生资金划付/税费，转让损益是台账口径
   （与赎回回执同口径的精确分数应计值）。
7. 转让功能沿用单 worker + 进程写锁 + `BEGIN IMMEDIATE` 的串行化模型；转让与申赎/结费/赎回
   共用 `events.seq` 入账顺序，并发请求下 seq 顺序即事务取得写锁的顺序。

## 8. 转让功能交付说明（改动 / 实测 / 未完成）

### 8.1 做成了什么

- **新 API**：`POST /api/transfers`（五要素 + OpenAPI 中文说明与 5 个预填示例）、
  `GET /api/transfers`（回执列表）；`/docs` 文案新增「动线 B：低于高水位转让 → 继续结费 → 买方赎回」。
- **记账模型**：新增 `transfers` 表（单号幂等、精确分数费/损益、原回执 JSON）；
  `batches` 新增 `cost_nav / hwm_start / source / transfer_id / parent_batch_id`；
  费用重放 `_replay_batch_fee` 改为从 `hwm_start` 起算，使受让批只承担转让后新费。
- **归费与损益**：转让回执列出卖方持有期每份累计费、转出份额已计业绩费（归卖方）、
  卖方费前/扣费后转让损益、卖方余量；买方回执口径字段（成本=成交价、接续水位）。
- **守恒与勾稽**：转让在同水位内过户，回执含 4 个份额快照 + `conservation_ok`；
  `/api/summary` 升级为三桶精确勾稽（已计总费 = 已赎回 + 已转出归卖方 + 在持）与
  `share_conservation` / `transfer_comparison`；批次台账新增来源、成本/起始水位、
  转出份额与转出归费/损益汇总。
- **幂等与退回**：同号同内容取原回执（响应头 `X-Idempotent-Replay: true`）；
  同号改报 `409 transfer_value_conflict`；超余量 `409 insufficient_remaining_shares`；
  新批号占用 `409 batch_exists`；未知卖方 `404`；非法整数 `422`（`StrictInt` 拒布尔/字符串）。
  所有拒绝在写事件前抛出或事务回滚，账面照旧（自测逐项核对余量/水位/列表不变）。
- **旧账续用**：`db.init_db()` 自动迁移旧 SQLite 库（补列回填 + `events` CHECK 表重建
  + 建 `transfers`），迁移幂等、seq 连续；专门构造了旧 schema 账本验证迁移后勾稽与转让。
- **演示与证据**：`DEMO.md` 新增 §7 转让分步指南（含预期数值表）；`scripts/demo.sh`
  新增第 12 段完整转让动线；`DEMO_OUTPUT.txt`、`SELFTEST_OUTPUT.txt` 已用本次代码重新实测归档。

### 8.2 实际测过什么（本机真实执行）

- `python3 -m pytest tests/ -q` → **9 passed**（含新增 `tests/test_transfers.py` 4 用例：
  三期两转让的低于高水位全动线与三桶数值、幂等/冲突/超量/占用/404、StrictInt 校验、
  旧库迁移续用）；三个模块分别单独运行亦全绿。
- `python3 scripts/selftest.py` → **检查项 1177 个，失败 0，退出码 0**（归档
  `SELFTEST_OUTPUT.txt`）。新增覆盖：`[3b]` 56 项确定性转让断言（精确到分数，含
  420=220+200+0 与中途 420=0+200+220 两个三桶时点）；`[4]` 随机流加入转让动作与独立
  参考模型（320 事件、16 个随机转让守恒核对 + 命名空间三桶恒等式）；`[6]` 旧账迁移 12 项；
  原 808 项（含 SQL trace 结构、150 期性能、COL 碰撞回归，后者改为独立干净账本运行）全部保留通过。
- 以 Dockerfile 同款命令启动 `uvicorn app.main:app --host 127.0.0.1 --port 8000`
  （独立临时账本 `/tmp/demo-run/ledger.db`），执行
  `BASE=http://127.0.0.1:8000 TAG=FINAL bash scripts/demo.sh` → **退出码 0**；
  核验 `/docs` 200、`/openapi.json` 含 `/api/transfers`；最终 summary 三桶精确相等
  （4603/5 = 3203/5 + 80 + 200，diff 0）、份额守恒 50=50。
- 另用独立脚本构造**旧版 schema**（无 transfer/新列）SQLite 账，验证迁移、旧数据勾稽
  （200=80+120）、迁移后转让（200=80+40+80）与 seq 续接（1→4）。

### 8.3 未完成 / 受限的工作

- **未在本机执行 `docker compose up --build`**：沙箱无 Docker CLI/守护进程且无 root/sudo，
  无法构建镜像或起 Compose；已用同款 uvicorn 命令 + YAML 解析 + 依赖同版本实测替代。
  在有 Docker 的环境按 README §2 执行即可复现（Compose 文件本次未改结构，仅应用代码演进，
  镜像构建会 COPY 最新 `app/`）。
- 未做真实多 worker/并发压测；写串行化沿用单 worker + 进程锁 + SQLite 写锁设计，
  转让与其他写操作在同一把进程锁内、同一 `BEGIN IMMEDIATE` 事务。
- 未加鉴权/多租户/资金划转；转让的「成交价」仅用于成本与台账损益，不对接真实交易与税费。
- 未提交 git commit（按约定仅在用户要求时提交）；工作区保留全部改动与重新生成的证据文件。
