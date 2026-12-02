#!/usr/bin/env python3
"""端到端自测：启动真实 uvicorn + SQLite，通过 HTTP 验证全部记账语义。

覆盖：
1. /healthz、/docs、/openapi.json 可达；
2. 题目指定的演示动线：低位申购 → 结费 → 同期同值重放取原回执 → 改报 409
   → 部分赎回回执（累计费/扣费损益）→ 超余量整笔退回 → 二期结费 → 清批；
3. 精确分数（3 份 × 1 分差额 × 20% = 3/5 分）与同水位聚合（N 批同水位
   结费的水位账语句数与 N 无关，用 SQL trace 计数验证）；
4. 入账顺序：赎回早于结费的份额不计费；申购晚于某期的批次不受该期影响；
5. 份额转让（本次新增）：低于高水位成交时卖方持有期已计费归卖方、卖方扣费后
   转让损益、买方新批按成交价记成本并接续高水位、只承担转让后新费；
   同号同内容取原回执 / 同号改报 409 / 超量 409 / 新批号占用 409 / 未知卖方 404；
   转让前后总份额与水位汇总份额相等；三桶精确勾稽
   （已计总费 = 已赎回 + 已转出归卖方 + 在持份额）；
6. 随机事件流差分测试（含转让操作，对照朴素参考模型）+ 全局费账勾稽差额为 0；
7. 旧版 SQLite 账本（无 transfer 表/新列、events CHECK 无 transfer）在线迁移续用；
8. 赎回回执扫描期数随已结期数线性增长（150 期）且数值正确。

用法：
    python3 scripts/selftest.py
退出码 0 表示全部通过。
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

E2E_DIR = Path(tempfile.mkdtemp(prefix="fee-ledger-e2e-"))
E2E_DB = E2E_DIR / "e2e.db"
os.environ["LEDGER_DB"] = str(E2E_DB)

# 延迟导入：确保 LEDGER_DB 在 app.config 读取前设置。
import uvicorn  # noqa: E402
from app.main import app  # noqa: E402

HOST = "127.0.0.1"
PORT = 18080
BASE = f"http://{HOST}:{PORT}"

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, name: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name} {detail}")
        FAILURES.append(f"{name} {detail}")


def F(obj: dict) -> Fraction:
    return Fraction(int(obj["numerator"]), int(obj["denominator"]))


class Client:
    def call(self, method: str, path: str, body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                try:
                    payload = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    payload = raw  # 非 JSON（如 /docs HTML）原样返回
                return resp.status, payload, resp.headers
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
            return e.code, payload, e.headers

    def post(self, path, body):
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)


# --------------------------------------------------------------------------- #
# 结构化检查：水位账读写语句数与同水位批数无关
# --------------------------------------------------------------------------- #

def structural_checks() -> None:
    print("\n[1] 水位聚合账结构检查（SQL trace 计数）")
    import app.config as cfg
    import app.db as dbmod
    import app.ledger as led

    original_db = os.environ["LEDGER_DB"]
    settle_counts: dict[int, dict[str, int]] = {}
    settle_sqls: dict[int, list[str]] = {}
    settle_fees: dict[int, Fraction] = {}

    for k in (1, 50):
        # 每个 k 使用独立库，避免上一组的水位残留影响读取账户数。
        struct_db = Path(tempfile.mkdtemp(prefix=f"fee-struct-k{k}-")) / "struct.db"
        cfg.DB_PATH = str(struct_db)
        dbmod.init_db()

        # 准备：k 个批次，每批 10 份，同以 100 分申购 → 同一水位 100。
        conn = dbmod.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(k):
                led.subscribe(conn, f"ST{k}-B{i:02d}", 10, 100)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        # 只对结费事务做 trace；按语句头提取「水位账操作模板」，
        # 忽略绑定值（trace 回调给出的 SQL 会展开参数）。
        counts: dict[str, int] = {}
        sqls: list[str] = []
        import re as _re

        def water_signature(sql: str):
            m = _re.match(
                r"\s*(select|delete|insert|update)\b.*?\b(?:into|from)\s+([a-z_]+)",
                sql.lower(),
                _re.S,
            )
            if not m or m.group(2) != "water_levels":
                return None
            op = m.group(1)
            if op == "insert" and "on conflict" in sql.lower():
                return "INSERT water_levels + ON CONFLICT 合并抬升"
            return f"{op.upper()} water_levels"

        def trace(sql: str, _counts=counts, _sqls=sqls) -> None:
            sig = water_signature(sql)
            if sig:
                _counts[sig] = _counts.get(sig, 0) + 1
                _sqls.append(sig)

        conn = dbmod.connect()
        conn.set_trace_callback(trace)
        conn.execute("BEGIN IMMEDIATE")
        try:
            receipt, replayed = led.settle(conn, f"ST{k}-P1", 101)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        settle_counts[k] = counts
        settle_sqls[k] = sqls
        settle_fees[k] = F(receipt["total_fee"])
        check(replayed is False, f"k={k} 结费首次执行")
        check(receipt["affected_water_levels"] == 1, f"k={k} 只跨越 1 个水位账户")
        check(receipt["water_accounts_read"] == 1, f"k={k} 只读 1 个水位账户")
        check(settle_fees[k] == Fraction(2 * k, 1), f"k={k} 总费=2k 分",
              f"got {settle_fees[k]}")

    check(settle_counts[1] == settle_counts[50],
          "结费对水位账的操作模板计数 k=1 与 k=50 完全相同",
          f"k1={settle_counts[1]} k50={settle_counts[50]}")
    check(settle_sqls[1] == settle_sqls[50],
          "结费对水位账执行的语句序列 k=1 与 k=50 完全一致（与同水位批数无关）")
    print(f"        trace k=1  : {settle_counts[1]}")
    for s in settle_sqls[1]:
        print(f"          - {s}")
    print(f"        trace k=50 : {settle_counts[50]}")

    # 精确分数：3 份 × 差额 1 分 × 20% = 3/5 分（独立库）。
    frac_db = Path(tempfile.mkdtemp(prefix="fee-struct-frac-")) / "frac.db"
    cfg.DB_PATH = str(frac_db)
    dbmod.init_db()
    conn = dbmod.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        led.subscribe(conn, "FRAC-B1", 3, 100)
        receipt, _ = led.settle(conn, "FRAC-P1", 101)
        conn.execute("COMMIT")
    finally:
        conn.close()
    check(F(receipt["total_fee"]) == Fraction(3, 5), "精确分数 3 份×1 分×20% = 3/5 分",
          f"got {receipt['total_fee']}")

    # 还原 e2e 数据库路径，供 HTTP 服务使用。
    cfg.DB_PATH = original_db


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def start_server() -> uvicorn.Server:
    cfg_uv = uvicorn.Config(app, host=HOST, port=PORT, log_level="error", lifespan="on")
    server = uvicorn.Server(cfg_uv)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("uvicorn 未能在测试端口启动")
    return server


class isolated_ledger:
    """把后续 HTTP 场景切到独立临时账本（服务进程内每次请求动态读取
    app.config.DB_PATH，因此无需重启 uvicorn）；退出时还原主 E2E 库。

    用于需要「干净水位账」的确定性回归（COL 碰撞、150 期性能），
    避免前一个随机流留下的水位账户影响其精确总额断言。
    """

    def __init__(self, tag: str):
        self.tag = tag
        self.original_db = None

    def __enter__(self):
        import app.config as cfg
        import app.db as dbmod
        self.cfg = cfg
        self.dbmod = dbmod
        self.original_db = cfg.DB_PATH
        d = Path(tempfile.mkdtemp(prefix=f"fee-ledger-{self.tag}-"))
        self.path = d / f"{self.tag}.db"
        cfg.DB_PATH = str(self.path)
        dbmod.init_db()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.cfg.DB_PATH = self.original_db
        self.dbmod.init_db()
        return False


def headline_scenario(c: Client) -> None:
    print("\n[2] 题目演示动线：低位申购 → 结费 → 重报/改报 → 部分赎回")
    s, r, _ = c.get("/healthz")
    check(s == 200 and r["status"] == "ok", "GET /healthz 200")

    s, raw, _ = c.call("GET", "/docs")
    check(s == 200 and isinstance(raw, str) and "swagger" in raw.lower(), "/docs 是 Swagger UI")

    s, spec, _ = c.get("/openapi.json")
    paths = set(spec.get("paths", {})) if isinstance(spec, dict) else set()
    check({"/api/subscriptions", "/api/settlements", "/api/redemptions",
           "/api/transfers", "/api/summary"} <= paths,
          "OpenAPI 包含全部核心路径（含 /api/transfers）")

    s, sub, _ = c.post("/api/subscriptions",
                       {"batch_id": "DEMO-B1", "shares": 100, "nav": 100})
    check(s == 200 and sub["initial_hwm"] == 100 and sub["remaining_shares"] == 100,
          "低位申购 100 份 @100 分，初始高水位=100", f"status={s} body={sub}")

    s, settle1, _ = c.post("/api/settlements", {"period": "DEMO-P1", "nav": 110})
    check(s == 200, "结费 DEMO-P1 nav=110 成功", f"status={s} body={settle1}")
    check(F(settle1["total_fee"]) == Fraction(200, 1), "本期总费 = 100×(110-100)×20% = 200 分",
          f"got {settle1.get('total_fee')}")
    lv = settle1["levels"][0]
    check(lv["shares"] == 100 and lv["diff"] == 10
          and F(lv["fee_per_share"]) == Fraction(2, 1)
          and F(lv["fee"]) == Fraction(200, 1)
          and settle1["affected_water_levels"] == 1,
          "水位明细：1 个水位账户、差额 10、每份费 2、总额 200")

    s, replay, headers = c.post("/api/settlements", {"period": "DEMO-P1", "nav": 110})
    check(s == 200 and replay == settle1, "同期同值重报返回与首次完全相同的原回执")
    check(headers.get("X-Idempotent-Replay") == "true", "重报响应头 X-Idempotent-Replay=true")

    s, conflict, _ = c.post("/api/settlements", {"period": "DEMO-P1", "nav": 112})
    check(s == 409 and conflict["error"]["code"] == "period_value_conflict",
          "同期改报 nav=112 → 409 period_value_conflict", f"status={s} body={conflict}")

    s, periods, _ = c.get("/api/periods")
    p1 = next(p for p in periods["periods"] if p["period"] == "DEMO-P1")
    check(p1["nav"] == 110 and F(p1["total_fee"]) == Fraction(200, 1),
          "改报被退后原账照旧（P1 仍为 nav=110/总费 200）")

    s, red, _ = c.post("/api/redemptions",
                      {"batch_id": "DEMO-B1", "shares": 40, "exit_nav": 115})
    check(s == 200, "部分赎回 40 份 @115 成功", f"status={s} body={red}")
    check(F(red["cumulative_fee"]) == Fraction(80, 1), "退出份额累计费 = 40×2 = 80 分",
          f"got {red.get('cumulative_fee')}")
    check(F(red["gross_pnl"]) == Fraction(600, 1), "费前损益 = 40×(115-100) = 600 分",
          f"got {red.get('gross_pnl')}")
    check(F(red["net_pnl"]) == Fraction(520, 1), "扣费损益 = 600-80 = 520 分",
          f"got {red.get('net_pnl')}")
    check(red["remaining_shares"] == 60 and red["periods_scanned"] == 1
          and red["fee_period_count"] == 1,
          "回执余量 60、扫描 1 期、1 期触发费")
    check(F(red["fee_breakdown"][0]["fee_for_redeemed_shares"]) == Fraction(80, 1),
          "逐期费分摊明细 = 80 分")

    s, over, _ = c.post("/api/redemptions",
                       {"batch_id": "DEMO-B1", "shares": 99999, "exit_nav": 115})
    check(s == 409 and over["error"]["code"] == "insufficient_remaining_shares",
          "赎回 99999 超余量 → 409 整笔退回", f"status={s} body={over}")
    check(over["error"]["details"]["remaining_shares"] == 60, "退回详情给出余量 60")

    s, batches, _ = c.get("/api/batches")
    b1 = next(b for b in batches["batches"] if b["batch_id"] == "DEMO-B1")
    check(b1["remaining_shares"] == 60, "超量退回后批次余量仍为 60")

    s, settle2, _ = c.post("/api/settlements", {"period": "DEMO-P2", "nav": 120})
    check(s == 200 and F(settle2["total_fee"]) == Fraction(120, 1),
          "二期 nav=120：仅对剩余 60 份、自水位 110 的差额 10 计费 = 120 分",
          f"status={s} body={settle2.get('total_fee')}")

    s, red2, _ = c.post("/api/redemptions",
                       {"batch_id": "DEMO-B1", "shares": 60, "exit_nav": 125})
    check(s == 200, "赎回剩余 60 份 @125 成功")
    check(F(red2["cumulative_fee"]) == Fraction(240, 1),
          "第二批退出累计费 = 60×(2+2) = 240 分（两期线性重放）",
          f"got {red2.get('cumulative_fee')}")
    check(F(red2["net_pnl"]) == Fraction(1260, 1),
          "扣费损益 = 60×(125-100)-240 = 1260 分", f"got {red2.get('net_pnl')}")
    check(red2["remaining_shares"] == 0 and red2["periods_scanned"] == 2,
          "清批余量 0、扫描期数 2")

    s, summary, _ = c.get("/api/summary")
    fl = summary["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "费账勾稽：结费总额 = 已赎回归属费 + 剩余份额应计费，差额 0",
          f"reconciled={fl['reconciled']} diff={fl['reconciliation_diff']}")
    check(F(fl["settlement_fees_charged_total"]) == Fraction(320, 1)
          and F(fl["fees_attributed_to_redeemed"]) == Fraction(320, 1),
          "演示动线费额合计 320 分且全部归属退出份额")


def fraction_and_ordering(c: Client) -> None:
    print("\n[3] 精确分数 / 同水位多批 / 入账顺序")
    # 同水位两批：3 + 7 = 10 份 @100，一期 nav=101。
    c.post("/api/subscriptions", {"batch_id": "FR-G1", "shares": 3, "nav": 100})
    c.post("/api/subscriptions", {"batch_id": "FR-G2", "shares": 7, "nav": 100})
    s, st, _ = c.post("/api/settlements", {"period": "FR-P1", "nav": 101})
    check(s == 200 and F(st["total_fee"]) == Fraction(2, 1)
          and st["levels"][0]["shares"] == 10
          and F(st["levels"][0]["fee_per_share"]) == Fraction(1, 5),
          "同水位 3+7 聚合为 1 个账户 10 份；每份费 1/5、总费 2 分",
          f"body={st}")

    s, r1, _ = c.post("/api/redemptions", {"batch_id": "FR-G1", "shares": 3, "exit_nav": 101})
    check(s == 200 and F(r1["cumulative_fee"]) == Fraction(3, 5)
          and F(r1["gross_pnl"]) == Fraction(3, 1)
          and F(r1["net_pnl"]) == Fraction(12, 5),
          "3 份赎回：累计费 3/5、费前 3、扣费损益 12/5", f"body={r1}")
    s, r2, _ = c.post("/api/redemptions", {"batch_id": "FR-G2", "shares": 7, "exit_nav": 101})
    check(F(r2["cumulative_fee"]) == Fraction(7, 5) and F(r2["net_pnl"]) == Fraction(28, 5),
          "7 份赎回：累计费 7/5、扣费损益 28/5")

    # 顺序：先部分赎回 4 份，再结费 → 退出的 4 份不被计费。
    c.post("/api/subscriptions", {"batch_id": "ORD-C1", "shares": 10, "nav": 100})
    s, early, _ = c.post("/api/redemptions",
                        {"batch_id": "ORD-C1", "shares": 4, "exit_nav": 105})
    check(s == 200 and F(early["cumulative_fee"]) == 0 and F(early["net_pnl"]) == Fraction(20, 1)
          and early["periods_scanned"] == 0,
          "结费前赎回 4 份：累计费 0、损益 4×(105-100)=20、扫描 0 期", f"body={early}")

    s, st3, _ = c.post("/api/settlements", {"period": "ORD-P1", "nav": 110})
    check(F(st3["total_fee"]) == Fraction(12, 1)
          and st3["levels"][0]["shares"] == 6,
          "随后结费只对剩余 6 份计费：6×10/5 = 12", f"body={st3}")

    s, late, _ = c.post("/api/redemptions",
                       {"batch_id": "ORD-C1", "shares": 6, "exit_nav": 110})
    check(F(late["cumulative_fee"]) == Fraction(12, 1) and F(late["net_pnl"]) == Fraction(48, 1),
          "剩余 6 份赎回：累计费 12、扣费损益 6×(110-100)-12=48")

    # 晚于某期入账的批次不受该期影响。
    c.post("/api/subscriptions", {"batch_id": "ORD-C2", "shares": 2, "nav": 100})
    s, st4, _ = c.post("/api/settlements", {"period": "ORD-P2", "nav": 115})
    check(F(st4["total_fee"]) == Fraction(6, 1)
          and st4["levels"][0]["hwm_before"] == 100
          and st4["levels"][0]["shares"] == 2,
          "ORD-C2 在 ORD-P1(nav110) 之后才入账 @100；ORD-P2 只对其按差额 15 计费 6 分",
          f"body={st4}")
    s, c2r, _ = c.post("/api/redemptions",
                       {"batch_id": "ORD-C2", "shares": 2, "exit_nav": 115})
    check(c2r["periods_scanned"] == 1 and F(c2r["cumulative_fee"]) == Fraction(6, 1),
          "ORD-C2 赎回只线性重放 ORD-P2 一期")

    # 未知批次 / 非法入参。
    s, nf, _ = c.post("/api/redemptions", {"batch_id": "NO-SUCH", "shares": 1, "exit_nav": 100})
    check(s == 404 and nf["error"]["code"] == "batch_not_found", "未知批次赎回 → 404")
    s, bad, _ = c.post("/api/subscriptions", {"batch_id": "BAD", "shares": 0, "nav": 100})
    check(s == 422, "份额 0 → 422 校验错误")
    s, bad2, _ = c.post("/api/subscriptions", {"batch_id": "BAD2", "shares": 1, "nav": 0})
    check(s == 422, "净值 0 → 422 校验错误")


# --------------------------------------------------------------------------- #
# 转让确定性场景：低于高水位转让 → 归费 → 继续结费 → 买方赎回 → 三桶勾稽
# --------------------------------------------------------------------------- #

def transfer_scenario(c: Client) -> None:
    print("\n[3b] 份额转让：低于高水位成交、归费归属、买方新批接续水位与赎回")

    def trf_buckets() -> tuple[Fraction, Fraction, Fraction, Fraction]:
        """按 TRF 命名空间汇总三桶（自测 HTTP 库与前序场景共用，需按 ID 前缀隔离）。"""
        _s, periods, _ = c.get("/api/periods")
        charged = sum((F(p["total_fee"]) for p in periods["periods"]
                       if p["period"].startswith("TRF-")), Fraction(0))
        _s, reds, _ = c.get("/api/redemptions")
        redeemed = sum((F(r["cumulative_fee"]) for r in reds["redemptions"]
                        if r["batch_id"].startswith("TRF-")), Fraction(0))
        _s, trs, _ = c.get("/api/transfers")
        transferred = sum((F(t["seller_accrued_fee"]) for t in trs["transfers"]
                           if t["seller_batch_id"].startswith("TRF-")), Fraction(0))
        _s, bats, _ = c.get("/api/batches")
        remaining = sum(
            (F(b["cumulative_fee_per_share"]) * int(b["remaining_shares"])
             for b in bats["batches"] if b["batch_id"].startswith("TRF-")),
            Fraction(0),
        )
        return charged, redeemed, transferred, remaining

    # 卖方 TRF-S：100 份 @100；TRF-P1 nav=110 → 总费 200，水位抬到 110。
    s, sub, _ = c.post("/api/subscriptions",
                       {"batch_id": "TRF-S", "shares": 100, "nav": 100})
    check(s == 200 and sub["initial_hwm"] == 100, "TRF 卖方申购 100 份 @100")
    s, p1, _ = c.post("/api/settlements", {"period": "TRF-P1", "nav": 110})
    check(s == 200 and F(p1["total_fee"]) == Fraction(200),
          "TRF-P1 nav=110 总费 200（100×10/5）")

    # T1：40 份 @105 —— 成交价低于当前高水位 110。
    t1_req = {"transfer_id": "TRF-T1", "seller_batch_id": "TRF-S",
              "buyer_batch_id": "TRF-B1", "shares": 40, "price_nav": 105}
    s, t1, _ = c.post("/api/transfers", t1_req)
    check(s == 200, "TRF-T1 低于高水位转让 40 份 @105 成功", f"status={s} body={t1}")
    check(F(t1["seller_fee_per_share_during_holding"]) == Fraction(2),
          "T1 卖方持有期每份累计费 = P1 的 2 分")
    check(F(t1["seller_accrued_fee"]) == Fraction(80),
          "T1 转出 40 份在卖方持有期已计业绩费 80 分仍归卖方",
          f"got {t1.get('seller_accrued_fee')}")
    check(F(t1["seller_gross_transfer_pnl"]) == Fraction(200),
          "T1 卖方费前转让损益 = 40×(105-100) = 200")
    check(F(t1["seller_net_transfer_pnl"]) == Fraction(120),
          "T1 卖方扣费后转让损益 = 200-80 = 120")
    check(t1["seller_remaining_shares"] == 60, "T1 后卖方余量 60")
    check(t1["buyer_cost_nav"] == 105 and t1["buyer_inherited_hwm"] == 110
          and t1["buyer_remaining_shares"] == 40,
          "T1 买方新批成本=成交价 105、接续高水位 110、份额 40")
    check(t1["conservation_ok"] is True
          and t1["fund_total_shares_before"] == 100
          and t1["fund_total_shares_after"] == 100
          and t1["water_aggregate_shares_before"] == 100
          and t1["water_aggregate_shares_after"] == 100
          and t1["water_level_shares_before"] == 100
          and t1["water_level_shares_after"] == 100,
          "T1 转让前后基金总份额与水位汇总份额均为 100（同水位过户净变动 0）",
          f"receipt={t1.get('fund_total_shares_before')}->{t1.get('fund_total_shares_after')}")
    check(t1["periods_scanned"] == 1 and t1["fee_period_count"] == 1
          and F(t1["fee_breakdown"][0]["fee_for_transferred_shares"]) == Fraction(80),
          "T1 回执扫描 1 期且逐期分摊费 80")

    # 同号同内容重送 → 原回执 + 重放头。
    s, t1re, hdr = c.post("/api/transfers", t1_req)
    check(s == 200 and t1re == t1 and hdr.get("X-Idempotent-Replay") == "true",
          "TRF-T1 同号同内容重送返回逐字相同原回执且带重放头")

    # 同号改报（份额/价格）→ 409，原账照旧。
    s, conf, _ = c.post("/api/transfers", {**t1_req, "shares": 41})
    check(s == 409 and conf["error"]["code"] == "transfer_value_conflict",
          "TRF-T1 同号改份额 41 → 409 transfer_value_conflict", f"body={conf}")
    s, conf2, _ = c.post("/api/transfers", {**t1_req, "price_nav": 106})
    check(s == 409 and conf2["error"]["code"] == "transfer_value_conflict",
          "TRF-T1 同号改价 106 → 409 transfer_value_conflict")

    # 超量转让（卖方余 60）→ 409 整笔退回。
    s, over, _ = c.post("/api/transfers", {
        "transfer_id": "TRF-OVER", "seller_batch_id": "TRF-S",
        "buyer_batch_id": "TRF-OVER-B", "shares": 99999, "price_nav": 105})
    check(s == 409 and over["error"]["code"] == "insufficient_remaining_shares",
          "TRF 超量转让 99999 → 409 整笔退回", f"body={over}")
    check(over["error"]["details"]["remaining_shares"] == 60,
          "超量退回详情给出卖方余量 60")

    # 买方新批号已占用（TRF-B1 已由 T1 创建）→ 409。
    s, dupb, _ = c.post("/api/transfers", {
        "transfer_id": "TRF-DUPB", "seller_batch_id": "TRF-S",
        "buyer_batch_id": "TRF-B1", "shares": 10, "price_nav": 106})
    check(s == 409 and dupb["error"]["code"] == "batch_exists",
          "买方新批号 TRF-B1 已占用 → 409 batch_exists", f"body={dupb}")

    # 未知卖方 → 404；非法入参 → 422。
    s, nf, _ = c.post("/api/transfers", {
        "transfer_id": "TRF-NO", "seller_batch_id": "NO-TRF",
        "buyer_batch_id": "TRF-NO-B", "shares": 1, "price_nav": 100})
    check(s == 404 and nf["error"]["code"] == "batch_not_found",
          "未知卖方转让 → 404 batch_not_found")
    s, bad0, _ = c.post("/api/transfers", {
        "transfer_id": "TRF-BAD0", "seller_batch_id": "TRF-S",
        "buyer_batch_id": "TRF-BAD", "shares": 0, "price_nav": 100})
    check(s == 422, "转让份额 0 → 422")
    s, badp, _ = c.post("/api/transfers", {
        "transfer_id": "TRF-BADP", "seller_batch_id": "TRF-S",
        "buyer_batch_id": "TRF-BADP-B", "shares": 1, "price_nav": 0})
    check(s == 422, "成交价 0 → 422")

    # 退回后账目照旧：卖方余量仍 60；转让列表仍只有 T1 一笔成功单。
    s, batches, _ = c.get("/api/batches")
    sb = next(b for b in batches["batches"] if b["batch_id"] == "TRF-S")
    check(sb["remaining_shares"] == 60 and sb["transferred_out_shares"] == 40,
          "各类退回后 TRF-S 余量 60、累计转出 40 不变")
    s, trs, _ = c.get("/api/transfers")
    check([t["transfer_id"] for t in trs["transfers"] if t["transfer_id"].startswith("TRF-")]
          == ["TRF-T1"], "转让回执列表中 TRF 命名空间仅有 T1（退回单不留账）")

    # TRF-P2 nav=120：水位 110 聚合 = 卖方 60 + 买方 B1 40 = 100 → 总费 200。
    s, p2, _ = c.post("/api/settlements", {"period": "TRF-P2", "nav": 120})
    check(s == 200 and F(p2["total_fee"]) == Fraction(200)
          and p2["levels"][0]["shares"] == 100,
          "TRF-P2 nav=120：同水位聚合 100 份（60+40）→ 总费 200")

    # T2：再转 30 份（卖方余 60）给 TRF-B2，成交价 118 < 当前水位 120。
    t2_req = {"transfer_id": "TRF-T2", "seller_batch_id": "TRF-S",
              "buyer_batch_id": "TRF-B2", "shares": 30, "price_nav": 118}
    s, t2, _ = c.post("/api/transfers", t2_req)
    check(s == 200, "TRF-T2 第二笔转让 30 份 @118 成功", f"body={t2}")
    check(F(t2["seller_fee_per_share_during_holding"]) == Fraction(4),
          "T2 卖方经历 P1/P2：每份累计费 2+2=4")
    check(F(t2["seller_accrued_fee"]) == Fraction(120),
          "T2 卖方归费 = 30×4 = 120")
    check(F(t2["seller_gross_transfer_pnl"]) == Fraction(540),
          "T2 费前损益 = 30×(118-100) = 540")
    check(F(t2["seller_net_transfer_pnl"]) == Fraction(420),
          "T2 扣费转让损益 = 540-120 = 420")
    check(t2["seller_remaining_shares"] == 30
          and t2["buyer_cost_nav"] == 118 and t2["buyer_inherited_hwm"] == 120
          and t2["conservation_ok"] is True,
          "T2 后卖方余 30；买方 B2 成本 118、接续水位 120；守恒成立")

    # TRF-P3 nav=121：水位 120 聚合 100 份（S30+B1 40+B2 30）→ 总费 20。
    s, p3, _ = c.post("/api/settlements", {"period": "TRF-P3", "nav": 121})
    check(s == 200 and F(p3["total_fee"]) == Fraction(20),
          "TRF-P3 nav=121：100 份×1 分×20% = 20 分（精确分数）")

    # 未赎回前的三桶核对（TRF 命名空间）：已计 420 = 已转出 200 + 在持 220。
    charged_m, redeemed_m, transferred_m, remaining_m = trf_buckets()
    check((charged_m, redeemed_m, transferred_m, remaining_m)
          == (Fraction(420), Fraction(0), Fraction(200), Fraction(220)),
          "TRF 结完 P3 未赎回：三桶 420 = 赎回 0 + 转出 200 + 在持 220",
          f"charged={charged_m} redeemed={redeemed_m} "
          f"transferred={transferred_m} remaining={remaining_m}")
    check(charged_m - (redeemed_m + transferred_m + remaining_m) == 0,
          "TRF 命名空间三桶恒等式差额 0")
    s, summ, _ = c.get("/api/summary")
    fl = summ["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "全局费账勾稽（含前序已清场景）差额 0", f"diff={fl['reconciliation_diff']}")
    check(summ["share_conservation"]["equal"] is True
          and summ["shares"]["fund_outstanding"] == 100
          and summ["shares"]["water_aggregate"] == 100,
          "在持阶段全局基金总份额=水位汇总=100（前序场景均已清仓）")

    # 买方 B1 赎回 40 @125：只承担转让后 P2/P3 → 费 88；成本 105 → 净 712。
    s, rb1, _ = c.post("/api/redemptions",
                       {"batch_id": "TRF-B1", "shares": 40, "exit_nav": 125})
    check(s == 200, "买方 TRF-B1 按新批赎回 40 @125 成功", f"body={rb1}")
    check(rb1["periods_scanned"] == 2 and rb1["fee_period_count"] == 2
          and [x["period"] for x in rb1["fee_breakdown"]] == ["TRF-P2", "TRF-P3"],
          "B1 只扫描转让后 P2/P3（P1 不计入买方）")
    check(F(rb1["cumulative_fee"]) == Fraction(88),
          "B1 累计费 = 40×(2 + 1/5) = 88（不含转让前 P1 的 80）",
          f"got {rb1.get('cumulative_fee')}")
    check(F(rb1["gross_pnl"]) == Fraction(800),
          "B1 费前损益按成交价成本 105：40×(125-105) = 800")
    check(F(rb1["net_pnl"]) == Fraction(712), "B1 扣费损益 = 800-88 = 712")

    # 买方 B2 赎回 30 @121：只承担 P3 → 费 6；成本 118 → 净 84。
    s, rb2, _ = c.post("/api/redemptions",
                       {"batch_id": "TRF-B2", "shares": 30, "exit_nav": 121})
    check(s == 200 and rb2["periods_scanned"] == 1,
          "B2 只扫描转让后的 TRF-P3 一期")
    check(F(rb2["cumulative_fee"]) == Fraction(6)
          and F(rb2["gross_pnl"]) == Fraction(90)
          and F(rb2["net_pnl"]) == Fraction(84),
          "B2 费 6、费前 90（30×(121-118)）、扣费 84")

    # 卖方 S 清剩余 30 @125：重放 P1/P2/P3 → 费 126、净 624。
    s, rs, _ = c.post("/api/redemptions",
                      {"batch_id": "TRF-S", "shares": 30, "exit_nav": 125})
    check(s == 200 and rs["periods_scanned"] == 3,
          "卖方 TRF-S 清批扫描全部三期")
    check(F(rs["cumulative_fee"]) == Fraction(126)
          and F(rs["gross_pnl"]) == Fraction(750)
          and F(rs["net_pnl"]) == Fraction(624),
          "卖方剩余 30：费 126（30×21/5）、费前 750、净 624")

    # 最终三桶勾稽（TRF 命名空间）：420 = 已赎回 220（88+6+126）+ 已转出 200 + 在持 0。
    charged_f, redeemed_f, transferred_f, remaining_f = trf_buckets()
    check((charged_f, redeemed_f, transferred_f, remaining_f)
          == (Fraction(420), Fraction(220), Fraction(200), Fraction(0)),
          "TRF 全清后三桶 420 = 赎回 220 + 转出 200 + 在持 0",
          f"charged={charged_f} redeemed={redeemed_f} "
          f"transferred={transferred_f} remaining={remaining_f}")
    check(charged_f - (redeemed_f + transferred_f + remaining_f) == 0,
          "TRF 全清后命名空间三桶恒等式差额 0")
    s, summ2, _ = c.get("/api/summary")
    fl2 = summ2["fee_ledger"]
    check(fl2["reconciled"] is True and F(fl2["reconciliation_diff"]) == 0,
          "TRF 全清后全局三桶勾稽差额 0", f"{fl2}")
    check(summ2["share_conservation"] == {
        "fund_total_shares": 0, "water_aggregate_shares": 0,
        "subscribed_minus_redeemed": 0, "equal": True},
        "TRF 全清后全局总份额与水位汇总均归零且相等（前序场景亦已清仓）")
    check(summ2["counts"]["transfers"] == 2 and summ2["counts"]["transfer_in_batches"] == 2,
          "汇总计数恰为 2 笔转让、2 个受让批（随机/迁移场景在其后运行）",
          f"counts={summ2['counts']}")

    # /api/transfers 列表与事件流可查。
    s, trlist, _ = c.get("/api/transfers")
    ids = [t["transfer_id"] for t in trlist["transfers"] if t["transfer_id"].startswith("TRF-")]
    check(ids == ["TRF-T1", "TRF-T2"], "GET /api/transfers 按 seq 返回 T1/T2")
    s, evs, _ = c.get("/api/events?limit=300")
    kinds = [(e["kind"], e["ref"]) for e in evs["events"]]
    check(("transfer", "TRF-T1") in kinds and ("transfer", "TRF-T2") in kinds,
          "全局事件流包含两笔 transfer 事件（seq 顺序入账）")
    print("        TRF 场景关键数： charged=420 redeemed=220 transferred=200 remaining=0 diff=0")


# --------------------------------------------------------------------------- #
# 随机差分测试
# --------------------------------------------------------------------------- #

class RefBatch:
    def __init__(self, bid, shares, nav):
        self.bid = bid
        self.sub_nav = nav
        self.remaining = shares
        self.hwm = nav
        self.cum_fps = Fraction(0)
        self.sub_seq = 0
        self.raise_count = 0


class RefBook:
    """朴素逐批参考模型（与水位聚合实现应严格等价）。"""

    def __init__(self, prefix: str = "RND"):
        self.prefix = prefix
        self.seq = 0
        self.batches: dict[str, RefBatch] = {}
        self.period_nav: dict[str, int] = {}
        self.period_seq: list[int] = []
        self.transfer_ids: set[str] = set()
        self.charge_total = Fraction(0)
        self.fee_on_redeemed = Fraction(0)
        self.gross_realized = Fraction(0)
        self.net_realized = Fraction(0)
        self.redeem_fee_by_ns = Fraction(0)
        self.gross_by_ns = Fraction(0)
        self.net_by_ns = Fraction(0)
        self.charge_by_ns = Fraction(0)
        self.transfer_fee_total = Fraction(0)
        self.transfer_fee_by_ns = Fraction(0)
        self.transfer_gross_by_ns = Fraction(0)
        self.transfer_net_by_ns = Fraction(0)

    def subscribe(self, bid, shares, nav):
        if bid in self.batches:
            return "batch_exists"
        self.seq += 1
        b = RefBatch(bid, shares, nav)
        b.sub_seq = self.seq
        self.batches[bid] = b
        return "ok"

    def settle(self, period, nav):
        if period in self.period_nav:
            return ("replay" if self.period_nav[period] == nav else "conflict"), None
        self.seq += 1
        self.period_nav[period] = nav
        self.period_seq.append(self.seq)
        fee = Fraction(0)
        for b in self.batches.values():
            if nav > b.hwm:
                diff = nav - b.hwm
                fps = Fraction(diff, 5)
                b.cum_fps += fps
                b.raise_count += 1
                fee += b.remaining * fps
                b.hwm = nav
        self.charge_total += fee
        if period.startswith(f"{self.prefix}-P"):
            self.charge_by_ns += fee
        return "ok", fee

    def redeem(self, bid, r, e):
        b = self.batches.get(bid)
        if b is None:
            return "not_found", None
        if r > b.remaining:
            return "over", None
        self.seq += 1
        redeem_seq = self.seq
        scanned = sum(1 for ps in self.period_seq if b.sub_seq < ps < redeem_seq)
        fee = r * b.cum_fps
        gross = Fraction(r * (e - b.sub_nav))
        net = gross - fee
        b.remaining -= r
        self.fee_on_redeemed += fee
        self.gross_realized += gross
        self.net_realized += net
        if bid.startswith(f"{self.prefix}-"):
            self.redeem_fee_by_ns += fee
            self.gross_by_ns += gross
            self.net_by_ns += net
        return "ok", {"fee": fee, "gross": gross, "net": net,
                      "remaining": b.remaining, "scanned": scanned}

    def transfer(self, tid, sid, bid, r, price):
        """参考模型转让：卖方按当前 cum_fps 把转出份额的已计费归卖方；

        买方新批成本=成交价、高水位接续卖方当前 hwm、cum_fps 清零（只担转让后费）。
        """
        s = self.batches.get(sid)
        if s is None:
            return "not_found", None
        if r > s.remaining:
            return "over", {"remaining": s.remaining}
        if bid in self.batches:
            return "buyer_exists", None
        self.seq += 1
        tseq = self.seq
        fee = r * s.cum_fps
        gross = Fraction(r * (price - s.sub_nav))
        net = gross - fee
        s.remaining -= r
        nb = RefBatch(bid, r, price)   # sub_nav=成交价（成本）
        nb.hwm = s.hwm                 # 接续转让时高水位
        nb.cum_fps = Fraction(0)       # 转让前的费不落在买方
        nb.sub_seq = tseq
        self.batches[bid] = nb
        self.transfer_ids.add(tid)
        self.transfer_fee_total += fee
        if sid.startswith(f"{self.prefix}-"):
            self.transfer_fee_by_ns += fee
            self.transfer_gross_by_ns += gross
            self.transfer_net_by_ns += net
        return "ok", {
            "fee": fee, "gross": gross, "net": net,
            "seller_remaining": s.remaining,
            "inherited_hwm": s.hwm,
            "buyer_cost": price,
        }

    def remaining_fee_total(self) -> Fraction:
        """所有在持批次剩余份额承担的当前累计费（三桶勾稽第三桶）。"""
        return sum((b.remaining * b.cum_fps for b in self.batches.values()), Fraction(0))


def random_differential(c: Client, seed: int = 20261201, ops: int = 320,
                        prefix: str = "RND") -> None:
    print(f"\n[4] 随机事件流差分测试（含转让；seed={seed}, ops={ops}, prefix={prefix}）")
    rnd = random.Random(seed)
    ref = RefBook(prefix=prefix)
    first_settle_receipt: dict[str, dict] = {}
    created_batches: list[str] = []
    created_periods: list[str] = []
    created_transfers: list[dict] = []  # {"tid","body","receipt"}
    nav_choices = [90, 95, 100, 100, 105, 110, 120, 130]

    for i in range(ops):
        action = rnd.choices(
            ["subscribe", "settle", "redeem", "transfer"],
            weights=[0.28, 0.26, 0.30, 0.16], k=1,
        )[0]

        if action == "subscribe":
            bid = f"{prefix}-B{i:04d}"
            shares = rnd.randint(1, 20)
            nav = rnd.choice(nav_choices)
            expect = ref.subscribe(bid, shares, nav)
            s, body, _ = c.post("/api/subscriptions",
                               {"batch_id": bid, "shares": shares, "nav": nav})
            if expect == "ok":
                check(s == 200 and body["batch_id"] == bid
                      and body["initial_hwm"] == nav, f"rnd#{i} subscribe {bid}")
                created_batches.append(bid)
            else:
                check(s == 409 and body["error"]["code"] == "batch_exists",
                      f"rnd#{i} duplicate batch {bid} → 409")
            # 偶尔重复申购已存在批次。
            if created_batches and rnd.random() < 0.15:
                old = rnd.choice(created_batches)
                s, body, _ = c.post("/api/subscriptions",
                                   {"batch_id": old, "shares": 1, "nav": 100})
                check(s == 409 and body["error"]["code"] == "batch_exists",
                      f"rnd#{i} re-subscribe existing {old} → 409")

        elif action == "settle":
            p = f"{prefix}-P{i:04d}"
            nav = rnd.choice(nav_choices)
            outcome, ref_fee = ref.settle(p, nav)
            if outcome == "ok":
                s, body, _ = c.post("/api/settlements", {"period": p, "nav": nav})
                check(s == 200, f"rnd#{i} settle {p} nav={nav}")
                first_settle_receipt[p] = body
                created_periods.append(p)
                api_fee = F(body["total_fee"])
                check(api_fee == ref_fee,
                      f"rnd#{i} {p} 本期总费与朴素参考模型一致 ref={ref_fee} api={api_fee}")
                check(F(body["total_fee"]) == sum((F(lv["fee"]) for lv in body["levels"]),
                                                  Fraction(0)),
                      f"rnd#{i} 回执总费 == 水位明细之和")
            elif outcome == "replay":
                # 驱动使用全新期号名，重放/改报由下方专门分支覆盖。
                pass

        # 专门制造同期重放与改报（每 ~12 步一次）。
        if i % 12 == 5 and created_periods:
            p = rnd.choice(created_periods)
            orig_nav = ref.period_nav[p]
            s, replay, hdr = c.post("/api/settlements", {"period": p, "nav": orig_nav})
            check(s == 200 and replay == first_settle_receipt[p]
                  and hdr.get("X-Idempotent-Replay") == "true",
                  f"rnd#{i} 同期同值重放 {p} 取原回执")
            bad_nav = orig_nav + rnd.choice([1, 2, 5])
            s, conf, _ = c.post("/api/settlements", {"period": p, "nav": bad_nav})
            check(s == 409 and conf["error"]["code"] == "period_value_conflict",
                  f"rnd#{i} 同期改报 {p} nav={bad_nav} → 409")

        # 专门制造转让单的同号同内容重放与同号改报（每 ~13 步一次）。
        if i % 13 == 7 and created_transfers:
            tr = rnd.choice(created_transfers)
            s, replay, hdr = c.post("/api/transfers", tr["body"])
            check(s == 200 and replay == tr["receipt"]
                  and hdr.get("X-Idempotent-Replay") == "true",
                  f"rnd#{i} 转让同号同内容重送 {tr['tid']} 取原回执")
            bad_body = dict(tr["body"])
            bad_body["price_nav"] = int(tr["body"]["price_nav"]) + rnd.choice([1, 2, 5])
            s, conf, _ = c.post("/api/transfers", bad_body)
            check(s == 409 and conf["error"]["code"] == "transfer_value_conflict",
                  f"rnd#{i} 转让同号改报 {tr['tid']} → 409 transfer_value_conflict")

        if action == "redeem" and created_batches:
            bid = rnd.choice(created_batches)
            b = ref.batches[bid]
            # 上限 = 余量 + 6：既覆盖余量内的合法赎回，也稳定构造超量退回
            # （余量为 0 时 r 仍 ≥1，必然超量）。
            r = rnd.randint(1, b.remaining + 6)
            e = rnd.choice(nav_choices)
            outcome, expected = ref.redeem(bid, r, e)
            s, body, _ = c.post("/api/redemptions",
                               {"batch_id": bid, "shares": r, "exit_nav": e})
            if outcome == "over":
                check(s == 409 and body["error"]["code"] == "insufficient_remaining_shares",
                      f"rnd#{i} redeem {bid} r={r} > rem={b.remaining} → 409 整笔退回")
                # 余量必须未变。
                s, batches, _ = c.get("/api/batches")
                bb = next(x for x in batches["batches"] if x["batch_id"] == bid)
                check(bb["remaining_shares"] == b.remaining,
                      f"rnd#{i} 超量退回后 {bid} 余量不变 {b.remaining}")
            elif outcome == "not_found":
                check(s == 404, f"rnd#{i} redeem unknown → 404")
            else:
                check(s == 200, f"rnd#{i} redeem {bid} r={r} e={e} 成功", f"body={body}")
                check(F(body["cumulative_fee"]) == expected["fee"],
                      f"rnd#{i} {bid} 累计费 {expected['fee']} == API {body.get('cumulative_fee')}")
                check(F(body["gross_pnl"]) == expected["gross"],
                      f"rnd#{i} {bid} 费前损益 {expected['gross']}")
                check(F(body["net_pnl"]) == expected["net"],
                      f"rnd#{i} {bid} 扣费损益 {expected['net']}")
                check(body["remaining_shares"] == expected["remaining"],
                      f"rnd#{i} {bid} 余量 {expected['remaining']}")
                check(body["periods_scanned"] == expected["scanned"],
                      f"rnd#{i} {bid} 扫描期数 {expected['scanned']}")

        if action == "transfer" and created_batches:
            sid = rnd.choice(created_batches)
            sref = ref.batches[sid]
            tid = f"{prefix}-TR{i:04d}"
            bid = f"{prefix}-TB{i:04d}"
            # 约 18% 概率故意复用已占用买方批号，稳定构造 batch_exists 退回。
            if rnd.random() < 0.18:
                bid = rnd.choice(created_batches)
            r = rnd.randint(1, sref.remaining + 6)  # 覆盖合法转让与超量退回
            price = rnd.choice(nav_choices)
            outcome, expected = ref.transfer(tid, sid, bid, r, price)
            body_req = {
                "transfer_id": tid, "seller_batch_id": sid,
                "buyer_batch_id": bid, "shares": r, "price_nav": price,
            }
            s, body, _ = c.post("/api/transfers", body_req)
            if outcome == "over":
                check(s == 409 and body["error"]["code"] == "insufficient_remaining_shares",
                      f"rnd#{i} transfer {sid} r={r} > rem={sref.remaining} → 409 整笔退回",
                      f"status={s} body={body}")
                check(body["error"]["details"]["remaining_shares"] == sref.remaining,
                      f"rnd#{i} 超量转让详情余量 {sref.remaining}")
                s, batches, _ = c.get("/api/batches")
                bb = next(x for x in batches["batches"] if x["batch_id"] == sid)
                check(bb["remaining_shares"] == sref.remaining,
                      f"rnd#{i} 超量转让退回后 {sid} 余量不变 {sref.remaining}")
            elif outcome == "buyer_exists":
                check(s == 409 and body["error"]["code"] == "batch_exists",
                      f"rnd#{i} 转让买方批号 {bid} 已占用 → 409 batch_exists",
                      f"status={s} body={body}")
            else:
                check(s == 200, f"rnd#{i} transfer {tid} {sid}→{bid} {r}@{price} 成功",
                      f"status={s} body={body}")
                check(F(body["seller_accrued_fee"]) == expected["fee"],
                      f"rnd#{i} 转让卖方归费 {expected['fee']} == API {body.get('seller_accrued_fee')}")
                check(F(body["seller_gross_transfer_pnl"]) == expected["gross"],
                      f"rnd#{i} 转让卖方费前损益 {expected['gross']}")
                check(F(body["seller_net_transfer_pnl"]) == expected["net"],
                      f"rnd#{i} 转让卖方扣费损益 {expected['net']}")
                check(body["seller_remaining_shares"] == expected["seller_remaining"],
                      f"rnd#{i} 转让后卖方余量 {expected['seller_remaining']}")
                check(body["buyer_cost_nav"] == expected["buyer_cost"]
                      and body["buyer_inherited_hwm"] == expected["inherited_hwm"],
                      f"rnd#{i} 买方成本={price}、接续水位={expected['inherited_hwm']}")
                check(body["conservation_ok"] is True
                      and body["fund_total_shares_before"] == body["fund_total_shares_after"]
                      and body["water_aggregate_shares_before"] == body["water_aggregate_shares_after"],
                      f"rnd#{i} 转让份额守恒（总份额/水位聚合前后相等）",
                      f"body={body.get('fund_total_shares_before')}->"
                      f"{body.get('fund_total_shares_after')}")
                created_batches.append(bid)
                created_transfers.append({"tid": tid, "body": body_req, "receipt": body})

    # 命名空间汇总核对（本前缀的赎回回执与期回执）。
    s, reds, _ = c.get("/api/redemptions")
    api_fee = sum((F(x["cumulative_fee"]) for x in reds["redemptions"]
                   if x["batch_id"].startswith(f"{prefix}-")), Fraction(0))
    api_gross = sum((F(x["gross_pnl"]) for x in reds["redemptions"]
                     if x["batch_id"].startswith(f"{prefix}-")), Fraction(0))
    api_net = sum((F(x["net_pnl"]) for x in reds["redemptions"]
                   if x["batch_id"].startswith(f"{prefix}-")), Fraction(0))
    check(api_fee == ref.redeem_fee_by_ns, "随机流 RND 累计费总额与参考模型一致",
          f"api={api_fee} ref={ref.redeem_fee_by_ns}")
    check(api_gross == ref.gross_by_ns, "随机流 RND 费前损益总额一致")
    check(api_net == ref.net_by_ns, "随机流 RND 扣费损益总额一致")

    s, periods, _ = c.get("/api/periods")
    api_charge = sum((F(p["total_fee"]) for p in periods["periods"]
                      if p["period"].startswith(f"{prefix}-P")), Fraction(0))
    check(api_charge == ref.charge_by_ns, "随机流 RND 结费总额与参考模型一致",
          f"api={api_charge} ref={ref.charge_by_ns}")

    # 转让命名空间核对：卖方归费 / 费前 / 扣费损益总额。
    s, trs, _ = c.get("/api/transfers")
    api_tr_fee = sum((F(x["seller_accrued_fee"]) for x in trs["transfers"]
                      if x["seller_batch_id"].startswith(f"{prefix}-")), Fraction(0))
    api_tr_gross = sum((F(x["seller_gross_transfer_pnl"]) for x in trs["transfers"]
                       if x["seller_batch_id"].startswith(f"{prefix}-")), Fraction(0))
    api_tr_net = sum((F(x["seller_net_transfer_pnl"]) for x in trs["transfers"]
                     if x["seller_batch_id"].startswith(f"{prefix}-")), Fraction(0))
    check(api_tr_fee == ref.transfer_fee_by_ns, "随机流 RND 转让卖方归费总额与参考模型一致",
          f"api={api_tr_fee} ref={ref.transfer_fee_by_ns}")
    check(api_tr_gross == ref.transfer_gross_by_ns, "随机流 RND 转让费前损益总额一致")
    check(api_tr_net == ref.transfer_net_by_ns, "随机流 RND 转让扣费损益总额一致")

    # 在持份额费用（含转让受让新批，按各自 hwm_start 重放）与参考模型一致。
    s, batches_resp, _ = c.get("/api/batches")
    api_remaining_fee_ns = sum(
        (F(b["cumulative_fee_per_share"]) * int(b["remaining_shares"])
         for b in batches_resp["batches"]
         if b["batch_id"].startswith(f"{prefix}-")),
        Fraction(0),
    )
    ref_remaining_fee = ref.remaining_fee_total()
    check(api_remaining_fee_ns == ref_remaining_fee,
          "随机流 RND 在持份额应计费（含受让批）与参考模型一致",
          f"api={api_remaining_fee_ns} ref={ref_remaining_fee}")

    # 命名空间三桶恒等式：RND 已计总费 = 已赎回 + 已转出归卖方 + 在持。
    ns_diff = api_charge - (api_fee + api_tr_fee + api_remaining_fee_ns)
    check(ns_diff == 0, "随机流 RND 三桶勾稽差额为 0（已计=已赎回+已转出+在持）",
          f"charge={api_charge} redeemed={api_fee} transferred={api_tr_fee} "
          f"remaining={api_remaining_fee_ns} diff={ns_diff}")
    check(ref.charge_total == ref.fee_on_redeemed + ref.transfer_fee_total
          + ref.remaining_fee_total(),
          "参考模型自身三桶恒等式成立")

    s, summary, _ = c.get("/api/summary")
    fl = summary["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "随机流结束后全局费账勾稽（三桶）差额为 0", f"{fl}")
    check(summary["share_conservation"]["equal"] is True
          and summary["shares"]["conservation_ok"] is True,
          "随机流结束后基金总份额=水位汇总份额", f"{summary['share_conservation']}")


def collision_regression(c: Client) -> None:
    print("\n[4b] 回归：本期净值等于已存在水位账户时合并不重复计数")
    c.post("/api/subscriptions", {"batch_id": "COL-A", "shares": 10, "nav": 100})
    s, st, _ = c.post("/api/settlements", {"period": "COL-P1", "nav": 110})
    check(s == 200 and F(st["total_fee"]) == Fraction(20, 1),
          "COL-P1：10 份 @100 → 110，费 10×10/5 = 20")

    # 之后才入账的低位批次 @95，其水位 95 与既有水位 110 并存。
    c.post("/api/subscriptions", {"batch_id": "COL-B", "shares": 5, "nav": 95})
    s, st2, _ = c.post("/api/settlements", {"period": "COL-P2", "nav": 110})
    check(s == 200 and F(st2["total_fee"]) == Fraction(15, 1)
          and st2["affected_water_levels"] == 1,
          "COL-P2：仅低位水位 95 被跨越（5×15/5=15）；目标水位 110 当期不费")

    # 关键：合并进已存在的 110 账户后，聚合份额必须是 10+5=15，而不是 25。
    s, st3, _ = c.post("/api/settlements", {"period": "COL-P3", "nav": 111})
    check(s == 200 and F(st3["total_fee"]) == Fraction(3, 1),
          "COL-P3：合并水位 110 聚合 15 份 ×1 分 ×20% = 3 分（旧 bug 会算成 5）",
          f"body={st3.get('total_fee')}")

    s, summary, _ = c.get("/api/summary")
    wl = {w["hwm"]: w["shares"] for w in summary["water_levels"]}
    check(wl.get(111) == 15, "水位账最终 hwm=111 的聚合份额为 15", f"water={wl}")
    fl = summary["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "COL 场景后全局费账勾稽仍为 0", f"diff={fl['reconciliation_diff']}")


def linearity_check(c: Client) -> None:
    print("\n[5] 赎回回执线性扫描检查（150 个已结期）")
    c.post("/api/subscriptions", {"batch_id": "PERF-B1", "shares": 1000, "nav": 100})
    first_p001 = None
    for i in range(1, 151):
        s, body, _ = c.post("/api/settlements",
                            {"period": f"PERF-P{i:03d}", "nav": 100 + i})
        if s != 200:
            check(False, f"PERF settle {i} 失败", str(body))
            return
        if i == 1:
            first_p001 = body
    t0 = time.perf_counter()
    s, red, _ = c.post("/api/redemptions",
                       {"batch_id": "PERF-B1", "shares": 1, "exit_nav": 260})
    elapsed = time.perf_counter() - t0
    check(s == 200, "150 期后赎回 1 份成功", str(red)[:300])
    check(red["periods_scanned"] == 150 and red["fee_period_count"] == 150,
          "回执扫描/触发期数均为 150（随已结期数线性）",
          f"scanned={red.get('periods_scanned')}")
    # 每期差额恒为 1 → 每份每期费 1/5；150 期累计每份 30 分；1 份 → 30 分。
    check(F(red["cumulative_fee"]) == Fraction(30, 1),
          "150 期单调抬升的累计费 = 150×(1/5) = 30 分/份", f"got {red.get('cumulative_fee')}")
    check(elapsed < 5.0, f"赎回回执耗时 {elapsed*1000:.1f}ms（线性扫描，远低于阈值）")
    print(f"        redemption HTTP+scan elapsed = {elapsed*1000:.1f} ms")

    # 重放一个早期期号仍取原回执（与循环中首次响应逐字一致）。
    s, replay, hdr = c.post("/api/settlements", {"period": "PERF-P001", "nav": 101})
    check(s == 200 and hdr.get("X-Idempotent-Replay") == "true"
          and replay == first_p001,
          "150 期后重放 PERF-P001 仍返回首次原回执")


# --------------------------------------------------------------------------- #
# 旧 SQLite 账迁移续用（旧 schema：无 transfers 表、batches 无新列、
# events.kind CHECK 仅三种事件）
# --------------------------------------------------------------------------- #

_OLD_SCHEMA = """
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('subscribe', 'settle', 'redeem')),
    ref TEXT NOT NULL, payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE batches (
    batch_id TEXT PRIMARY KEY, sub_nav INTEGER NOT NULL CHECK (sub_nav > 0),
    initial_shares INTEGER NOT NULL CHECK (initial_shares > 0),
    remaining_shares INTEGER NOT NULL CHECK (remaining_shares >= 0),
    hwm INTEGER NOT NULL CHECK (hwm > 0), sub_seq INTEGER NOT NULL REFERENCES events(seq),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE water_levels (hwm INTEGER PRIMARY KEY CHECK (hwm > 0),
                           shares INTEGER NOT NULL CHECK (shares > 0));
CREATE TABLE periods (
    period_no TEXT PRIMARY KEY, nav INTEGER NOT NULL CHECK (nav > 0),
    seq INTEGER NOT NULL UNIQUE REFERENCES events(seq),
    total_fee_num INTEGER NOT NULL, total_fee_den INTEGER NOT NULL,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE period_levels (
    id INTEGER PRIMARY KEY AUTOINCREMENT, period_no TEXT NOT NULL REFERENCES periods(period_no),
    seq INTEGER NOT NULL, hwm_before INTEGER NOT NULL, nav INTEGER NOT NULL,
    diff INTEGER NOT NULL CHECK (diff > 0), shares_at_level INTEGER NOT NULL CHECK (shares_at_level > 0),
    fee_per_share_num INTEGER NOT NULL, fee_per_share_den INTEGER NOT NULL,
    fee_num INTEGER NOT NULL, fee_den INTEGER NOT NULL,
    UNIQUE (period_no, hwm_before)
);
CREATE TABLE redemptions (
    redemption_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    seq INTEGER NOT NULL UNIQUE REFERENCES events(seq),
    shares INTEGER NOT NULL CHECK (shares > 0), exit_nav INTEGER NOT NULL CHECK (exit_nav > 0),
    sub_nav INTEGER NOT NULL, remaining_after INTEGER NOT NULL, current_hwm INTEGER NOT NULL,
    cum_fee_num INTEGER NOT NULL, cum_fee_den INTEGER NOT NULL,
    gross_pnl_num INTEGER NOT NULL, gross_pnl_den INTEGER NOT NULL,
    net_pnl_num INTEGER NOT NULL, net_pnl_den INTEGER NOT NULL,
    periods_scanned INTEGER NOT NULL, receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
"""


def migration_checks() -> None:
    print("\n[6] 旧 SQLite 账本在线迁移与续用（含在旧账上做转让）")
    import app.config as cfg
    import app.db as dbmod
    import app.ledger as led

    original_db = cfg.DB_PATH
    old_dir = Path(tempfile.mkdtemp(prefix="fee-ledger-migrate-"))
    old_db = old_dir / "old-ledger.db"
    raw = sqlite3.connect(str(old_db))
    try:
        raw.executescript(_OLD_SCHEMA)
        # 旧动线：OLD-B1 100@100 → OLD-P1 nav110 费 200 → 赎回 40@115 费 80，
        # 余 60、水位 110 聚合 60。
        raw.execute("INSERT INTO events(seq,kind,ref,payload_json) VALUES (1,'subscribe','OLD-B1','{}')")
        raw.execute("INSERT INTO batches(batch_id,sub_nav,initial_shares,remaining_shares,hwm,sub_seq)"
                    " VALUES ('OLD-B1',100,100,60,110,1)")
        raw.execute("INSERT INTO water_levels(hwm,shares) VALUES (110,60)")
        raw.execute("INSERT INTO events(seq,kind,ref,payload_json) VALUES (2,'settle','OLD-P1','{}')")
        raw.execute("INSERT INTO periods(period_no,nav,seq,total_fee_num,total_fee_den,receipt_json)"
                    " VALUES ('OLD-P1',110,2,200,1,'{}')")
        raw.execute(
            "INSERT INTO period_levels(period_no,seq,hwm_before,nav,diff,shares_at_level,"
            "fee_per_share_num,fee_per_share_den,fee_num,fee_den) "
            "VALUES ('OLD-P1',2,100,110,10,100,2,1,200,1)")
        raw.execute("INSERT INTO events(seq,kind,ref,payload_json) VALUES (3,'redeem','OLD-B1','{}')")
        raw.execute(
            "INSERT INTO redemptions(redemption_id,batch_id,seq,shares,exit_nav,sub_nav,"
            "remaining_after,current_hwm,cum_fee_num,cum_fee_den,gross_pnl_num,gross_pnl_den,"
            "net_pnl_num,net_pnl_den,periods_scanned,receipt_json) "
            "VALUES ('R-000003','OLD-B1',3,40,115,100,60,110,80,1,600,1,520,1,1,'{}')")
        raw.commit()
    finally:
        raw.close()

    try:
        cfg.DB_PATH = str(old_db)
        dbmod.init_db()  # 建 transfers 表 + 迁移 events CHECK / batches 新列
        conn = dbmod.connect()
        try:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(batches)")}
            check({"cost_nav", "hwm_start", "source", "transfer_id",
                   "parent_batch_id"} <= cols, "旧账 batches 已补齐转让相关列")
            ev_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()[0]
            check("transfer" in ev_sql, "旧账 events.kind CHECK 已扩展允许 transfer（表重建）")
            brow = conn.execute(
                "SELECT cost_nav,hwm_start,source FROM batches WHERE batch_id='OLD-B1'"
            ).fetchone()
            check(tuple(brow) == (100, 100, "subscription"),
                  "旧批次新列回填：cost_nav=100、hwm_start=100、source=subscription",
                  f"got {tuple(brow)}")

            s0 = led.summary(conn)
            fl0 = s0["fee_ledger"]
            check(fl0["reconciled"] is True and F(fl0["reconciliation_diff"]) == 0,
                  "迁移后旧账原动线三桶（赎回+在持）勾稽为 0", f"{fl0}")
            check(F(fl0["settlement_fees_charged_total"]) == Fraction(200)
                  and F(fl0["fees_attributed_to_redeemed"]) == Fraction(80)
                  and F(fl0["fees_accrued_on_remaining"]) == Fraction(120),
                  "旧账迁移后费桶数值不变：200 = 已赎回 80 + 在持 60×2 = 120")

            # 在旧账上直接做一笔转让：20 份 OLD-B1 → OLD-NEW-B @105（水位 110）。
            conn.execute("BEGIN IMMEDIATE")
            try:
                rec, replayed = led.transfer(
                    conn, "OLD-TR1", "OLD-B1", "OLD-NEW-B", 20, 105)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            check(replayed is False, "旧账上首笔转让首次执行")
            check(F(rec["seller_accrued_fee"]) == Fraction(40)
                  and F(rec["seller_net_transfer_pnl"]) == Fraction(60)
                  and rec["buyer_inherited_hwm"] == 110
                  and rec["buyer_cost_nav"] == 105
                  and rec["conservation_ok"] is True,
                  "旧账转让：卖方归费 20×2=40、净损益 20×5-40=60、买方接续 110/成本 105、守恒")

            s1 = led.summary(conn)
            fl1 = s1["fee_ledger"]
            check(fl1["reconciled"] is True and F(fl1["reconciliation_diff"]) == 0,
                  "旧账转让后三桶勾稽仍为 0", f"{fl1}")
            check(F(fl1["settlement_fees_charged_total"]) == Fraction(200)
                  and F(fl1["fees_attributed_to_redeemed"]) == Fraction(80)
                  and F(fl1["fees_attributed_to_transferred"]) == Fraction(40)
                  and F(fl1["fees_accrued_on_remaining"]) == Fraction(80),
                  "旧账转让后：200 = 赎回 80 + 转出 40 + 在持(卖方余40×2) 80",
                  f"{fl1}")
            check(s1["share_conservation"]["equal"] is True
                  and s1["share_conservation"]["fund_total_shares"] == 60,
                  "旧账转让后总份额 60（卖方 40 + 受让 20）= 水位汇总 60")
        finally:
            conn.close()

        # 重新打开 + 重复 init_db：数据持久、seq 续接、迁移幂等。
        dbmod.init_db()
        conn2 = dbmod.connect()
        try:
            check(int(conn2.execute("SELECT MAX(seq) FROM events").fetchone()[0]) == 4,
                  "迁移后事件 seq 从旧账最大值 3 续接到 4")
            tr = conn2.execute(
                "SELECT buyer_batch_id, shares, price_nav FROM transfers WHERE transfer_id='OLD-TR1'"
            ).fetchone()
            check(tuple(tr) == ("OLD-NEW-B", 20, 105), "转让单已持久化到新 transfers 表")
            kinds = [r[0] for r in conn2.execute("SELECT kind FROM events ORDER BY seq")]
            check(kinds == ["subscribe", "settle", "redeem", "transfer"],
                  "旧事件 kind 原样保留且新事件使用 transfer")
        finally:
            conn2.close()
        print("        旧账迁移续用检查全部通过")
    finally:
        cfg.DB_PATH = original_db
        dbmod.init_db()  # 还原自测 HTTP 库路径的表状态（幂等）


def main() -> int:
    structural_checks()
    server = start_server()
    c = Client()
    try:
        headline_scenario(c)
        fraction_and_ordering(c)
        transfer_scenario(c)
        random_differential(c)
        # 确定性回归各自使用干净账本，避免随机流残留水位账户干扰精确总额断言。
        with isolated_ledger("collision"):
            collision_regression(c)
        with isolated_ledger("perf"):
            linearity_check(c)
        migration_checks()
    finally:
        server.should_exit = True
        time.sleep(0.3)

    print("\n" + "=" * 72)
    print(f"检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        print("失败项：")
        for f in FAILURES:
            print("  - " + f)
        print("SELFTEST FAILED")
        return 1
    print("SELFTEST OK：全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
