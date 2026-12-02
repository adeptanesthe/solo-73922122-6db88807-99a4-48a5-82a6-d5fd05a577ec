# /docs 演示指南：低位申购 → 结费 → 部分赎回

启动服务后打开 <http://localhost:8000/docs>（根路径 `/` 会 302 跳到 `/docs`）。
Swagger UI 中每个接口都带中文说明和预填示例，按下面顺序点 **Try it out → Execute** 即可。

> 单位约定：净值一律是**费前、每份、整数分**（`100 = 1.00 元/份`，`110 = 1.10 元/份`）；
> 费额/损益以**分**为单位，用精确分数 `{numerator, denominator}` 表示。

## 0. 启动

```bash
docker compose up --build        # 推荐；http://localhost:8000/docs
# 或本地：pip install -r requirements.txt && uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 1. 低位申购一批（初始高水位 = 申购净值）

`POST /api/subscriptions`，选择示例 **low_subscribe**：

```json
{ "batch_id": "DEMO-B1", "shares": 100, "nav": 100 }
```

回执：`batch_id=DEMO-B1`，`initial_hwm=100`，`remaining_shares=100`。

## 2. 期末结费（净值高于水位，按差额 20% 计费并抬水位）

`POST /api/settlements`，示例 **settle_up**：

```json
{ "period": "DEMO-P1", "nav": 110 }
```

回执关键值：

- `total_fee = 200/1 分`（= 100 份 × (110−100) 分 × 20%）；
- `levels[0]`：`hwm_before=100, shares=100, diff=10, fee_per_share=2/1, fee=200/1`；
- `affected_water_levels=1`。

## 3. 幂等重报与改报退回

- 再发一次完全相同的 `{"period":"DEMO-P1","nav":110}`：返回**与第 2 步逐字相同的原回执**，
  响应头带 `X-Idempotent-Replay: true`。
- 改报 `{"period":"DEMO-P1","nav":112}`：HTTP **409**
  `error.code = period_value_conflict`，原账不变；`GET /api/periods` 中 P1 仍是 110/总费 200。

## 4. 部分赎回（回执给退出份额累计费与扣费损益）

`POST /api/redemptions`，示例 **partial_redeem**：

```json
{ "batch_id": "DEMO-B1", "shares": 40, "exit_nav": 115 }
```

回执关键值：

| 字段 | 值 | 含义 |
|---|---|---|
| `cumulative_fee` | `80/1` 分 | 40 份 × 每份费 2（P1 差额 10×20%） |
| `gross_pnl` | `600/1` 分 | 40 × (115−100) 费前损益 |
| `net_pnl` | `520/1` 分 | 600 − 80 扣费损益 |
| `remaining_shares` | 60 | 批次剩余 |
| `periods_scanned` | 1 | 线性重放的已结期数 |

## 5. 超余量整笔退回

```json
{ "batch_id": "DEMO-B1", "shares": 99999, "exit_nav": 115 }
```

→ HTTP **409** `insufficient_remaining_shares`，`details.remaining_shares=60`；
`GET /api/batches` 中余量仍是 60，没有任何账目变动。

## 6. 二期结费与清批（验证退出份额不再计费）

```json
POST /api/settlements   { "period": "DEMO-P2", "nav": 120 }
```

P1 后水位已抬到 110，且第 4 步已退出 40 份，故本期只对剩余 60 份计费：
`total_fee = 60 × (120−110) × 20% = 120 分`。

```json
POST /api/redemptions   { "batch_id": "DEMO-B1", "shares": 60, "exit_nav": 125 }
```

线性重放两期（每份费 2 + 2 = 4）：`cumulative_fee=240`，`gross_pnl=1500`，
`net_pnl=1260`，`remaining_shares=0`。

## 7. 份额转让：低于高水位转让后继续结费与赎回（本次新增）

`POST /api/transfers` 填写 **转让单号、卖方批号、买方新批号、转让份额（正整数）、
每份成交价（正整数分）**。核心规则：

- 受让份额**按成交价记成本**（买方以后赎回的费前损益对成交价计算）；
- 买方新批**接续卖方在转让时的高水位**（费用轨迹不断档）；
- 转出份额在卖方持有期间**已计的业绩费仍归卖方**，回执列出这笔费与卖方扣费后转让损益；
- 买方按新批赎回时**只承担转让之后新计的费**；
- 转让前后基金总份额与水位汇总份额相等（同水位过户，聚合账净变动为 0）；
- 同转让单号同内容重送取原回执（`X-Idempotent-Replay: true`），同号改报 `409`；
  卖方余量不足或买方新批号已占用均 `409` 整笔退回、账面照旧。

### 7.1 准备：低位申购 + 一期结费（把卖方水位抬到 110）

```json
POST /api/subscriptions  { "batch_id": "DEMO-TR-S", "shares": 100, "nav": 100 }
POST /api/settlements    { "period": "DEMO-TR-P1", "nav": 110 }
```

P1 总费 `200/1` 分（100×(110−100)×20%），卖方批 `DEMO-TR-S` 高水位 = 110。

### 7.2 低于高水位转让 40 份，成交价 105 分（1.05 元 < 高水位 1.10 元）

```json
POST /api/transfers
{
  "transfer_id": "DEMO-TR-T1",
  "seller_batch_id": "DEMO-TR-S",
  "buyer_batch_id": "DEMO-TR-B",
  "shares": 40,
  "price_nav": 105
}
```

回执关键值（与 `DEMO_OUTPUT.txt` 中 `TAG=FINAL` 实测一致）：

| 字段 | 值 | 含义 |
|---|---|---|
| `seller_accrued_fee` | `80/1` 分 | 40 份 × P1 每份费 2（卖方持有期已计，**仍归卖方**） |
| `seller_gross_transfer_pnl` | `200/1` 分 | 40 × (105−100) 卖方费前转让损益 |
| `seller_net_transfer_pnl` | `120/1` 分 | 200 − 80 卖方**扣费后转让损益** |
| `seller_remaining_shares` | 60 | 卖方余量 |
| `buyer_cost_nav` | 105 | 买方按成交价记成本 |
| `buyer_inherited_hwm` | 110 | 买方接续原批转让时高水位（不是成交价 105） |
| `conservation_ok` | `true` | 总份额/水位汇总转让前后相等（本单口径均为 100；与同库其他批次合并看全局值） |
| `fee_breakdown[0]` | `fee_for_transferred_shares=80/1` | 逐期归费明细（TR-P1） |

### 7.3 幂等与三类退回（都不改账）

- 同内容重送同一 `transfer_id` → 返回**逐字相同原回执**，响应头 `X-Idempotent-Replay: true`；
- 同单号把 `shares` 改成 41（或改 `price_nav`）→ **409 `transfer_value_conflict`**；
- `shares: 99999`（卖方仅余 60）→ **409 `insufficient_remaining_shares`**，
  `details.remaining_shares=60`；
- `buyer_batch_id` 复用已存在的 `DEMO-TR-B` → **409 `batch_exists`**；
- 未知卖方批号 → **404 `batch_not_found`**；`shares=0` 或 `price_nav=0` → **422**
  （数值字段为 `StrictInt`，布尔/小数字符串同样 422）。

### 7.4 转让后继续结费

```json
POST /api/settlements   { "period": "DEMO-TR-P2", "nav": 120 }
```

水位 110 聚合份额 = 卖方剩余 60 + 买方新批 40 = **100**（转让不改变该水位聚合），
差额 10、每份费 2 → 本期总费 **200 分**；两批水位同步抬到 120。

### 7.5 买方按新批赎回（只承担转让后新计的费）

```json
POST /api/redemptions   { "batch_id": "DEMO-TR-B", "shares": 40, "exit_nav": 125 }
```

- `periods_scanned=1`：只重放转让之后的 `DEMO-TR-P2`，**不含转让前的 P1**；
- `cumulative_fee = 40 × 2 = 80/1` 分（转让前那 80 分已由转让回执归卖方）；
- `gross_pnl = 40 × (125−105) = 800/1`（成本用成交价 105）；
- `net_pnl = 720/1`。

卖方随后可赎回剩余 60 份 `DEMO-TR-S` @125：重放 P1+P2，累计费 `240`、
费前 `1500`、扣费损益 `1260`（见 `scripts/demo.sh` 第 12.10 步与 `DEMO_OUTPUT.txt`）。

### 7.6 汇总三桶勾稽

`GET /api/summary` 的 `fee_ledger` 用精确分数核对：

```
各期结费总额 = fees_attributed_to_redeemed（已赎回份额承担）
            + fees_attributed_to_transferred（已转出份额在卖方持有期承担，归卖方）
            + fees_accrued_on_remaining（在持批次剩余份额 × 当前每份累计费）
```

转让动线闭环后 `reconciled=true`、`reconciliation_diff=0`；
`share_conservation.equal=true`（`fund_total_shares == water_aggregate_shares`）。
转让回执列表见 `GET /api/transfers`，事件流中 `kind="transfer"` 即转让入账序号。

> 命令行等价动线（含上述全部步骤与退回演示）：`BASE=http://127.0.0.1:8000 TAG=FINAL bash scripts/demo.sh`，
> 完整实测输出存档于 [`DEMO_OUTPUT.txt`](DEMO_OUTPUT.txt)（其中转让段为 `FINAL-TR-*`）。

## 8. 精确分数与同水位聚合（可选延伸）

```json
POST /api/subscriptions { "batch_id": "F-G1", "shares": 3, "nav": 100 }
POST /api/subscriptions { "batch_id": "F-G2", "shares": 7, "nav": 100 }
POST /api/settlements   { "period": "F-P1", "nav": 101 }
```

两个批次同水位 100，结费只产生**一个水位账户明细**（`shares=10`）：
每份费 `1/5` 分、本期总费 `2/1` 分；赎回 F-G1 的 3 份时累计费为精确的 `3/5` 分，
扣费损益 `12/5` 分。

## 9. 扣费前后对比与勾稽

`GET /api/summary`：

- `realized_comparison`：费前损益 / 已赎回份额累计费 / 扣费后损益（含买方按成交价成本赎回的损益）；
- `transfer_comparison`：全部转让单的卖方费前转让损益 / 归卖方的转出份额已计费 / 卖方扣费后转让损益；
- `fee_ledger`：结费计费总额 = 已赎回归属费 + **已转出归卖方费** + 剩余份额应计费，
  `reconciled=true`、`reconciliation_diff=0/1`（精确分数）；
- `share_conservation` / `shares`：申购新增 − 赎回 = 在持总份额 = 水位汇总份额；
  `total_transferred` 为累计过户份额（不改变总份额）；
- `water_levels`：当前各水位聚合份额（转让在同一水位内过户，聚合值不变）。

> 命令行等价动线见 `scripts/demo.sh`（带时间戳/`TAG` ID，可反复运行，已含转让段），
> 一次完整实测输出存档在 `DEMO_OUTPUT.txt`（9 条 pytest 与 1177 项自测的结果见
> `SELFTEST_OUTPUT.txt` 与 README §5）。
