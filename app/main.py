"""FastAPI 接单入口。

启动（本地）：uvicorn app.main:app --host 0.0.0.0 --port 8000
启动（容器）：docker compose up --build
交互式演示：浏览器打开 http://localhost:8000/docs
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from . import config, db, ledger
from .errors import LedgerError
from .schemas import (
    RedemptionReceipt,
    RedemptionIn,
    SettlementIn,
    SettlementReceipt,
    SubscriptionIn,
    SubscriptionReceipt,
    TransferIn,
    TransferReceipt,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title=config.API_TITLE,
    version=config.API_VERSION,
    description=(
        "## 同一量化策略的分批申赎 · 高水位业绩费回测台账\n\n"
        "- 所有净值均为 **费前、每份、整数分**（100 = 1.00 元/份）。\n"
        "- 每批申购录入**正整数份额**与申购净值，申购净值即该批**初始高水位**。\n"
        "- 申购 / 赎回 / 结费按**入账序号**生效；SQLite 留账。\n"
        "- 期末录入期号与净值：净值高于某水位时，对该水位聚合的剩余份额按\n"
        "  **每份差额 × 20%** 计业绩费（`Fraction` 精确分数），并把水位抬到本期净值。\n"
        "- 同期同值重报返回**原回执**（响应头 `X-Idempotent-Replay: true`）；\n"
        "  同期异值 **409 整笔退回，原账照旧**。\n"
        "- 按批赎回填份额与退出净值；超出余量 **409 整笔退回**。\n"
        "  赎回回执给出**退出份额累计费**与**扣费损益**，退出份额此后不再计费。\n"
        "- `POST /api/transfers` 份额转让：填转让单号、卖方批号、买方新批号、转让份额、\n"
        "  每份成交价（正整数分）。受让份额**按成交价记成本**，并**接续原批转让时的高水位**；\n"
        "  转出份额在卖方持有期已计的业绩费**仍归卖方**（回执列出该费与卖方扣费后转让损益）；\n"
        "  买方按新批赎回，只承担转让后新计的费。转让前后基金总份额与水位汇总份额相等。\n"
        "  同号同内容重送取原回执（`X-Idempotent-Replay: true`），同号改报 / 余量不足 /\n"
        "  新批号已占用均 **409 整笔退回，账面照旧**。旧 SQLite 账本启动时自动迁移续用。\n\n"
        "### /docs 演示动线 A（低位申购 → 结费 → 部分赎回）\n"
        "1. `POST /api/subscriptions`：`{\"batch_id\":\"DEMO-B1\",\"shares\":100,\"nav\":100}`\n"
        "2. `POST /api/settlements`：`{\"period\":\"DEMO-P1\",\"nav\":110}` → 本期总费 200 分\n"
        "3. 再次调用同一期同值 → 原回执；把 nav 改成 112 → 409 退回\n"
        "4. `POST /api/redemptions`：`{\"batch_id\":\"DEMO-B1\",\"shares\":40,\"exit_nav\":115}`\n"
        "   → 累计费 80 分、费前损益 600 分、扣费损益 520 分、剩余 60 份\n"
        "5. `GET /api/summary` 查看扣费前后对比与费账勾稽（差额应为 0）。\n\n"
        "### /docs 演示动线 B（低于高水位转让 → 继续结费 → 买方赎回）\n"
        "1. 申购卖方批 `DEMO-TR-S` 100 份 @100；结费 `DEMO-TR-P1` nav=110（总费 200，水位抬到 110）\n"
        "2. `POST /api/transfers`："
        "`{\"transfer_id\":\"DEMO-TR-T1\",\"seller_batch_id\":\"DEMO-TR-S\","
        "\"buyer_batch_id\":\"DEMO-TR-B\",\"shares\":40,\"price_nav\":105}`\n"
        "   成交价 105 **低于当前高水位 110**：卖方持有期已计费 80 分归卖方、扣费后转让损益 120 分；\n"
        "   买方新批成本 105、接续高水位 110；总份额/水位份额前后均为 100\n"
        "3. 同单同内容重送 → 原回执；把 shares 改成 41 重报 → 409；超量转让 99999 → 409；\n"
        "   买方批号复用 `DEMO-TR-B` → 409 batch_exists\n"
        "4. 结费 `DEMO-TR-P2` nav=120：水位 110 聚合仍 100 份（卖方 60 + 买方 40）→ 总费 200\n"
        "5. 买方赎回 `DEMO-TR-B` 40 份 @125：只重放转让后的 P2 → 累计费 80、\n"
        "   费前损益 800（40×(125−105)）、扣费损益 720\n"
        "6. `GET /api/summary`：已计总费 = 已赎回 + 已转出（归卖方）+ 在持份额费用，差额 0。\n"
    ),
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)


# --------------------------------------------------------------------------- #
# 异常处理
# --------------------------------------------------------------------------- #

@app.exception_handler(LedgerError)
async def ledger_error_handler(_request: Request, exc: LedgerError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


# --------------------------------------------------------------------------- #
# 基础路由
# --------------------------------------------------------------------------- #

@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs", status_code=302)


@app.get(
    "/healthz",
    tags=["基础"],
    summary="健康检查（含 SQLite 连通性）",
    response_model=dict[str, Any],
)
def healthz() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "service": "batch-fee-ledger", "db_path": config.DB_PATH}


# --------------------------------------------------------------------------- #
# 接单：申购 / 结费 / 赎回
# --------------------------------------------------------------------------- #

_SUB_EXAMPLES = {
    "low_subscribe": {
        "summary": "演示：低位 1.00 元/份 申购 100 份",
        "value": {"batch_id": "DEMO-B1", "shares": 100, "nav": 100},
    },
    "auto_batch_id": {
        "summary": "不填批次号，由台账生成 B-000001",
        "value": {"shares": 20, "nav": 98},
    },
}

_SETTLE_EXAMPLES = {
    "settle_up": {
        "summary": "演示：期末净值 1.10 元（110 分），高于初始水位 100",
        "value": {"period": "DEMO-P1", "nav": 110},
    },
    "settle_flat": {
        "summary": "净值未超过任何水位：零费，期号仍入账",
        "value": {"period": "DEMO-P0", "nav": 95},
    },
}

_REDEEM_EXAMPLES = {
    "partial_redeem": {
        "summary": "演示：对 DEMO-B1 部分赎回 40 份，退出净值 1.15 元（115 分）",
        "value": {"batch_id": "DEMO-B1", "shares": 40, "exit_nav": 115},
    },
    "over_reject": {
        "summary": "超出余量：整笔退回（409），账目不变",
        "value": {"batch_id": "DEMO-B1", "shares": 99999, "exit_nav": 115},
    },
}

_TRANSFER_EXAMPLES = {
    "below_hwm_transfer": {
        "summary": "演示：低于高水位转让 40 份，成交价 1.05 元（105 分），卖方水位已到 110",
        "value": {
            "transfer_id": "DEMO-TR-T1",
            "seller_batch_id": "DEMO-TR-S",
            "buyer_batch_id": "DEMO-TR-B",
            "shares": 40,
            "price_nav": 105,
        },
    },
    "same_id_replay": {
        "summary": "同转让单号同内容重送：返回原回执（响应头 X-Idempotent-Replay=true）",
        "value": {
            "transfer_id": "DEMO-TR-T1",
            "seller_batch_id": "DEMO-TR-S",
            "buyer_batch_id": "DEMO-TR-B",
            "shares": 40,
            "price_nav": 105,
        },
    },
    "changed_report_reject": {
        "summary": "同单号改报份额/价格：409 transfer_value_conflict，原账照旧",
        "value": {
            "transfer_id": "DEMO-TR-T1",
            "seller_batch_id": "DEMO-TR-S",
            "buyer_batch_id": "DEMO-TR-B",
            "shares": 41,
            "price_nav": 105,
        },
    },
    "over_transfer_reject": {
        "summary": "转让份额超过卖方余量：409 insufficient_remaining_shares 整笔退回",
        "value": {
            "transfer_id": "DEMO-TR-OVER",
            "seller_batch_id": "DEMO-TR-S",
            "buyer_batch_id": "DEMO-TR-OVER-B",
            "shares": 99999,
            "price_nav": 105,
        },
    },
    "occupied_buyer_reject": {
        "summary": "买方新批号已占用（如 DEMO-TR-B）：409 batch_exists 整笔退回",
        "value": {
            "transfer_id": "DEMO-TR-DUPB",
            "seller_batch_id": "DEMO-TR-S",
            "buyer_batch_id": "DEMO-TR-B",
            "shares": 10,
            "price_nav": 106,
        },
    },
}


@app.post(
    "/api/subscriptions",
    response_model=SubscriptionReceipt,
    tags=["接单"],
    summary="录入一批申购（正整数份额 + 申购净值，申购净值即初始高水位）",
    response_description="申购回执",
)
def create_subscription(
    payload: SubscriptionIn = Body(..., openapi_examples=_SUB_EXAMPLES),
) -> SubscriptionReceipt:
    with db.write_tx() as conn:
        receipt = ledger.subscribe(conn, payload.batch_id, payload.shares, payload.nav)
    return SubscriptionReceipt(**receipt)


@app.post(
    "/api/settlements",
    response_model=SettlementReceipt,
    tags=["接单"],
    summary="期末录入期号与净值并结费（同期同值取原回执，改报 409 退回）",
    response_description="本期结费回执（含本期总费精确分数）",
)
def create_settlement(
    response: Response,
    payload: SettlementIn = Body(..., openapi_examples=_SETTLE_EXAMPLES),
) -> SettlementReceipt:
    with db.write_tx() as conn:
        receipt, replayed = ledger.settle(conn, payload.period, payload.nav)
    if replayed:
        # 回执本体是首次原回执；用响应头标明这是幂等重放。
        response.headers["X-Idempotent-Replay"] = "true"
    return SettlementReceipt(**receipt)


@app.post(
    "/api/redemptions",
    response_model=RedemptionReceipt,
    tags=["接单"],
    summary="按批赎回（份额 + 退出净值；超余量整笔退回）",
    response_description="赎回回执：退出份额累计费 + 扣费损益",
)
def create_redemption(
    payload: RedemptionIn = Body(..., openapi_examples=_REDEEM_EXAMPLES),
) -> RedemptionReceipt:
    with db.write_tx() as conn:
        receipt = ledger.redeem(conn, payload.batch_id, payload.shares, payload.exit_nav)
    return RedemptionReceipt(**receipt)


@app.post(
    "/api/transfers",
    response_model=TransferReceipt,
    tags=["接单"],
    summary="份额转让（转让单号/卖方批号/买方新批号/份额/每份成交价；幂等与整笔退回）",
    response_description=(
        "转让回执：卖方持有期已计业绩费（归卖方）+ 卖方扣费后转让损益；"
        "买方新批成本=成交价、高水位接续卖方转让时水位；份额守恒核对"
    ),
)
def create_transfer(
    response: Response,
    payload: TransferIn = Body(..., openapi_examples=_TRANSFER_EXAMPLES),
) -> TransferReceipt:
    with db.write_tx() as conn:
        receipt, replayed = ledger.transfer(
            conn,
            payload.transfer_id,
            payload.seller_batch_id,
            payload.buyer_batch_id,
            payload.shares,
            payload.price_nav,
        )
    if replayed:
        # 回执本体是首次原回执；用响应头标明这是幂等重放。
        response.headers["X-Idempotent-Replay"] = "true"
    return TransferReceipt(**receipt)


# --------------------------------------------------------------------------- #
# 账目查询与扣费前后对比
# --------------------------------------------------------------------------- #

@app.get(
    "/api/batches",
    tags=["账目"],
    summary="批次台账：余量、当前水位、每份累计费、已赎回费与已实现扣费损益",
)
def get_batches() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        return {"batches": ledger.list_batches(conn)}
    finally:
        conn.close()


@app.get(
    "/api/periods",
    tags=["账目"],
    summary="已结期回执列表（按入账顺序）",
)
def get_periods() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        return {"periods": ledger.list_periods(conn)}
    finally:
        conn.close()


@app.get(
    "/api/redemptions",
    tags=["账目"],
    summary="赎回回执列表（按入账顺序）",
)
def get_redemptions() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        return {"redemptions": ledger.list_redemptions(conn)}
    finally:
        conn.close()


@app.get(
    "/api/transfers",
    tags=["账目"],
    summary="转让回执列表（按入账顺序；含卖方归费与扣费转让损益）",
)
def get_transfers() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        return {"transfers": ledger.list_transfers(conn)}
    finally:
        conn.close()


@app.get(
    "/api/events",
    tags=["账目"],
    summary="全局入账事件流（seq 即入账顺序，默认最近 200 条）",
)
def get_events(limit: int = 200) -> dict[str, Any]:
    limit = max(1, min(int(limit), 2000))
    conn = db.read_conn()
    try:
        return {"events": ledger.list_events(conn, limit=limit)}
    finally:
        conn.close()


@app.get(
    "/api/summary",
    tags=["账目"],
    summary="扣费前后损益对比 + 费账勾稽（勾稽差额应为 0）",
)
def get_summary() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        return ledger.summary(conn)
    finally:
        conn.close()
