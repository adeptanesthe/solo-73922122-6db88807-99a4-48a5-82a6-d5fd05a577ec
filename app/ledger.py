"""核心记账逻辑（与 Web 框架无关，可直接在 SQLite 连接上调用）。

记账顺序模型
------------
events.seq 是全局入账序号。申购 / 结费 / 赎回都先落 events，随后在同一事务内
更新账目。所有生效判定只看 seq：

- 结费只对「结费时已入账」的批次生效（其 sub_seq < 本期 seq）；
- 赎回只对「赎回时仍在余量内」的份额生效，赎回之后的结费不再覆盖退出份额；
- 赎回回执的累计费通过按 seq 线性重放已结期数得到，计算量 O(已结期数)。

水位聚合账
----------
同一高水位值的所有批次合并为 water_levels 一行（份额求和）。结费遇到
nav > hwm 时：按该水位聚合份额计算总额费，删除旧水位行，把全部被跨越水位
合并抬升到 nav 行。结费读写的水位账目数 = 不同水位值的数量，与每个水位下
的批次数无关。
"""

from __future__ import annotations

import json
from fractions import Fraction
from typing import Any

from . import config
from .errors import LedgerError
from .units import frac_decimal, frac_obj, frac_text, fen_to_yuan_text

_ALL_SEQ = 10**18  # 汇总/对账时重放全部已结期

_FEE_DEN = config.PERFORMANCE_FEE_RATE_DEN  # 20% = 1/5


# --------------------------------------------------------------------------- #
# 基础辅助
# --------------------------------------------------------------------------- #

def _insert_event(conn, kind: str, ref: str, payload: dict[str, Any]) -> int:
    cur = conn.execute(
        "INSERT INTO events(kind, ref, payload_json) VALUES (?, ?, ?)",
        (kind, ref, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )
    return int(cur.lastrowid)


def _frac_fields(f: Fraction) -> dict[str, Any]:
    """扁平金额对象：既是精确分数（numerator/denominator），又带可读文本。"""
    return {
        "numerator": f.numerator,
        "denominator": f.denominator,
        "text": frac_text(f),
        "decimal": frac_decimal(f),
        "yuan": fen_to_yuan_text(f),
    }


def _load_receipt(row) -> dict[str, Any]:
    return json.loads(row["receipt_json"])


# --------------------------------------------------------------------------- #
# 申购
# --------------------------------------------------------------------------- #

def subscribe(conn, batch_id: str | None, shares: int, nav: int) -> dict[str, Any]:
    """录入一批申购。正整数份额 + 费前整数分申购净值；申购净值即初始高水位。"""
    if batch_id is None or not str(batch_id).strip():
        seq = _insert_event(conn, "subscribe", "", {"shares": shares, "nav": nav})
        batch_id = f"B-{seq:06d}"
        conn.execute("UPDATE events SET ref = ? WHERE seq = ?", (batch_id, seq))
    else:
        batch_id = str(batch_id).strip()
        dup = conn.execute("SELECT batch_id FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if dup is not None:
            raise LedgerError(
                409,
                "batch_exists",
                f"批次号 {batch_id} 已入账，申购接单被退回（如需追加请使用新批次号）",
                {"batch_id": batch_id},
            )
        seq = _insert_event(conn, "subscribe", batch_id, {"shares": shares, "nav": nav})

    conn.execute(
        """
        INSERT INTO batches(
            batch_id, sub_nav, initial_shares, remaining_shares, hwm, sub_seq,
            cost_nav, hwm_start, source
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'subscription')
        """,
        (batch_id, nav, shares, shares, nav, seq, nav, nav),
    )
    # 同水位聚合：初始水位 = 申购净值。
    conn.execute(
        """
        INSERT INTO water_levels(hwm, shares) VALUES (?, ?)
        ON CONFLICT(hwm) DO UPDATE SET shares = water_levels.shares + excluded.shares
        """,
        (nav, shares),
    )

    return {
        "receipt_type": "subscription",
        "batch_id": batch_id,
        "seq": seq,
        "shares": shares,
        "subscription_nav": nav,
        "initial_hwm": nav,
        "remaining_shares": shares,
        "unit": "净值单位：费前每份整数分（100 = 1.00 元/份）；份额为正整数",
        "message": f"批次 {batch_id} 已按入账序号 {seq} 入账，申购净值 {nav} 分/份登记为初始高水位。",
    }


# --------------------------------------------------------------------------- #
# 期末结费
# --------------------------------------------------------------------------- #

def settle(conn, period: int | str, nav: int) -> tuple[dict[str, Any], bool]:
    """录入一期净值并结费。返回 (回执, 是否为重放)。

    同期同值：返回首次回执（replayed=True 由路由加响应头，回执本体保持原样）。
    同期异值：抛 LedgerError(409)，事务回滚，原账照旧。
    """
    period_key = str(period).strip()
    if not period_key:
        raise LedgerError(422, "empty_period", "期号不能为空")

    existing = conn.execute(
        "SELECT nav, receipt_json FROM periods WHERE period_no = ?", (period_key,)
    ).fetchone()
    if existing is not None:
        if int(existing["nav"]) == nav:
            return _load_receipt(existing), True
        raise LedgerError(
            409,
            "period_value_conflict",
            f"期号 {period_key} 已按净值 {existing['nav']} 分结账；"
            f"改报净值 {nav} 分被整笔退回，原账照旧。",
            {
                "period": period_key,
                "existing_nav": int(existing["nav"]),
                "reported_nav": nav,
            },
        )

    seq = _insert_event(conn, "settle", period_key, {"nav": nav})

    # 读取全部当前水位账户（一行 = 一个不同高水位；与同水位批数无关）。
    level_rows = conn.execute(
        "SELECT hwm, shares FROM water_levels ORDER BY hwm ASC"
    ).fetchall()

    items: list[dict[str, Any]] = []
    total_fee = Fraction(0, 1)
    crossed: list[tuple[int, int, int, Fraction, Fraction]] = []
    crossed_shares_sum = 0

    for row in level_rows:
        hwm = int(row["hwm"])
        level_shares = int(row["shares"])
        if hwm < nav:
            diff = nav - hwm  # 整数分
            fee_per_share = Fraction(diff, _FEE_DEN)  # diff × 20% = diff/5（分/份）
            fee = Fraction(level_shares * diff, _FEE_DEN)
            total_fee += fee
            crossed.append((hwm, level_shares, diff, fee_per_share, fee))
            crossed_shares_sum += level_shares
            items.append(
                {
                    "hwm_before": hwm,
                    "nav": nav,
                    "shares": level_shares,
                    "diff": diff,
                    "fee_per_share": frac_obj(fee_per_share),
                    "fee": frac_obj(fee),
                }
            )
        # hwm == nav：该水位账户本期不触发，份额保留在目标行中；
        # hwm > nav：本期不触发，水位原样保留。

    # 水位账迁移：每个被跨越的旧水位账户删除，份额合并抬升到本期净值账户。
    for hwm, _shares, _diff, _fps, _fee in crossed:
        conn.execute("DELETE FROM water_levels WHERE hwm = ?", (hwm,))
    if crossed:
        # 注意：excluded 只带「本次迁入份额」crossed_shares_sum。
        # 若 nav 目标行已存在（hwm == nav 的账户未被删除），ON CONFLICT 会把
        # 迁入份额加到其既有份额上；若不存在则直接插入。两种情况都不重复计数。
        conn.execute(
            """
            INSERT INTO water_levels(hwm, shares) VALUES (?, ?)
            ON CONFLICT(hwm) DO UPDATE SET shares = water_levels.shares + excluded.shares
            """,
            (nav, crossed_shares_sum),
        )
        # 批次水位同步：一条集合式 UPDATE，语句数与批数无关。
        conn.execute("UPDATE batches SET hwm = ? WHERE hwm < ?", (nav, nav))

    receipt: dict[str, Any] = {
        "receipt_type": "period_settlement",
        "period": period_key,
        "seq": seq,
        "nav": nav,
        "unit": "净值为费前每份整数分；费额单位为分，采用精确分数",
        "fee_rate": "超过高水位差额的 20%（即 1/5）",
        "total_fee": frac_obj(total_fee),
        "total_fee_text": frac_text(total_fee),
        "total_fee_decimal": frac_decimal(total_fee),
        "total_fee_yuan": fen_to_yuan_text(total_fee),
        "affected_water_levels": len(crossed),
        "water_accounts_read": len(level_rows),
        "levels": items,
        "replayed": False,
        "message": (
            f"期号 {period_key} 按入账序号 {seq} 结费完成：本期总费 {frac_text(total_fee)}；"
            f"跨越并抬升 {len(crossed)} 个水位账户（水位账读写数与同水位批数无关）。"
        ),
    }

    conn.execute(
        """
        INSERT INTO periods(period_no, nav, seq, total_fee_num, total_fee_den, receipt_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            period_key,
            nav,
            seq,
            total_fee.numerator,
            total_fee.denominator,
            json.dumps(receipt, ensure_ascii=False),
        ),
    )

    # 期主表落账后再写水位明细（period_levels.period_no 外键指向 periods）。
    for hwm, level_shares, diff, fps, fee in crossed:
        conn.execute(
            """
            INSERT INTO period_levels(
                period_no, seq, hwm_before, nav, diff, shares_at_level,
                fee_per_share_num, fee_per_share_den, fee_num, fee_den
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                period_key,
                seq,
                hwm,
                nav,
                diff,
                level_shares,
                fps.numerator,
                fps.denominator,
                fee.numerator,
                fee.denominator,
            ),
        )
    return receipt, False


# --------------------------------------------------------------------------- #
# 赎回：线性重放已结期数
# --------------------------------------------------------------------------- #

def _replay_batch_fee(
    conn,
    batch: Any,
    before_seq: int = _ALL_SEQ,
) -> tuple[Fraction, list[dict[str, Any]], int, int]:
    """按入账顺序线性重放该批经历的结费，求「每份累计费」。

    只统计 sub_seq < period.seq < before_seq 的期：
    - 早于申购/受让入账的期不适用；
    - 晚于（或等于）本次赎回/转让事件的期不适用——退出份额此后不再计费。

    重放起点水位取 batches.hwm_start：
    - 普通申购批 hwm_start = sub_nav（申购净值即初始高水位）；
    - 转让受让批 hwm_start = 转让时接续的卖方高水位（与其成交价成本无关），
      因此买方只承担转让后新计的费；转让前已计的费由转让回执归属卖方。

    返回 (每份累计费 Fraction, 逐期触发明细, 重放后当前水位, 实际扫描期数)。
    复杂度 O(已结期数)。
    """
    sub_seq = int(batch["sub_seq"])
    row_keys = batch.keys() if hasattr(batch, "keys") else []
    if "hwm_start" in row_keys and batch["hwm_start"] is not None:
        start_hwm = int(batch["hwm_start"])
    else:  # 防御性回退：极旧行无 hwm_start 时以入账净值为起点
        start_hwm = int(batch["sub_nav"])
    hwm = start_hwm
    cum_fps = Fraction(0, 1)
    breakdown: list[dict[str, Any]] = []

    periods = conn.execute(
        """
        SELECT period_no, nav, seq FROM periods
        WHERE seq > ? AND seq < ?
        ORDER BY seq ASC
        """,
        (sub_seq, before_seq),
    ).fetchall()
    scanned = len(periods)

    for p in periods:
        nav = int(p["nav"])
        if nav > hwm:
            diff = nav - hwm
            fps = Fraction(diff, _FEE_DEN)
            cum_fps += fps
            breakdown.append(
                {
                    "period": p["period_no"],
                    "hwm_before": hwm,
                    "nav": nav,
                    "diff": diff,
                    "fee_per_share": frac_obj(fps),
                }
            )
            hwm = nav
    return cum_fps, breakdown, hwm, scanned


def redeem(conn, batch_id: str, shares: int, exit_nav: int) -> dict[str, Any]:
    """按批赎回。超余量整笔退回；否则出回执并扣减余量与水位聚合份额。"""
    batch = conn.execute(
        "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise LedgerError(
            404,
            "batch_not_found",
            f"批次 {batch_id} 不存在，赎回接单被退回",
            {"batch_id": batch_id},
        )

    remaining = int(batch["remaining_shares"])
    if shares > remaining:
        raise LedgerError(
            409,
            "insufficient_remaining_shares",
            f"赎回 {shares} 份超过批次 {batch_id} 剩余 {remaining} 份，整笔退回，账目不变。",
            {
                "batch_id": batch_id,
                "requested_shares": shares,
                "remaining_shares": remaining,
            },
        )

    seq = _insert_event(
        conn, "redeem", batch_id, {"shares": shares, "exit_nav": exit_nav}
    )

    # 出回执的计算量随已结期数次线性增长。
    cum_fps, period_breakdown, hwm_replayed, periods_scanned = _replay_batch_fee(
        conn, batch, before_seq=seq
    )
    current_hwm = int(batch["hwm"])  # 结费时集合式同步，应与重放结果一致
    if hwm_replayed != current_hwm:
        # 防御性对齐：若历史数据不一致，以重放轨迹为准并修正批次水位。
        current_hwm = hwm_replayed

    cumulative_fee = Fraction(shares, 1) * cum_fps
    gross_pnl = Fraction(shares * (exit_nav - int(batch["sub_nav"])), 1)
    net_pnl = gross_pnl - cumulative_fee

    remaining_after = remaining - shares

    # 扣减批次余量。
    conn.execute(
        "UPDATE batches SET remaining_shares = ? WHERE batch_id = ?",
        (remaining_after, batch_id),
    )

    # 扣减该水位聚合账；聚合份额归零则删除水位行。
    wl = conn.execute(
        "SELECT shares FROM water_levels WHERE hwm = ?", (current_hwm,)
    ).fetchone()
    agg_shares = int(wl["shares"]) if wl is not None else 0
    new_agg = agg_shares - shares
    if new_agg < 0:
        #  invariant 被破坏时不应发生；整笔回滚以保账平。
        raise LedgerError(
            500,
            "water_account_inconsistent",
            "水位聚合份额小于赎回份额，账目一致性校验失败，事务回滚",
            {"batch_id": batch_id, "hwm": current_hwm, "agg_shares": agg_shares, "redeem": shares},
        )
    if new_agg == 0:
        conn.execute("DELETE FROM water_levels WHERE hwm = ?", (current_hwm,))
    else:
        conn.execute(
            "UPDATE water_levels SET shares = ? WHERE hwm = ?",
            (new_agg, current_hwm),
        )

    breakdown_out: list[dict[str, Any]] = []
    for item in period_breakdown:
        fee_for_tranche = Fraction(shares) * Fraction(item["diff"], _FEE_DEN)
        breakdown_out.append({**item, "fee_for_redeemed_shares": frac_obj(fee_for_tranche)})

    redemption_id = f"R-{seq:06d}"
    receipt: dict[str, Any] = {
        "receipt_type": "redemption",
        "redemption_id": redemption_id,
        "seq": seq,
        "batch_id": batch_id,
        "redeemed_shares": shares,
        "subscription_nav": int(batch["sub_nav"]),
        "exit_nav": exit_nav,
        "current_hwm": current_hwm,
        "cumulative_fee": frac_obj(cumulative_fee),
        "cumulative_fee_text": frac_text(cumulative_fee),
        "cumulative_fee_decimal": frac_decimal(cumulative_fee),
        "cumulative_fee_yuan": fen_to_yuan_text(cumulative_fee),
        "gross_pnl": frac_obj(gross_pnl),
        "gross_pnl_text": frac_text(gross_pnl),
        "net_pnl": frac_obj(net_pnl),
        "net_pnl_text": frac_text(net_pnl),
        "net_pnl_decimal": frac_decimal(net_pnl),
        "net_pnl_yuan": fen_to_yuan_text(net_pnl),
        "remaining_shares": remaining_after,
        "periods_scanned": periods_scanned,
        "fee_period_count": len(period_breakdown),
        "fee_breakdown": breakdown_out,
        "message": (
            f"赎回回执 {redemption_id}：退出 {shares} 份，累计费 {frac_text(cumulative_fee)}，"
            f"费前损益 {frac_text(gross_pnl)}，扣费损益 {frac_text(net_pnl)}；"
            f"退出份额自此不再参与结费，批次剩余 {remaining_after} 份。"
        ),
    }

    conn.execute(
        """
        INSERT INTO redemptions(
            redemption_id, batch_id, seq, shares, exit_nav, sub_nav,
            remaining_after, current_hwm,
            cum_fee_num, cum_fee_den,
            gross_pnl_num, gross_pnl_den,
            net_pnl_num, net_pnl_den,
            periods_scanned, receipt_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            redemption_id,
            batch_id,
            seq,
            shares,
            exit_nav,
            int(batch["sub_nav"]),
            remaining_after,
            current_hwm,
            cumulative_fee.numerator,
            cumulative_fee.denominator,
            gross_pnl.numerator,
            gross_pnl.denominator,
            net_pnl.numerator,
            net_pnl.denominator,
            len(period_breakdown),
            json.dumps(receipt, ensure_ascii=False),
        ),
    )
    return receipt


# --------------------------------------------------------------------------- #
# 份额转让：同一基金内持有人之间过户，成本与高水位分别接续
# --------------------------------------------------------------------------- #


def _transfer_content_matches(row: Any, *, seller_batch_id: str, buyer_batch_id: str,
                              shares: int, price_nav: int) -> bool:
    return (
        row["seller_batch_id"] == seller_batch_id
        and row["buyer_batch_id"] == buyer_batch_id
        and int(row["shares"]) == shares
        and int(row["price_nav"]) == price_nav
    )


def transfer(
    conn,
    transfer_id: str,
    seller_batch_id: str,
    buyer_batch_id: str,
    shares: int,
    price_nav: int,
) -> tuple[dict[str, Any], bool]:
    """录入一笔份额转让。返回 (回执, 是否为重放)。

    语义（与题目逐条对齐）：
    - 转让单号 + 卖方批号 + 买方新批号 + 转让份额(正整数) + 每份成交价(正整数分)；
    - 买方新批 ``sub_nav/cost_nav = 成交价``（按成交价记成本，赎回损益以此为基准），
      但 ``hwm/hwm_start = 卖方转让时的当前高水位``（接续原批高水位轨迹）；
    - 转出份额在卖方持有期间、转让入账之前已计的业绩费，按线性重放求每份累计费，
      全额计入转让回执 ``seller_accrued_fee``，仍归卖方；卖方转让损益 =
      份额×(成交价−卖方原申购净值) − 该笔费；
    - 买方新批的入账 seq = 转让事件 seq，重放只覆盖其后的结费，故只承担转让后新费；
    - 转让只在批次间过户：卖方余量减 T、买方新批余量增 T，二者处于同一水位，
      water_levels 聚合份额与基金总份额前后均不变；
    - 同转让单号同内容 → 取原回执（replayed=True，路由加响应头）；
      同号异内容 → 409 transfer_value_conflict，事务回滚；
    - 卖方余量不足 → 409 insufficient_remaining_shares；
      买方新批号已占用 → 409 batch_exists；卖方不存在 → 404；
      所有拒绝均在写事件前抛出（幂等命中除外），账面照旧。
    """
    transfer_id = str(transfer_id).strip()
    seller_batch_id = str(seller_batch_id).strip()
    buyer_batch_id = str(buyer_batch_id).strip()

    # 1) 转让单号幂等：同号同内容取原回执；同号改报整笔退回。
    existing = conn.execute(
        "SELECT receipt_json, seller_batch_id, buyer_batch_id, shares, price_nav "
        "FROM transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if existing is not None:
        if _transfer_content_matches(
            existing,
            seller_batch_id=seller_batch_id,
            buyer_batch_id=buyer_batch_id,
            shares=shares,
            price_nav=price_nav,
        ):
            return _load_receipt(existing), True
        raise LedgerError(
            409,
            "transfer_value_conflict",
            f"转让单号 {transfer_id} 已按另一组内容入账（卖方 {existing['seller_batch_id']}、"
            f"买方 {existing['buyer_batch_id']}、份额 {int(existing['shares'])}、"
            f"成交价 {int(existing['price_nav'])} 分）；改报被整笔退回，原账照旧。",
            {
                "transfer_id": transfer_id,
                "existing": {
                    "seller_batch_id": existing["seller_batch_id"],
                    "buyer_batch_id": existing["buyer_batch_id"],
                    "shares": int(existing["shares"]),
                    "price_nav": int(existing["price_nav"]),
                },
                "reported": {
                    "seller_batch_id": seller_batch_id,
                    "buyer_batch_id": buyer_batch_id,
                    "shares": shares,
                    "price_nav": price_nav,
                },
            },
        )

    # 2) 卖方批次必须存在。
    seller = conn.execute(
        "SELECT * FROM batches WHERE batch_id = ?", (seller_batch_id,)
    ).fetchone()
    if seller is None:
        raise LedgerError(
            404,
            "batch_not_found",
            f"卖方批次 {seller_batch_id} 不存在，转让接单被退回",
            {"batch_id": seller_batch_id, "role": "seller"},
        )

    # 3) 余量校验（在写事件之前，超量整笔退回）。
    remaining = int(seller["remaining_shares"])
    if shares > remaining:
        raise LedgerError(
            409,
            "insufficient_remaining_shares",
            f"转让 {shares} 份超过卖方批次 {seller_batch_id} 剩余 {remaining} 份，"
            f"整笔退回，账目不变。",
            {
                "transfer_id": transfer_id,
                "seller_batch_id": seller_batch_id,
                "requested_shares": shares,
                "remaining_shares": remaining,
            },
        )

    # 4) 买方新批号不得已被占用（申购批/其他受让批/卖方自身）。
    occupied = conn.execute(
        "SELECT batch_id, source FROM batches WHERE batch_id = ?", (buyer_batch_id,)
    ).fetchone()
    if occupied is not None:
        raise LedgerError(
            409,
            "batch_exists",
            f"买方新批号 {buyer_batch_id} 已被占用（批次来源 {occupied['source']}），"
            f"转让 {transfer_id} 整笔退回，账目不变；请改用未占用的新批号。",
            {
                "transfer_id": transfer_id,
                "buyer_batch_id": buyer_batch_id,
                "occupied_source": occupied["source"],
            },
        )

    # 5) 入账事件（seq 即全局入账顺序）。
    seq = _insert_event(
        conn,
        "transfer",
        transfer_id,
        {
            "seller_batch_id": seller_batch_id,
            "buyer_batch_id": buyer_batch_id,
            "shares": shares,
            "price_nav": price_nav,
        },
    )

    # 6) 重放卖方自入账到本转让之间的结费，求转出份额在卖方持有期已计的每份费。
    cum_fps, period_breakdown, hwm_replayed, periods_scanned = _replay_batch_fee(
        conn, seller, before_seq=seq
    )
    current_hwm = int(seller["hwm"])
    if hwm_replayed != current_hwm:
        # 防御性对齐：历史不一致时以重放轨迹为准。
        current_hwm = hwm_replayed

    seller_fee_ps = cum_fps
    seller_accrued_fee = Fraction(shares, 1) * cum_fps
    seller_gross_pnl = Fraction(shares * (price_nav - int(seller["sub_nav"])), 1)
    seller_net_pnl = seller_gross_pnl - seller_accrued_fee

    # 转让前的总份额 / 水位汇总份额（守恒快照）。
    total_shares_before = int(
        conn.execute("SELECT COALESCE(SUM(remaining_shares), 0) AS s FROM batches").fetchone()["s"]
    )
    water_total_before = int(
        conn.execute("SELECT COALESCE(SUM(shares), 0) AS s FROM water_levels").fetchone()["s"]
    )
    wl = conn.execute(
        "SELECT shares FROM water_levels WHERE hwm = ?", (current_hwm,)
    ).fetchone()
    level_agg_before = int(wl["shares"]) if wl is not None else 0

    # 7) 卖方余量扣减。
    seller_remaining_after = remaining - shares
    conn.execute(
        "UPDATE batches SET remaining_shares = ? WHERE batch_id = ?",
        (seller_remaining_after, seller_batch_id),
    )

    # 8) 买方新批：成本 = 成交价；高水位接续卖方转让时水位。
    conn.execute(
        """
        INSERT INTO batches(
            batch_id, sub_nav, initial_shares, remaining_shares, hwm, sub_seq,
            cost_nav, hwm_start, source, transfer_id, parent_batch_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'transfer_in', ?, ?)
        """,
        (
            buyer_batch_id,
            price_nav,          # sub_nav 同时是赎回损益的成本基准
            shares,
            shares,
            current_hwm,        # 当前高水位接续
            seq,
            price_nav,          # cost_nav 明确成本口径
            current_hwm,        # 费用重放起点 = 接续水位
            transfer_id,
            seller_batch_id,
        ),
    )

    # 9) 水位聚合账过户：卖方水位账户先减 T（转出卖方批次），
    #    再以同一 hwm 给买方新批加 T。源/目标水位相同，聚合总额不变；
    #    显式两步 + 非负校验，使过户在水位账上留痕且可核对。
    new_level_agg = level_agg_before - shares
    if new_level_agg < 0:
        raise LedgerError(
            500,
            "water_account_inconsistent",
            "水位聚合份额小于转让份额，账目一致性校验失败，事务回滚",
            {
                "transfer_id": transfer_id,
                "hwm": current_hwm,
                "level_agg_shares": level_agg_before,
                "transfer_shares": shares,
            },
        )
    if new_level_agg == 0:
        conn.execute("DELETE FROM water_levels WHERE hwm = ?", (current_hwm,))
    else:
        conn.execute(
            "UPDATE water_levels SET shares = ? WHERE hwm = ?",
            (new_level_agg, current_hwm),
        )
    conn.execute(
        """
        INSERT INTO water_levels(hwm, shares) VALUES (?, ?)
        ON CONFLICT(hwm) DO UPDATE SET shares = water_levels.shares + excluded.shares
        """,
        (current_hwm, shares),
    )

    total_shares_after = int(
        conn.execute("SELECT COALESCE(SUM(remaining_shares), 0) AS s FROM batches").fetchone()["s"]
    )
    water_total_after = int(
        conn.execute("SELECT COALESCE(SUM(shares), 0) AS s FROM water_levels").fetchone()["s"]
    )
    level_agg_after = int(
        conn.execute("SELECT shares FROM water_levels WHERE hwm = ?", (current_hwm,)).fetchone()["shares"]
    )

    breakdown_out: list[dict[str, Any]] = []
    for item in period_breakdown:
        fee_for_tranche = Fraction(shares) * Fraction(item["diff"], _FEE_DEN)
        breakdown_out.append({**item, "fee_for_transferred_shares": frac_obj(fee_for_tranche)})

    receipt: dict[str, Any] = {
        "receipt_type": "transfer",
        "transfer_id": transfer_id,
        "seq": seq,
        "seller_batch_id": seller_batch_id,
        "buyer_batch_id": buyer_batch_id,
        "transferred_shares": shares,
        "deal_price_nav": price_nav,
        "unit": "份额为正整数；成交价为费前每份整数分（105 = 1.05 元/份）；费额为精确分数（分）",
        # 卖方口径
        "seller_sub_nav": int(seller["sub_nav"]),
        "hwm_at_transfer": current_hwm,
        "seller_fee_per_share_during_holding": frac_obj(seller_fee_ps),
        "seller_accrued_fee": frac_obj(seller_accrued_fee),
        "seller_accrued_fee_text": frac_text(seller_accrued_fee),
        "seller_accrued_fee_decimal": frac_decimal(seller_accrued_fee),
        "seller_accrued_fee_yuan": fen_to_yuan_text(seller_accrued_fee),
        "seller_gross_transfer_pnl": frac_obj(seller_gross_pnl),
        "seller_gross_transfer_pnl_text": frac_text(seller_gross_pnl),
        "seller_net_transfer_pnl": frac_obj(seller_net_pnl),
        "seller_net_transfer_pnl_text": frac_text(seller_net_pnl),
        "seller_net_transfer_pnl_decimal": frac_decimal(seller_net_pnl),
        "seller_net_transfer_pnl_yuan": fen_to_yuan_text(seller_net_pnl),
        "seller_remaining_shares": seller_remaining_after,
        # 买方口径
        "buyer_batch_id": buyer_batch_id,
        "buyer_cost_nav": price_nav,
        "buyer_inherited_hwm": current_hwm,
        "buyer_initial_shares": shares,
        "buyer_remaining_shares": shares,
        # 守恒
        "fund_total_shares_before": total_shares_before,
        "fund_total_shares_after": total_shares_after,
        "water_aggregate_shares_before": water_total_before,
        "water_aggregate_shares_after": water_total_after,
        "water_level_hwm": current_hwm,
        "water_level_shares_before": level_agg_before,
        "water_level_shares_after": level_agg_after,
        "conservation_ok": (
            total_shares_before == total_shares_after == water_total_before == water_total_after
            and level_agg_before == level_agg_after
        ),
        "periods_scanned": periods_scanned,
        "fee_period_count": len(period_breakdown),
        "fee_breakdown": breakdown_out,
        "replayed": False,
        "message": (
            f"转让单 {transfer_id} 按入账序号 {seq} 过户 {shares} 份："
            f"卖方 {seller_batch_id} 持有期已计业绩费 {frac_text(seller_accrued_fee)} 仍归卖方，"
            f"卖方费前转让损益 {frac_text(seller_gross_pnl)}、扣费后 {frac_text(seller_net_pnl)}，"
            f"余量 {seller_remaining_after}；买方新批 {buyer_batch_id} 按成交价 {price_nav} 分记成本、"
            f"接续高水位 {current_hwm}，仅承担转让后新计的费；"
            f"总份额与水位汇总份额转让前后均为 {total_shares_after}。"
        ),
    }

    conn.execute(
        """
        INSERT INTO transfers(
            transfer_id, seq, seller_batch_id, buyer_batch_id, shares, price_nav,
            seller_sub_nav, inherited_hwm,
            seller_fee_ps_num, seller_fee_ps_den,
            seller_fee_num, seller_fee_den,
            seller_gross_num, seller_gross_den,
            seller_net_num, seller_net_den,
            seller_remaining, periods_scanned, fee_period_count, receipt_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            transfer_id,
            seq,
            seller_batch_id,
            buyer_batch_id,
            shares,
            price_nav,
            int(seller["sub_nav"]),
            current_hwm,
            seller_fee_ps.numerator,
            seller_fee_ps.denominator,
            seller_accrued_fee.numerator,
            seller_accrued_fee.denominator,
            seller_gross_pnl.numerator,
            seller_gross_pnl.denominator,
            seller_net_pnl.numerator,
            seller_net_pnl.denominator,
            seller_remaining_after,
            periods_scanned,
            len(period_breakdown),
            json.dumps(receipt, ensure_ascii=False),
        ),
    )
    return receipt, False


# --------------------------------------------------------------------------- #
# 查询与对比汇总
# --------------------------------------------------------------------------- #

def list_batches(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM batches ORDER BY sub_seq ASC, batch_id ASC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        b = dict(r)
        cum_fps, _bd, hwm_now, _scanned = _replay_batch_fee(conn, r, before_seq=_ALL_SEQ)
        # 用精确分数求和，避免 SQL 浮点。
        fee_sum = Fraction(0, 1)
        for rr in conn.execute(
            "SELECT cum_fee_num, cum_fee_den, net_pnl_num, net_pnl_den, shares FROM redemptions WHERE batch_id=?",
            (b["batch_id"],),
        ).fetchall():
            fee_sum += Fraction(int(rr["cum_fee_num"]), int(rr["cum_fee_den"]))
        net_sum = Fraction(0, 1)
        redeem_shares = 0
        for rr in conn.execute(
            "SELECT net_pnl_num, net_pnl_den, shares FROM redemptions WHERE batch_id=?",
            (b["batch_id"],),
        ).fetchall():
            net_sum += Fraction(int(rr["net_pnl_num"]), int(rr["net_pnl_den"]))
            redeem_shares += int(rr["shares"])

        # 作为卖方转出的份额与归属卖方的转让已计费/转让损益。
        transferred_out_shares = 0
        transfer_fee_sum = Fraction(0, 1)
        transfer_net_sum = Fraction(0, 1)
        for tr in conn.execute(
            """
            SELECT shares, seller_fee_num, seller_fee_den,
                   seller_net_num, seller_net_den
            FROM transfers WHERE seller_batch_id = ?
            """,
            (b["batch_id"],),
        ).fetchall():
            transferred_out_shares += int(tr["shares"])
            transfer_fee_sum += Fraction(int(tr["seller_fee_num"]), int(tr["seller_fee_den"]))
            transfer_net_sum += Fraction(int(tr["seller_net_num"]), int(tr["seller_net_den"]))

        cost_nav = int(b["cost_nav"]) if b.get("cost_nav") is not None else int(b["sub_nav"])
        hwm_start = int(b["hwm_start"]) if b.get("hwm_start") is not None else int(b["sub_nav"])
        out.append(
            {
                "batch_id": b["batch_id"],
                "sub_seq": b["sub_seq"],
                "source": b.get("source") or "subscription",
                "sub_nav": b["sub_nav"],
                "cost_nav": cost_nav,
                "hwm_start": hwm_start,
                "initial_shares": b["initial_shares"],
                "remaining_shares": b["remaining_shares"],
                "redeemed_shares": redeem_shares,
                "transferred_out_shares": transferred_out_shares,
                "exited_shares": redeem_shares + transferred_out_shares,
                "hwm": hwm_now,
                "cumulative_fee_per_share": frac_obj(cum_fps),
                "redeemed_fee_total": frac_obj(fee_sum),
                "realized_net_pnl": frac_obj(net_sum),
                "transfer_fee_total": frac_obj(transfer_fee_sum),
                "transfer_net_pnl_total": frac_obj(transfer_net_sum),
                "transfer_id": b.get("transfer_id"),
                "parent_batch_id": b.get("parent_batch_id"),
                "created_at": b.get("created_at"),
            }
        )
    return out


def list_periods(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT receipt_json FROM periods ORDER BY seq ASC").fetchall()
    return [_load_receipt(r) for r in rows]


def list_redemptions(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT receipt_json FROM redemptions ORDER BY seq ASC").fetchall()
    return [_load_receipt(r) for r in rows]


def list_transfers(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT receipt_json FROM transfers ORDER BY seq ASC").fetchall()
    return [_load_receipt(r) for r in rows]


def list_events(conn, limit: int = 200) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, kind, ref, payload_json, created_at FROM events ORDER BY seq DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        {
            "seq": int(r["seq"]),
            "kind": r["kind"],
            "ref": r["ref"],
            "payload": json.loads(r["payload_json"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def summary(conn) -> dict[str, Any]:
    """扣费前后损益对比 + 费账勾稽（精确分数，差额应为 0）+ 份额守恒。

    费账恒等式（转让加入后为三个归属桶）：

        各期结费总额 = 已赎回份额承担费（redemptions.cum_fee）
                     + 已转出份额在卖方持有期承担费（transfers.seller_fee）
                     + 在持批次剩余份额 × 当前每份累计费

    份额守恒：基金总份额 = Σ batches.remaining_shares = Σ water_levels.shares，
    转让只在批次间过户、不改变两端合计；申购新增份额 − 赎回份额 = 在持总份额。
    """
    batches = list_batches(conn)
    period_rows = conn.execute("SELECT * FROM periods ORDER BY seq ASC").fetchall()
    redemption_rows = conn.execute("SELECT * FROM redemptions ORDER BY seq ASC").fetchall()
    transfer_rows = conn.execute("SELECT * FROM transfers ORDER BY seq ASC").fetchall()
    water_rows = conn.execute("SELECT hwm, shares FROM water_levels ORDER BY hwm").fetchall()

    # 份额口径：申购批的 initial_shares 才是基金新增份额；受让批的 initial 是过户来的存量。
    total_subscribed_shares = sum(
        b["initial_shares"] for b in batches if b.get("source") == "subscription"
    )
    total_transfer_in_shares = sum(
        b["initial_shares"] for b in batches if b.get("source") == "transfer_in"
    )
    total_subscription_cost = Fraction(
        sum(
            b["initial_shares"] * b["sub_nav"]
            for b in batches
            if b.get("source") == "subscription"
        ),
        1,
    )
    total_redeemed_shares = sum(int(r["shares"]) for r in redemption_rows)
    total_transferred_shares = sum(int(t["shares"]) for t in transfer_rows)
    total_transfer_consideration = Fraction(
        sum(int(t["shares"]) * int(t["price_nav"]) for t in transfer_rows), 1
    )
    total_exit_proceeds = Fraction(
        sum(int(r["shares"]) * int(r["exit_nav"]) for r in redemption_rows), 1
    )

    gross_realized = sum(
        (Fraction(int(r["gross_pnl_num"]), int(r["gross_pnl_den"])) for r in redemption_rows),
        Fraction(0, 1),
    )
    fees_on_redeemed = sum(
        (Fraction(int(r["cum_fee_num"]), int(r["cum_fee_den"])) for r in redemption_rows),
        Fraction(0, 1),
    )
    net_realized = gross_realized - fees_on_redeemed

    # 转让回执中归属卖方的已计业绩费（转出份额在卖方持有期间产生）。
    fees_on_transferred = sum(
        (Fraction(int(t["seller_fee_num"]), int(t["seller_fee_den"])) for t in transfer_rows),
        Fraction(0, 1),
    )
    transfer_gross = sum(
        (Fraction(int(t["seller_gross_num"]), int(t["seller_gross_den"])) for t in transfer_rows),
        Fraction(0, 1),
    )
    transfer_net = sum(
        (Fraction(int(t["seller_net_num"]), int(t["seller_net_den"])) for t in transfer_rows),
        Fraction(0, 1),
    )

    fees_charged_total = sum(
        (Fraction(int(p["total_fee_num"]), int(p["total_fee_den"])) for p in period_rows),
        Fraction(0, 1),
    )

    remaining_shares_total = sum(b["remaining_shares"] for b in batches)
    water_shares_total = sum(int(w["shares"]) for w in water_rows)
    fees_on_remaining = Fraction(0, 1)
    for b in batches:
        if b["remaining_shares"] > 0:
            # list_batches 已算过每份累计费；这里直接按批次行重放一次保持独立。
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (b["batch_id"],)).fetchone()
            cum_fps, _, _, _ = _replay_batch_fee(conn, row, before_seq=_ALL_SEQ)
            fees_on_remaining += Fraction(b["remaining_shares"], 1) * cum_fps

    reconciliation_diff = fees_charged_total - (
        fees_on_redeemed + fees_on_transferred + fees_on_remaining
    )
    share_conservation_ok = (
        remaining_shares_total == water_shares_total
        and total_subscribed_shares - total_redeemed_shares == remaining_shares_total
    )

    latest_nav = int(period_rows[-1]["nav"]) if period_rows else None
    mtm_gross = Fraction(0, 1)
    if latest_nav is not None:
        # 每批以自身成本基准（申购净值 / 受让成交价）计盯市损益。
        for b in batches:
            mtm_gross += Fraction(b["remaining_shares"] * (latest_nav - b["sub_nav"]), 1)
    mtm_net = mtm_gross - fees_on_remaining

    return {
        "unit": "金额单位：分（精确分数）；净值单位：费前每份整数分",
        "counts": {
            "batches": len(batches),
            "subscription_batches": sum(1 for b in batches if b.get("source") == "subscription"),
            "transfer_in_batches": sum(1 for b in batches if b.get("source") == "transfer_in"),
            "settled_periods": len(period_rows),
            "redemptions": len(redemption_rows),
            "transfers": len(transfer_rows),
            "water_level_accounts": len(water_rows),
        },
        "shares": {
            "subscribed_new_shares": total_subscribed_shares,
            "transfer_in_shares": total_transfer_in_shares,
            "total_redeemed": total_redeemed_shares,
            "total_transferred": total_transferred_shares,
            "fund_outstanding": remaining_shares_total,
            "water_aggregate": water_shares_total,
            "conservation_ok": share_conservation_ok,
        },
        "subscription_cost": _frac_fields(total_subscription_cost),
        "transfer_consideration": _frac_fields(total_transfer_consideration),
        "exit_proceeds": _frac_fields(total_exit_proceeds),
        "realized_comparison": {
            "gross_pnl_before_fee": _frac_fields(gross_realized),
            "fees_on_redeemed_shares": _frac_fields(fees_on_redeemed),
            "net_pnl_after_fee": _frac_fields(net_realized),
            "fee_drag_vs_gross": _frac_fields(fees_on_redeemed),
        },
        "transfer_comparison": {
            "gross_transfer_pnl": _frac_fields(transfer_gross),
            "fees_on_transferred_shares_attributed_to_seller": _frac_fields(fees_on_transferred),
            "net_transfer_pnl_after_fee": _frac_fields(transfer_net),
        },
        "fee_ledger": {
            "settlement_fees_charged_total": _frac_fields(fees_charged_total),
            "fees_attributed_to_redeemed": _frac_fields(fees_on_redeemed),
            "fees_attributed_to_transferred": _frac_fields(fees_on_transferred),
            "fees_accrued_on_remaining": _frac_fields(fees_on_remaining),
            "reconciliation_diff": _frac_fields(reconciliation_diff),
            "reconciled": reconciliation_diff == 0,
        },
        "share_conservation": {
            "fund_total_shares": remaining_shares_total,
            "water_aggregate_shares": water_shares_total,
            "subscribed_minus_redeemed": total_subscribed_shares - total_redeemed_shares,
            "equal": share_conservation_ok,
        },
        "mark_to_latest_period": {
            "latest_period_nav": latest_nav,
            "unrealized_gross_pnl": _frac_fields(mtm_gross),
            "unrealized_net_pnl_after_accrued_fee": _frac_fields(mtm_net),
        },
        "water_levels": [{"hwm": int(w["hwm"]), "shares": int(w["shares"])} for w in water_rows],
        "batches": batches,
    }
