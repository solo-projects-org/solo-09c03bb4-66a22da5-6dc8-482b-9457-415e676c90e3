#!/usr/bin/env bash
# 用 curl 手工走一遍“导入 -> 试算 -> 签发 -> 轮询 -> 凭包号下载”，
# 并复现“制包期间换表 -> 旧试算重做 -> 新试算签发成功”的竞态。
#
# 用法：
#   bash demo/curl_demo.sh                 # 默认 http://127.0.0.1:8000
#   BASE_URL=http://localhost:8000 bash demo/curl_demo.sh
#
# 依赖：curl、python3（仅用于从 JSON 取 id）。完整断言式演示见 demo/demo.py。
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="$HERE/data"
HAPPY_DATE=2026-11-15
RACE_DATE=2026-11-16

# 先生成样例 CSV（若尚未生成）
python3 "$HERE/sample_data.py" >/dev/null

jqget() { python3 -c 'import json,sys; print(json.load(sys.stdin)["'"$1"'"])'; }

echo "== 健康检查 =="
curl -fsS "$BASE_URL/health"; echo

echo "== 重置演示日（幂等） =="
curl -fsS -X DELETE "$BASE_URL/api/days/$HAPPY_DATE" >/dev/null || true
curl -fsS -X DELETE "$BASE_URL/api/days/$RACE_DATE" >/dev/null || true

echo "== 1) 导入 happy CSV =="
curl -fsS -X PUT "$BASE_URL/api/days/$HAPPY_DATE/dataset" \
  -H 'Content-Type: text/csv; charset=utf-8' \
  --data-binary @"$DATA/day_happy_$HAPPY_DATE.csv"; echo

echo "== 2) 试算 出发站 x 15m =="
TRIAL_HAPPY="$(curl -fsS -X POST "$BASE_URL/api/trials" -H 'Content-Type: application/json' \
  -d "{\"date\":\"$HAPPY_DATE\",\"location_type\":\"station\",\"bucket_minutes\":15}" | jqget trial_id)"
echo "trial_id=$TRIAL_HAPPY"

echo "== 3) 签发 =="
PKG_HAPPY="$(curl -fsS -X POST "$BASE_URL/api/trials/$TRIAL_HAPPY/issue" | jqget package_id)"
echo "package_id=$PKG_HAPPY"

echo "== 4) 轮询直到成功 =="
for i in $(seq 1 50); do
  STATUS="$(curl -fsS "$BASE_URL/api/issues/$PKG_HAPPY" | jqget status)"
  echo "  status=$STATUS"
  [ "$STATUS" = "succeeded" ] && break
  [ "$STATUS" = "failed" ] && { echo "签发意外失败"; exit 1; }
  sleep 0.2
done

echo "== 5) 凭包号下载原件，前 5 行 =="
curl -fsS "$BASE_URL/api/packages/$PKG_HAPPY/download" | head -5

echo "== 6) 竞态：导入 race v1 并试算 =="
curl -fsS -X PUT "$BASE_URL/api/days/$RACE_DATE/dataset" \
  -H 'Content-Type: text/csv; charset=utf-8' \
  --data-binary @"$DATA/day_race_v1_$RACE_DATE.csv" >/dev/null
TRIAL_RACE_OLD="$(curl -fsS -X POST "$BASE_URL/api/trials" -H 'Content-Type: application/json' \
  -d "{\"date\":\"$RACE_DATE\",\"location_type\":\"station\",\"bucket_minutes\":15}" | jqget trial_id)"
PKG_RACE_OLD="$(curl -fsS -X POST "$BASE_URL/api/trials/$TRIAL_RACE_OLD/issue" | jqget package_id)"
echo "old package=$PKG_RACE_OLD，立即换表 v2 ..."

echo "== 7) 制包期间整份替换为 v2 =="
curl -fsS -X PUT "$BASE_URL/api/days/$RACE_DATE/dataset" \
  -H 'Content-Type: text/csv; charset=utf-8' \
  --data-binary @"$DATA/day_race_v2_$RACE_DATE.csv" | python3 -m json.tool

echo "== 8) 轮询旧包（预期 failed / DATASET_CHANGED_DURING_PACKAGING） =="
for i in $(seq 1 50); do
  BODY="$(curl -fsS "$BASE_URL/api/issues/$PKG_RACE_OLD")"
  STATUS="$(printf '%s' "$BODY" | jqget status)"
  echo "  status=$STATUS"
  [ "$STATUS" = "failed" ] && { printf '%s\n' "$BODY" | python3 -m json.tool; break; }
  [ "$STATUS" = "succeeded" ] && { echo "竞态未复现：换表晚于签发提交"; exit 1; }
  sleep 0.2
done

echo "== 9) 旧包下载预期 404 =="
curl -sS -o /dev/null -w 'download old package HTTP %{http_code}\n' \
  "$BASE_URL/api/packages/$PKG_RACE_OLD/download" || true

echo "== 10) 基于 v2 重做试算并签发 =="
TRIAL_RACE_NEW="$(curl -fsS -X POST "$BASE_URL/api/trials" -H 'Content-Type: application/json' \
  -d "{\"date\":\"$RACE_DATE\",\"location_type\":\"station\",\"bucket_minutes\":15}" | jqget trial_id)"
PKG_RACE_NEW="$(curl -fsS -X POST "$BASE_URL/api/trials/$TRIAL_RACE_NEW/issue" | jqget package_id)"
for i in $(seq 1 50); do
  STATUS="$(curl -fsS "$BASE_URL/api/issues/$PKG_RACE_NEW" | jqget status)"
  [ "$STATUS" = "succeeded" ] && break
  [ "$STATUS" = "failed" ] && { echo "新包签发失败"; exit 1; }
  sleep 0.2
done
echo "new package=$PKG_RACE_NEW 内容："
curl -fsS "$BASE_URL/api/packages/$PKG_RACE_NEW/download"

echo "全部 curl 演示步骤完成。"
