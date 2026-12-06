#!/usr/bin/env python3
"""协作审听剧情演示（进程内真实 HTTP + SQLite + 存储柜，无第三方依赖）。

剧情：
1. 两位剪辑员从同一底稿各自另存，单边增改自动合稿，同字段冲突选边后合；
2. 审听员只对真正变动的时间段补审（挪位置/叠音如何影响意见有效性）；
3. 全轴覆盖后转正为公开版，同号重放得原回执，撤回意见不改历史回执；
4. 重启后仍可继续编辑、审听、转正，既有直接发布入口继续可用。

运行：python3 demo_collaboration.py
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
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm), b"WAVE",
        b"fmt ", 16, 1, 1, 8000, 16000, 2, 16, b"data", len(pcm),
    )
    return header + pcm


def post(base, path, payload):
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def get(base, path):
    with urllib.request.urlopen(base + path, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def seg(seg_id, rid, s0, s1, ps):
    d = {"recording_id": rid, "source_start": s0, "source_end": s1,
         "program_start": ps}
    if seg_id is not None:
        d["seg_id"] = seg_id
    return d


def main():
    tmp = tempfile.mkdtemp(prefix="sound-collab-demo-")
    threads = []
    cabs = {}
    try:
        for i in range(1, 4):
            cid = "cab-%d" % i
            httpd = cabinet.serve(cid, os.path.join(tmp, cid), "127.0.0.1", 0)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            threads.append(t)
            cabs[cid] = "http://127.0.0.1:%d" % httpd.server_address[1]
        db_path = os.path.join(tmp, "archive.db")
        httpd = server.serve(db_path, "127.0.0.1", 0)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        threads.append(t)
        base = "http://127.0.0.1:%d" % port

        for cid, url in cabs.items():
            post(base, "/cabinets", {"cabinet_id": cid, "base_url": url})
        for rid, value in (("A", 100), ("B", 200)):
            req = urllib.request.Request(
                base + "/recordings", data=make_wav([value] * 16), method="POST",
                headers={"X-Recording-Id": rid})
            urllib.request.urlopen(req, timeout=15).read()
            post(base, "/rights/holders",
                 {"recording_id": rid, "holder": "持-" + rid})
            post(base, "/rights/licenses",
                 {"recording_id": rid, "holder": "持-" + rid,
                  "start": 0, "end": 16})

        print("== ① 共同底稿 v1：A 的 [0,8) 放在节目 0 处 ==")
        _, v1 = post(base, "/scripts",
                     {"based_on": None,
                      "segments": [seg(None, "A", 0, 8, 0)]})
        id_a = v1["segments"][0]["seg_id"]
        print("   v1 =", v1["version_id"], "片段编号", id_a)

        print("== ② 剪辑员甲另存 v2：A 挪到节目起点 2；乙另存 v3：加入 B 叠在 [0,4) ==")
        _, v2 = post(base, "/scripts",
                     {"based_on": v1["version_id"],
                      "segments": [seg(id_a, "A", 0, 8, 2)]})
        _, v3 = post(base, "/scripts",
                     {"based_on": v1["version_id"],
                      "segments": [seg(id_a, "A", 0, 8, 0),
                                   seg(None, "B", 0, 4, 0)]})
        print("   v2 =", v2["version_id"], " v3 =", v3["version_id"])

        print("== ③ 合稿（无冲突，单边改动自动纳入，保留两版来历）==")
        code, m = post(base, "/scripts/merge",
                       {"left_version": v2["version_id"],
                        "right_version": v3["version_id"],
                        "merge_base": v1["version_id"], "choices": {}})
        print("   ", code, "合稿版", m["version_id"], "来历", m["parents"],
              "片段", [(s["seg_id"], s["recording_id"], s["program_start"])
                      for s in m["segments"]])

        print("== ④ 冲突演示：两版把 A 的节目起点改成不同值 ==")
        _, c1 = post(base, "/scripts",
                     {"based_on": v1["version_id"],
                      "segments": [seg(id_a, "A", 0, 8, 5)]})
        _, c2 = post(base, "/scripts",
                     {"based_on": v1["version_id"],
                      "segments": [seg(id_a, "A", 0, 8, 9)]})
        code, conflict = post(base, "/scripts/merge",
                              {"left_version": c1["version_id"],
                               "right_version": c2["version_id"],
                               "merge_base": v1["version_id"], "choices": {}})
        print("   未选边 ->", code, conflict["conflicts"])
        code, resolved = post(base, "/scripts/merge",
                              {"left_version": c1["version_id"],
                               "right_version": c2["version_id"],
                               "merge_base": v1["version_id"],
                               "choices": {str(id_a): "left"}})
        print("   选 left ->", code, "节目起点",
              resolved["segments"][0]["program_start"])

        print("== ⑤ 审听：v1 全轴签署后，看意见在各版的有效区间与待审空档 ==")
        _, review = post(base, "/reviews",
                         {"version_id": v1["version_id"], "start": 0, "end": 8})
        rid = review["review_id"]
        for vid in (v1["version_id"], v2["version_id"], v3["version_id"],
                    m["version_id"]):
            st = get(base, "/scripts/%d/review-status" % vid)
            print("   版", vid, "有效意见", st["valid_reviews"],
                  "待审空档", st["gaps"])

        print("== ⑥ 只补审真正变动的时间段，使合稿版从开头到结尾（含静音）全覆盖 ==")
        st = get(base, "/scripts/%d/review-status" % m["version_id"])
        for s, e in st["gaps"]:
            post(base, "/reviews",
                 {"version_id": m["version_id"], "start": s, "end": e})
        st = get(base, "/scripts/%d/review-status" % m["version_id"])
        print("   合稿版 fully_covered =", st["fully_covered"],
              "有效意见数 =", len(st["valid_reviews"]))

        print("== ⑦ 转正为公开版（办理单 PROMO-DEMO-1）==")
        code, receipt = post(base, "/promotions",
                             {"request_id": "PROMO-DEMO-1",
                              "draft_version": m["version_id"]})
        print("   ", code, "公开版号", receipt["public_version"],
              "审听依据意见",
              [r["review_id"] for r in receipt["review_basis"]["valid_reviews"]])
        code, again = post(base, "/promotions",
                           {"request_id": "PROMO-DEMO-1",
                            "draft_version": m["version_id"]})
        print("   同号重送 ->", code, "原公开版号", again["public_version"])
        code, switched = post(base, "/promotions",
                              {"request_id": "PROMO-DEMO-1",
                               "draft_version": v1["version_id"]})
        print("   同号换稿 ->", code, switched["error"])

        print("== ⑧ 撤回一条审听意见：历史转正回执不变 ==")
        post(base, "/reviews/revoke", {"review_id": rid})
        promo = get(base, "/promotions?request_id=PROMO-DEMO-1")["promotions"][0]
        print("   回执保留的依据意见数 =",
              len(promo["review_basis"]["valid_reviews"]))

        print("== ⑨ 重启后端：稿件、意见、转正回执都在，可继续办理 ==")
        httpd.shutdown()
        httpd.server_close()
        httpd = server.serve(db_path, "127.0.0.1", port)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        scripts = get(base, "/scripts")
        print("   重启后稿件版本数 =", len(scripts["versions"]))
        promo = get(base, "/promotions?request_id=PROMO-DEMO-1")["promotions"][0]
        print("   重启后转正回执公开版号 =", promo["public_version"])
        code, direct = post(base, "/program/publish", {"segments": [
            {"recording_id": "B", "source_start": 0, "source_end": 2,
             "program_start": 0}]})
        print("   既有直接发布入口仍可用 ->", code, "新版", direct["version"])
        httpd.shutdown()
        httpd.server_close()
        print("演示完成。")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
