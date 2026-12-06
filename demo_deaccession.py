#!/usr/bin/env python3
"""永久除藏剧情演示：办理单受理 -> 柜失联待确认 -> 柜恢复上线后结案。

真实 HTTP：进程内启动 4 个柜 + 1 个管理后端，全部走 HTTP 接口。
演示要点：

* 受理后该档案立即停止下载/入藏/补存/新节目采用；
* 已发布节目（当前版与历史版）从受理时刻起去掉该档案的贡献，
  同一节目里的其他录音仍在原位置可播，ETag 失效；
* 旧存储柜暂时连不上时办理单停留在「已受理、仍待确认」，绝不误报完成；
* 柜恢复上线后同号同档重送，继续同一办理单直至实际结案；
* 来源查询保留档案编号与坐标，并能区分除藏与普通许可撤回。

运行：python3 demo_deaccession.py
"""

import json
import os
import shutil
import struct
import tempfile
import threading
import urllib.error
import urllib.request

from archive import cabinet, server


def make_wav(samples):
    pcm = struct.pack("<%dh" % len(samples), *samples)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm), b"WAVE",
        b"fmt ", 16, 1, 1, 8000, 16000, 2, 16,
        b"data", len(pcm),
    ) + pcm


def samples_of(wav_bytes):
    return list(struct.unpack("<%dh" % ((len(wav_bytes) - 44) // 2), wav_bytes[44:]))


def post(url, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


def show(title):
    print("\n=== %s ===" % title)


def main():
    tmp = tempfile.mkdtemp(prefix="deaccession-demo-")
    httpds = []
    try:
        cab_urls, cab_dirs, cab_ports = {}, {}, {}
        for i in (1, 2, 3, 4):
            cid = "cab-%d" % i
            data_dir = os.path.join(tmp, cid)
            httpd = cabinet.serve(cid, data_dir, "127.0.0.1", 0)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            httpds.append(httpd)
            cab_urls[cid] = "http://127.0.0.1:%d" % httpd.server_address[1]
            cab_dirs[cid], cab_ports[cid] = data_dir, httpd.server_address[1]
        backend = server.serve(os.path.join(tmp, "archive.db"), "127.0.0.1", 0)
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        httpds.append(backend)
        base = "http://127.0.0.1:%d" % backend.server_address[1]
        for cid, url in cab_urls.items():
            post(base + "/cabinets", {"cabinet_id": cid, "base_url": url})

        show("登记馆藏录音并发布节目（受访者 VOICE 叠在配乐 MUSIC 上）")
        voice = make_wav([1200, 1300, 1400, 1500, 1600, 1700, 1800, 1900])
        music = make_wav([100, 200, 300, 400, 500, 600, 700, 800])
        for rid, data in (("VOICE", voice), ("MUSIC", music)):
            req = urllib.request.Request(
                base + "/recordings", data=data, method="POST",
                headers={"X-Recording-Id": rid})
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(rid, json.loads(resp.read().decode())["status"])
        post(base + "/rights/holders", {"recording_id": "VOICE", "holder": "受访者甲"})
        post(base + "/rights/holders", {"recording_id": "MUSIC", "holder": "作曲人乙"})
        post(base + "/rights/licenses",
             {"recording_id": "VOICE", "holder": "受访者甲", "start": 0, "end": 8})
        post(base + "/rights/licenses",
             {"recording_id": "MUSIC", "holder": "作曲人乙", "start": 0, "end": 8})
        _, pub = post(base + "/program/publish", {"segments": [
            {"recording_id": "VOICE", "source_start": 0, "source_end": 8,
             "program_start": 0},
            {"recording_id": "MUSIC", "source_start": 0, "source_end": 8,
             "program_start": 2},
        ]})
        _, h, body = get(base + "/program")
        print("已发布 v%s，当前节目样本: %s  ETag: %s"
              % (pub["version"], samples_of(body), h["ETag"]))

        show("VOICE 按移交约定办理永久除藏；先让一台旧存储柜失联")
        _, _, placement = get(base + "/recordings/VOICE/placement")
        placement = json.loads(placement.decode())
        down_cab = placement["copies"][0]["cabinet_id"]
        for h_ in list(httpds):
            if getattr(h_, "cabinet_state", None) and \
                    h_.cabinet_state.cabinet_id == down_cab:
                h_.shutdown()
                h_.server_close()
                httpds.remove(h_)
        print("柜 %s 已停机（暂时连不上）" % down_cab)
        code, resp = post(base + "/deaccessions",
                          {"request_id": "DAC-0001", "recording_id": "VOICE"})
        print("受理结果: HTTP %s, status=%s" % (code, resp["status"]))
        print("  仍待确认的柜:", resp["pending"]["cabinets"],
              "（绝不因柜失联而误报完成）")

        show("受理即刻生效：下载/补存/新节目采用全部停止")
        st, _, body = get(base + "/recordings/VOICE/download")
        print("  原件下载 -> HTTP %s: %s" % (st, json.loads(body.decode())["error"]))
        _, r = post(base + "/supplements", {
            "request_id": "sup-late", "recording_id": "VOICE",
            "shard_type": "first", "target_cabinet": "cab-4"})
        print("  补存 -> HTTP 409:", r["error"])
        _, r = post(base + "/program/publish", {"segments": [
            {"recording_id": "VOICE", "source_start": 0, "source_end": 8,
             "program_start": 0}]})
        print("  新节目采用 -> HTTP 409:", r["error"])

        show("已发布节目：VOICE 的贡献被去掉，MUSIC 仍在原位置可播")
        _, h2, body2 = get(base + "/program")
        print("  当前版样本: %s  ETag: %s（原 ETag 已失效）"
              % (samples_of(body2), h2["ETag"]))
        _, _, bodyv = get(base + "/program/versions/1")
        print("  历史版 v1:  %s（长度与时间轴不变）" % samples_of(bodyv))
        _, _, raw = get(base + "/program/versions/1/sources?start=0&end=4")
        src = json.loads(raw.decode())
        for span in src["spans"][:2]:
            for s in span["sources"]:
                print("  溯源 [%d,%d) %s: playable=%s deaccessioned=%s"
                      % (span["start"], span["end"], s["recording_id"],
                         s["playable"], s["deaccessioned"]))

        show("柜恢复上线：同号同档重送，继续同一办理单直至结案")
        httpd = cabinet.serve(down_cab, cab_dirs[down_cab], "127.0.0.1",
                              cab_ports[down_cab])
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        httpds.append(httpd)
        print("柜 %s 已恢复" % down_cab)
        code, resp = post(base + "/deaccessions",
                          {"request_id": "DAC-0001", "recording_id": "VOICE"})
        print("结案结果: HTTP %s, status=%s, completed_at=%s"
              % (code, resp["status"], resp["completed_at"]))
        for cid in sorted(cab_urls):
            _, _, raw = get(cab_urls[cid] + "/shards?recording=VOICE")
            left = json.loads(raw.decode())["shards"]
            print("  柜 %s 上 VOICE 实际剩余分片: %s" % (cid, left or "无"))
        _, _, q = get(base + "/deaccessions/DAC-0001")
        q = json.loads(q.decode())
        print("  办理单查询: status=%s, pending=%s"
              % (q["status"], q["pending"]))
        _, _, body3 = get(base + "/program")
        print("  结案后节目仍可播（MUSIC 保留）:", samples_of(body3))
    finally:
        for h in httpds:
            h.shutdown()
            h.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
