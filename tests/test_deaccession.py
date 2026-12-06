"""永久除藏端到端测试：真实 HTTP + 真实 SQLite + 真实磁盘。

覆盖：受理后停止下载/入藏/补存/新节目采用；当前版与历史版同步去掉贡献且
其他录音仍可播；来源查询区分除藏与普通撤回；结案核实（柜失联不报完成、
恢复上线后结案、未入账分片清除、持退架许可未清空的柜）；同号同档续办、
同号改档与重复立单拒绝；迟到补存/发布不能写回；重启续办；删除授权核验。

运行：python3 run_tests.py 或 python3 -m unittest -v tests.test_deaccession
"""

import json
import os
import shutil
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from archive import cabinet, client, server


def make_wav(samples, rate=8000, channels=1, bits=16):
    pcm = struct.pack("<%dh" % len(samples), *samples)
    byte_rate = rate * channels * bits // 8
    block_align = channels * bits // 8
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm), b"WAVE",
        b"fmt ", 16, 1, channels, rate, byte_rate, block_align, bits,
        b"data", len(pcm),
    )
    return header + pcm


def wav_samples(wav_bytes):
    assert wav_bytes[:4] == b"RIFF" and wav_bytes[8:12] == b"WAVE"
    data = wav_bytes[44:]
    return list(struct.unpack("<%dh" % (len(data) // 2), data))


def post_json(url, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def get_json(url, want_error=False):
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if want_error:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        raise AssertionError("意外的 HTTP %s" % exc.code)


def get_raw(url, headers=None, want_error=False):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        if want_error:
            return exc.code, dict(exc.headers or {}), exc.read()
        raise AssertionError("意外的 HTTP 错误: %r" % exc)


class DeaccessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sound-deaccession-")
        self.threads = []
        self.cabinets = {}  # id -> (base_url, data_dir, port, httpd)
        for i in range(1, 6):
            cid = "cab-%d" % i
            data_dir = os.path.join(self.tmp, cid)
            httpd = cabinet.serve(cid, data_dir, "127.0.0.1", 0)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            self.threads.append(t)
            self.cabinets[cid] = ["http://127.0.0.1:%d" % port, data_dir, port, httpd]
        self.db_path = os.path.join(self.tmp, "archive.db")
        self.httpd = server.serve(self.db_path, "127.0.0.1", 0)
        self.backend_port = self.httpd.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.backend_port
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)
        for cid, (url, _, _, _) in self.cabinets.items():
            code, _ = post_json(self.base + "/cabinets",
                                {"cabinet_id": cid, "base_url": url})
            self.assertEqual(code, 200)
        # 两份馆藏录音：A 是除藏目标，B 是同一节目里的其他录音。
        self.register("A", make_wav([1000, 1001, 1002, 1003]))
        self.register("B", make_wav([100, 200, 300, 400]))
        for rid, holder in (("A", "甲"), ("B", "乙")):
            code, _ = post_json(self.base + "/rights/holders",
                                {"recording_id": rid, "holder": holder})
            self.assertEqual(code, 200)
            code, _ = post_json(self.base + "/rights/licenses", {
                "recording_id": rid, "holder": holder, "start": 0, "end": 4})
            self.assertEqual(code, 200)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for cid, (_, _, _, httpd) in self.cabinets.items():
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 小助手 ----------
    def register(self, rid, wav_bytes):
        req = urllib.request.Request(
            self.base + "/recordings", data=wav_bytes, method="POST",
            headers={"X-Recording-Id": rid})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def deaccession(self, request_id, rid):
        return post_json(self.base + "/deaccessions",
                         {"request_id": request_id, "recording_id": rid})

    def publish(self, segments):
        return post_json(self.base + "/program/publish", {"segments": segments})

    def program(self, path="/program", headers=None, want_error=False):
        return get_raw(self.base + path, headers=headers, want_error=want_error)

    def cabinet_shards(self, cid, rid):
        """直接问柜：该档案在此柜上实际还有哪些分片。"""
        return client.http_get_json(
            self.cabinets[cid][0] + "/shards", {"recording": rid})["shards"]

    def stop_cabinet(self, cid):
        self.cabinets[cid][3].shutdown()
        self.cabinets[cid][3].server_close()

    def start_cabinet(self, cid):
        """柜恢复上线：同一目录、同一端口，字节仍在。"""
        _, data_dir, port, _ = self.cabinets[cid]
        httpd = cabinet.serve(cid, data_dir, "127.0.0.1", port)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)
        self.cabinets[cid][3] = httpd

    def restart_backend(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = server.serve(self.db_path, "127.0.0.1", self.backend_port)
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)

    def mirror_all(self, rid, cab, prefix):
        for stype in ("first", "second", "check"):
            code, resp = post_json(self.base + "/supplements", {
                "request_id": "%s-%s" % (prefix, stype),
                "recording_id": rid, "shard_type": stype, "target_cabinet": cab})
            self.assertEqual(code, 200, resp)

    def publish_ab(self):
        """A 放节目 0 处，B 叠到 2 处：节目样本 6。"""
        code, resp = self.publish([
            {"recording_id": "A", "source_start": 0, "source_end": 4,
             "program_start": 0},
            {"recording_id": "B", "source_start": 0, "source_end": 4,
             "program_start": 2},
        ])
        self.assertEqual(code, 200, resp)
        return resp["version"]

    # ---------- 受理后：下载/入藏/补存/新节目采用全部停止，其他档案不受影响 ----------
    def test_01_acceptance_blocks_operations_and_others_unaffected(self):
        code, resp = self.deaccession("dac-1", "A")
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "completed")  # 全部柜在线：一单到底
        # 原件下载永久停止
        code, body = get_json(self.base + "/recordings/A/download", want_error=True)
        self.assertEqual(code, 409)
        self.assertIn("永久除藏", body["error"])
        # 新的入藏停止（即使内容一致也不再接受）
        req = urllib.request.Request(
            self.base + "/recordings", data=make_wav([1000, 1001, 1002, 1003]),
            method="POST", headers={"X-Recording-Id": "A"})
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("除藏后重新入藏应被拒绝")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 409)
        # 补存停止
        code, resp = post_json(self.base + "/supplements", {
            "request_id": "sup-after", "recording_id": "A",
            "shard_type": "first", "target_cabinet": "cab-4"})
        self.assertEqual(code, 409)
        self.assertIn("永久除藏", resp["error"])
        # 不能再被新节目采用
        code, resp = self.publish([
            {"recording_id": "A", "source_start": 0, "source_end": 4,
             "program_start": 0}])
        self.assertEqual(code, 409)
        self.assertIn("永久除藏", resp["error"])
        # 元数据与放置查询保留，并带除藏标记
        code, meta = get_json(self.base + "/recordings/A")
        self.assertEqual(code, 200)
        _, pl = get_json(self.base + "/recordings/A/placement")
        self.assertTrue(pl["deaccessioned"])
        self.assertEqual(pl["deaccession_request_id"], "dac-1")
        self.assertEqual(pl["copies"], [])  # 结案后账面副本已清空
        # 未登记的档案不能立除藏单
        code, _ = self.deaccession("dac-ghost", "GHOST")
        self.assertEqual(code, 404)
        # 其他档案不受影响：下载、补存、发布照常
        body = client.http_get(self.base + "/recordings/B/download")
        self.assertEqual(body, make_wav([100, 200, 300, 400]))
        code, resp = post_json(self.base + "/supplements", {
            "request_id": "sup-b", "recording_id": "B",
            "shard_type": "first", "target_cabinet": "cab-4"})
        self.assertEqual(code, 200)
        code, resp = self.publish([
            {"recording_id": "B", "source_start": 0, "source_end": 4,
             "program_start": 0}])
        self.assertEqual(code, 200, resp)
        # 新录音登记照常
        reg = self.register("C", make_wav([1, 2]))
        self.assertEqual(reg["status"], "registered")

    # ---------- 展陈：当前版与历史版同步去掉贡献，时间轴与其他录音不变 ----------
    def test_03_program_drops_contribution_all_versions(self):
        v1 = self.publish_ab()
        _, h0, body0 = self.program()
        self.assertEqual(wav_samples(body0), [1000, 1001, 1102, 1203, 300, 400])
        etag0 = h0["ETag"]
        # 再发布 v2（同样内容），除藏对当前版与历史版同时生效
        v2 = self.publish_ab()
        self.assertNotEqual(v1, v2)
        _, hv0, _ = self.program("/program/versions/%d" % v1)
        code, resp = self.deaccession("dac-prog", "A")
        self.assertEqual(resp["status"], "completed")
        # 当前版（v2）：A 的贡献被去掉，B 的位置与节目长度不变
        _, h2, body2 = self.program()
        self.assertEqual(wav_samples(body2), [0, 0, 100, 200, 300, 400])
        self.assertEqual(len(body2), len(body0))
        self.assertNotEqual(h2["ETag"], etag0)  # 音频变化，原 ETag 失效
        # 历史版 v1 同样立即生效（音频一致，各自 ETag 均因视图代数前进而失效）
        _, hv, bodyv = self.program("/program/versions/%d" % v1)
        self.assertEqual(wav_samples(bodyv), [0, 0, 100, 200, 300, 400])
        self.assertNotEqual(hv["ETag"], hv0["ETag"])
        # 旧 ETag 续传 -> 返回当前视图完整响应（既有规则不变）
        st, _, body = self.program(headers={
            "Range": "bytes=44-51", "If-Range": etag0})
        self.assertEqual(st, 200)
        self.assertEqual(wav_samples(body), [0, 0, 100, 200, 300, 400])
        # 只含 B 的新发布照常（其他录音可继续展陈）
        code, resp = self.publish([
            {"recording_id": "B", "source_start": 0, "source_end": 4,
             "program_start": 0}])
        self.assertEqual(code, 200, resp)
        _, _, body3 = self.program()
        self.assertEqual(wav_samples(body3), [100, 200, 300, 400])

    # ---------- 来源查询：保留档案编号与坐标，区分除藏与普通许可撤回 ----------
    def test_04_sources_distinguish_deaccession_from_revocation(self):
        v1 = self.publish_ab()
        code, _ = self.deaccession("dac-src", "A")
        self.assertEqual(code, 200)
        _, q = get_json(
            self.base + "/program/versions/%d/sources?start=0&end=6" % v1)
        a_src = next(s for s in q["spans"][0]["sources"]
                     if s["recording_id"] == "A")
        # 档案编号与坐标保留，deaccessioned 标记区分于普通撤回
        self.assertTrue(a_src["deaccessioned"])
        self.assertFalse(a_src["playable"])
        self.assertEqual((a_src["source_start"], a_src["source_end"]), (0, 2))
        b_src = next(s for s in q["spans"][2]["sources"]
                     if s["recording_id"] == "B")
        self.assertFalse(b_src["deaccessioned"])
        self.assertTrue(b_src["playable"])
        # 普通许可撤回：playable 变 false，但 deaccessioned 仍为 false
        _, rights = get_json(self.base + "/rights?recording_id=B")
        lic = rights["licenses"][0]["license_id"]
        post_json(self.base + "/rights/licenses/revoke", {"license_id": lic})
        _, q2 = get_json(
            self.base + "/program/versions/%d/sources?start=0&end=6" % v1)
        b_src2 = next(s for s in q2["spans"][2]["sources"]
                      if s["recording_id"] == "B")
        self.assertFalse(b_src2["deaccessioned"])
        self.assertFalse(b_src2["playable"])
        a_src2 = next(s for s in q2["spans"][1]["sources"]
                      if s["recording_id"] == "A")
        self.assertTrue(a_src2["deaccessioned"])

    # ---------- 结案核实：柜失联不报完成，恢复上线后凭原单结案 ----------
    def test_05_finalize_waits_for_unreachable_cabinet_then_completes(self):
        _, pl = get_json(self.base + "/recordings/A/placement")
        victim = pl["copies"][0]["cabinet_id"]
        self.stop_cabinet(victim)  # 旧存储柜暂时连不上
        code, resp = self.deaccession("dac-wait", "A")
        self.assertEqual(code, 200)
        # 不能误报完成：状态仍是已受理，待确认柜明确列出
        self.assertEqual(resp["status"], "accepted")
        self.assertIn(victim, resp["pending"]["cabinets"])
        # 查询可区分：已受理 / 仍待确认的柜 / 实际结案
        _, q = get_json(self.base + "/deaccessions/dac-wait")
        self.assertEqual(q["status"], "accepted")
        self.assertIn(victim, q["pending"]["cabinets"])
        cab_detail = next(c for c in q["cabinets"] if c["cabinet_id"] == victim)
        self.assertFalse(cab_detail["confirmed"])
        self.assertIn("不可达", cab_detail["note"])
        # 其余柜已确认清除
        for c in q["cabinets"]:
            if c["cabinet_id"] != victim:
                self.assertTrue(c["confirmed"], c)
        # 柜恢复上线：同号同档重送，继续同一办理单直至结案
        self.start_cabinet(victim)
        code, resp = self.deaccession("dac-wait", "A")
        self.assertEqual(resp["status"], "completed")
        self.assertEqual(resp["pending"]["cabinets"], [])
        self.assertFalse(resp["pending"]["program_assets"])
        self.assertIsNotNone(resp["completed_at"])
        # 每个柜上实际都已无该档案分片（直接问柜，不只看账）
        for cid in self.cabinets:
            self.assertEqual(self.cabinet_shards(cid, "A"), [], cid)
        _, q = get_json(self.base + "/deaccessions/dac-wait")
        self.assertEqual(q["status"], "completed")

    # ---------- 未入账分片：回复丢失实际写入的副本也在清除范围 ----------
    def test_06_unaccounted_shard_from_lost_reply_removed(self):
        # 回复丢失：柜上实际写入 check，但账上没有 cab-4 的副本。
        code, resp = post_json(self.base + "/supplements", {
            "request_id": "sup-lost", "recording_id": "A",
            "shard_type": "check", "target_cabinet": "cab-4",
            "simulate_lost_reply": True})
        self.assertEqual(resp["status"], "in_progress")
        _, pl = get_json(self.base + "/recordings/A/placement")
        self.assertFalse(any(c["cabinet_id"] == "cab-4" for c in pl["copies"]))
        self.assertEqual(self.cabinet_shards("cab-4", "A"), ["check"])
        # 结案以柜的实际列表为准，未入账分片同样被清除
        code, resp = self.deaccession("dac-lost", "A")
        self.assertEqual(resp["status"], "completed")
        cab4 = next(c for c in resp["cabinets"] if c["cabinet_id"] == "cab-4")
        self.assertEqual(cab4["found"], ["check"])
        self.assertTrue(cab4["confirmed"])
        self.assertEqual(self.cabinet_shards("cab-4", "A"), [])

    # ---------- 已获退架许可但尚未清空的柜也纳入结案核实 ----------
    def test_07_retire_permitted_cabinet_cleared_and_permit_still_executes(self):
        self.mirror_all("A", "cab-4", "mir-a")
        self.mirror_all("A", "cab-5", "mir-b")
        # B 的分片也参与退架冗余核算，一并镜像才能发证
        self.mirror_all("B", "cab-4", "mirb-a")
        self.mirror_all("B", "cab-5", "mirb-b")
        _, pl = get_json(self.base + "/recordings/A/placement")
        target = next(c["cabinet_id"] for c in pl["copies"]
                      if c["shard_type"] == "first"
                      and c["cabinet_id"] not in ("cab-4", "cab-5"))
        code, resp = post_json(self.base + "/retirements",
                               {"request_id": "ret-1", "cabinet_id": target})
        self.assertEqual(resp["status"], "permit_issued")
        permit_id = resp["permit_id"]  # 许可已发，柜尚未清空
        # 除藏结案：持退架许可未清空的柜同样被逐片核实清除
        code, resp = self.deaccession("dac-ret", "A")
        self.assertEqual(resp["status"], "completed")
        self.assertEqual(self.cabinet_shards(target, "A"), [])
        # 退架许可之后执行仍正常（柜删除幂等），退架功能不受除藏影响
        code, exec_resp = post_json(self.base + "/retirements/execute",
                                    {"permit_id": permit_id})
        self.assertEqual(exec_resp["status"], "executed")
        _, permits = get_json(self.base + "/permits")
        self.assertTrue(any(p["permit_id"] == permit_id
                            and p["status"] == "executed"
                            for p in permits["permits"]))

    # ---------- 其他档案的退架功能在除藏后照常 ----------
    def test_02_other_recording_retirement_still_works(self):
        code, resp = self.deaccession("dac-others", "A")
        self.assertEqual(resp["status"], "completed")
        # B 的退架全流程：镜像 -> 许可 -> 执行 -> 仍可下载
        self.mirror_all("B", "cab-4", "mirb-a")
        self.mirror_all("B", "cab-5", "mirb-b")
        _, pl = get_json(self.base + "/recordings/B/placement")
        target = next(c["cabinet_id"] for c in pl["copies"]
                      if c["shard_type"] == "first"
                      and c["cabinet_id"] not in ("cab-4", "cab-5"))
        code, resp = post_json(self.base + "/retirements",
                               {"request_id": "ret-b", "cabinet_id": target})
        self.assertEqual(resp["status"], "permit_issued")
        code, exec_resp = post_json(self.base + "/retirements/execute",
                                    {"permit_id": resp["permit_id"]})
        self.assertEqual(exec_resp["status"], "executed")
        body = client.http_get(self.base + "/recordings/B/download")
        self.assertEqual(body, make_wav([100, 200, 300, 400]))

    # ---------- 幂等：同号同档续办；同号改档与同档重复立单拒绝 ----------
    def test_08_idempotency_and_conflicts(self):
        code, r1 = self.deaccession("dac-idem", "A")
        self.assertEqual(r1["status"], "completed")
        # 同号同档重送：同一办理单，结案时间不变
        code, r2 = self.deaccession("dac-idem", "A")
        self.assertEqual(code, 200)
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["completed_at"], r1["completed_at"])
        self.assertEqual(r2["accepted_at"], r1["accepted_at"])
        # 同号改档：拒绝
        code, resp = self.deaccession("dac-idem", "B")
        self.assertEqual(code, 409)
        self.assertIn("同号改档", resp["error"])
        # 同一档案不能重复立单，响应指明已有办理单号
        code, resp = self.deaccession("dac-new", "A")
        self.assertEqual(code, 409)
        self.assertIn("dac-idem", resp["error"])
        # B 未立单，正常办理自己的单
        code, resp = self.deaccession("dac-b", "B")
        self.assertEqual(resp["status"], "completed")
        # 列表与按档案过滤可查
        _, lst = get_json(self.base + "/deaccessions?recording_id=A")
        self.assertEqual(len(lst["deaccessions"]), 1)
        self.assertEqual(lst["deaccessions"][0]["request_id"], "dac-idem")

    # ---------- 迟到的补存与重新入藏不能把已清除分片写回 ----------
    def test_09_late_supplement_cannot_write_back(self):
        # 受理前开始办理、回复丢失的补存（in_progress）
        code, resp = post_json(self.base + "/supplements", {
            "request_id": "sup-inflight", "recording_id": "A",
            "shard_type": "check", "target_cabinet": "cab-4",
            "simulate_lost_reply": True})
        self.assertEqual(resp["status"], "in_progress")
        code, resp = self.deaccession("dac-late", "A")
        self.assertEqual(resp["status"], "completed")
        self.assertEqual(self.cabinet_shards("cab-4", "A"), [])
        # 受理后重发同号补存：拒绝，不能把已除藏内容写回或重新入账
        code, resp = post_json(self.base + "/supplements", {
            "request_id": "sup-inflight", "recording_id": "A",
            "shard_type": "check", "target_cabinet": "cab-4"})
        self.assertEqual(code, 409)
        self.assertIn("永久除藏", resp["error"])
        # 新号补存同样拒绝
        code, resp = post_json(self.base + "/supplements", {
            "request_id": "sup-brand-new", "recording_id": "A",
            "shard_type": "first", "target_cabinet": "cab-5"})
        self.assertEqual(code, 409)
        # 柜上没有写回任何分片，账面也没有重新入账
        for cid in self.cabinets:
            self.assertEqual(self.cabinet_shards(cid, "A"), [], cid)
        _, pl = get_json(self.base + "/recordings/A/placement")
        self.assertEqual(pl["copies"], [])

    # ---------- 服务重启后凭原单核实并继续 ----------
    def test_10_restart_resume_finalize(self):
        _, pl = get_json(self.base + "/recordings/A/placement")
        victim = pl["copies"][0]["cabinet_id"]
        self.stop_cabinet(victim)
        code, resp = self.deaccession("dac-restart", "A")
        self.assertEqual(resp["status"], "accepted")
        # 后端重启：办理单与待确认状态完整保留
        self.restart_backend()
        _, q = get_json(self.base + "/deaccessions/dac-restart")
        self.assertEqual(q["status"], "accepted")
        self.assertIn(victim, q["pending"]["cabinets"])
        # 柜恢复后按原单继续，直至结案
        self.start_cabinet(victim)
        code, resp = self.deaccession("dac-restart", "A")
        self.assertEqual(resp["status"], "completed")
        for cid in self.cabinets:
            self.assertEqual(self.cabinet_shards(cid, "A"), [], cid)

    # ---------- 馆内素材清除：该录音片段删除，其他录音素材与版次保留 ----------
    def test_11_program_assets_cleared_others_kept(self):
        v1 = self.publish_ab()
        pdir = os.path.join(self.tmp, "programs")
        seg_a = "v%d_seg0.pcm" % v1
        seg_b = "v%d_seg1.pcm" % v1
        self.assertTrue(os.path.exists(os.path.join(pdir, seg_a)))
        self.assertTrue(os.path.exists(os.path.join(pdir, seg_b)))
        code, resp = self.deaccession("dac-assets", "A")
        self.assertEqual(resp["status"], "completed")
        self.assertIn(seg_a, resp["assets"]["files"])
        # 该录音的节目片段已清除，其他录音的素材保留
        self.assertFalse(os.path.exists(os.path.join(pdir, seg_a)))
        self.assertTrue(os.path.exists(os.path.join(pdir, seg_b)))
        # 历史版与当前版仍可播放：A 静音，B 在原位置可播
        _, _, body = self.program("/program/versions/%d" % v1)
        self.assertEqual(wav_samples(body), [0, 0, 100, 200, 300, 400])
        _, _, body = self.program()
        self.assertEqual(wav_samples(body), [0, 0, 100, 200, 300, 400])
        # 范围播放也正常（只读 B 的块）
        st, _, tail = self.program(headers={"Range": "bytes=-8"})
        self.assertEqual(st, 206)
        self.assertEqual(list(struct.unpack("<4h", tail)), [100, 200, 300, 400])

    # ---------- 删除授权：柜身份与授权核验，范围只到这份档案 ----------
    def test_12_delete_authorization_verified(self):
        code, resp = self.deaccession("dac-auth", "A")
        self.assertEqual(resp["status"], "completed")
        permit = resp["cabinets"][0]["permit_id"]
        cab_id = resp["cabinets"][0]["cabinet_id"]
        cab_url = self.cabinets[cab_id][0]
        # 伪造授权 -> 柜核验后拒绝删除
        status, body, _ = client.http_post(
            cab_url + "/delete",
            {"recording": "B", "type": "first", "permit": "dpermit-fake",
             "verify": self.base + "/deaccessions/verify"})
        self.assertEqual(status, 403)
        # 拿 A 的授权删 B -> 越出本单删除范围，同样拒绝
        status, body, _ = client.http_post(
            cab_url + "/delete",
            {"recording": "B", "type": "first", "permit": permit,
             "verify": self.base + "/deaccessions/verify"})
        self.assertEqual(status, 403)
        # B 的分片原样保留
        _, pl = get_json(self.base + "/recordings/B/placement")
        self.assertTrue(all(c["live_verified"] for c in pl["copies"]))
        body = client.http_get(self.base + "/recordings/B/download")
        self.assertEqual(body, make_wav([100, 200, 300, 400]))

    # ---------- 受理即冻结：进行中的发布不能留下未计入素材 ----------
    def test_13_inflight_publish_leaves_no_unaccounted_assets(self):
        v1 = self.publish_ab()
        pdir = os.path.join(self.tmp, "programs")
        before = sorted(os.listdir(pdir))
        code, resp = self.deaccession("dac-pub", "A")
        self.assertEqual(resp["status"], "completed")
        # 受理后含 A 的发布失败：播放地址仍指向原版，目录无新文件残留
        code, resp = self.publish([
            {"recording_id": "A", "source_start": 0, "source_end": 4,
             "program_start": 0},
            {"recording_id": "B", "source_start": 0, "source_end": 4,
             "program_start": 2},
        ])
        self.assertEqual(code, 409)
        after = sorted(os.listdir(pdir))
        self.assertEqual(set(after), set(before) - {"v%d_seg0.pcm" % v1})
        _, lst = get_json(self.base + "/program/versions")
        self.assertEqual(lst["current_version"], v1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
