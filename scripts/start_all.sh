#!/usr/bin/env bash
# 启动一整套本机服务：1 个管理后端 + 4 个独立柜（真实进程、各自持久化目录）。
# 用法： ./scripts/start_all.sh
# 停止： ./scripts/stop_all.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="$ROOT/run"
mkdir -p "$RUN_DIR/data" "$RUN_DIR/logs"

BACKEND_PORT="${BACKEND_PORT:-8080}"
BASE_CAB_PORT="${BASE_CAB_PORT:-9101}"

# ---- 4 个柜：独立进程、独立数据目录、独立日志、独立 pid ----
for i in 1 2 3 4; do
  CAB_ID="cab-$i"
  PORT=$((BASE_CAB_PORT + i - 1))
  python3 -m archive.cabinet \
    --id "$CAB_ID" \
    --dir "$RUN_DIR/data/$CAB_ID" \
    --host 127.0.0.1 --port "$PORT" \
    > "$RUN_DIR/logs/$CAB_ID.log" 2>&1 &
  echo $! > "$RUN_DIR/logs/$CAB_ID.pid"
  echo "启动柜 $CAB_ID，端口 $PORT，pid $(cat "$RUN_DIR/logs/$CAB_ID.pid")"
done

# ---- 管理后端 ----
python3 -m archive.server \
  --db "$RUN_DIR/data/archive.db" \
  --host 127.0.0.1 --port "$BACKEND_PORT" \
  > "$RUN_DIR/logs/backend.log" 2>&1 &
echo $! > "$RUN_DIR/logs/backend.pid"
echo "启动管理后端，端口 $BACKEND_PORT，pid $(cat "$RUN_DIR/logs/backend.pid")"

# ---- 等待就绪并登记柜 ----
sleep 1
for i in 1 2 3 4; do
  PORT=$((BASE_CAB_PORT + i - 1))
  curl -sS -X POST "http://127.0.0.1:$BACKEND_PORT/cabinets" \
    -H 'Content-Type: application/json' \
    -d "{\"cabinet_id\":\"cab-$i\",\"base_url\":\"http://127.0.0.1:$PORT\"}" \
    -o /dev/null -w "登记 cab-$i -> HTTP %{http_code}\n"
done
echo "全部就绪。后端地址 http://127.0.0.1:$BACKEND_PORT"
