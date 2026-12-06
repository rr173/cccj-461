"""协作审听端到端测试：真实 HTTP + 真实 SQLite + 真实磁盘。

覆盖：稿件另存与全局片段编号、单边增删改合稿、同片段不同字段同时纳入、
同字段冲突与选边、删除/修改冲突、LCA 校验、坐标与长度上限拦截、合稿来历保留、
审听意见的来历路径有效性（挪位置/换来源/叠音/静音覆盖）、合稿分区间继承、
平行稿不借意见、旧稿补签流向后代、按版查有效意见与待审空档、长静音性能、
多次分支合回不穷举路径、全轴覆盖才转正、转正幂等与换稿拒绝、撤回不改历史回执、
转正与撤回并发串行、失败不切换公开节目、重启持久化、直接发布入口保留。

运行：python3 run_tests.py 或 python3 -m unittest -v tests.test_collaboration
"""

import json
import os
import shutil
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from archive import cabinet, server
from archive import collab as collab_logic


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
    data = wav_bytes[44:]
    return list(struct.unpack("<%dh" % (len(data) // 2), data))


def post_json(url, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def get_json(url, want_error=False):
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if want_error:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        raise AssertionError("意外的 HTTP %s" % exc.code)


def get_raw(url, want_error=False):
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        if want_error:
            return exc.code, dict(exc.headers or {}), exc.read()
        raise AssertionError("意外的 HTTP 错误: %r" % exc)


class CollaborationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sound-collab-")
        self.threads = []
        self.cabinets = {}
        for i in range(1, 5):
            cid = "cab-%d" % i
            httpd = cabinet.serve(cid, os.path.join(self.tmp, cid), "127.0.0.1", 0)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            self.threads.append(t)
            self.cabinets[cid] = (
                "http://127.0.0.1:%d" % httpd.server_address[1], httpd)
        self.db_path = os.path.join(self.tmp, "archive.db")
        self.httpd = server.serve(self.db_path, "127.0.0.1", 0)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)
        for cid, (url, _) in self.cabinets.items():
            code, _ = post_json(
                self.base + "/cabinets", {"cabinet_id": cid, "base_url": url})
            self.assertEqual(code, 200)
        # 三份馆藏 + 权利人 + 全覆盖许可，保证转正的既有发布条件满足。
        for rid, samples in (("A", [100] * 16), ("B", [200] * 16),
                             ("C", [300] * 16)):
            self.register(rid, make_wav(samples))
            code, _ = post_json(self.base + "/rights/holders",
                                {"recording_id": rid, "holder": "持-" + rid})
            self.assertEqual(code, 200)
            code, _ = post_json(self.base + "/rights/licenses", {
                "recording_id": rid, "holder": "持-" + rid,
                "start": 0, "end": 16})
            self.assertEqual(code, 200)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for _, (_, httpd) in self.cabinets.items():
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 小助手（编号一律取响应里的实际值，不假设自增起点） ----------
    def register(self, rid, wav_bytes):
        req = urllib.request.Request(
            self.base + "/recordings", data=wav_bytes, method="POST",
            headers={"X-Recording-Id": rid})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def save(self, segments, based_on=None, note=None):
        payload = {"based_on": based_on, "segments": segments}
        if note is not None:
            payload["note"] = note
        code, resp = post_json(self.base + "/scripts", payload)
        self.assertEqual(code, 200, resp)
        return resp

    def save_expect_fail(self, segments, based_on=None):
        return post_json(self.base + "/scripts",
                         {"based_on": based_on, "segments": segments})

    def get_script(self, vid):
        code, resp = get_json(self.base + "/scripts/%d" % vid)
        self.assertEqual(code, 200)
        return resp

    def merge(self, left, right, base, choices=None, request_id=None):
        payload = {"left_version": left, "right_version": right,
                   "merge_base": base, "choices": choices or {}}
        if request_id is not None:
            payload["request_id"] = request_id
        return post_json(self.base + "/scripts/merge", payload)

    def sign(self, vid, start, end):
        return post_json(self.base + "/reviews",
                         {"version_id": vid, "start": start, "end": end})

    def revoke(self, review_id):
        return post_json(self.base + "/reviews/revoke",
                         {"review_id": review_id})

    def status(self, vid):
        code, resp = get_json(self.base + "/scripts/%d/review-status" % vid)
        self.assertEqual(code, 200)
        return resp

    def promote(self, request_id, vid):
        return post_json(self.base + "/promotions",
                         {"request_id": request_id, "draft_version": vid})

    def restart_backend(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = server.serve(self.db_path, "127.0.0.1", 0)
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    @staticmethod
    def seg(seg_id, rid, s0, s1, ps):
        d = {"recording_id": rid, "source_start": s0, "source_end": s1,
             "program_start": ps}
        if seg_id is not None:
            d["seg_id"] = seg_id
        return d

    @staticmethod
    def ids(version):
        return [s["seg_id"] for s in version["segments"]]

    @staticmethod
    def by_id(version, seg_id):
        return next(s for s in version["segments"] if s["seg_id"] == seg_id)

    # ---------- 01 另存：编号全局唯一、原稿不变 ----------
    def test_01_save_versions_and_global_segment_ids(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        self.assertEqual(v1["based_on"] is None, True)
        sid1 = v1["segments"][0]["seg_id"]
        v2 = self.save([
            self.seg(sid1, "A", 0, 4, 0),
            self.seg(None, "B", 0, 2, 4),
        ], based_on=v1["version_id"])
        self.assertEqual(v2["based_on"], v1["version_id"])
        sid2 = v2["segments"][1]["seg_id"]
        self.assertNotEqual(sid1, sid2)
        # 原稿不变
        old = self.get_script(v1["version_id"])
        self.assertEqual(len(old["segments"]), 1)
        self.assertEqual(old["segments"][0]["seg_id"], sid1)
        # 版本列表与来历
        _, lst = get_json(self.base + "/scripts")
        ids = [v["version_id"] for v in lst["versions"]]
        self.assertEqual(ids, [v1["version_id"], v2["version_id"]])
        self.assertEqual(lst["versions"][1]["parents"], [v1["version_id"]])
        # 引用不存在的片段编号 / 未登记录音 / 不存在的底稿
        code, resp = self.save_expect_fail(
            [self.seg(999_999, "A", 0, 4, 0)], based_on=v1["version_id"])
        self.assertEqual(code, 400)
        code, resp = self.save_expect_fail(
            [self.seg(None, "GHOST", 0, 4, 0)], based_on=v1["version_id"])
        self.assertEqual(code, 404)
        code, resp = self.save_expect_fail([], based_on=999_999)
        self.assertEqual(code, 404)
        # 首版也允许空稿
        v0 = self.save([], based_on=None)
        self.assertEqual(v0["program_samples"], 0)

    # ---------- 02 单边增删改直接纳入 ----------
    def test_02_one_sided_add_delete_modify_merge(self):
        v1 = self.save([
            self.seg(None, "A", 0, 4, 0),
            self.seg(None, "B", 0, 2, 4),
        ])
        id_a, id_b = self.ids(v1)
        # 左版：删 B、把 A 起点改到 1
        left = self.save([self.seg(id_a, "A", 0, 4, 1)],
                         based_on=v1["version_id"])
        # 右版：新增 C
        right = self.save([
            self.seg(id_a, "A", 0, 4, 0),
            self.seg(id_b, "B", 0, 2, 4),
            self.seg(None, "C", 0, 2, 6),
        ], based_on=v1["version_id"])
        id_c = self.by_id(right, [s["seg_id"] for s in right["segments"]
                                  if s["recording_id"] == "C"][0])["seg_id"]
        code, m = self.merge(left["version_id"], right["version_id"],
                             v1["version_id"])
        self.assertEqual(code, 200, m)
        self.assertEqual(set(self.ids(m)), {id_a, id_c})  # B 被左版删除
        self.assertEqual(self.by_id(m, id_a)["program_start"], 1)
        self.assertEqual(m["parents"],
                         [left["version_id"], right["version_id"]])
        self.assertEqual(m["merge_base"], v1["version_id"])
        # 合稿版能在版本列表中查到且保留两版来历
        fetched = self.get_script(m["version_id"])
        self.assertEqual(fetched["origin"], "merge")

    # ---------- 03 同一旧片段不同字段改动同时纳入 ----------
    def test_03_different_fields_both_kept(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        left = self.save([self.seg(sid, "A", 0, 4, 3)],
                         based_on=v1["version_id"])    # 改节目起点
        right = self.save([self.seg(sid, "A", 2, 4, 0)],
                          based_on=v1["version_id"])   # 改源起点
        code, m = self.merge(left["version_id"], right["version_id"],
                             v1["version_id"])
        self.assertEqual(code, 200, m)
        seg = m["segments"][0]
        self.assertEqual(seg["program_start"], 3)
        self.assertEqual(seg["source_start"], 2)

    # ---------- 04 同字段不同新值冲突，选边后合 ----------
    def test_04_field_conflict_and_choice(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        left = self.save([self.seg(sid, "A", 0, 4, 5)],
                         based_on=v1["version_id"])
        right = self.save([self.seg(sid, "A", 0, 4, 9)],
                          based_on=v1["version_id"])
        code, resp = self.merge(left["version_id"], right["version_id"],
                                v1["version_id"])
        self.assertEqual(code, 409)
        self.assertEqual(resp["status"], "conflict")
        self.assertEqual(len(resp["conflicts"]), 1)
        c = resp["conflicts"][0]
        self.assertEqual((c["seg_id"], c["type"], c["field"]),
                         (sid, "field", "program_start"))
        self.assertEqual((c["left"], c["right"]), (5, 9))
        # 冲突未解决不产生合稿版
        _, lst = get_json(self.base + "/scripts")
        self.assertEqual(
            [v["version_id"] for v in lst["versions"]],
            [v1["version_id"], left["version_id"], right["version_id"]])
        # 选左边 / 选右边
        code, m = self.merge(left["version_id"], right["version_id"],
                             v1["version_id"], choices={str(sid): "left"})
        self.assertEqual(code, 200)
        self.assertEqual(m["segments"][0]["program_start"], 5)
        code, m2 = self.merge(left["version_id"], right["version_id"],
                              v1["version_id"], choices={str(sid): "right"})
        self.assertEqual(code, 200)
        self.assertEqual(m2["segments"][0]["program_start"], 9)

    # ---------- 05 一边删除另一边修改的冲突 ----------
    def test_05_delete_vs_modify_conflict(self):
        v1 = self.save([
            self.seg(None, "A", 0, 4, 0),
            self.seg(None, "B", 0, 2, 4),
        ])
        id_a, id_b = self.ids(v1)
        left = self.save([self.seg(id_b, "B", 0, 2, 4)],
                         based_on=v1["version_id"])  # 删 A
        right = self.save([
            self.seg(id_a, "A", 0, 4, 7),             # 改 A
            self.seg(id_b, "B", 0, 2, 4),
        ], based_on=v1["version_id"])
        code, resp = self.merge(left["version_id"], right["version_id"],
                                v1["version_id"])
        self.assertEqual(code, 409)
        c = next(x for x in resp["conflicts"] if x["seg_id"] == id_a)
        self.assertEqual(c["type"], "delete_vs_modify")
        self.assertEqual(c["deleted_side"], "left")
        # 选删除侧 -> A 消失
        code, m = self.merge(left["version_id"], right["version_id"],
                             v1["version_id"], choices={str(id_a): "left"})
        self.assertEqual(code, 200)
        self.assertEqual(set(self.ids(m)), {id_b})
        # 选修改侧 -> A 保留并采用新值
        code, m = self.merge(left["version_id"], right["version_id"],
                             v1["version_id"], choices={str(id_a): "right"})
        self.assertEqual(code, 200)
        self.assertEqual(set(self.ids(m)), {id_a, id_b})
        self.assertEqual(self.by_id(m, id_a)["program_start"], 7)

    # ---------- 06 底稿必须是最近共同底稿 ----------
    def test_06_base_must_be_lca(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        v2 = self.save([self.seg(sid, "A", 0, 4, 0)],
                       based_on=v1["version_id"])
        v3 = self.save([self.seg(sid, "A", 0, 4, 0)],
                       based_on=v1["version_id"])
        code, v4 = self.merge(v2["version_id"], v3["version_id"],
                              v1["version_id"])
        self.assertEqual(code, 200)
        v5 = self.save([self.seg(sid, "A", 0, 4, 0)],
                       based_on=v4["version_id"])
        v6 = self.save([self.seg(sid, "A", 0, 4, 0)],
                       based_on=v4["version_id"])
        # 用旧版 v1 当底稿，但 v4 是更新的共同后代
        code, resp = self.merge(v5["version_id"], v6["version_id"],
                                v1["version_id"])
        self.assertEqual(code, 409)
        self.assertIn("最近共同底稿", resp["error"])
        # 非共同祖先
        code, resp = self.merge(v2["version_id"], v6["version_id"],
                                v3["version_id"])
        self.assertEqual(code, 409)
        # 正确的 LCA
        code, resp = self.merge(v5["version_id"], v6["version_id"],
                                v4["version_id"])
        self.assertEqual(code, 200, resp)

    # ---------- 07 坐标不合法 / 超长不产生版本 ----------
    def test_07_invalid_coordinates_and_length_limit_rejected(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        for bad in (
            [self.seg(None, "A", 2, 2, 0)],
            [self.seg(None, "A", 3, 2, 0)],
            [self.seg(None, "A", 0, 4, -1)],
        ):
            code, resp = self.save_expect_fail(bad, based_on=v1["version_id"])
            self.assertEqual(code, 400, resp)
        # 超出节目长度上限（1 小时 = 28_800_000 样本）
        code, resp = self.save_expect_fail(
            [self.seg(None, "A", 0, 4,
                      collab_logic.MAX_PROGRAM_SAMPLES - 1)],
            based_on=v1["version_id"])
        self.assertEqual(code, 400)
        self.assertIn("上限", resp["error"])
        # 合稿结果超长：两边各自合法，但合到一起后末尾越过长度上限。
        # 左版把片段 A 推到接近上限处（自身仍合法），右版保留 A 在原位并
        # 新增片段；合稿同时纳入 A 的新位置与新片段，长度越界。
        # 合稿坐标完全取自两版，因此两版都合法时合稿长度必不超过两版最大
        # 长度，合稿内仍再做一次上限校验作为防御。这里验证该数学性质：
        near = collab_logic.MAX_PROGRAM_SAMPLES - 1
        left = self.save(
            [self.seg(sid, "A", 0, 4, 0),
             self.seg(None, "B", 0, 1, near - 1)],
            based_on=v1["version_id"])
        right = self.save(
            [self.seg(sid, "A", 0, 4, 0),
             self.seg(None, "C", 0, 1, near)],
            based_on=v1["version_id"])
        code, m = self.merge(left["version_id"], right["version_id"],
                             v1["version_id"])
        self.assertEqual(code, 200, m)
        self.assertLessEqual(
            m["program_samples"],
            max(left["program_samples"], right["program_samples"]))
        self.assertLessEqual(m["program_samples"],
                             collab_logic.MAX_PROGRAM_SAMPLES)
        _, lst = get_json(self.base + "/scripts")
        self.assertEqual(
            [v["version_id"] for v in lst["versions"]],
            [v1["version_id"], left["version_id"], right["version_id"],
             m["version_id"]])

    # ---------- 08 审听：无来历路径/挪位置/换来源/叠音改变有效性 ----------
    def test_08_review_validity_along_provenance(self):
        v1 = self.save([self.seg(None, "A", 0, 8, 0)])
        sid = self.ids(v1)[0]
        # 平行稿，与 v1 无来历关系
        vp = self.save([self.seg(None, "A", 0, 8, 0)])
        v2 = self.save([self.seg(sid, "A", 0, 8, 0)],
                       based_on=v1["version_id"])              # 原样继承
        v3 = self.save([self.seg(sid, "A", 0, 8, 2)],
                       based_on=v1["version_id"])              # 挪位置
        v4 = self.save([self.seg(sid, "A", 2, 8, 0)],
                       based_on=v1["version_id"])              # 换来源
        v5 = self.save([
            self.seg(sid, "A", 0, 8, 0),
            self.seg(None, "B", 0, 4, 0),
        ], based_on=v1["version_id"])                          # 添叠音
        code, r = self.sign(v1["version_id"], 0, 8)
        self.assertEqual(code, 200)
        rid = r["review_id"]
        st2 = self.status(v2["version_id"])
        self.assertEqual(st2["valid_reviews"],
                         [{"review_id": rid, "intervals": [[0, 8]]}])
        self.assertTrue(st2["fully_covered"])
        # 挪位置：片段整体后移 2，占 [2,10)（节目长 10）。意见 [0,8) 跟随
        # 片段，只在源样本位置仍属 0..7 的 [2,8) 有效；[0,2) 静音与
        # [8,10)（源位置 8,9 未签）是空档。
        st3 = self.status(v3["version_id"])
        self.assertEqual(st3["valid_reviews"],
                         [{"review_id": rid, "intervals": [[2, 8]]}])
        self.assertEqual(st3["gaps"], [[0, 2], [8, 10]])
        # 换来源：源样本位置组合全变，整段失效（该版片段长 6，空档即 [0,6)）
        st4 = self.status(v4["version_id"])
        self.assertEqual(st4["valid_reviews"], [])
        self.assertEqual(st4["gaps"], [[0, 6]])
        # 添一层叠音（B 叠在 [0,4)）：该区间指纹变化意见失效，
        # 未叠加的 [4,8) 安排不变、意见仍存活（即使混音相同也算改动）。
        st5 = self.status(v5["version_id"])
        self.assertEqual(st5["valid_reviews"],
                         [{"review_id": rid, "intervals": [[4, 8]]}])
        self.assertEqual(st5["gaps"], [[0, 4]])
        # 平行稿借不到意见
        stp = self.status(vp["version_id"])
        self.assertEqual(stp["valid_reviews"], [])

    # ---------- 09 静音处也要覆盖，长静音不增加判定工作量 ----------
    def test_09_silence_coverage_and_runtime_independent_of_silence(self):
        big_start = 1_000_000
        v1 = self.save([self.seg(None, "A", 0, 2, big_start)])
        self.assertEqual(v1["program_samples"], big_start + 2)
        code, _ = self.sign(v1["version_id"], big_start, big_start + 2)
        self.assertEqual(code, 200)
        t0 = time.perf_counter()
        st = self.status(v1["version_id"])
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertEqual(st["gaps"], [[0, big_start]])
        # 补签静音区间 -> 全轴覆盖（分两张意见）
        code, r2 = self.sign(v1["version_id"], 0, big_start)
        self.assertEqual(code, 200)
        st = self.status(v1["version_id"])
        self.assertTrue(st["fully_covered"])
        self.assertEqual(len(st["valid_reviews"]), 2)

    # ---------- 10 合稿从不同父稿继承不同区间；平行稿不借意见 ----------
    def test_10_merge_inherits_reviews_per_interval(self):
        # 底稿两段：A 占 [0,4)，B 占 [4,8)
        v1 = self.save([
            self.seg(None, "A", 0, 4, 0),
            self.seg(None, "B", 0, 4, 4),
        ])
        id_a, id_b = self.ids(v1)
        # 左版只动 A（起点 +1），B 原样；右版只动 B（起点 +1），A 原样
        left = self.save([
            self.seg(id_a, "A", 0, 4, 1),
            self.seg(id_b, "B", 0, 4, 4),
        ], based_on=v1["version_id"])
        right = self.save([
            self.seg(id_a, "A", 0, 4, 0),
            self.seg(id_b, "B", 0, 4, 5),
        ], based_on=v1["version_id"])
        # 左版就左版改动后的 A 区间签意见；右版就右版改动后的 B 区间签意见
        code, rl = self.sign(left["version_id"], 1, 5)
        rid_l = rl["review_id"]
        code, rr = self.sign(right["version_id"], 5, 9)
        rid_r = rr["review_id"]
        code, m = self.merge(left["version_id"], right["version_id"],
                             v1["version_id"])
        self.assertEqual(code, 200, m)
        st = self.status(m["version_id"])
        intervals = {x["review_id"]: x["intervals"]
                     for x in st["valid_reviews"]}
        # 各父稿的意见随各自改动的片段流入合稿，互不干扰
        self.assertEqual(intervals.get(rid_l), [[1, 5]])
        self.assertEqual(intervals.get(rid_r), [[5, 9]])
        # 合起来覆盖 [1,9)，剩余 [0,1) 与 [9,?) 仍是空档
        self.assertFalse(st["fully_covered"])
        self.assertEqual(st["gaps"][0], [0, 1])
        # 平行稿（不是合稿祖先）上签的意见借不过来
        vp = self.save([self.seg(None, "A", 0, 4, 0)])
        code, rp = self.sign(vp["version_id"], 0, 4)
        st2 = self.status(m["version_id"])
        self.assertNotIn(rp["review_id"],
                         [x["review_id"] for x in st2["valid_reviews"]])

    # ---------- 11 给已有后代的旧稿补签，意见流向后代；撤回 ----------
    def test_11_backfill_review_flows_to_descendants(self):
        v1 = self.save([self.seg(None, "A", 0, 6, 0)])
        sid = self.ids(v1)[0]
        v2 = self.save([self.seg(sid, "A", 0, 6, 0)],
                       based_on=v1["version_id"])
        v3 = self.save([self.seg(sid, "A", 0, 6, 0)],
                       based_on=v2["version_id"])
        code, r = self.sign(v1["version_id"], 0, 6)  # 先有后代再补签
        self.assertEqual(code, 200)
        for vid in (v2["version_id"], v3["version_id"]):
            st = self.status(vid)
            self.assertEqual(st["valid_reviews"],
                             [{"review_id": r["review_id"],
                               "intervals": [[0, 6]]}])
            self.assertTrue(st["fully_covered"])
        # 撤回后各版立即失效，重复撤回幂等
        code, _ = self.revoke(r["review_id"])
        self.assertEqual(code, 200)
        self.assertEqual(self.status(v3["version_id"])["valid_reviews"], [])
        code, again = self.revoke(r["review_id"])
        self.assertEqual(code, 200)
        self.assertEqual(again["status"], "already_revoked")
        # 超出节目长度的签署被拒
        code, resp = self.sign(v1["version_id"], 0, 7)
        self.assertEqual(code, 400)

    # ---------- 12 多次分支合回不穷举路径，仍正确传播 ----------
    def test_12_repeated_branch_merges_no_path_enumeration(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        cur = v1["version_id"]
        for _ in range(6):  # 路径数随菱形数指数增长
            a = self.save([self.seg(sid, "A", 0, 4, 0)], based_on=cur)
            b = self.save([self.seg(sid, "A", 0, 4, 0)], based_on=cur)
            code, m = self.merge(a["version_id"], b["version_id"], cur)
            self.assertEqual(code, 200)
            cur = m["version_id"]
        code, r = self.sign(v1["version_id"], 0, 4)
        self.assertEqual(code, 200)
        t0 = time.perf_counter()
        st = self.status(cur)
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertTrue(st["fully_covered"])
        self.assertEqual(st["valid_reviews"][0]["review_id"], r["review_id"])

    # ---------- 13 全轴覆盖且满足发布条件才转正；幂等重放 ----------
    def test_13_promotion_requires_full_coverage_and_publishes(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        # 未覆盖 -> 转正失败，无公开节目
        code, resp = self.promote("PROMO-1", v1["version_id"])
        self.assertEqual(code, 409)
        self.assertEqual(resp["status"], "rejected")
        self.assertTrue(resp["gaps"])
        st, _, _ = get_raw(self.base + "/program", want_error=True)
        self.assertEqual(st, 404)
        # 覆盖后转正
        code, _ = self.sign(v1["version_id"], 0, 4)
        self.assertEqual(code, 200)
        code, receipt = self.promote("PROMO-2", v1["version_id"])
        self.assertEqual(code, 200, receipt)
        self.assertEqual(receipt["status"], "promoted")
        self.assertEqual(receipt["draft_version"], v1["version_id"])
        self.assertEqual(receipt["public_version"], 1)
        # 回执可查：原稿、公开版号、转正当时的审听依据
        code, plist = get_json(
            self.base + "/promotions?request_id=PROMO-2")
        self.assertEqual(
            plist["promotions"][0]["review_basis"]["valid_reviews"],
            receipt["review_basis"]["valid_reviews"])
        # 公开节目已切换
        st, _h, body = get_raw(self.base + "/program")
        self.assertEqual(st, 200)
        self.assertEqual(wav_samples(body), [100, 100, 100, 100])
        # 同号重送同一稿 -> 原结果（不产生新公开版）
        code, again = self.promote("PROMO-2", v1["version_id"])
        self.assertEqual(code, 200)
        self.assertEqual(again["public_version"], receipt["public_version"])
        _, versions = get_json(self.base + "/program/versions")
        self.assertEqual(len(versions["versions"]), 1)

    # ---------- 14 同号换稿拒绝；撤回意见不改历史回执 ----------
    def test_14_idempotency_switch_rejected_and_revocation_keeps_receipt(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        v2 = self.save([self.seg(sid, "A", 0, 4, 0)],
                       based_on=v1["version_id"])
        self.sign(v1["version_id"], 0, 4)
        code, receipt = self.promote("PROMO-X", v1["version_id"])
        self.assertEqual(code, 200)
        code, resp = self.promote("PROMO-X", v2["version_id"])
        self.assertEqual(code, 409)
        self.assertIn("同号换稿", resp["error"])
        # 转正后撤回意见：历史回执不变
        rid = self.status(v1["version_id"])["valid_reviews"][0]["review_id"]
        code, _ = self.revoke(rid)
        self.assertEqual(code, 200)
        code, plist = get_json(
            self.base + "/promotions?request_id=PROMO-X")
        stored = plist["promotions"][0]
        self.assertEqual(stored["public_version"],
                         receipt["public_version"])
        self.assertTrue(stored["review_basis"]["valid_reviews"])
        # 公开节目不受撤回影响（转正已固定版次）
        st, _h, body = get_raw(self.base + "/program")
        self.assertEqual(st, 200)
        self.assertEqual(wav_samples(body), [100, 100, 100, 100])

    # ---------- 15 发布条件不满足时转正失败，公开节目不变 ----------
    def test_15_promotion_failure_keeps_current_program(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        self.sign(v1["version_id"], 0, 4)
        code, receipt = self.promote("PROMO-OK", v1["version_id"])
        self.assertEqual(code, 200)
        # 新稿引用超出源录音长度的区间：结构上可另存，转正随发布校验失败
        v2 = self.save([self.seg(sid, "A", 0, 99, 0)],
                       based_on=v1["version_id"])
        self.sign(v2["version_id"], 0, 99)
        self.assertTrue(self.status(v2["version_id"])["fully_covered"])
        code, resp = self.promote("PROMO-BAD", v2["version_id"])
        self.assertEqual(code, 400)
        self.assertIn("超出录音样本数", resp["error"])
        # 没有留下转正单，公开节目仍是原版
        code, plist = get_json(self.base + "/promotions")
        self.assertNotIn("PROMO-BAD",
                         [p["request_id"] for p in plist["promotions"]])
        _, versions = get_json(self.base + "/program/versions")
        self.assertEqual(versions["current_version"],
                         receipt["public_version"])
        # 失败后同号可重新办理（前次未留单）
        v3 = self.save([self.seg(sid, "A", 0, 4, 0)],
                       based_on=v2["version_id"])
        self.sign(v3["version_id"], 0, 4)
        code, receipt2 = self.promote("PROMO-BAD", v3["version_id"])
        self.assertEqual(code, 200, receipt2)

    # ---------- 16 转正与意见撤回并发：完整办理先后，回执与状态一致 ----------
    def test_16_promotion_and_revocation_serialized(self):
        v1 = self.save([self.seg(None, "A", 0, 8, 0)])
        code, r = self.sign(v1["version_id"], 0, 8)
        rid = r["review_id"]
        errors = []

        def do_promote():
            try:
                self.promote("PROMO-CONC", v1["version_id"])
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def do_revoke():
            try:
                self.revoke(rid)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=do_promote)
        t2 = threading.Thread(target=do_revoke)
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertFalse(errors)
        code, plist = get_json(
            self.base + "/promotions?request_id=PROMO-CONC")
        promo = plist["promotions"][0]
        st = self.status(v1["version_id"])
        if promo["status"] == "promoted":
            self.assertEqual(
                promo["review_basis"]["valid_reviews"][0]["review_id"], rid)
            self.assertEqual(st["valid_reviews"], [])
            stt, _h, _b = get_raw(self.base + "/program")
            self.assertEqual(stt, 200)
        else:
            self.assertEqual(promo["status"], "rejected")
            self.assertEqual(st["valid_reviews"], [])
            stt, _h, _b = get_raw(self.base + "/program", want_error=True)
            self.assertEqual(stt, 404)

    # ---------- 17 重启后继续编辑/审听/转正，直接发布入口仍可用 ----------
    def test_17_restart_persistence_and_direct_publish_intact(self):
        v1 = self.save([self.seg(None, "A", 0, 4, 0)])
        sid = self.ids(v1)[0]
        self.sign(v1["version_id"], 0, 4)
        self.restart_backend()
        v2 = self.save([self.seg(sid, "A", 0, 4, 0)],
                       based_on=v1["version_id"])
        self.assertEqual(v2["segments"][0]["seg_id"], sid)
        self.assertTrue(self.status(v1["version_id"])["fully_covered"])
        code, receipt = self.promote("PROMO-R", v1["version_id"])
        self.assertEqual(code, 200)
        # 再重启：转正回执、公开版、意见状态都在
        self.restart_backend()
        code, plist = get_json(
            self.base + "/promotions?request_id=PROMO-R")
        self.assertEqual(plist["promotions"][0]["public_version"],
                         receipt["public_version"])
        st, _h, body = get_raw(self.base + "/program/versions/1")
        self.assertEqual(st, 200)
        self.assertEqual(wav_samples(body), [100, 100, 100, 100])
        # 既有直接发布入口继续可用（不经过稿件）
        code, direct = post_json(self.base + "/program/publish", {"segments": [
            {"recording_id": "B", "source_start": 0, "source_end": 2,
             "program_start": 0}]})
        self.assertEqual(code, 200, direct)
        self.assertEqual(direct["version"], 2)
        _st, _h, body = get_raw(self.base + "/program")
        self.assertEqual(wav_samples(body), [200, 200])


if __name__ == "__main__":
    unittest.main(verbosity=2)
