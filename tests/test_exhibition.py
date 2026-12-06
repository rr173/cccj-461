"""展陈服务端到端测试：真实 HTTP + 真实 SQLite + 真实磁盘。

覆盖：叠放混音与限幅、空隙填零与录音复用、撤权前后（含历史版）、
迟到许可只用于再发布、字节范围与旧 ETag 续传、柜离线后按块播放、
发布失败保持原版、名单冻结、来源查询分段、重启持久化。

运行：python3 run_tests.py 或 python3 -m unittest -v tests.test_exhibition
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

from archive import cabinet, server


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


class ExhibitionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sound-exhibition-")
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

    # ---------- 小助手 ----------
    def register(self, rid, wav_bytes):
        req = urllib.request.Request(
            self.base + "/recordings", data=wav_bytes, method="POST",
            headers={"X-Recording-Id": rid})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def add_holder(self, rid, holder):
        return post_json(self.base + "/rights/holders",
                         {"recording_id": rid, "holder": holder})

    def add_license(self, rid, holder, start, end):
        code, resp = post_json(self.base + "/rights/licenses", {
            "recording_id": rid, "holder": holder, "start": start, "end": end})
        self.assertEqual(code, 200, resp)
        return resp["license_id"]

    def revoke(self, license_id):
        return post_json(self.base + "/rights/licenses/revoke",
                         {"license_id": license_id})

    def publish(self, segments):
        return post_json(self.base + "/program/publish", {"segments": segments})

    def program(self, path="/program", headers=None, want_error=False):
        return get_raw(self.base + path, headers=headers, want_error=want_error)

    def corrupt(self, rid, shard_type):
        _, pl = get_json(self.base + "/recordings/%s/placement" % rid)
        cab = next(c["cabinet_id"] for c in pl["copies"]
                   if c["shard_type"] == shard_type)
        return post_json(self.cabinets[cab][0] + "/admin/corrupt",
                         {"recording": rid, "shard_type": shard_type})

    def restart_backend(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = server.serve(self.db_path, "127.0.0.1", 0)
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.threads.append(t)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    # ---------- 叠放混音与 16 位限幅 ----------
    def test_01_overlap_mix_and_clamp(self):
        self.register("A", make_wav([30000] * 4))
        self.register("B", make_wav([10000] * 4))
        self.add_holder("A", "甲")
        self.add_holder("B", "乙")
        self.add_license("A", "甲", 0, 4)
        self.add_license("B", "乙", 0, 4)
        code, resp = self.publish([
            {"recording_id": "A", "source_start": 0, "source_end": 4,
             "program_start": 0},
            {"recording_id": "B", "source_start": 0, "source_end": 4,
             "program_start": 2},
        ])
        self.assertEqual(code, 200, resp)
        self.assertEqual(resp["version"], 1)
        self.assertEqual(resp["program_samples"], 6)
        status, headers, body = self.program()
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "audio/wav")
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(headers.get("ETag"), '"v1g0"')
        self.assertEqual(int(headers.get("Content-Length")), 44 + 12)
        # 同一位置相加并限制到 16 位：30000+10000=40000 -> 32767
        self.assertEqual(wav_samples(body),
                         [30000, 30000, 32767, 32767, 10000, 10000])
        # 固定版次可独立访问，内容与节目地址一致
        status, headers2, body2 = self.program("/program/versions/1")
        self.assertEqual(status, 200)
        self.assertEqual(body2, body)
        self.assertEqual(headers2.get("ETag"), '"v1g0"')
        # 版次列表
        _, lst = get_json(self.base + "/program/versions")
        self.assertEqual(lst["current_version"], 1)
        self.assertEqual(lst["versions"][0]["program_samples"], 6)
        self.assertEqual(len(lst["versions"][0]["segments"]), 2)
        # 未知版次
        status, _, _ = self.program("/program/versions/99", want_error=True)
        self.assertEqual(status, 404)

    # ---------- 空隙填零、同一录音多次使用、节目长度 ----------
    def test_02_gap_fill_zero_and_recording_reuse(self):
        self.register("A", make_wav([5, 6]))
        self.add_holder("A", "甲")
        self.add_license("A", "甲", 0, 2)
        code, resp = self.publish([
            {"recording_id": "A", "source_start": 0, "source_end": 2,
             "program_start": 0},
            {"recording_id": "A", "source_start": 0, "source_end": 2,
             "program_start": 5},
        ])
        self.assertEqual(code, 200, resp)
        # 节目长度到最后一段在节目中的结束位置为止
        self.assertEqual(resp["program_samples"], 7)
        _, _, body = self.program()
        self.assertEqual(wav_samples(body), [5, 6, 0, 0, 0, 5, 6])

    # ---------- 撤权前后：当前版与历史版、重叠许可 ----------
    def test_03_revocation_updates_current_and_historical_version(self):
        self.register("A", make_wav([1000, 1001, 1002, 1003]))
        self.register("B", make_wav([100, 200, 300, 400]))
        for rid, holder in (("A", "甲"), ("A", "乙"), ("B", "丙")):
            self.add_holder(rid, holder)
        l1 = self.add_license("A", "甲", 0, 4)
        l2 = self.add_license("A", "甲", 0, 4)  # 同一人可给出重叠的许可
        self.add_license("A", "乙", 0, 4)
        self.add_license("B", "丙", 0, 4)
        code, resp = self.publish([
            {"recording_id": "A", "source_start": 0, "source_end": 4,
             "program_start": 0},
            {"recording_id": "B", "source_start": 0, "source_end": 4,
             "program_start": 2},
        ])
        self.assertEqual(code, 200, resp)
        _, h0, body0 = self.program()
        self.assertEqual(wav_samples(body0),
                         [1000, 1001, 1102, 1203, 300, 400])
        etag0 = h0["ETag"]
        # 撤回甲的第一张许可：仍有重叠的第二张覆盖 -> 音频不变（授权视图代数仍前进）
        _, r1 = self.revoke(l1)
        self.assertEqual(r1["status"], "revoked")
        _, h1, body1 = self.program()
        self.assertEqual(wav_samples(body1), wav_samples(body0))
        self.assertNotEqual(h1["ETag"], etag0)
        # 撤回甲的第二张许可：甲已没有该版可用的其他许可 -> A 的贡献被去掉
        self.revoke(l2)
        _, h2, body2 = self.program()
        self.assertEqual(wav_samples(body2), [0, 0, 100, 200, 300, 400])
        self.assertNotEqual(h2["ETag"], h1["ETag"])
        # 节目长度、其他录音与它们的位置保持原样
        self.assertEqual(len(body2), len(body0))
        # 历史版同样立即反映撤回，原播放地址仍可用
        _, hv, bodyv = self.program("/program/versions/1")
        self.assertEqual(wav_samples(bodyv), [0, 0, 100, 200, 300, 400])
        self.assertEqual(hv["ETag"], h2["ETag"])
        # 撤回永久且幂等可查
        _, again = self.revoke(l2)
        self.assertEqual(again["status"], "already_revoked")
        # 溯源查询里 A 已不可播
        _, src = get_json(self.base + "/program/versions/1/sources?start=0&end=6")
        a_src = next(s for s in src["spans"][0]["sources"]
                     if s["recording_id"] == "A")
        self.assertFalse(a_src["playable"])

    # ---------- 发布后新增的许可只用于再发布 ----------
    def test_04_late_license_applies_only_after_republish(self):
        self.register("C", make_wav([7, 7]))
        self.add_holder("C", "甲")
        self.add_holder("C", "乙")
        self.add_license("C", "甲", 0, 2)
        seg = [{"recording_id": "C", "source_start": 0, "source_end": 2,
                "program_start": 0}]
        code, resp = self.publish(seg)
        self.assertEqual(resp["version"], 1)
        # 乙没有许可 -> 整段不参与混音
        _, _, body = self.program()
        self.assertEqual(wav_samples(body), [0, 0])
        # 发布后新增的许可不进 v1 的授权视图
        self.add_license("C", "乙", 0, 2)
        _, _, body = self.program()
        self.assertEqual(wav_samples(body), [0, 0])
        # 再发布产生 v2，采用新许可
        code, resp2 = self.publish(seg)
        self.assertEqual(resp2["version"], 2)
        _, _, body = self.program()
        self.assertEqual(wav_samples(body), [7, 7])
        # v1 保持原授权视图
        _, _, body1 = self.program("/program/versions/1")
        self.assertEqual(wav_samples(body1), [0, 0])

    # ---------- 字节范围与旧 ETag 续传 ----------
    def test_05_byte_range_and_if_range_with_old_etag(self):
        self.register("A", make_wav([10, 20, 30, 40]))
        self.add_holder("A", "甲")
        lic = self.add_license("A", "甲", 0, 4)
        self.publish([{"recording_id": "A", "source_start": 0, "source_end": 4,
                       "program_start": 0}])
        total = 44 + 8
        # 普通单一范围
        st, h, body = self.program(headers={"Range": "bytes=44-47"})
        self.assertEqual(st, 206)
        self.assertEqual(h["Content-Range"], "bytes 44-47/%d" % total)
        self.assertEqual(body, struct.pack("<2h", 10, 20))
        etag = h["ETag"]
        # 奇数字节边界（落在样本中间）也按字节精确切
        st, _, body = self.program(headers={"Range": "bytes=45-48"})
        self.assertEqual(st, 206)
        self.assertEqual(body, struct.pack("<4h", 10, 20, 30, 40)[1:5])
        # 后缀范围：拖到节目末尾
        st, _, body = self.program(headers={"Range": "bytes=-4"})
        self.assertEqual(st, 206)
        self.assertEqual(body, struct.pack("<2h", 30, 40))
        # 越界 -> 416
        st, h, _ = self.program(headers={"Range": "bytes=999-"}, want_error=True)
        self.assertEqual(st, 416)
        self.assertEqual(h["Content-Range"], "bytes */%d" % total)
        # If-Range 匹配当前 ETag -> 正常 206
        st, _, body = self.program(
            headers={"Range": "bytes=44-47", "If-Range": etag})
        self.assertEqual(st, 206)
        self.assertEqual(len(body), 4)
        # 撤回使音频字节变化 -> 旧 ETag 失效
        self.revoke(lic)
        _, h_new, full = self.program()
        self.assertEqual(wav_samples(full), [0, 0, 0, 0])
        self.assertNotEqual(h_new["ETag"], etag)
        # 旧 ETag 续传 -> 返回当前视图的完整响应（避免前后两段来自不同授权状态）
        st, h, body = self.program(
            headers={"Range": "bytes=44-47", "If-Range": etag})
        self.assertEqual(st, 200)
        self.assertNotIn("Content-Range", h)
        self.assertEqual(len(body), total)
        self.assertEqual(wav_samples(body), [0, 0, 0, 0])
        # 新 ETag 续传 -> 206
        st, _, body = self.program(
            headers={"Range": "bytes=44-47", "If-Range": h_new["ETag"]})
        self.assertEqual(st, 206)
        self.assertEqual(body, b"\x00" * 4)

    # ---------- 柜离线后仍可按块播放 + 重启 ----------
    def test_06_tail_range_with_cabinets_offline_and_restart(self):
        samples = list(range(100))
        self.register("A", make_wav(samples))
        self.add_holder("A", "甲")
        self.add_license("A", "甲", 0, 100)
        self.publish([{"recording_id": "A", "source_start": 20,
                       "source_end": 100, "program_start": 10}])
        # 全部存储柜离线（直接结束进程）
        for _, (_, httpd) in self.cabinets.items():
            httpd.shutdown()
            httpd.server_close()
        # 已发布版不依赖柜：完整 GET 与尾部范围都正常，
        # 只读取响应涉及的音频块，不恢复整份原录音。
        st, _, body = self.program()
        self.assertEqual(st, 200)
        self.assertEqual(wav_samples(body), [0] * 10 + samples[20:100])
        st, h, tail = self.program(headers={"Range": "bytes=-20"})
        self.assertEqual(st, 206)
        self.assertEqual(list(struct.unpack("<10h", tail)), samples[90:100])
        # 服务重启后（同一数据库与节目目录）仍可播放
        self.restart_backend()
        st, _, body = self.program("/program/versions/1")
        self.assertEqual(st, 200)
        self.assertEqual(wav_samples(body), [0] * 10 + samples[20:100])

    # ---------- 发布失败：播放地址仍指向原版 ----------
    def test_07_publish_failures_keep_previous_program(self):
        self.register("OK", make_wav([1, 2, 3, 4]))
        self.add_holder("OK", "甲")
        self.add_license("OK", "甲", 0, 4)
        self.register("NOHOLDER", make_wav([1, 2]))
        self.register("TEXT", b"this is not a wav file")
        self.register("STEREO", make_wav([1, 2], channels=2))
        self.register("RATE", make_wav([1, 2], rate=16000))
        for rid in ("TEXT", "STEREO", "RATE"):
            self.add_holder(rid, "甲")
        self.register("BROKEN", make_wav([9, 9, 9, 9]))
        self.corrupt("BROKEN", "first")
        self.corrupt("BROKEN", "second")

        def seg(rid, **kw):
            return [dict({"recording_id": rid, "source_start": 0,
                          "source_end": 2, "program_start": 0}, **kw)]

        # 参与发布的录音须至少登记一位权利人
        code, _ = self.publish(seg("NOHOLDER"))
        self.assertEqual(code, 409)
        # 无效区间
        for bad in (seg("OK", source_start=2, source_end=2),
                    seg("OK", source_start=3, source_end=2),
                    seg("OK", source_start=-1),
                    seg("OK", source_end=5),
                    seg("OK", program_start=-1)):
            code, _ = self.publish(bad)
            self.assertEqual(code, 400, bad)
        # 未登记录音
        code, _ = self.publish(seg("GHOST"))
        self.assertEqual(code, 404)
        # 格式不符
        for rid in ("TEXT", "STEREO", "RATE"):
            code, resp = self.publish(seg(rid, source_end=1))
            self.assertEqual(code, 400, (rid, resp))
            self.assertIn("格式不符", resp["error"])
        # 所选原件无法通过档案校验
        code, _ = self.publish(seg("BROKEN", source_end=4))
        self.assertEqual(code, 409)
        # 从未成功发布 -> 播放地址 404
        st, _, _ = self.program(want_error=True)
        self.assertEqual(st, 404)
        # 成功发布后再失败：播放地址仍指向原版
        code, _ = self.publish(seg("OK", source_end=4))
        self.assertEqual(code, 200)
        _, h1, b1 = self.program()
        code, _ = self.publish(seg("OK", source_end=99))
        self.assertEqual(code, 400)
        _, h2, b2 = self.program()
        self.assertEqual((b2, h2["ETag"]), (b1, h1["ETag"]))
        self.assertEqual(wav_samples(b2), [1, 2, 3, 4])

    # ---------- 名单在首次成功发布后固定 ----------
    def test_08_roster_frozen_after_first_publish(self):
        self.register("A", make_wav([1, 2]))
        code, _ = self.add_holder("A", "甲")
        self.assertEqual(code, 200)
        self.add_license("A", "甲", 0, 2)
        code, _ = self.publish([{"recording_id": "A", "source_start": 0,
                                 "source_end": 2, "program_start": 0}])
        self.assertEqual(code, 200)
        # 名单已固定：新权利人登记被拒
        code, resp = self.add_holder("A", "乙")
        self.assertEqual(code, 409)
        self.assertIn("固定", resp["error"])
        # 既有权利人仍可录入新许可（只影响再发布）
        code, _ = post_json(self.base + "/rights/licenses",
                            {"recording_id": "A", "holder": "甲",
                             "start": 0, "end": 1})
        self.assertEqual(code, 200)
        # 未登记的权利人不能录入许可
        code, _ = post_json(self.base + "/rights/licenses",
                            {"recording_id": "A", "holder": "乙",
                             "start": 0, "end": 1})
        self.assertEqual(code, 409)
        # 查询权利状态
        _, info = get_json(self.base + "/rights?recording_id=A")
        self.assertTrue(info["frozen"])
        self.assertEqual(info["holders"], ["甲"])
        self.assertEqual(len(info["licenses"]), 2)
        # 未登记录音
        code, _ = self.add_holder("GHOST", "甲")
        self.assertEqual(code, 404)

    # ---------- 溯源查询：按状态变化位置分段，重叠来源分别列出 ----------
    def test_09_sources_query_spans(self):
        self.register("A", make_wav([1, 2, 3, 4, 5, 6]))
        self.register("B", make_wav([7, 8]))
        self.add_holder("A", "甲")
        self.add_holder("A", "乙")
        self.add_holder("B", "丙")
        l1 = self.add_license("A", "甲", 0, 4)
        l2 = self.add_license("A", "乙", 2, 6)
        l3 = self.add_license("B", "丙", 0, 2)
        code, _ = self.publish([
            {"recording_id": "A", "source_start": 0, "source_end": 6,
             "program_start": 0},
            {"recording_id": "B", "source_start": 0, "source_end": 2,
             "program_start": 1},
        ])
        self.assertEqual(code, 200)
        _, q = get_json(self.base + "/program/versions/1/sources?start=0&end=6")
        self.assertEqual(q["program_samples"], 6)
        spans = [(s["start"], s["end"]) for s in q["spans"]]
        self.assertEqual(spans, [(0, 1), (1, 2), (2, 3), (3, 4), (4, 6)])

        def src_of(span, rid):
            return next(s for s in span["sources"] if s["recording_id"] == rid)

        # [0,1)：只有 A，乙无覆盖 -> 不可播
        a = src_of(q["spans"][0], "A")
        self.assertEqual((a["source_start"], a["source_end"]), (0, 1))
        self.assertEqual(a["licenses"], {"甲": [l1], "乙": []})
        self.assertFalse(a["playable"])
        # [1,2)：A 与 B 重叠，分别列出
        self.assertEqual(len(q["spans"][1]["sources"]), 2)
        b = src_of(q["spans"][1], "B")
        self.assertEqual((b["source_start"], b["source_end"]), (0, 1))
        self.assertTrue(b["playable"])
        # [2,3)：甲乙都覆盖 -> 可播
        a = src_of(q["spans"][2], "A")
        self.assertEqual(a["licenses"], {"甲": [l1], "乙": [l2]})
        self.assertTrue(a["playable"])
        # [4,6)：甲不再覆盖 -> 不可播
        a = src_of(q["spans"][4], "A")
        self.assertEqual(a["licenses"], {"甲": [], "乙": [l2]})
        self.assertFalse(a["playable"])
        # 撤回甲的许可：发布时覆盖的许可编号仍列出，当前可播性变化
        self.revoke(l1)
        _, q2 = get_json(self.base + "/program/versions/1/sources?start=0&end=6")
        a = src_of(q2["spans"][2], "A")
        self.assertEqual(a["licenses"], {"甲": [l1], "乙": [l2]})
        self.assertFalse(a["playable"])
        b = src_of(q2["spans"][2], "B")
        self.assertTrue(b["playable"])
        # 无效查询
        code, _ = get_json(
            self.base + "/program/versions/1/sources?start=5&end=2",
            want_error=True)
        self.assertEqual(code, 400)
        code, _ = get_json(
            self.base + "/program/versions/1/sources?start=0&end=7",
            want_error=True)
        self.assertEqual(code, 400)
        code, _ = get_json(self.base + "/program/versions/9/sources",
                           want_error=True)
        self.assertEqual(code, 404)

    # ---------- 重启持久化 ----------
    def test_10_restart_persistence(self):
        self.register("A", make_wav([11, 22, 33, 44]))
        self.add_holder("A", "甲")
        lic = self.add_license("A", "甲", 0, 4)
        self.publish([{"recording_id": "A", "source_start": 0, "source_end": 4,
                       "program_start": 0}])
        _, h1, b1 = self.program()
        self.restart_backend()
        _, h2, b2 = self.program()
        self.assertEqual((b2, h2["ETag"]), (b1, h1["ETag"]))
        _, _, bv = self.program("/program/versions/1")
        self.assertEqual(bv, b1)
        # 重启后撤回仍生效
        self.revoke(lic)
        _, h3, b3 = self.program()
        self.assertEqual(wav_samples(b3), [0, 0, 0, 0])
        self.assertNotEqual(h3["ETag"], h1["ETag"])
        _, lst = get_json(self.base + "/program/versions")
        self.assertEqual(lst["current_version"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
