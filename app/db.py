"""SQLite 持久化与记账事务。

设计要点（对应任务的复杂度约束）：

1. events 是全局入账顺序表，seq 单调递增；申购、结费、赎回都先写 events，
   所有「按入账顺序生效」的判定都基于 seq。
2. water_levels 是「同水位聚合账」：一行 = 一个当前高水位值 + 处于该水位的
   所有批次剩余份额之和。结费时只读写「被跨越的水位账户」（每个不同水位一行），
   与该水位下挂了多少个批次无关——同水位批数再大，结费的账目数仍是 O(不同水位数)。
3. batches 保存每批的份额、申购净值、当前剩余与当前水位；结费抬水位用一条
   集合式 UPDATE 完成，语句数与批数无关。
4. periods 保存期号、净值与「原回执 JSON」：同期同值重报直接取原回执；
   同期异值在业务层拒绝，绝不覆盖。
5. period_levels 保存每次结费在每个被跨越水位上的每份费（精确分数）与总额，
   供赎回回执按已结期数线性重放计算退出份额累计费。
6. redemptions 保存每笔赎回回执与精确费/损益，供对账与汇总。
7. transfers 保存每笔份额转让回执（转让单号幂等）；受让批次以成交价记成本
   （batches.sub_nav = 成交价），但费用重放起点 hwm_start 接续卖方转让时高水位。
8. init_db 对旧版 SQLite 账做在线迁移：扩展 events.kind CHECK（表重建）、
   给 batches 补 cost_nav/hwm_start/source/transfer_id/parent_batch_id 列并回填，
   旧账数据全部保留、可继续记账。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

from . import config

# 进程内写锁：单 uvicorn worker 下把写事务串行化，保证 seq 顺序即请求入账顺序。
_WRITE_LOCK = threading.Lock()

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL CHECK (kind IN ('subscribe', 'settle', 'redeem', 'transfer')),
    ref          TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id         TEXT PRIMARY KEY,
    sub_nav          INTEGER NOT NULL CHECK (sub_nav > 0),
    initial_shares   INTEGER NOT NULL CHECK (initial_shares > 0),
    remaining_shares INTEGER NOT NULL CHECK (remaining_shares >= 0),
    hwm              INTEGER NOT NULL CHECK (hwm > 0),
    sub_seq          INTEGER NOT NULL REFERENCES events(seq),
    -- 成本基准净值（损益口径）：申购批 = 申购净值；受让批 = 每份成交价。
    cost_nav         INTEGER,
    -- 费用重放的起始高水位：申购批 = 申购净值；受让批 = 转让时接续的卖方高水位。
    hwm_start        INTEGER,
    -- 批次来源：subscription=申购入账；transfer_in=转让受让新批。
    source           TEXT NOT NULL DEFAULT 'subscription' CHECK (source IN ('subscription', 'transfer_in')),
    -- 受让批的转让单号与卖方批号（溯源；申购批为 NULL）。
    transfer_id     TEXT,
    parent_batch_id TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 水位聚合账：hwm 为当前高水位（整数分），shares 为该水位下全部批次剩余份额之和。
CREATE TABLE IF NOT EXISTS water_levels (
    hwm    INTEGER PRIMARY KEY CHECK (hwm > 0),
    shares INTEGER NOT NULL CHECK (shares > 0)
);

CREATE TABLE IF NOT EXISTS periods (
    period_no      TEXT PRIMARY KEY,
    nav            INTEGER NOT NULL CHECK (nav > 0),
    seq            INTEGER NOT NULL UNIQUE REFERENCES events(seq),
    total_fee_num  INTEGER NOT NULL,
    total_fee_den  INTEGER NOT NULL CHECK (total_fee_den > 0),
    receipt_json   TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 每期、每个被跨越水位的结费明细（每份费 = diff * 1/5，精确分数）。
CREATE TABLE IF NOT EXISTS period_levels (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    period_no          TEXT NOT NULL REFERENCES periods(period_no),
    seq                INTEGER NOT NULL,
    hwm_before         INTEGER NOT NULL,
    nav                INTEGER NOT NULL,
    diff               INTEGER NOT NULL CHECK (diff > 0),
    shares_at_level    INTEGER NOT NULL CHECK (shares_at_level > 0),
    fee_per_share_num  INTEGER NOT NULL,
    fee_per_share_den  INTEGER NOT NULL CHECK (fee_per_share_den > 0),
    fee_num            INTEGER NOT NULL,
    fee_den            INTEGER NOT NULL CHECK (fee_den > 0),
    UNIQUE (period_no, hwm_before)
);

CREATE TABLE IF NOT EXISTS redemptions (
    redemption_id      TEXT PRIMARY KEY,
    batch_id           TEXT NOT NULL REFERENCES batches(batch_id),
    seq                INTEGER NOT NULL UNIQUE REFERENCES events(seq),
    shares             INTEGER NOT NULL CHECK (shares > 0),
    exit_nav           INTEGER NOT NULL CHECK (exit_nav > 0),
    sub_nav            INTEGER NOT NULL,
    remaining_after    INTEGER NOT NULL CHECK (remaining_after >= 0),
    current_hwm        INTEGER NOT NULL,
    cum_fee_num        INTEGER NOT NULL,
    cum_fee_den        INTEGER NOT NULL CHECK (cum_fee_den > 0),
    gross_pnl_num      INTEGER NOT NULL,
    gross_pnl_den      INTEGER NOT NULL CHECK (gross_pnl_den > 0),
    net_pnl_num        INTEGER NOT NULL,
    net_pnl_den        INTEGER NOT NULL CHECK (net_pnl_den > 0),
    periods_scanned    INTEGER NOT NULL,
    receipt_json       TEXT NOT NULL,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_periods_seq ON periods(seq);
CREATE INDEX IF NOT EXISTS idx_period_levels_seq ON period_levels(seq);
CREATE INDEX IF NOT EXISTS idx_redemptions_batch ON redemptions(batch_id);
CREATE INDEX IF NOT EXISTS idx_redemptions_seq ON redemptions(seq);
CREATE INDEX IF NOT EXISTS idx_batches_hwm ON batches(hwm);

-- 份额转让单：转让单号主键（同号同内容重放取原回执，同号异内容 409）。
-- 卖方已计业绩费（转让前持有期间）与卖方扣费后转让损益均留精确分数。
CREATE TABLE IF NOT EXISTS transfers (
    transfer_id        TEXT PRIMARY KEY,
    seq                INTEGER NOT NULL UNIQUE REFERENCES events(seq),
    seller_batch_id    TEXT NOT NULL REFERENCES batches(batch_id),
    buyer_batch_id     TEXT NOT NULL UNIQUE REFERENCES batches(batch_id),
    shares             INTEGER NOT NULL CHECK (shares > 0),
    price_nav          INTEGER NOT NULL CHECK (price_nav > 0),
    seller_sub_nav     INTEGER NOT NULL,
    inherited_hwm      INTEGER NOT NULL CHECK (inherited_hwm > 0),
    seller_fee_ps_num  INTEGER NOT NULL,
    seller_fee_ps_den  INTEGER NOT NULL CHECK (seller_fee_ps_den > 0),
    seller_fee_num     INTEGER NOT NULL,
    seller_fee_den     INTEGER NOT NULL CHECK (seller_fee_den > 0),
    seller_gross_num   INTEGER NOT NULL,
    seller_gross_den   INTEGER NOT NULL CHECK (seller_gross_den > 0),
    seller_net_num     INTEGER NOT NULL,
    seller_net_den     INTEGER NOT NULL CHECK (seller_net_den > 0),
    seller_remaining   INTEGER NOT NULL CHECK (seller_remaining >= 0),
    periods_scanned    INTEGER NOT NULL,
    fee_period_count   INTEGER NOT NULL,
    receipt_json       TEXT NOT NULL,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_transfers_seller ON transfers(seller_batch_id);
CREATE INDEX IF NOT EXISTS idx_transfers_buyer ON transfers(buyer_batch_id);
CREATE INDEX IF NOT EXISTS idx_transfers_seq ON transfers(seq);
"""


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """把旧版账本（无转让功能）在线升级到当前 schema，数据原样保留。

    - batches 补 cost_nav/hwm_start/source/transfer_id/parent_batch_id 列并回填；
    - events.kind 的 CHECK 约束旧版只允许三种事件，SQLite 不能直接改 CHECK，
      按官方表重建流程重建 events 并复制全部事件（seq 与 sqlite_sequence 保持连续）。
    """
    batch_cols = {r["name"] for r in conn.execute("PRAGMA table_info(batches)").fetchall()}
    if "cost_nav" not in batch_cols:
        conn.execute("ALTER TABLE batches ADD COLUMN cost_nav INTEGER")
        conn.execute("UPDATE batches SET cost_nav = sub_nav WHERE cost_nav IS NULL")
    if "hwm_start" not in batch_cols:
        conn.execute("ALTER TABLE batches ADD COLUMN hwm_start INTEGER")
        conn.execute("UPDATE batches SET hwm_start = sub_nav WHERE hwm_start IS NULL")
    if "source" not in batch_cols:
        conn.execute(
            "ALTER TABLE batches ADD COLUMN source TEXT NOT NULL DEFAULT 'subscription'"
        )
    if "transfer_id" not in batch_cols:
        conn.execute("ALTER TABLE batches ADD COLUMN transfer_id TEXT")
    if "parent_batch_id" not in batch_cols:
        conn.execute("ALTER TABLE batches ADD COLUMN parent_batch_id TEXT")

    ev_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='events'"
    ).fetchone()
    ev_sql = ev_row["sql"] if ev_row is not None else ""
    if "transfer" not in (ev_sql or ""):
        # 表重建期间关闭外键强制（PRAGMA foreign_keys 不能在事务内切换）。
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN")
            conn.execute(
                """
                CREATE TABLE events_new (
                    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind         TEXT NOT NULL CHECK (kind IN ('subscribe', 'settle', 'redeem', 'transfer')),
                    ref          TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                )
                """
            )
            conn.execute(
                """
                INSERT INTO events_new(seq, kind, ref, payload_json, created_at)
                SELECT seq, kind, ref, payload_json, created_at FROM events
                """
            )
            conn.execute("DROP TABLE events")
            conn.execute("ALTER TABLE events_new RENAME TO events")
            conn.execute(
                "UPDATE sqlite_sequence SET seq = (SELECT MAX(seq) FROM events) "
                "WHERE name = 'events'"
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")


def connect() -> sqlite3.Connection:
    """打开一个新连接（autocommit 模式，由调用方显式 BEGIN）。"""
    db_path = config.DB_PATH
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    """建表（幂等）并把旧版账本迁移到当前 schema。"""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        _migrate_schema(conn)
    finally:
        conn.close()


def read_conn() -> sqlite3.Connection:
    return connect()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """串行化写事务：BEGIN IMMEDIATE 立即拿写锁，异常回滚。"""
    with _WRITE_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
