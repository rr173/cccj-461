#!/usr/bin/env python3
"""展陈服务剧情演示：叠放混音、撤权前后、旧 ETag 续传。

真实 HTTP：进程内启动 3 个柜 + 1 个管理后端，全部走 HTTP 接口。
运行：python3 demo_exhibition.py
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
    tmp = tempfile.mkdtemp(prefix="exhibition-demo-")
    httpds = []
    try:
        cab_urls = {}
        for i in (1, 2, 3):
            cid = "cab-%d" % i
            httpd = cabinet.serve(cid, os.path.join(tmp, cid), "127.0.0.1", 0)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            httpds.append(httpd)
            cab_urls[cid] = "http://127.0.0.1:%d" % httpd.server_address[1]
        backend = server.serve(os.path.join(tmp, "archive.db"), "127.0.0.1", 0)
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        httpds.append(backend)
        base = "http://127.0.0.1:%d" % backend.server_address[1]
        for cid, url in cab_urls.items():
            post(base + "/cabinets", {"cabinet_id": cid, "base_url": url})

        show("登记馆藏录音（8 kHz 单声道有符号 16 位 PCM WAV）")
        voice = make_wav([1200, 1300, 1400, 1500, 1600, 1700, 1800, 1900])
        music = make_wav([100, 200, 300, 400, 500, 600, 700, 800])
        for rid, data in (("VOICE", voice), ("MUSIC", music)):
            req = urllib.request.Request(
                base + "/recordings", data=data, method="POST",
                headers={"X-Recording-Id": rid})
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(rid, json.loads(resp.read().decode())["status"])

        show("登记权利人并录入有编号的许可")
        post(base + "/rights/holders", {"recording_id": "VOICE", "holder": "受访者甲"})
        post(base + "/rights/holders", {"recording_id": "VOICE", "holder": "受访者乙"})
        post(base + "/rights/holders", {"recording_id": "MUSIC", "holder": "作曲人丙"})
        _, la = post(base + "/rights/licenses",
                     {"recording_id": "VOICE", "holder": "受访者甲",
                      "start": 0, "end": 8})
        _, lb = post(base + "/rights/licenses",
                     {"recording_id": "VOICE", "holder": "受访者乙",
                      "start": 0, "end": 8})
        _, lc = post(base + "/rights/licenses",
                     {"recording_id": "MUSIC", "holder": "作曲人丙",
                      "start": 0, "end": 8})
        print("许可编号: 甲=%s 乙=%s 丙=%s"
              % (la["license_id"], lb["license_id"], lc["license_id"]))

        show("发布节目：解说叠在背景音上（节目样本 2..7 重叠）")
        code, pub = post(base + "/program/publish", {"segments": [
            {"recording_id": "VOICE", "source_start": 0, "source_end": 8,
             "program_start": 0},
            {"recording_id": "MUSIC", "source_start": 0, "source_end": 8,
             "program_start": 2},
        ]})
        print("发布:", pub["status"], "版次:", pub["version"],
              "节目样本数:", pub["program_samples"])
        _, h, body = get(base + "/program")
        print("当前节目样本:", samples_of(body), " ETag:", h["ETag"])

        show("受访者乙撤回许可：解说的贡献被去掉，长度与位置不变")
        print(post(base + "/rights/licenses/revoke",
                   {"license_id": lb["license_id"]}))
        _, h2, body2 = get(base + "/program")
        print("撤权后样本:  ", samples_of(body2), " ETag:", h2["ETag"])
        _, _, bodyv = get(base + "/program/versions/1")
        print("历史版 v1 同样生效:", samples_of(bodyv))

        show("旧 ETag 续传：If-Range 不匹配 -> 返回当前视图完整响应")
        st, _, r = get(base + "/program",
                       headers={"Range": "bytes=44-51", "If-Range": h["ETag"]})
        print("旧 ETag + Range -> HTTP %s, 返回 %d 字节（200=完整响应，"
              "避免前后两段来自不同授权状态）" % (st, len(r)))
        st, h4, r = get(base + "/program",
                        headers={"Range": "bytes=44-51", "If-Range": h2["ETag"]})
        print("新 ETag + Range -> HTTP %s, 返回 %d 字节（206=%s）"
              % (st, len(r), h4.get("Content-Range")))

        show("发布后新增的许可只用于再发布")
        post(base + "/rights/licenses",
             {"recording_id": "VOICE", "holder": "受访者乙", "start": 0, "end": 8})
        _, _, body5 = get(base + "/program/versions/1")
        print("乙补了许可，v1 仍静音:", samples_of(body5))
        _, pub2 = post(base + "/program/publish", {"segments": [
            {"recording_id": "VOICE", "source_start": 0, "source_end": 8,
             "program_start": 0},
            {"recording_id": "MUSIC", "source_start": 0, "source_end": 8,
             "program_start": 2},
        ]})
        _, _, body6 = get(base + "/program")
        print("再发布 v%s 后节目恢复:" % pub2["version"], samples_of(body6))

        show("馆员溯源查询（按状态变化位置分段，重叠来源分别列出）")
        _, _, raw = get(base + "/program/versions/1/sources?start=0&end=10")
        print(json.dumps(json.loads(raw.decode()), ensure_ascii=False, indent=2))
    finally:
        for h in httpds:
            h.shutdown()
            h.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
