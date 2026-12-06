#!/usr/bin/env bash
# 协作审听接口 curl 走查（需先 ./scripts/start_all.sh，并已有带许可的馆藏录音）。
# 用法： ./scripts/curl_collaboration.sh
set -euo pipefail
BACKEND_PORT="${BACKEND_PORT:-8080}"
BASE="http://127.0.0.1:$BACKEND_PORT"
RID="REC-COLLAB-001"
RID2="REC-COLLAB-002"

echo "== 准备两份馆藏 WAV（8kHz/单声道/16-bit PCM，各 8 样本）+ 权利人和全覆盖许可 =="
BACKEND_PORT="$BACKEND_PORT" RID="$RID" RID2="$RID2" python3 - <<'PY'
import json
import os
import struct
import sys
import urllib.request

def wav(n):
    pcm = struct.pack("<%dh" % n, *[100] * n)
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE",
        b"fmt ", 16, 1, 1, 8000, 16000, 2, 16, b"data", len(pcm)) + pcm

base = "http://127.0.0.1:%s" % os.environ["BACKEND_PORT"]
for rid in (os.environ["RID"], os.environ["RID2"]):
    req = urllib.request.Request(base + "/recordings", data=wav(8), method="POST",
        headers={"X-Recording-Id": rid})
    urllib.request.urlopen(req).read()
    def pj(path, payload):
        r = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
            method="POST", headers={"Content-Type": "application/json"})
        urllib.request.urlopen(r).read()
    pj("/rights/holders", {"recording_id": rid, "holder": "持-" + rid})
    pj("/rights/licenses", {"recording_id": rid, "holder": "持-" + rid,
                            "start": 0, "end": 8})
print("馆藏与许可就绪")
PY

echo "== 1) 首版稿件 v1（based_on 传 null）=="
curl -sS -X POST "$BASE/scripts" -H 'Content-Type: application/json' -d "{
  \"based_on\": null,
  \"segments\": [{\"recording_id\": \"$RID\", \"source_start\": 0, \"source_end\": 8, \"program_start\": 0}]
}"; echo

echo "== 2) 两位剪辑员各自从 v1 另存：v2 加片段，v3 改原片段节目起点 =="
curl -sS -X POST "$BASE/scripts" -H 'Content-Type: application/json' -d "{
  \"based_on\": 1,
  \"segments\": [
    {\"seg_id\": 1, \"recording_id\": \"$RID\", \"source_start\": 0, \"source_end\": 8, \"program_start\": 0},
    {\"recording_id\": \"$RID2\", \"source_start\": 0, \"source_end\": 4, \"program_start\": 8}
  ]}"; echo
curl -sS -X POST "$BASE/scripts" -H 'Content-Type: application/json' -d "{
  \"based_on\": 1,
  \"segments\": [
    {\"seg_id\": 1, \"recording_id\": \"$RID\", \"source_start\": 0, \"source_end\": 8, \"program_start\": 2}
  ]}"; echo

echo "== 3) 合稿（底稿 v1，两版 v2/v3；单边改动应自动纳入）=="
curl -sS -X POST "$BASE/scripts/merge" -H 'Content-Type: application/json' -d '{
  "left_version": 2, "right_version": 3, "merge_base": 1, "choices": {}
}'; echo

echo "== 4) 冲突演示：两版把同一字段改成不同值，先返回 409 冲突清单 =="
curl -sS -X POST "$BASE/scripts" -H 'Content-Type: application/json' -d '{
  "based_on": 1,
  "segments": [{"seg_id": 1, "recording_id": "'"$RID"'", "source_start": 0, "source_end": 8, "program_start": 5}]}'; echo
curl -sS -X POST "$BASE/scripts" -H 'Content-Type: application/json' -d '{
  "based_on": 1,
  "segments": [{"seg_id": 1, "recording_id": "'"$RID"'", "source_start": 0, "source_end": 8, "program_start": 9}]}'; echo
curl -sS -X POST "$BASE/scripts/merge" -H 'Content-Type: application/json' -d '{
  "left_version": 5, "right_version": 6, "merge_base": 1, "choices": {}
}'; echo
echo "== 选边 left 后再合（冲突消解，产生合稿版）=="
curl -sS -X POST "$BASE/scripts/merge" -H 'Content-Type: application/json' -d '{
  "left_version": 5, "right_version": 6, "merge_base": 1, "choices": {"1": "left"}
}'; echo

echo "== 5) 审听员对 v1 签署 [0,8)，并查各版审听状态（有效意见/待审空档）=="
curl -sS -X POST "$BASE/reviews" -H 'Content-Type: application/json' \
  -d '{"version_id": 1, "start": 0, "end": 8}'; echo
curl -sS "$BASE/scripts/1/review-status"; echo
curl -sS "$BASE/scripts/3/review-status"; echo

echo "== 6) 按编号撤回审听意见（可重复撤回，返回 already_revoked）=="
curl -sS -X POST "$BASE/reviews/revoke" -H 'Content-Type: application/json' \
  -d '{"review_id": 1}'; echo
curl -sS -X POST "$BASE/reviews/revoke" -H 'Content-Type: application/json' \
  -d '{"review_id": 1}'; echo

echo "== 7) 全轴覆盖后转正（办理单号 PROMO-CURL-1），再同号重放得原结果 =="
curl -sS -X POST "$BASE/reviews" -H 'Content-Type: application/json' \
  -d '{"version_id": 1, "start": 0, "end": 8}'; echo
curl -sS -X POST "$BASE/promotions" -H 'Content-Type: application/json' \
  -d '{"request_id": "PROMO-CURL-1", "draft_version": 1}'; echo
curl -sS -X POST "$BASE/promotions" -H 'Content-Type: application/json' \
  -d '{"request_id": "PROMO-CURL-1", "draft_version": 1}'; echo
echo "== 转正回执查询（原稿 / 公开版号 / 审听依据）=="
curl -sS "$BASE/promotions?request_id=PROMO-CURL-1"; echo
echo "== 公开节目已切换 =="
curl -sS -o /dev/null -w 'GET /program -> %{http_code}\n' "$BASE/program"
