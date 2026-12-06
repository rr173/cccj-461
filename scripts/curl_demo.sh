#!/usr/bin/env bash
# 用 curl 走一遍核心调用（需先 ./scripts/start_all.sh）。
# 用法： ./scripts/curl_demo.sh
set -euo pipefail
BACKEND_PORT="${BACKEND_PORT:-8080}"
BASE="http://127.0.0.1:$BACKEND_PORT"
RID="REC-CURL-001"

echo "== 健康检查 =="
curl -sS "$BASE/health"; echo

echo "== 登记录音（11 字节，奇数长度），编号 $RID =="
head -c 11 /dev/urandom > /tmp/recording.bin
curl -sS -X POST "$BASE/recordings" \
  -H "X-Recording-Id: $RID" \
  --data-binary @/tmp/recording.bin; echo

echo "== 查询放置（含实时校验结果）=="
curl -sS "$BASE/recordings/$RID/placement"; echo

echo "== 补存一份 first 到 cab-4（稳定编号 sup-curl-1）=="
curl -sS -X POST "$BASE/supplements" -H 'Content-Type: application/json' \
  -d "{\"request_id\":\"sup-curl-1\",\"recording_id\":\"$RID\",\"shard_type\":\"first\",\"target_cabinet\":\"cab-4\"}"; echo

echo "== 同号同内容重发（幂等，返回原办理结果）=="
curl -sS -X POST "$BASE/supplements" -H 'Content-Type: application/json' \
  -d "{\"request_id\":\"sup-curl-1\",\"recording_id\":\"$RID\",\"shard_type\":\"first\",\"target_cabinet\":\"cab-4\"}"; echo

echo "== 下载恢复并核对 =="
curl -sS "$BASE/recordings/$RID/download" -o /tmp/recovered.bin
cmp /tmp/recording.bin /tmp/recovered.bin && echo "逐字节一致"

echo "== 冗余不足时申请退架 cab-1（预期 409，含受阻档案）=="
curl -sS -X POST "$BASE/retirements" -H 'Content-Type: application/json' \
  -d '{"request_id":"ret-curl-1","cabinet_id":"cab-1"}'; echo

echo "== 查询退架申请办理结果 =="
curl -sS "$BASE/retirements?request_id=ret-curl-1"; echo
