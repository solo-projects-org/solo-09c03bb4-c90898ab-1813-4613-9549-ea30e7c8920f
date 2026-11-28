#!/usr/bin/env bash
# 旧库升级演示：
#   1) 生成旧版库（紧凑时刻格式 + 旧代码漏判放进来的亚秒重叠单）；
#   2) 用 Docker Compose 启动新版服务，启动时自动迁移旧库（保留原单）；
#   3) 用 API 请求验证：冲突双方单号列出、冲突单暂缓计入累计里程、
#      其他装车照常计入、旧读数按原时刻匹配/更正、读数列表按实际时间排序。
#
# 用法: bash scripts/demo-legacy.sh
# 清理: docker compose -p wheelset-legacy -f docker-compose.yml -f docker-compose.legacy.yml down
set -euo pipefail
cd "$(dirname "$0")/.."

BASE="${BASE:-http://localhost:8001}"
LEGACY_DIR="data-legacy"
COMPOSE=(docker compose -p wheelset-legacy -f docker-compose.yml -f docker-compose.legacy.yml)
PY="$(command -v python3 || true)"

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
req() {
  local method="$1" path="$2" body="${3:-}"
  printf '\n--> %s %s\n' "$method" "$path"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "$BASE$path" -H 'Content-Type: application/json' -d "$body"
  else
    curl -sS -X "$method" "$BASE$path"
  fi | { [ -n "$PY" ] && "$PY" -m json.tool 2>/dev/null || cat; }
  echo
}

say "1. 生成旧版库（紧凑时刻格式；含旧代码漏判的亚秒重叠单）"
rm -rf "$LEGACY_DIR"
python3 scripts/make_legacy_db.py "$LEGACY_DIR/wheelset.db"

say "2. 启动新版服务（启动日志可见迁移行数；原单保留）"
"${COMPOSE[@]}" up --build -d
for i in $(seq 1 60); do
  curl -sf "$BASE/health" >/dev/null 2>&1 && break
  sleep 1
done
req GET /health
"${COMPOSE[@]}" logs wheelset-api 2>&1 | grep -E "wheelset-db|Uvicorn" || true

say "3. 查 WS-LEG-1：冲突双方单号列出，冲突单暂缓计入，正常单 MO-0004 的 200 照常计入"
# 预期：conflicts = [MO-0001 x MO-0002（同轮对）, MO-0003 x MO-0009（同机车轮位）]，
# MO-0001/0002/0003 暂缓计入，confirmed_km_total = 200（仅 MO-0004）。
req GET /wheelsets/WS-LEG-1/history

say "4. 查涉事另一方 WS-LEG-2：同一冲突对从另一侧也可见"
req GET /wheelsets/WS-LEG-2/history

say "5. 读数列表按实际时间排序（同秒的整秒在前、小数在后）"
req GET /locomotives/DF4-9001/readings

say "6. 旧读数按原时刻更正：2026-02-01T08:00:00Z 的读数 5000 -> 5001（原地更正，不新增）"
req PUT /readings '{"locomotive":"DF4-9001","read_at":"2026-02-01T08:00:00Z","km":5001}'
req GET /locomotives/DF4-9001/readings

say "7. 更正即时反映：MO-0001 走行公里 800 -> 799（仍因冲突暂缓计入）"
req GET /wheelsets/WS-LEG-1/history

say "8. 换单演示：新批次按实际 UTC 时刻校验，重叠即整批回滚，原台账继续供数"
# 真亚秒重叠（MO-4001 卸车晚于 MO-4002 装车 0.7s）-> 409
req PUT /orders/batch '{
  "orders": [
    {"order_no":"MO-4001","locomotive":"DF4-9001","wheel_pos":"L1","wheelset_id":"WS-LEG-1",
     "loaded_at":"2026-02-01T08:00:00Z","unloaded_at":"2026-02-03T10:00:00.700000Z"},
    {"order_no":"MO-4002","locomotive":"DF4-9001","wheel_pos":"L1","wheelset_id":"WS-LEG-1",
     "loaded_at":"2026-02-03T10:00:00Z","unloaded_at":"2026-02-05T10:00:00Z"}
  ]
}'
req GET /health

say "9. 人工修正后整批换单成功：按新台账出数，冲突清零"
# MO-0002 装车改到 MO-0001 卸车时刻、MO-0009 装车改到 MO-0003 卸车时刻（首尾相接放行）
req PUT /orders/batch '{
  "orders": [
    {"order_no":"MO-0001","locomotive":"DF4-9001","wheel_pos":"L1","wheelset_id":"WS-LEG-1",
     "loaded_at":"2026-02-01T08:00:00Z","unloaded_at":"2026-02-03T10:00:00.700000Z"},
    {"order_no":"MO-0002","locomotive":"DF4-9001","wheel_pos":"L1","wheelset_id":"WS-LEG-1",
     "loaded_at":"2026-02-03T10:00:00.700000Z","unloaded_at":"2026-02-05T10:00:00Z"},
    {"order_no":"MO-0003","locomotive":"DF4-9001","wheel_pos":"L1","wheelset_id":"WS-LEG-1",
     "loaded_at":"2026-02-06T08:00:00Z","unloaded_at":"2026-02-08T08:00:00.300000Z"},
    {"order_no":"MO-0009","locomotive":"DF4-9001","wheel_pos":"L1","wheelset_id":"WS-LEG-2",
     "loaded_at":"2026-02-08T08:00:00.300000Z","unloaded_at":"2026-02-10T08:00:00Z"},
    {"order_no":"MO-0004","locomotive":"DF4-9001","wheel_pos":"L2","wheelset_id":"WS-LEG-1",
     "loaded_at":"2026-02-10T08:00:00Z","unloaded_at":"2026-02-12T08:00:00Z"}
  ]
}'
# 预期：conflicts 清空，WS-LEG-1 合计 799 + 600 + 100.1 + 200 = 1699.1
req GET /wheelsets/WS-LEG-1/history

say "完成。清理: ${COMPOSE[*]} down；旧库文件在 ./data-legacy/"
