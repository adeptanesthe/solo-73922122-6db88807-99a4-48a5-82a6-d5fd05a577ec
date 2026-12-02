#!/usr/bin/env bash
# =============================================================================
# 分批申赎高水位结费 —— 命令行演示动线（与 /docs 中手动操作完全一致）
#
# 前提：服务已启动，例如：
#   docker compose up --build        # 或本地：uvicorn app.main:app --port 8000
#
# 用法：
#   bash scripts/demo.sh                      # 对 http://127.0.0.1:8000 演示
#   BASE=http://127.0.0.1:8000 bash scripts/demo.sh
#
# 本脚本使用带时间戳的批次号/期号，可反复运行；每一步都会打印回执。
# =============================================================================
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
TAG="${TAG:-$(date +%Y%m%d%H%M%S)}"
B1="DEMO-${TAG}-B1"
B2="DEMO-${TAG}-B2"
P1="DEMO-${TAG}-P1"
P2="DEMO-${TAG}-P2"
P3="DEMO-${TAG}-P3"

# 美化 JSON（无 jq 依赖；--no-ensure-ascii 保留中文）
pretty() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

# post_json PATH JSON  —— 打印 HTTP 状态与美化后的响应
post_json() {
  local path="$1"; local body="$2"
  echo "----------------------------------------------------------------------"
  echo "POST ${path}"
  echo "请求: ${body}"
  local tmp; tmp="$(mktemp)"
  local code
  code="$(curl -sS -o "${tmp}" -w '%{http_code}' -X POST "${BASE}${path}" \
      -H 'Content-Type: application/json' --data "${body}")"
  echo "HTTP ${code}"
  pretty < "${tmp}"
  rm -f "${tmp}"
}

get_json() {
  echo "----------------------------------------------------------------------"
  echo "GET ${1}"
  curl -sS "${BASE}${1}" | pretty
}

echo "======================================================================"
echo " 分批申赎 · 高水位 20% 业绩费演示  BASE=${BASE}  TAG=${TAG}"
echo " 单位约定：净值为费前每份整数分（100 = 1.00 元/份）；费额为精确分数（分）"
echo "======================================================================"

get_json "/healthz"

# 1) 低位申购：1.00 元/份 申购 100 份，初始高水位 = 100
post_json "/api/subscriptions" "{\"batch_id\":\"${B1}\",\"shares\":100,\"nav\":100}"

# 2) 同水位第二批 50 份（用于展示“同水位多批合并为一个水位账”）
post_json "/api/subscriptions" "{\"batch_id\":\"${B2}\",\"shares\":50,\"nav\":100}"

# 3) 期末结费 P1：净值 1.10 元（110 分）
#    水位 100 聚合份额 150；差额 10；每份费 10×20% = 2 分；
#    本期总费 = 150 × 2 = 300 分。
post_json "/api/settlements" "{\"period\":\"${P1}\",\"nav\":110}"

# 4) 同期同值重报：应返回与第 3 步完全相同的原回执（响应头 X-Idempotent-Replay）
echo "----------------------------------------------------------------------"
echo "POST /api/settlements （同期同值重报，观察响应头）"
curl -sS -D - -o /tmp/replay.json -X POST "${BASE}/api/settlements" \
  -H 'Content-Type: application/json' --data "{\"period\":\"${P1}\",\"nav\":110}" \
  | grep -iE 'HTTP/|x-idempotent-replay' || true
pretty < /tmp/replay.json; rm -f /tmp/replay.json

# 5) 同期改报净值 112：应 409 整笔退回，原账照旧
post_json "/api/settlements" "{\"period\":\"${P1}\",\"nav\":112}"

# 6) 对 B1 部分赎回 40 份，退出净值 1.15 元（115 分）
#    B1 在 P1 被计费：每份累计费 2 分；退出 40 份 → 累计费 80 分；
#    费前损益 = 40×(115-100) = 600 分；扣费损益 = 600-80 = 520 分；剩余 60 份。
post_json "/api/redemptions" "{\"batch_id\":\"${B1}\",\"shares\":40,\"exit_nav\":115}"

# 7) 超余量赎回 99999 份：应 409 整笔退回，余量不变
post_json "/api/redemptions" "{\"batch_id\":\"${B1}\",\"shares\":99999,\"exit_nav\":115}"

# 8) 二期结费 P2：净值 1.20 元（120 分）
#    B1 剩余 60 份在水位 110（P1 已抬升），差额 10 → 费 60×2 = 120；
#    B2 仍有 50 份在水位 110（同一聚合账）→ 费 50×2 = 100；本期总费 220。
post_json "/api/settlements" "{\"period\":\"${P2}\",\"nav\":120}"

# 9) 赎回 B1 剩余 60 份，退出净值 1.25 元（125 分）
#    线性重放两期：每份累计费 2+2=4；累计费 60×4=240；
#    费前损益 60×(125-100)=1500；扣费损益 1260。
post_json "/api/redemptions" "{\"batch_id\":\"${B1}\",\"shares\":60,\"exit_nav\":125}"

# 10) 精确分数演示：新批 3 份 @100，P3 净值 101 → 总费 3×1×20% = 3/5 分
post_json "/api/subscriptions" "{\"batch_id\":\"${B2}-FRAC\",\"shares\":3,\"nav\":100}"
post_json "/api/settlements" "{\"period\":\"${P3}\",\"nav\":101}"
post_json "/api/redemptions" "{\"batch_id\":\"${B2}-FRAC\",\"shares\":3,\"exit_nav\":101}"

# ======================================================================
# 12) 份额转让演示：低于高水位转让 → 归费归卖方 → 继续结费 → 买方赎回
#     （与 DEMO.md「动线 B」、/docs 中 TransferIn 示例一致）
# ======================================================================
TS="${TAG}-TR"
TSELL="${TS}-S"   # 卖方批号，如 DEMO-FINAL-TR-S
TBUY="${TS}-B"    # 买方新批号，如 DEMO-FINAL-TR-B
TID="${TS}-T1"    # 转让单号，如 DEMO-FINAL-TR-T1
TP1="${TS}-P1"
TP2="${TS}-P2"

# 12.1 卖方低位申购 100 份 @100 分，初始高水位 = 100
post_json "/api/subscriptions" "{\"batch_id\":\"${TSELL}\",\"shares\":100,\"nav\":100}"

# 12.2 结费 TP1 nav=110：水位 100 聚合 100 份，差额 10，每份费 2，本期总费 200；
#      卖方批次高水位抬到 110。
post_json "/api/settlements" "{\"period\":\"${TP1}\",\"nav\":110}"

# 12.3 转让 40 份，每份成交价 105 分（1.05 元）——低于当前高水位 110（1.10 元）。
#      回执关键值：
#      - 卖方持有期已计业绩费 = 40 × 2 = 80 分，仍归卖方（seller_accrued_fee）；
#      - 卖方费前转让损益 = 40 × (105−100) = 200 分；
#      - 卖方扣费后转让损益 = 200 − 80 = 120 分；卖方余量 60；
#      - 买方新批成本 buyer_cost_nav=105（按成交价记成本），
#        接续高水位 buyer_inherited_hwm=110；
#      - 总份额/水位汇总份额转让前后均为 100（conservation_ok=true）。
post_json "/api/transfers" "{\"transfer_id\":\"${TID}\",\"seller_batch_id\":\"${TSELL}\",\"buyer_batch_id\":\"${TBUY}\",\"shares\":40,\"price_nav\":105}"

# 12.4 同转让单号、同内容重送：应返回与 12.3 完全相同的原回执，
#      响应头带 X-Idempotent-Replay: true。
echo "----------------------------------------------------------------------"
echo "POST /api/transfers （同号同内容重送，观察响应头）"
curl -sS -D - -o /tmp/tr-replay.json -X POST "${BASE}/api/transfers" \
  -H 'Content-Type: application/json' \
  --data "{\"transfer_id\":\"${TID}\",\"seller_batch_id\":\"${TSELL}\",\"buyer_batch_id\":\"${TBUY}\",\"shares\":40,\"price_nav\":105}" \
  | grep -iE 'HTTP/|x-idempotent-replay' || true
pretty < /tmp/tr-replay.json; rm -f /tmp/tr-replay.json

# 12.5 同单号改报份额 41：应 409 transfer_value_conflict，原回执/账目照旧
post_json "/api/transfers" "{\"transfer_id\":\"${TID}\",\"seller_batch_id\":\"${TSELL}\",\"buyer_batch_id\":\"${TBUY}\",\"shares\":41,\"price_nav\":105}"

# 12.6 超量转让 99999 份（卖方仅剩 60）：应 409 insufficient_remaining_shares 整笔退回
post_json "/api/transfers" "{\"transfer_id\":\"${TS}-OVER\",\"seller_batch_id\":\"${TSELL}\",\"buyer_batch_id\":\"${TS}-OVER-B\",\"shares\":99999,\"price_nav\":105}"

# 12.7 买方新批号复用已占用的 ${TBUY}：应 409 batch_exists 整笔退回
post_json "/api/transfers" "{\"transfer_id\":\"${TS}-DUPB\",\"seller_batch_id\":\"${TSELL}\",\"buyer_batch_id\":\"${TBUY}\",\"shares\":10,\"price_nav\":106}"

# 12.8 转让后继续结费 TP2 nav=120：
#      水位 110 聚合份额 = 卖方剩余 60 + 买方新批 40 = 100（转让不改变水位聚合）；
#      差额 10、每份费 2 → 本期总费 200；两批水位同步抬到 120。
post_json "/api/settlements" "{\"period\":\"${TP2}\",\"nav\":120}"

# 12.9 买方按新批 ${TBUY} 赎回 40 份 @125：
#      重放只覆盖转让之后的 TP2（TP1 不计入买方）→ 累计费 = 40×2 = 80；
#      成本是成交价 105 → 费前损益 = 40×(125−105) = 800；扣费损益 = 720；
#      periods_scanned=1。
post_json "/api/redemptions" "{\"batch_id\":\"${TBUY}\",\"shares\":40,\"exit_nav\":125}"

# 12.10 卖方赎回剩余 60 份 @125：重放 TP1+TP2，每份累计费 2+2=4 → 累计费 240；
#       费前损益 = 60×(125−100) = 1500；扣费损益 = 1260。
post_json "/api/redemptions" "{\"batch_id\":\"${TSELL}\",\"shares\":60,\"exit_nav\":125}"

# 12.11 转让回执列表
get_json "/api/transfers"

# 13) 账目与扣费前后对比（含转让三桶勾稽与份额守恒）
get_json "/api/summary"
get_json "/api/batches"

echo "======================================================================"
echo " 演示完成。可在 ${BASE}/docs 中重复以上操作（示例已预填到 Swagger）。"
echo " 关键勾稽：/api/summary -> fee_ledger.reconciled 应为 true、reconciliation_diff=0"
echo "   恒等式：已计总费 = 已赎回份额费 + 已转出(归卖方)费 + 在持份额费（精确分数）"
echo "   份额守恒：share_conservation.equal=true（基金总份额 = 水位汇总份额）"
echo "======================================================================"
