"""转让 API 回归集：低于高水位转让的归费、买方新批赎回、幂等/退回、旧账迁移。

运行：
    pip install -r requirements-dev.txt
    pytest -q
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from fractions import Fraction
from pathlib import Path

import pytest

# 独立账本。注意：不要在模块导入期重绑 app.config.DB_PATH——pytest 会先收集
# 全部测试模块，导入期重绑会影响先收集的 test_ledger 的模块级客户端。
# 改为在 module 级 fixture 内切换，并在结束后还原。
_TMP = Path(tempfile.mkdtemp(prefix="fee-ledger-transfer-pytest-"))
_DB = _TMP / "transfer.db"
os.environ["LEDGER_DB"] = str(_DB)

from fastapi.testclient import TestClient  # noqa: E402

import app.config as config  # noqa: E402
import app.db as dbmod  # noqa: E402
import app.ledger as led  # noqa: E402
from app.main import app  # noqa: E402


def frac(d: dict) -> Fraction:
    return Fraction(int(d["numerator"]), int(d["denominator"]))


@pytest.fixture(scope="module")
def client():
    original_db = config.DB_PATH
    config.DB_PATH = str(_DB)
    dbmod.init_db()
    try:
        with TestClient(app) as c:
            yield c
    finally:
        config.DB_PATH = original_db
        dbmod.init_db()


def test_transfer_below_hwm_attribution_and_buyer_redemption(client):
    """低于高水位转让：卖方归费/转让损益、买方接续水位与成本、三期三桶勾稽。"""
    # 卖方 100 份 @100；P1 nav=110 → 总费 200，水位抬到 110。
    assert client.post("/api/subscriptions",
                       json={"batch_id": "TR-S", "shares": 100, "nav": 100}).status_code == 200
    r = client.post("/api/settlements", json={"period": "TR-P1", "nav": 110})
    assert r.status_code == 200 and frac(r.json()["total_fee"]) == Fraction(200)

    # 第一笔转让 40 份，成交价 105 < 接续水位 110。
    r = client.post("/api/transfers", json={
        "transfer_id": "TR-T1", "seller_batch_id": "TR-S",
        "buyer_batch_id": "TR-B1", "shares": 40, "price_nav": 105})
    assert r.status_code == 200, r.text
    t1 = r.json()
    assert frac(t1["seller_fee_per_share_during_holding"]) == Fraction(2)
    assert frac(t1["seller_accrued_fee"]) == Fraction(80)       # 40 × (110-100)/5
    assert frac(t1["seller_gross_transfer_pnl"]) == Fraction(200)  # 40×(105-100)
    assert frac(t1["seller_net_transfer_pnl"]) == Fraction(120)
    assert t1["seller_remaining_shares"] == 60
    assert t1["buyer_cost_nav"] == 105 and t1["buyer_inherited_hwm"] == 110
    assert t1["conservation_ok"] is True
    assert (t1["fund_total_shares_before"], t1["fund_total_shares_after"]) == (100, 100)
    assert (t1["water_aggregate_shares_before"], t1["water_aggregate_shares_after"]) == (100, 100)
    assert t1["periods_scanned"] == 1 and t1["fee_period_count"] == 1
    assert frac(t1["fee_breakdown"][0]["fee_for_transferred_shares"]) == Fraction(80)

    # P2 nav=120：水位 110 聚合仍 100（卖方 60 + 买方 40）→ 总费 200。
    r = client.post("/api/settlements", json={"period": "TR-P2", "nav": 120})
    assert r.status_code == 200 and frac(r.json()["total_fee"]) == Fraction(200)

    # 第二笔转让 30 份（卖方余 60），成交价 118 < 当前水位 120。
    r = client.post("/api/transfers", json={
        "transfer_id": "TR-T2", "seller_batch_id": "TR-S",
        "buyer_batch_id": "TR-B2", "shares": 30, "price_nav": 118})
    assert r.status_code == 200, r.text
    t2 = r.json()
    # 卖方经历 P1/P2：每份费 2+2=4；30 份 → 120。
    assert frac(t2["seller_fee_per_share_during_holding"]) == Fraction(4)
    assert frac(t2["seller_accrued_fee"]) == Fraction(120)
    assert frac(t2["seller_gross_transfer_pnl"]) == Fraction(540)  # 30×(118-100)
    assert frac(t2["seller_net_transfer_pnl"]) == Fraction(420)
    assert t2["seller_remaining_shares"] == 30
    assert t2["buyer_cost_nav"] == 118 and t2["buyer_inherited_hwm"] == 120
    assert t2["conservation_ok"] is True

    # P3 nav=121：水位 120 聚合 100 份 → 总费 100×1/5 = 20（精确分数）。
    r = client.post("/api/settlements", json={"period": "TR-P3", "nav": 121})
    assert r.status_code == 200 and frac(r.json()["total_fee"]) == Fraction(20)

    # 结完 P3 尚未赎回：三桶勾稽——已计 420 = 已转出 200 + 在持 220（无赎回）。
    s = client.get("/api/summary").json()
    fl = s["fee_ledger"]
    assert fl["reconciled"] is True and frac(fl["reconciliation_diff"]) == 0
    assert frac(fl["settlement_fees_charged_total"]) == Fraction(420)
    assert frac(fl["fees_attributed_to_transferred"]) == Fraction(200)
    # 在持：S 30×(2+2+1/5)=126；B1 40×(2+1/5)=88；B2 30×(1/5)=6 → 220
    assert frac(fl["fees_accrued_on_remaining"]) == Fraction(220)
    assert s["share_conservation"]["equal"] is True
    assert s["shares"]["fund_outstanding"] == 100
    assert s["shares"]["water_aggregate"] == 100

    # 买方 B1 赎回 40 @125：只承担转让后的 P2/P3，累计费 88；成本 105。
    r = client.post("/api/redemptions",
                    json={"batch_id": "TR-B1", "shares": 40, "exit_nav": 125})
    assert r.status_code == 200, r.text
    rb1 = r.json()
    assert rb1["periods_scanned"] == 2 and rb1["fee_period_count"] == 2
    assert frac(rb1["cumulative_fee"]) == Fraction(88)
    assert frac(rb1["gross_pnl"]) == Fraction(800)      # 40×(125-105)
    assert frac(rb1["net_pnl"]) == Fraction(712)
    assert [x["period"] for x in rb1["fee_breakdown"]] == ["TR-P2", "TR-P3"]

    # 买方 B2 赎回 30 @121：只承担 P3，费 6；成本 118。
    r = client.post("/api/redemptions",
                    json={"batch_id": "TR-B2", "shares": 30, "exit_nav": 121})
    rb2 = r.json()
    assert r.status_code == 200
    assert rb2["periods_scanned"] == 1
    assert frac(rb2["cumulative_fee"]) == Fraction(6)
    assert frac(rb2["gross_pnl"]) == Fraction(90)      # 30×(121-118)
    assert frac(rb2["net_pnl"]) == Fraction(84)

    # 卖方清剩余 30 @125：重放 P1/P2/P3，费 126。
    r = client.post("/api/redemptions",
                    json={"batch_id": "TR-S", "shares": 30, "exit_nav": 125})
    rs = r.json()
    assert r.status_code == 200
    assert rs["periods_scanned"] == 3
    assert frac(rs["cumulative_fee"]) == Fraction(126)
    assert frac(rs["gross_pnl"]) == Fraction(750)      # 30×(125-100)
    assert frac(rs["net_pnl"]) == Fraction(624)

    # 最终三桶：已计 420 = 已赎回 (88+6+126=220) + 已转出 200 + 在持 0。
    s = client.get("/api/summary").json()
    fl = s["fee_ledger"]
    assert fl["reconciled"] is True and frac(fl["reconciliation_diff"]) == 0
    assert frac(fl["fees_attributed_to_redeemed"]) == Fraction(220)
    assert frac(fl["fees_attributed_to_transferred"]) == Fraction(200)
    assert frac(fl["fees_accrued_on_remaining"]) == 0
    assert s["share_conservation"] == {
        "fund_total_shares": 0, "water_aggregate_shares": 0,
        "subscribed_minus_redeemed": 0, "equal": True}
    assert s["counts"]["transfers"] == 2
    assert s["counts"]["transfer_in_batches"] == 2

    trs = client.get("/api/transfers").json()["transfers"]
    assert [t["transfer_id"] for t in trs] == ["TR-T1", "TR-T2"]
    ev = client.get("/api/events?limit=50").json()["events"]
    assert any(e["kind"] == "transfer" and e["ref"] == "TR-T1" for e in ev)

    batches = {b["batch_id"]: b for b in client.get("/api/batches").json()["batches"]}
    assert batches["TR-B1"]["source"] == "transfer_in"
    assert batches["TR-B1"]["cost_nav"] == 105
    assert batches["TR-B1"]["hwm_start"] == 110
    assert batches["TR-B1"]["transfer_id"] == "TR-T1"
    assert batches["TR-B1"]["parent_batch_id"] == "TR-S"
    assert batches["TR-S"]["transferred_out_shares"] == 70
    assert frac(batches["TR-S"]["transfer_fee_total"]) == Fraction(200)


def test_transfer_idempotency_conflict_and_rejections(client):
    # 新场景，避免与上一用例 ID 冲突。
    client.post("/api/subscriptions", json={"batch_id": "ID-S", "shares": 50, "nav": 100})
    client.post("/api/settlements", json={"period": "ID-P1", "nav": 108})  # 每份费 8/5

    body = {"transfer_id": "ID-T1", "seller_batch_id": "ID-S",
            "buyer_batch_id": "ID-B", "shares": 10, "price_nav": 104}
    r = client.post("/api/transfers", json=body)
    assert r.status_code == 200, r.text
    first = r.json()
    # 10 份 × 8/5 = 16 分卖方费；gross 10×(104-100)=40；net 24。
    assert frac(first["seller_accrued_fee"]) == Fraction(16)
    assert frac(first["seller_net_transfer_pnl"]) == Fraction(24)

    # 同号同内容 → 原回执 + 重放头。
    r = client.post("/api/transfers", json=body)
    assert r.status_code == 200
    assert r.json() == first
    assert r.headers.get("x-idempotent-replay") == "true"

    # 同号改份额 → 409，且账目不变（转让列表仍只有一笔、卖方余量 40）。
    changed = dict(body, shares=11)
    r = client.post("/api/transfers", json=changed)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "transfer_value_conflict"
    r = client.post("/api/transfers", json=dict(body, price_nav=105))
    assert r.status_code == 409 and r.json()["error"]["code"] == "transfer_value_conflict"
    batches = {b["batch_id"]: b for b in client.get("/api/batches").json()["batches"]}
    assert batches["ID-S"]["remaining_shares"] == 40
    assert len(client.get("/api/transfers").json()["transfers"]) >= 1

    # 超量转让（卖方余 40）→ 409 整笔退回。
    r = client.post("/api/transfers", json={
        "transfer_id": "ID-OVER", "seller_batch_id": "ID-S",
        "buyer_batch_id": "ID-OVER-B", "shares": 41, "price_nav": 104})
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "insufficient_remaining_shares"
    assert err["details"]["remaining_shares"] == 40

    # 买方新批号已占用（ID-B 是 T1 的买方；也等于任何既有批次）→ 409。
    r = client.post("/api/transfers", json={
        "transfer_id": "ID-DUPB", "seller_batch_id": "ID-S",
        "buyer_batch_id": "ID-B", "shares": 1, "price_nav": 104})
    assert r.status_code == 409 and r.json()["error"]["code"] == "batch_exists"

    # 买方批号与卖方相同（= 已占用）→ 同样 409。
    r = client.post("/api/transfers", json={
        "transfer_id": "ID-SELF", "seller_batch_id": "ID-S",
        "buyer_batch_id": "ID-S", "shares": 1, "price_nav": 104})
    assert r.status_code == 409 and r.json()["error"]["code"] == "batch_exists"

    # 未知卖方 → 404。
    r = client.post("/api/transfers", json={
        "transfer_id": "ID-NOSELLER", "seller_batch_id": "NO-SUCH",
        "buyer_batch_id": "ID-NO-B", "shares": 1, "price_nav": 100})
    assert r.status_code == 404 and r.json()["error"]["code"] == "batch_not_found"

    # 退回后账目照旧：ID-S 余 40、ID-B 受让 10 同接续水位 108，
    # 故 108 水位聚合 = 40 + 10 = 50（转让前后该聚合总额不变）。
    s = client.get("/api/summary").json()
    wl = {w["hwm"]: w["shares"] for w in s["water_levels"]}
    assert wl.get(108) == 50
    assert s["share_conservation"]["equal"] is True


def test_transfer_validation(client):
    base = {"transfer_id": "V-T", "seller_batch_id": "TR-S",
            "buyer_batch_id": "V-B", "shares": 1, "price_nav": 100}
    assert client.post("/api/transfers", json={**base, "shares": 0}).status_code == 422
    assert client.post("/api/transfers", json={**base, "price_nav": 0}).status_code == 422
    assert client.post("/api/transfers", json={**base, "shares": True}).status_code == 422
    bad_id = {**base, "transfer_id": "bad id!"}
    assert client.post("/api/transfers", json=bad_id).status_code == 422
    # 非法 JSON 类型（字符串份额）→ 422
    r = client.post("/api/transfers", json={**base, "shares": "10"})
    assert r.status_code == 422


def test_old_sqlite_ledger_migration_and_continuation():
    """旧版 schema 账本（无 transfer/新列）启动迁移后数据保留、勾稽平、可继续转让。"""
    old_dir = Path(tempfile.mkdtemp(prefix="fee-ledger-old-"))
    old_db = old_dir / "old.db"
    conn = sqlite3.connect(old_db)
    conn.executescript(
        """
        CREATE TABLE events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK (kind IN ('subscribe','settle','redeem')),
            ref TEXT NOT NULL, payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
        CREATE TABLE batches (
            batch_id TEXT PRIMARY KEY, sub_nav INTEGER NOT NULL,
            initial_shares INTEGER NOT NULL, remaining_shares INTEGER NOT NULL,
            hwm INTEGER NOT NULL, sub_seq INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
        CREATE TABLE water_levels (hwm INTEGER PRIMARY KEY, shares INTEGER NOT NULL);
        CREATE TABLE periods (
            period_no TEXT PRIMARY KEY, nav INTEGER NOT NULL, seq INTEGER NOT NULL UNIQUE,
            total_fee_num INTEGER NOT NULL, total_fee_den INTEGER NOT NULL,
            receipt_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
        CREATE TABLE period_levels (
            id INTEGER PRIMARY KEY AUTOINCREMENT, period_no TEXT NOT NULL, seq INTEGER NOT NULL,
            hwm_before INTEGER NOT NULL, nav INTEGER NOT NULL, diff INTEGER NOT NULL,
            shares_at_level INTEGER NOT NULL, fee_per_share_num INTEGER NOT NULL,
            fee_per_share_den INTEGER NOT NULL, fee_num INTEGER NOT NULL, fee_den INTEGER NOT NULL,
            UNIQUE (period_no, hwm_before));
        CREATE TABLE redemptions (
            redemption_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, seq INTEGER NOT NULL UNIQUE,
            shares INTEGER NOT NULL, exit_nav INTEGER NOT NULL, sub_nav INTEGER NOT NULL,
            remaining_after INTEGER NOT NULL, current_hwm INTEGER NOT NULL,
            cum_fee_num INTEGER NOT NULL, cum_fee_den INTEGER NOT NULL,
            gross_pnl_num INTEGER NOT NULL, gross_pnl_den INTEGER NOT NULL,
            net_pnl_num INTEGER NOT NULL, net_pnl_den INTEGER NOT NULL,
            periods_scanned INTEGER NOT NULL, receipt_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
        """
    )
    conn.execute("INSERT INTO events(seq,kind,ref,payload_json) VALUES (1,'subscribe','OLD-B1','{}')")
    conn.execute(
        "INSERT INTO batches(batch_id,sub_nav,initial_shares,remaining_shares,hwm,sub_seq) "
        "VALUES ('OLD-B1',100,100,60,110,1)")
    conn.execute("INSERT INTO water_levels VALUES (110,60)")
    conn.execute("INSERT INTO events(seq,kind,ref,payload_json) VALUES (2,'settle','OLD-P1','{}')")
    conn.execute(
        "INSERT INTO periods(period_no,nav,seq,total_fee_num,total_fee_den,receipt_json) "
        "VALUES ('OLD-P1',110,2,200,1,'{}')")
    conn.execute(
        "INSERT INTO period_levels(period_no,seq,hwm_before,nav,diff,shares_at_level,"
        "fee_per_share_num,fee_per_share_den,fee_num,fee_den) "
        "VALUES ('OLD-P1',2,100,110,10,100,2,1,200,1)")
    conn.execute("INSERT INTO events(seq,kind,ref,payload_json) VALUES (3,'redeem','OLD-B1','{}')")
    conn.execute(
        "INSERT INTO redemptions(redemption_id,batch_id,seq,shares,exit_nav,sub_nav,"
        "remaining_after,current_hwm,cum_fee_num,cum_fee_den,gross_pnl_num,gross_pnl_den,"
        "net_pnl_num,net_pnl_den,periods_scanned,receipt_json) "
        "VALUES ('R-3','OLD-B1',3,40,115,100,60,110,80,1,600,1,520,1,1,'{}')")
    conn.commit()
    conn.close()

    original_db = config.DB_PATH
    try:
        config.DB_PATH = str(old_db)
        dbmod.init_db()  # 触发迁移
        conn = dbmod.connect()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(batches)")}
        assert {"cost_nav", "hwm_start", "source", "transfer_id", "parent_batch_id"} <= cols
        row = conn.execute(
            "SELECT cost_nav,hwm_start,source FROM batches WHERE batch_id='OLD-B1'").fetchone()
        assert tuple(row) == (100, 100, "subscription")
        ev_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='events'").fetchone()[0]
        assert "transfer" in ev_sql

        s = led.summary(conn)
        assert s["fee_ledger"]["reconciled"] is True
        assert frac(s["fee_ledger"]["reconciliation_diff"]) == 0

        conn.execute("BEGIN IMMEDIATE")
        try:
            rec, replayed = led.transfer(
                conn, "OLD-TR1", "OLD-B1", "OLD-NEW-B", 20, 105)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        assert replayed is False
        assert frac(rec["seller_accrued_fee"]) == Fraction(40)
        assert frac(rec["seller_net_transfer_pnl"]) == Fraction(60)
        assert rec["buyer_inherited_hwm"] == 110
        assert rec["conservation_ok"] is True

        s2 = led.summary(conn)
        fl = s2["fee_ledger"]
        assert fl["reconciled"] is True and frac(fl["reconciliation_diff"]) == 0
        # 200 = 已赎回 80 + 已转出 40 + 在持(卖方余40×2) 80
        assert frac(fl["settlement_fees_charged_total"]) == 200
        assert frac(fl["fees_attributed_to_redeemed"]) == 80
        assert frac(fl["fees_attributed_to_transferred"]) == 40
        assert frac(fl["fees_accrued_on_remaining"]) == 80
        conn.close()

        # 重新打开连接与重复 init_db，数据仍在、seq 续接。
        dbmod.init_db()
        conn2 = dbmod.connect()
        assert conn2.execute("SELECT MAX(seq) FROM events").fetchone()[0] == 4
        assert conn2.execute(
            "SELECT buyer_batch_id FROM transfers WHERE transfer_id='OLD-TR1'").fetchone()[0] == "OLD-NEW-B"
        conn2.close()
    finally:
        config.DB_PATH = original_db
        dbmod.init_db()
