"""端到端可复跑测试：柜与后端全部以真实 HTTP 服务在临时端口运行。

直接运行：  python3 run_tests.py
或：        python3 -m unittest -v tests.test_archive
"""

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid

from archive import cabinet, client, server, shards


def http(method, url, data=None, headers=None, want_error=False):
    req = urllib.request.Request(url=url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            return resp.status, json.loads(body.decode("utf-8")) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read()
        payload = json.loads(body.decode("utf-8")) if body else {}
        if want_error:
            return exc.code, payload
        raise AssertionError("意外的 HTTP %s: %s" % (exc.code, payload))


def post_json(url, payload):
    # 业务级 409（退架被拒、幂等冲突等）作为正常响应返回，由用例断言。
    return http("POST", url, json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json"}, want_error=True)


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sound-archive-")
        self.threads = []
        self.cabinets = {}          # id -> (base_url, data_dir, httpd)
        for i in range(1, 6):
            cid = "cab-%d" % i
            port = 0
            httpd = cabinet.serve(
                cid, os.path.join(self.tmp, cid), "127.0.0.1", port
            )
            actual_port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            self.threads.append(t)
            self.cabinets[cid] = (
                "http://127.0.0.1:%d" % actual_port,
                os.path.join(self.tmp, cid),
                httpd,
            )
        self.db_path = os.path.join(self.tmp, "archive.db")
        self.httpd = server.serve(self.db_path, "127.0.0.1", 0)
        self.backend_port = self.httpd.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.backend_port
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)
        for cid, (url, _, _) in self.cabinets.items():
            code, resp = post_json(self.base + "/cabinets",
                                   {"cabinet_id": cid, "base_url": url})
            self.assertEqual(code, 200)
        # 奇数长度：101 字节，前半 51、后半补零后 51。
        self.audio = bytes((i * 7 + 3) % 256 for i in range(101))
        self.rid = "rec-%s" % uuid.uuid4().hex[:8]
        code, resp = http(
            "POST", self.base + "/recordings", self.audio,
            {"X-Recording-Id": self.rid},
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "registered")
        self.placement = resp["placement"]
        # 三种分片初次分别存入三个不同的柜。
        self.assertEqual(len(set(self.placement.values())), 3)
        self.assertTrue(set(self.placement) == set(shards.SHARD_TYPES))

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for _, (_, _, httpd) in self.cabinets.items():
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 基础：切分数学 ----------
    def test_01_shard_math_odd_length(self):
        pieces = shards.split(self.audio)
        self.assertEqual(len(pieces[shards.FIRST]), 51)
        self.assertEqual(len(pieces[shards.SECOND]), 51)
        self.assertEqual(len(pieces[shards.CHECK]), 51)
        for combo in (
            {shards.FIRST, shards.SECOND},
            {shards.FIRST, shards.CHECK},
            {shards.SECOND, shards.CHECK},
        ):
            got = shards.reconstruct({k: pieces[k] for k in combo}, 101)
            self.assertEqual(got, self.audio)
        even = b"abcdef"
        pieces2 = shards.split(even)
        self.assertEqual(shards.reconstruct(pieces2, 6), even)

    def test_02_download_original_bytes(self):
        body = client.http_get(self.base + "/recordings/%s/download" % self.rid)
        self.assertEqual(body, self.audio)

    # ---------- 停柜 + 损坏仍可恢复 ----------
    def test_03_cabinet_down_and_corrupt_copy_recovery(self):
        # 让一个有分片的柜进入“读不出来”状态（故障注入）。
        victim = next(iter(self.placement.values()))
        self._cabinet_read_fail(victim)
        # 再损坏另一个柜上的副本（先补一份到第四柜再损坏）。
        rid = self.rid
        supplement_target = "cab-4"
        req = "sup-%s" % uuid.uuid4().hex[:8]
        code, resp = post_json(self.base + "/supplements", {
            "request_id": req, "recording_id": rid,
            "shard_type": "first", "target_cabinet": supplement_target,
        })
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "completed")
        code, resp = client.http_post_json(
            url_of(self, supplement_target) + "/admin/corrupt",
            {"recording": rid, "shard_type": "first"},
        )
        self.assertEqual(code, 200)
        # 损坏副本不影响：下载应跳过问题分片并核对通过。
        body = client.http_get(self.base + "/recordings/%s/download" % rid)
        self.assertEqual(body, self.audio)
        # placement 能看出哪份没通过实时校验。
        code, pl = http("GET", self.base + "/recordings/%s/placement" % rid)
        bad = [c for c in pl["copies"] if not c["live_verified"]]
        self.assertTrue(any(c["cabinet_id"] == supplement_target for c in bad))

    # ---------- 补存：无原始件，从现存分片重建 ----------
    def test_04_supplement_rebuild_without_original(self):
        rid = self.rid
        # 先删掉两个柜上的 first 账面与实体，只保留 second+check，再要求补 first。
        first_cab = self.placement["first"]
        second_cab = self.placement["second"]
        check_cab = self.placement["check"]
        # 把 first 唯一实体损坏，模拟 first 实件不可用。
        client.http_post_json(
            self.cabinets[first_cab][0] + "/admin/corrupt",
            {"recording": rid, "shard_type": "first"},
        )
        req = "sup-rebuild-%s" % uuid.uuid4().hex[:8]
        code, resp = post_json(self.base + "/supplements", {
            "request_id": req, "recording_id": rid,
            "shard_type": "first", "target_cabinet": "cab-4",
        })
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "completed")
        self.assertIn("rebuilt", resp["source"])
        # 新副本实存且校验通过 -> placement 可见且 live_verified。
        code, pl = http("GET", self.base + "/recordings/%s/placement" % rid)
        match = [c for c in pl["copies"]
                 if c["cabinet_id"] == "cab-4" and c["shard_type"] == "first"]
        self.assertEqual(len(match), 1)
        self.assertTrue(match[0]["live_verified"])
        # 同号同内容重发 -> 返回原办理结果。
        code2, resp2 = post_json(self.base + "/supplements", {
            "request_id": req, "recording_id": rid,
            "shard_type": "first", "target_cabinet": "cab-4",
        })
        self.assertEqual(code2, 200)
        self.assertEqual(resp2["request_id"], req)
        # 同号改内容 -> 拒绝。
        code3, resp3 = post_json(self.base + "/supplements", {
            "request_id": req, "recording_id": rid,
            "shard_type": "second", "target_cabinet": "cab-4",
        }, )
        self.assertEqual(code3, 409)
        self.assertIn("不同内容", resp3["error"])
        # 引用到的柜变量保留，便于读代码时对照
        self.assertTrue({first_cab, second_cab, check_cab} <= set(self.cabinets))

    # ---------- 回复丢失：执行成功但响应丢失，同号重发收敛 ----------
    def test_05_lost_reply_then_retry_converges(self):
        rid = self.rid
        req = "sup-lost-%s" % uuid.uuid4().hex[:8]
        code, resp = post_json(self.base + "/supplements", {
            "request_id": req, "recording_id": rid,
            "shard_type": "check", "target_cabinet": "cab-4",
            "simulate_lost_reply": True,
        })
        self.assertEqual(resp["status"], "in_progress")
        # 柜上其实已经写入。
        raw = client.http_get(
            url_of(self, "cab-4") + "/shard",
            {"recording": rid, "type": "check"},
        )
        self.assertEqual(
            shards.sha256_hex(raw),
            shards.sha256_hex(shards.split(self.audio)["check"]),
        )
        # 同号重发：探测到实存且校验通过，幂等收敛为 completed。
        code, resp = post_json(self.base + "/supplements", {
            "request_id": req, "recording_id": rid,
            "shard_type": "check", "target_cabinet": "cab-4",
        })
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "completed")
        # 请求可按编号查询。
        code, resp = http("GET", self.base + "/supplements?request_id=" + req)
        self.assertEqual(resp["requests"][0]["status"], "completed")

    def _cabinet_read_fail(self, cabinet_id):
        """让某柜对读取返回故障（模拟一柜读不出来），进程与磁盘仍在。"""
        st, _ = client.http_post_json(
            self.cabinets[cabinet_id][0] + "/admin/fail-read", {}
        )
        self.assertEqual(st, 200)

    def _cabinet_stop(self, cabinet_id):
        """真正停掉柜进程（独立启停演示）。"""
        self.cabinets[cabinet_id][2].shutdown()
        self.cabinets[cabinet_id][2].server_close()

    def _mirror_all_to(self, mirror_cab, prefix):
        """把三种分片各补一份到镜像柜，返回各补存请求号。"""
        reqs = []
        for stype in shards.SHARD_TYPES:
            rid_req = "%s-%s" % (prefix, stype)
            code, resp = post_json(self.base + "/supplements", {
                "request_id": rid_req,
                "recording_id": self.rid, "shard_type": stype,
                "target_cabinet": mirror_cab,
            })
            self.assertEqual(code, 200, resp)
            reqs.append(rid_req)
        return reqs

    # ---------- 退架：达标才发许可，许可永久占用 ----------
    def test_06_retirement_permit_and_execute(self):
        rid = self.rid
        # 严格规则：镜像柜本身也可能再坏。把三种分片各补到两个独立镜像柜，
        # 退任一原始柜后，再任抽掉一个剩余柜都仍有至少两种经校验分片。
        self._mirror_all_to("cab-4", "sup-mirror-a")
        self._mirror_all_to("cab-5", "sup-mirror-b")
        target = self.placement["first"]  # 退掉初次存放 first 的柜
        req = "ret-ok-%s" % uuid.uuid4().hex[:8]
        code, resp = post_json(self.base + "/retirements",
                               {"request_id": req, "cabinet_id": target})
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "permit_issued")
        permit_id = resp["permit_id"]
        # 许可一经发出即占用：同柜再申请必拒。
        code, resp2 = post_json(self.base + "/retirements",
                                {"request_id": "ret-dup-%s" % uuid.uuid4().hex[:6],
                                 "cabinet_id": target})
        self.assertEqual(code, 409)
        # 执行退架：只有持自己有效许可的柜能删。
        code, exec_resp = post_json(self.base + "/retirements/execute",
                                    {"permit_id": permit_id})
        self.assertEqual(exec_resp["status"], "executed")
        # 柜上对应分片已清除。
        listing = client.http_get_json(
            self.cabinets[target][0] + "/shards", {"recording": rid}
        )
        self.assertEqual(listing["shards"], [])
        # 已执行许可仍可查询。
        code, permits = http("GET", self.base + "/permits")
        self.assertTrue(any(p["permit_id"] == permit_id and p["status"] == "executed"
                            for p in permits["permits"]))
        # 退架后恢复仍成功。
        body = client.http_get(self.base + "/recordings/%s/download" % rid)
        self.assertEqual(body, self.audio)

    # ---------- 冗余不足：退架被拒，可查受阻档案 ----------
    def test_07_retirement_blocked_and_queryable(self):
        rid = self.rid  # 初始每种分片只有一个副本、各占一柜
        target = self.placement["first"]
        req = "ret-block-%s" % uuid.uuid4().hex[:8]
        code, resp = post_json(self.base + "/retirements",
                               {"request_id": req, "cabinet_id": target})
        self.assertEqual(code, 409)
        self.assertEqual(resp["status"], "rejected")
        self.assertTrue(any(b["recording_id"] == rid
                            for b in resp["blocked_recordings"]))
        # 受阻申请可查询。
        code, listed = http("GET", self.base + "/retirements?request_id=" + req)
        self.assertEqual(listed["requests"][0]["status"], "rejected")
        blocked = listed["requests"][0]["response"]["blocked_recordings"]
        self.assertTrue(blocked)
        # 未发许可 -> 柜上字节仍在。
        raw = client.http_get(
            self.cabinets[target][0] + "/shard",
            {"recording": rid, "type": "first"},
        )
        self.assertEqual(raw, shards.split(self.audio)["first"])

    # ---------- 并发退架不得共用同一份冗余 ----------
    def test_08_concurrent_retirements_do_not_share_redundancy(self):
        rid = self.rid
        # 只给 cab-4 补两种分片（first/second），check 仍唯一在原柜。
        for stype in ("first", "second"):
            post_json(self.base + "/supplements", {
                "request_id": "sup-conc-%s" % stype,
                "recording_id": rid, "shard_type": stype,
                "target_cabinet": "cab-4",
            })
        barrier = threading.Barrier(2)
        results = {}

        def ask(tag, cab):
            barrier.wait()
            code, resp = post_json(self.base + "/retirements", {
                "request_id": "ret-conc-%s" % tag, "cabinet_id": cab,
            })
            results[tag] = (code, resp)

        t1 = threading.Thread(target=ask, args=("a", self.placement["first"]))
        t2 = threading.Thread(target=ask, args=("b", self.placement["second"]))
        t1.start(); t2.start(); t1.join(); t2.join()
        # check 始终只有唯一持有者，两个申请都必须被拒，且都指向同一受阻录音。
        for tag, (code, resp) in results.items():
            self.assertEqual(code, 409, "申请 %s 不应通过: %s" % (tag, resp))
            self.assertTrue(any(b["recording_id"] == rid
                                for b in resp["blocked_recordings"]))

    # ---------- 无法核实的柜不能算作可用依据 ----------
    def test_09_unreachable_cabinet_not_counted(self):
        rid = self.rid
        # 把某柜置为不可读后，它账上的副本不能作为退架依据。
        victim = self.placement["second"]
        self._cabinet_read_fail(victim)
        req = "ret-down-%s" % uuid.uuid4().hex[:8]
        code, resp = post_json(self.base + "/retirements",
                               {"request_id": req, "cabinet_id": self.placement["first"]})
        self.assertEqual(code, 409)
        blocked = resp["blocked_recordings"][0]
        self.assertIn("不足两种", " ".join(blocked["reasons"]))

    # ---------- 同柜多片不算互相独立的柜 ----------
    def test_10_same_cabinet_multiple_shards_not_independent(self):
        rid = self.rid
        # 构造：first 原柜保留；把 second、check 两种片都补到同一个健康柜 cab-4，
        # 然后让 second、check 的原柜变成不可读（不能作为退架依据）。
        for stype in ("second", "check"):
            code, resp = post_json(self.base + "/supplements", {
                "request_id": "sup-samecab-%s" % stype,
                "recording_id": rid, "shard_type": stype,
                "target_cabinet": "cab-4",
            })
            self.assertEqual(code, 200, resp)
        self._cabinet_read_fail(self.placement["second"])
        self._cabinet_read_fail(self.placement["check"])
        # 此时经校验分片：first 在原柜，second/check 同在 cab-4（共两个柜）。
        # 申请退 first 原柜：虽然剩余仍有两种片，但全在 cab-4 一个柜上，
        # 再失去 cab-4 将归零；同柜多片不算互相独立 -> 必须拒绝。
        code, resp = post_json(self.base + "/retirements", {
            "request_id": "ret-samecab-%s" % uuid.uuid4().hex[:6],
            "cabinet_id": self.placement["first"],
        })
        self.assertEqual(code, 409)
        reasons = " ".join(resp["blocked_recordings"][0]["reasons"])
        self.assertIn("唯一经校验持有者", reasons)

    # ---------- 后端重启后状态延续 ----------
    def test_11_backend_restart_preserves_state(self):
        rid = self.rid
        self._mirror_all_to("cab-4", "sup-restart-a")
        self._mirror_all_to("cab-5", "sup-restart-b")
        permit_resp = post_json(self.base + "/retirements", {
            "request_id": "ret-restart-1",
            "cabinet_id": self.placement["first"],
        })[1]
        permit_id = permit_resp["permit_id"]
        # 重启后端（新进程对象、同一个 SQLite 文件）。
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = server.serve(self.db_path, "127.0.0.1", self.backend_port)
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)
        # 许可仍有效，且仍占用冗余：同柜再申请被拒。
        code, resp = post_json(self.base + "/retirements", {
            "request_id": "ret-restart-2",
            "cabinet_id": self.placement["first"],
        })
        self.assertEqual(code, 409)
        # 重启后继续执行退架。
        code, exec_resp = post_json(self.base + "/retirements/execute",
                                    {"permit_id": permit_id})
        self.assertEqual(exec_resp["status"], "executed")
        # 补存请求记录仍可查。
        code, listed = http("GET", self.base + "/supplements?request_id=sup-restart-a-first")
        self.assertEqual(listed["requests"][0]["status"], "completed")
        # 恢复仍成功。
        body = client.http_get(self.base + "/recordings/%s/download" % rid)
        self.assertEqual(body, self.audio)

    # ---------- 恢复失败要明确报错 ----------
    def test_12_unrecoverable_fails_explicitly(self):
        rid = self.rid
        # 让两个柜读不出来，只保留一种分片 -> 无法恢复。
        self._cabinet_read_fail(self.placement["second"])
        self._cabinet_read_fail(self.placement["check"])
        with self.assertRaises(client.HttpError) as ctx:
            client.http_get(self.base + "/recordings/%s/download" % rid)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("无法恢复", ctx.exception.body.decode("utf-8"))

    # ---------- 迟到的补存结果不能让已退架柜重新入账 ----------
    def test_13_late_supplement_to_retired_cabinet_never_counts(self):
        rid = self.rid
        self._mirror_all_to("cab-4", "sup-latepre-a")
        self._mirror_all_to("cab-5", "sup-latepre-b")
        target = self.placement["first"]
        permit_id = post_json(self.base + "/retirements", {
            "request_id": "ret-late-1", "cabinet_id": target,
        })[1]["permit_id"]
        post_json(self.base + "/retirements/execute", {"permit_id": permit_id})
        # 退架执行后，再往该柜补存（迟到结果/人工误操作）必须被拒绝，
        # 已退架柜永远不能重新进入可用账。
        code, resp = post_json(self.base + "/supplements", {
            "request_id": "sup-late-after",
            "recording_id": rid, "shard_type": "first",
            "target_cabinet": target,
        })
        self.assertEqual(code, 409)
        self.assertIn("永久退架", resp["error"])
        # 补存在写入前即被后端拒绝：柜上不会出现新的分片；
        # 而退架执行已清掉该柜上本许可覆盖的全部旧分片。
        listing = client.http_get_json(
            self.cabinets[target][0] + "/shards", {"recording": rid}
        )
        self.assertEqual(
            listing["shards"], [],
            "退架柜上不应残留或新写入任何该录音分片，实际: %s" % listing["shards"],
        )
        # 账面也没有该柜的副本。
        code, pl = http("GET", self.base + "/recordings/%s/placement" % rid)
        self.assertFalse(any(c["cabinet_id"] == target for c in pl["copies"]))
        # 该柜持有已执行许可，重启/失联都不改变这一事实。
        code, permits = http("GET", self.base + "/permits")
        self.assertTrue(
            any(p["cabinet_id"] == target and p["status"] == "executed"
                for p in permits["permits"])
        )
        # 让该柜不可读，其余柜的退架评估与它是否有字节无关。
        self._cabinet_read_fail(target)
        code, _ = post_json(self.base + "/retirements", {
            "request_id": "ret-late-check", "cabinet_id": "cab-5",
        })
        self.assertIn(code, (200, 409))

    # ---------- 柜必须核验许可才能删除 ----------
    def test_14_cabinet_rejects_delete_without_valid_permit(self):
        rid = self.rid
        target_url = self.cabinets[self.placement["first"]][0]
        # 伪造许可号直接打柜 -> 后端核验失败 -> 柜拒绝删除。
        status, body, _ = client.http_post(
            target_url + "/delete",
            {
                "recording": rid, "type": "first",
                "permit": "permit-fake",
                "verify": self.base + "/permits/verify",
            },
        )
        self.assertEqual(status, 403)
        # 字节还在。
        raw = client.http_get(
            target_url + "/shard", {"recording": rid, "type": "first"}
        )
        self.assertEqual(raw, shards.split(self.audio)["first"])

    # ---------- 不可变编号 ----------
    def test_15_immutable_recording_id(self):
        code, resp = http(
            "POST", self.base + "/recordings", b"different-content",
            {"X-Recording-Id": self.rid}, want_error=True,
        )
        self.assertEqual(code, 409)


def url_of(testcase, cabinet_id):
    return testcase.cabinets[cabinet_id][0]


if __name__ == "__main__":
    unittest.main(verbosity=2)
