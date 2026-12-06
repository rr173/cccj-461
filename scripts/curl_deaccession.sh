#!/usr/bin/env bash
# 用 curl 走一遍永久除藏的核心调用（需先 ./scripts/start_all.sh）。
# 用法： ./scripts/curl_deaccession.sh
set -euo pipefail
BACKEND_PORT="${BACKEND_PORT:-8080}"
BASE="http://127.0.0.1:$BACKEND_PORT"
RID="REC-DAC-001"

echo "== 登记录音并准备许可/节目 =="
python3 - <<'PY' > /tmp/dac_recording.wav
import struct, sys
samples = [1200, 1300, 1400, 1500, 1600, 1700, 1800, 1900]
pcm = struct.pack("<%dh" % len(samples), *samples)
sys.stdout.buffer.write(struct.pack(
    "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE",
    b"fmt ", 16, 1, 1, 8000, 16000, 2, 16, b"data", len(pcm)) + pcm)
PY
curl -sS -X POST "$BASE/recordings" -H "X-Recording-Id: $RID" \
  --data-binary @/tmp/dac_recording.wav; echo
curl -sS -X POST "$BASE/rights/holders" \
  -d "{\"recording_id\":\"$RID\",\"holder\":\"受访者甲\"}"; echo
curl -sS -X POST "$BASE/rights/licenses" \
  -d "{\"recording_id\":\"$RID\",\"holder\":\"受访者甲\",\"start\":0,\"end\":8}"; echo
curl -sS -X POST "$BASE/program/publish" -d "{\"segments\":[
  {\"recording_id\":\"$RID\",\"source_start\":0,\"source_end\":8,\"program_start\":0}]}"; echo
# 另一份已登记录音，用于演示「同号改档」
curl -sS -X POST "$BASE/recordings" -H "X-Recording-Id: REC-DAC-002" \
  --data-binary @/tmp/dac_recording.wav -o /dev/null -w "另一录音登记 -> HTTP %{http_code}\n"

echo "== 受理永久除藏（办理单 DAC-0001）=="
curl -sS -X POST "$BASE/deaccessions" -H 'Content-Type: application/json' \
  -d "{\"request_id\":\"DAC-0001\",\"recording_id\":\"$RID\"}"; echo

echo "== 受理后：下载 / 补存 / 新节目采用均被拒绝 =="
curl -sS -o /dev/null -w "下载 -> HTTP %{http_code}\n" "$BASE/recordings/$RID/download"
curl -sS -X POST "$BASE/supplements" -H 'Content-Type: application/json' \
  -d "{\"request_id\":\"sup-dac-1\",\"recording_id\":\"$RID\",\"shard_type\":\"first\",\"target_cabinet\":\"cab-4\"}"; echo
curl -sS -X POST "$BASE/program/publish" -d "{\"segments\":[
  {\"recording_id\":\"$RID\",\"source_start\":0,\"source_end\":8,\"program_start\":0}]}"; echo

echo "== 办理单查询（状态 / 待确认柜与素材 / 结案时间）=="
curl -sS "$BASE/deaccessions/DAC-0001"; echo

echo "== 同号同档重送：继续同一办理单（幂等）=="
curl -sS -X POST "$BASE/deaccessions" -H 'Content-Type: application/json' \
  -d "{\"request_id\":\"DAC-0001\",\"recording_id\":\"$RID\"}"; echo

echo "== 同号改档 / 同档重复立单：均 409 =="
curl -sS -X POST "$BASE/deaccessions" -H 'Content-Type: application/json' \
  -d '{"request_id":"DAC-0001","recording_id":"REC-DAC-002"}'; echo
curl -sS -X POST "$BASE/deaccessions" -H 'Content-Type: application/json' \
  -d "{\"request_id\":\"DAC-0002\",\"recording_id\":\"$RID\"}"; echo

echo "== 已发布版本仍可访问，该档案贡献已去掉；溯源可区分除藏 =="
curl -sS "$BASE/program/versions/1" -o /tmp/dac_v1.wav -w "历史版 v1 -> HTTP %{http_code}\n"
curl -sS "$BASE/program/versions/1/sources?start=0&end=8"; echo

echo "== 各柜上该档案实际剩余分片（应全部为空）=="
for i in 1 2 3 4; do
  PORT=$((9100 + i))
  echo -n "cab-$i: "
  curl -sS "http://127.0.0.1:$PORT/shards?recording=$RID"; echo
done
