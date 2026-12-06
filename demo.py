#!/usr/bin/env python3
"""可复跑的端到端演示：在临时目录里真实启动 1 个后端 + 5 个柜，
走完登记 -> 补存 -> 停柜/损坏/丢回复 -> 退架许可 -> 执行 -> 恢复 的完整流程。

运行：python3 demo.py
仅依赖标准库；所有进程内服务、SQLite 与分片字节都放在临时目录，结束即清。
"""

import json
import os
import shutil
import tempfile
import threading
import time
import urllib.request

from archive import cabinet, client, server, shards


def banner(title):
    print("\n" + "=" * 68)
    print("  " + title)
    print("=" * 68)


def main():
    work = tempfile.mkdtemp(prefix="sound-archive-demo-")
    print("临时工作目录:", work)
    httpds = []
    try:
        # ---- 启动 5 个独立柜（各自目录、各自持久化字节）----
        banner("1. 启动 5 个独立本地柜")
        cabinet_urls = {}
        for i in range(1, 6):
            cid = "cab-%d" % i
            data_dir = os.path.join(work, cid)
            httpd = cabinet.serve(cid, data_dir, "127.0.0.1", 0)
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            httpds.append(httpd)
            cabinet_urls[cid] = "http://127.0.0.1:%d" % port
            print("  柜 %s -> %s ，数据目录 %s" % (cid, cabinet_urls[cid], data_dir))

        # ---- 启动后端 ----
        db_path = os.path.join(work, "archive.db")
        backend = server.serve(db_path, "127.0.0.1", 0)
        backend_port = backend.server_address[1]
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        httpds.append(backend)
        base = "http://127.0.0.1:%d" % backend_port
        print("  管理后端 -> %s ，SQLite %s" % (base, db_path))

        for cid, url in cabinet_urls.items():
            client.http_post_json(base + "/cabinets",
                                  {"cabinet_id": cid, "base_url": url})

        # ---- 登记录音（奇数长度，验证补零语义）----
        banner("2. 登记录音（101 字节，奇数长度，后半补一个 0 字节）")
        audio = bytes((i * 13 + 5) % 256 for i in range(101))
        rid = "REC-DEMO-001"
        req = urllib.request.Request(
            base + "/recordings", data=audio, method="POST",
            headers={"X-Recording-Id": rid},
        )
        reg = json.loads(urllib.request.urlopen(req).read())
        print("  登记结果:", json.dumps(reg, ensure_ascii=False))
        pieces = shards.split(audio)
        print("  分片长度 first/second/check =",
              [len(pieces[t]) for t in shards.SHARD_TYPES])

        # ---- 下载核对 ----
        banner("3. 下载恢复，逐字节核对")
        got = client.http_get(base + "/recordings/%s/download" % rid)
        print("  恢复长度 %d，与原件一致: %s，整体校验: %s"
              % (len(got), got == audio, shards.sha256_hex(got) == reg["checksum"]))

        # ---- 故障注入：一柜读不出来 + 一个副本损坏 ----
        banner("4. 故障注入：让 cab 上的分片读不出来，并损坏另一个副本")
        placement = reg["placement"]
        down_cab = placement["second"]
        client.http_post_json(cabinet_urls[down_cab] + "/admin/fail-read", {})
        print("  柜 %s 已置为不可读（模拟一柜读不出来）" % down_cab)
        # 先补一份 first 到 cab-4，再把它损坏
        client.http_post_json(base + "/supplements", {
            "request_id": "demo-sup-first", "recording_id": rid,
            "shard_type": "first", "target_cabinet": "cab-4",
        })
        client.http_post_json(cabinet_urls["cab-4"] + "/admin/corrupt",
                              {"recording": rid, "shard_type": "first"})
        print("  cab-4 上的 first 副本已被损坏")
        got = client.http_get(base + "/recordings/%s/download" % rid)
        print("  跳过不可读/损坏分片后仍恢复成功:", got == audio)

        # ---- 回复丢失演示 ----
        banner("5. 模拟“操作已执行但回复丢失”，再用同号重发收敛")
        code, resp = client.http_post_json(base + "/supplements", {
            "request_id": "demo-sup-lost", "recording_id": rid,
            "shard_type": "check", "target_cabinet": "cab-4",
            "simulate_lost_reply": True,
        })
        print("  第一次（回复丢失）:", resp["status"])
        code, resp = client.http_post_json(base + "/supplements", {
            "request_id": "demo-sup-lost", "recording_id": rid,
            "shard_type": "check", "target_cabinet": "cab-4",
        })
        print("  同号重发 -> ", resp["status"], "| 说明:", resp.get("note", resp.get("source")))

        # 恢复不可读柜，便于后续退架核验
        client.http_post_json(cabinet_urls[down_cab] + "/admin/ok-read", {})

        # ---- 冗余达标前尝试退架（应被拒，可查受阻档案）----
        banner("6. 冗余不足时申请退架（预期被拒，并给出受阻原因）")
        target = placement["first"]
        code, resp = client.http_post_json(base + "/retirements", {
            "request_id": "demo-ret-blocked", "cabinet_id": target,
        })
        print("  HTTP", code, "| 状态:", resp["status"])
        for b in resp.get("blocked_recordings", []):
            print("   受阻档案", b["recording_id"], "原因:", "；".join(b["reasons"]))

        # ---- 补出足够冗余：两种片各有两个独立柜承载 ----
        banner("7. 向两个独立镜像柜补存，使退架后再坏任一柜仍有两种分片")
        for mirror in ("cab-4", "cab-5"):
            for st in shards.SHARD_TYPES:
                c, r = client.http_post_json(base + "/supplements", {
                    "request_id": "demo-mirror-%s-%s" % (mirror, st),
                    "recording_id": rid, "shard_type": st,
                    "target_cabinet": mirror,
                })
                assert c == 200, (c, r)
        print("  已在 cab-4、cab-5 各补齐三种分片")

        # ---- 再次申请退架（应发许可）----
        banner("8. 冗余达标，发出整柜退架许可")
        code, resp = client.http_post_json(base + "/retirements", {
            "request_id": "demo-ret-ok", "cabinet_id": target,
        })
        print("  HTTP", code, "| 状态:", resp["status"], "| 许可号:", resp["permit_id"])
        permit_id = resp["permit_id"]

        # 许可永久占用：同柜再申请必拒
        code, resp2 = client.http_post_json(base + "/retirements", {
            "request_id": "demo-ret-dup", "cabinet_id": target,
        })
        print("  同柜重复申请 -> HTTP", code, "|", resp2.get("reason", resp2.get("status")))

        # ---- 执行退架（柜核验许可后才删）----
        banner("9. 执行退架：只有持自己有效许可的柜才能清除分片")
        code, exec_resp = client.http_post_json(
            base + "/retirements/execute", {"permit_id": permit_id})
        print("  执行状态:", exec_resp["status"],
              "| 删除项数:", sum(1 for r in exec_resp["results"] if r["ok"]))

        # 迟到补存不能让退架柜重新入账
        code, late = client.http_post_json(base + "/supplements", {
            "request_id": "demo-late", "recording_id": rid,
            "shard_type": "first", "target_cabinet": target,
        })
        print("  向已退架柜补存 -> HTTP", code, "|", late["error"])

        # ---- 放置与许可查询 ----
        banner("10. 查询放置、许可与办理记录（重启后仍可查）")
        pl = json.loads(client.http_get(
            base + "/recordings/%s/placement" % rid).decode())
        print("  当前账面副本（柜/片/实时校验）:")
        for c in pl["copies"]:
            print("   ", c["cabinet_id"], c["shard_type"],
                  "live_verified =", c["live_verified"])
        permits = json.loads(client.http_get(base + "/permits").decode())
        for p in permits["permits"]:
            print("  许可", p["permit_id"], "柜", p["cabinet_id"], "状态", p["status"])

        # ---- 最终恢复 ----
        banner("11. 退架并损坏/停柜后，最终恢复原始字节")
        got = client.http_get(base + "/recordings/%s/download" % rid)
        print("  最终恢复长度 %d，与原始录音逐字节一致: %s" % (len(got), got == audio))
        print("\n演示完成。所有状态保存在:", work)
        print("（进程退出后临时目录将被清理；实际使用请用固定 --dir/--db 持久保存）")
    finally:
        for h in httpds:
            h.shutdown()
            h.server_close()
        time.sleep(0.2)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
