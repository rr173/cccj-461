#!/usr/bin/env bash
# 停止 start_all.sh 启动的全部本机服务（后端 + 柜）。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="$ROOT/run"

if [ ! -d "$RUN_DIR/logs" ]; then
  echo "没有发现运行目录 $RUN_DIR/logs"
  exit 0
fi
for pidfile in "$RUN_DIR"/logs/*.pid; do
  [ -e "$pidfile" ] || continue
  name="$(basename "$pidfile" .pid)"
  pid="$(cat "$pidfile")"
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid" && echo "已停止 $name (pid $pid)"
  else
    echo "$name (pid $pid) 已不在运行"
  fi
  rm -f "$pidfile"
done
