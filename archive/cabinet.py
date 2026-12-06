"""本地存储柜服务。

每个柜是一个可独立启停的本机 HTTP 进程，分片字节持久化在自己的目录里，
与其它柜互不共享。柜不理解录音整体，只按「档案编号 + 分片种类」存取字节。

故障注入（供本机演示）：

* ``POST /admin/fail-read`` / ``POST /admin/ok-read``
  让整个柜对读取返回 503（模拟一柜读不出来 / 恢复）；
* ``POST /admin/corrupt``  把某个已存分片覆写成损坏字节；
* ``POST /admin/drop-next`` 下一次写入或删除执行后不回 HTTP 响应
  （模拟操作已执行但回复丢失）。
"""

from __future__ import annotations

import argparse
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import shards


class CabinetState:
    def __init__(self, data_dir: str, cabinet_id: str):
        self.data_dir = data_dir
        self.cabinet_id = cabinet_id
        os.makedirs(data_dir, exist_ok=True)
        self.lock = threading.Lock()
        meta_path = os.path.join(data_dir, "cabinet.json")
        if os.path.exists(meta_path):
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            # 目录里已经有柜时，不允许换编号复用。
            if meta.get("cabinet_id") != cabinet_id:
                raise ValueError(
                    "目录 %s 已属于柜 %s，不能以 %s 启动"
                    % (data_dir, meta.get("cabinet_id"), cabinet_id)
                )
        else:
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({"cabinet_id": cabinet_id}, f)
        self.read_failing = False
        self.drop_next_ops = 0  # 还需要“执行后丢回复”的操作次数

    # ---- 磁盘布局：<data_dir>/shards/<recording>/<shard_type>.bin ----
    def _shard_path(self, recording_id: str, shard_type: str) -> str:
        if (
            not recording_id
            or shard_type not in shards.SHARD_TYPES
            or os.sep in recording_id
            or "/" in recording_id
            or ".." in recording_id
        ):
            raise ValueError("非法的档案编号或分片种类")
        d = os.path.join(self.data_dir, "shards", recording_id)
        return os.path.join(d, shard_type + ".bin")

    def has(self, recording_id: str, shard_type: str) -> bool:
        return os.path.exists(self._shard_path(recording_id, shard_type))

    def put(self, recording_id: str, shard_type: str, data: bytes) -> None:
        path = self._shard_path(recording_id, shard_type)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)

    def get(self, recording_id: str, shard_type: str) -> bytes:
        with open(self._shard_path(recording_id, shard_type), "rb") as f:
            return f.read()

    def delete(self, recording_id: str, shard_type: str) -> None:
        path = self._shard_path(recording_id, shard_type)
        if os.path.exists(path):
            os.remove(path)

    def list_recording(self, recording_id: str):
        d = os.path.join(self.data_dir, "shards", recording_id)
        if not os.path.isdir(d):
            return []
        return sorted(
            t for t in shards.SHARD_TYPES if os.path.exists(os.path.join(d, t + ".bin"))
        )

    def claim_drop(self) -> bool:
        """本次操作是否要在执行后丢掉回复。"""
        with self.lock:
            if self.drop_next_ops > 0:
                self.drop_next_ops -= 1
                return True
        return False


def make_handler(state: CabinetState):
    class CabinetHandler(BaseHTTPRequestHandler):
        server_version = "LocalCabinet/1.0"

        def log_message(self, fmt, *args):  # 安静一点
            pass

        # ---------- 工具 ----------
        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length) if length else b""

        def _drop_reply(self) -> bool:
            return state.claim_drop()

        # ---------- 路由 ----------
        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/health":
                    self._send_json(
                        200,
                        {"cabinet_id": state.cabinet_id, "read_failing": state.read_failing},
                    )
                    return
                if path == "/shards":
                    recording_id = qs.get("recording", [""])[0]
                    self._send_json(
                        200,
                        {
                            "cabinet_id": state.cabinet_id,
                            "recording_id": recording_id,
                            "shards": state.list_recording(recording_id),
                        },
                    )
                    return
                if path == "/shard":
                    recording_id = qs.get("recording", [""])[0]
                    shard_type = qs.get("type", [""])[0]
                    if state.read_failing:
                        self._send_json(503, {"error": "柜当前不可读（故障注入）"})
                        return
                    if shard_type not in shards.SHARD_TYPES or not state.has(
                        recording_id, shard_type
                    ):
                        self._send_json(404, {"error": "分片不存在"})
                        return
                    data = state.get(recording_id, shard_type)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-Shard-Checksum", shards.sha256_hex(data))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self._send_json(404, {"error": "未知路径"})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except OSError as exc:
                self._send_json(500, {"error": "读取失败: %s" % exc})

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/shard":
                    recording_id = qs.get("recording", [""])[0]
                    shard_type = qs.get("type", [""])[0]
                    if shard_type not in shards.SHARD_TYPES:
                        self._send_json(400, {"error": "未知分片种类"})
                        return
                    data = self._read_body()
                    state.put(recording_id, shard_type, data)  # 先执行
                    if self._drop_reply():  # 再模拟回复丢失
                        return
                    self._send_json(
                        200,
                        {
                            "status": "stored",
                            "cabinet_id": state.cabinet_id,
                            "recording_id": recording_id,
                            "shard_type": shard_type,
                            "checksum": shards.sha256_hex(data),
                            "length": len(data),
                        },
                    )
                    return

                if path == "/delete":
                    recording_id = qs.get("recording", [""])[0]
                    shard_type = qs.get("type", [""])[0]
                    permit_id = qs.get("permit", [""])[0]
                    if shard_type not in shards.SHARD_TYPES:
                        self._send_json(400, {"error": "未知分片种类"})
                        return
                    # 只有登记的柜持有自己的有效许可才能清除档案分片：
                    # 柜不自己判断许可，转而向管理后端核验。
                    verifier = qs.get("verify", [""])[0]
                    if not verifier:
                        self._send_json(400, {"error": "缺少许可核验地址"})
                        return
                    from .client import http_get_json

                    try:
                        verdict = http_get_json(
                            verifier,
                            {
                                "cabinet": state.cabinet_id,
                                "recording": recording_id,
                                "type": shard_type,
                                "permit": permit_id,
                            },
                            timeout=5,
                        )
                    except Exception as exc:  # 无法核验 -> 拒绝删除
                        self._send_json(502, {"error": "许可无法核验: %s" % exc})
                        return
                    if not verdict.get("valid"):
                        self._send_json(403, {"error": "许可无效或不属于本柜/本档案"})
                        return
                    existed = state.has(recording_id, shard_type)
                    state.delete(recording_id, shard_type)  # 先执行
                    if self._drop_reply():
                        return
                    self._send_json(
                        200,
                        {
                            "status": "deleted",
                            "existed": existed,
                            "cabinet_id": state.cabinet_id,
                            "recording_id": recording_id,
                            "shard_type": shard_type,
                            "permit_id": permit_id,
                        },
                    )
                    return

                if path == "/admin/fail-read":
                    state.read_failing = True
                    self._send_json(200, {"status": "read failing"})
                    return
                if path == "/admin/ok-read":
                    state.read_failing = False
                    self._send_json(200, {"status": "read ok"})
                    return
                if path == "/admin/drop-next":
                    with state.lock:
                        state.drop_next_ops += 1
                    self._send_json(200, {"status": "下一次写入/删除将执行但不回复"})
                    return
                if path == "/admin/corrupt":
                    payload = json.loads(self._read_body() or b"{}")
                    rid = payload.get("recording", "")
                    stype = payload.get("shard_type", "")
                    if stype not in shards.SHARD_TYPES or not state.has(rid, stype):
                        self._send_json(404, {"error": "分片不存在，无法损坏"})
                        return
                    original = state.get(rid, stype)
                    corrupted = bytes([original[0] ^ 0xFF]) + original[1:] if original else b"X"
                    state.put(rid, stype, corrupted)
                    self._send_json(
                        200,
                        {
                            "status": "corrupted",
                            "recording_id": rid,
                            "shard_type": stype,
                            "checksum": shards.sha256_hex(corrupted),
                        },
                    )
                    return
                self._send_json(404, {"error": "未知路径"})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})

    return CabinetHandler


def serve(cabinet_id: str, data_dir: str, host: str, port: int) -> ThreadingHTTPServer:
    state = CabinetState(data_dir, cabinet_id)
    ThreadingHTTPServer.allow_reuse_address = True
    # 充足的工作线程：删除前的许可核验回呼与并发请求不会因为线程耗尽而互相饿死。
    ThreadingHTTPServer.daemon_threads = True
    httpd = ThreadingHTTPServer((host, port), make_handler(state))
    httpd.timeout = 5
    httpd.cabinet_state = state  # 测试里可直接访问
    return httpd


def main(argv=None):
    parser = argparse.ArgumentParser(description="本地存储柜服务")
    parser.add_argument("--id", required=True, help="柜编号，如 cab-1")
    parser.add_argument("--dir", required=True, help="本柜持久化目录")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args(argv)
    httpd = serve(args.id, args.dir, args.host, args.port)
    print("柜 %s 监听 http://%s:%d ，数据目录 %s" % (args.id, args.host, args.port, args.dir))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
