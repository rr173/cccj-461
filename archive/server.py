"""声音档案馆管理后端（本机 HTTP + SQLite）。

职责：
* 登记录音（不可变档案编号、原始长度、整体校验值）与三种分片的期望校验值；
* 初次把三个分片分别存入不同柜，处理补存（稳定编号、幂等、可由现存分片重建）；
* 整柜退架许可：按“再坏任一剩余柜仍有至少两种经校验分片”的冗余规则核算；
* 下载恢复：跳过损坏/不可读分片，用至少两种分片重建并核对原始字节；
* 全部状态落 SQLite，重启后可继续办理并查清放置、许可与执行结果。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import client, shards

CABINET_TIMEOUT = 3.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    recording_id TEXT PRIMARY KEY,
    length       INTEGER NOT NULL,
    checksum     TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shards (
    recording_id TEXT NOT NULL,
    shard_type   TEXT NOT NULL,
    checksum     TEXT NOT NULL,
    length       INTEGER NOT NULL,
    PRIMARY KEY (recording_id, shard_type)
);
CREATE TABLE IF NOT EXISTS cabinets (
    cabinet_id    TEXT PRIMARY KEY,
    base_url      TEXT NOT NULL UNIQUE,
    registered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS copies (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    recording_id TEXT NOT NULL,
    shard_type   TEXT NOT NULL,
    cabinet_id   TEXT NOT NULL,
    checksum     TEXT NOT NULL,
    length       INTEGER NOT NULL,
    request_id   TEXT,
    UNIQUE (recording_id, shard_type, cabinet_id)
);
CREATE TABLE IF NOT EXISTS requests (
    request_id    TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,           -- supplement | retirement
    content_hash  TEXT NOT NULL,
    content_json  TEXT NOT NULL,
    status        TEXT NOT NULL,           -- in_progress | completed | rejected
    http_status   INTEGER,
    response_json TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS permits (
    permit_id   TEXT PRIMARY KEY,
    cabinet_id  TEXT NOT NULL,
    request_id  TEXT NOT NULL,
    status      TEXT NOT NULL,             -- issued | executed
    detail_json TEXT,
    created_at  TEXT NOT NULL,
    executed_at TEXT
);
CREATE TABLE IF NOT EXISTS permit_items (
    permit_id    TEXT NOT NULL,
    recording_id TEXT NOT NULL,
    shard_type   TEXT NOT NULL,
    PRIMARY KEY (permit_id, recording_id, shard_type)
);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     TEXT NOT NULL,
    kind   TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def content_hash(content: dict) -> str:
    return shards.sha256_hex(
        json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )


class ArchiveBackend:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        # 所有写操作串行化；退架核算涉及多步读写，必须在同一把锁内完成，
        # 保证并发退架不会共用同一份冗余。执行退架时柜会同步回呼核验许可，
        # 回呼只读取数据库，因此使用可重入锁避免自死锁。
        self.lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _log(self, conn, kind: str, detail: dict) -> None:
        conn.execute(
            "INSERT INTO events(at, kind, detail) VALUES (?, ?, ?)",
            (now_iso(), kind, json.dumps(detail, ensure_ascii=False)),
        )

    # ---------------- 柜通讯 ----------------
    def _cabinet_url(self, conn, cabinet_id: str) -> str:
        row = conn.execute(
            "SELECT base_url FROM cabinets WHERE cabinet_id=?", (cabinet_id,)
        ).fetchone()
        if not row:
            raise KeyError("未登记的柜: %s" % cabinet_id)
        return row["base_url"]

    def _cabinet_health(self, base_url: str) -> bool:
        try:
            client.http_get_json(base_url.rstrip("/") + "/health", timeout=CABINET_TIMEOUT)
            return True
        except Exception:
            return False

    def _cabinet_listing(self, base_url: str, recording_id: str):
        """返回 (可达, 柜上现存分片种类列表)。"""
        try:
            data = client.http_get_json(
                base_url.rstrip("/") + "/shards",
                {"recording": recording_id},
                timeout=CABINET_TIMEOUT,
            )
            return True, list(data.get("shards", []))
        except Exception:
            return False, []

    def _fetch_shard(self, base_url: str, recording_id: str, shard_type: str):
        """从某柜读取分片；不可达/不存在/IO 错误都抛异常。"""
        return client.http_get(
            base_url.rstrip("/") + "/shard",
            {"recording": recording_id, "type": shard_type},
            timeout=CABINET_TIMEOUT,
        )

    def _verified_copies(self, conn, recording_id: str, exclude_cabinets=()):
        """实时核验所有未被排除的账面副本。

        返回 ``(verified, problems)``：
        * verified: {shard_type: [cabinet_id, ...]}，只含实存且校验通过的副本；
        * problems:  逐副本/逐柜的核对说明（损坏、不可达、柜上缺失等）。
        """
        exclude = set(exclude_cabinets)
        rows = conn.execute(
            "SELECT c.shard_type, c.cabinet_id, c.checksum, c.length, cab.base_url "
            "FROM copies c JOIN cabinets cab ON cab.cabinet_id = c.cabinet_id "
            "WHERE c.recording_id=? ORDER BY c.cabinet_id, c.shard_type",
            (recording_id,),
        ).fetchall()
        expected = {
            r["shard_type"]: (r["checksum"], r["length"])
            for r in conn.execute(
                "SELECT shard_type, checksum, length FROM shards WHERE recording_id=?",
                (recording_id,),
            ).fetchall()
        }
        verified: dict = {}
        problems = []
        reachable_cache: dict = {}
        for row in rows:
            if row["cabinet_id"] in exclude:
                continue
            if row["cabinet_id"] not in reachable_cache:
                ok = self._cabinet_health(row["base_url"])
                reachable_cache[row["cabinet_id"]] = ok
                if not ok:
                    problems.append(
                        {"cabinet_id": row["cabinet_id"], "problem": "柜不可达，无法核实"}
                    )
            if not reachable_cache[row["cabinet_id"]]:
                continue
            try:
                data = self._fetch_shard(
                    row["base_url"], recording_id, row["shard_type"]
                )
            except Exception as exc:
                problems.append(
                    {
                        "cabinet_id": row["cabinet_id"],
                        "shard_type": row["shard_type"],
                        "problem": "读取失败: %s" % exc,
                    }
                )
                continue
            want = expected.get(row["shard_type"])
            if not want:
                problems.append(
                    {
                        "cabinet_id": row["cabinet_id"],
                        "shard_type": row["shard_type"],
                        "problem": "账面存在未登记的分片种类",
                    }
                )
                continue
            want_checksum, want_length = want
            got_checksum = shards.sha256_hex(data)
            if got_checksum != want_checksum or len(data) != want_length:
                problems.append(
                    {
                        "cabinet_id": row["cabinet_id"],
                        "shard_type": row["shard_type"],
                        "expected_checksum": want_checksum,
                        "actual_checksum": got_checksum,
                        "problem": "校验值不符（副本损坏）",
                    }
                )
                continue
            verified.setdefault(row["shard_type"], []).append(row["cabinet_id"])
        return verified, problems

    # ---------------- 录音登记与初次存放 ----------------
    def register_recording(self, recording_id: str, data: bytes) -> dict:
        if not recording_id:
            raise ValueError("缺少档案编号")
        overall_checksum = shards.sha256_hex(data)
        pieces = shards.split(data)
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                old = conn.execute(
                    "SELECT length, checksum FROM recordings WHERE recording_id=?",
                    (recording_id,),
                ).fetchone()
                if old:
                    if old["length"] != len(data) or old["checksum"] != overall_checksum:
                        raise ConflictError(
                            "档案编号 %s 已登记为不可变录音，内容不一致，拒绝覆盖"
                            % recording_id
                        )
                    placements = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT shard_type, cabinet_id, checksum FROM copies "
                            "WHERE recording_id=? ORDER BY shard_type, cabinet_id",
                            (recording_id,),
                        ).fetchall()
                    ]
                    return {
                        "status": "already_registered",
                        "recording_id": recording_id,
                        "copies": placements,
                    }

                cabinets = conn.execute(
                    "SELECT cabinet_id, base_url FROM cabinets ORDER BY cabinet_id"
                ).fetchall()
                if len(cabinets) < 3:
                    raise ConflictError(
                        "至少需要 3 个已登记柜才能初次存放三种分片，当前 %d 个"
                        % len(cabinets)
                    )

                # 三种分片初次分别存入不同柜；某柜失败就顺延到下一个柜。
                chosen = {}
                used = set()
                store_problems = []
                for stype in shards.SHARD_TYPES:
                    stored = False
                    for cab in cabinets:
                        if cab["cabinet_id"] in used:
                            continue
                        if not self._cabinet_health(cab["base_url"]):
                            store_problems.append(
                                {"cabinet_id": cab["cabinet_id"], "problem": "柜不可达"}
                            )
                            continue
                        try:
                            status, body, _ = client.http_post(
                                cab["base_url"].rstrip("/") + "/shard",
                                {"recording": recording_id, "type": stype},
                                data=pieces[stype],
                                timeout=CABINET_TIMEOUT,
                            )
                            if status >= 400:
                                store_problems.append(
                                    {"cabinet_id": cab["cabinet_id"], "problem": body[:200].decode("utf-8", "replace")}
                                )
                                continue
                        except Exception as exc:
                            store_problems.append(
                                {"cabinet_id": cab["cabinet_id"], "problem": str(exc)}
                            )
                            continue
                        chosen[stype] = cab["cabinet_id"]
                        used.add(cab["cabinet_id"])
                        stored = True
                        break
                    if not stored:
                        raise ConflictError(
                            "分片 %s 找不到可存放的柜，初次存放失败: %s"
                            % (stype, store_problems)
                        )

                conn.execute(
                    "INSERT INTO recordings(recording_id, length, checksum, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (recording_id, len(data), overall_checksum, now_iso()),
                )
                for stype, chunk in pieces.items():
                    conn.execute(
                        "INSERT INTO shards(recording_id, shard_type, checksum, length) "
                        "VALUES (?, ?, ?, ?)",
                        (
                            recording_id,
                            stype,
                            shards.sha256_hex(chunk),
                            len(chunk),
                        ),
                    )
                for stype, cab_id in chosen.items():
                    chunk = pieces[stype]
                    conn.execute(
                        "INSERT INTO copies(recording_id, shard_type, cabinet_id, "
                        "checksum, length, request_id) VALUES (?, ?, ?, ?, ?, NULL)",
                        (
                            recording_id,
                            stype,
                            cab_id,
                            shards.sha256_hex(chunk),
                            len(chunk),
                        ),
                    )
                self._log(
                    conn,
                    "recording_registered",
                    {
                        "recording_id": recording_id,
                        "length": len(data),
                        "checksum": overall_checksum,
                        "placement": chosen,
                    },
                )
                conn.commit()
                return {
                    "status": "registered",
                    "recording_id": recording_id,
                    "length": len(data),
                    "checksum": overall_checksum,
                    "placement": chosen,
                }
            finally:
                conn.close()

    # ---------------- 补存 ----------------
    def _obtain_shard_bytes(self, conn, recording_id: str, want_type: str):
        """没有原始上传件时，从现存分片复制或重建所需字节。

        优先直接复制同种类的完好副本；否则取另外两种分片重建。
        返回 (字节, 来源说明)。
        """
        rows = conn.execute(
            "SELECT c.cabinet_id, c.shard_type, cab.base_url "
            "FROM copies c JOIN cabinets cab ON cab.cabinet_id=c.cabinet_id "
            "WHERE c.recording_id=?",
            (recording_id,),
        ).fetchall()
        expect = conn.execute(
            "SELECT checksum, length FROM shards WHERE recording_id=? AND shard_type=?",
            (recording_id, want_type),
        ).fetchone()
        # 1) 直接复制同种类的完好副本（必须逐字节核对，损坏副本跳过）
        for row in rows:
            if row["shard_type"] != want_type:
                continue
            try:
                data = self._fetch_shard(row["base_url"], recording_id, want_type)
            except Exception:
                continue
            if (
                shards.sha256_hex(data) == expect["checksum"]
                and len(data) == expect["length"]
            ):
                return data, "copied from %s" % row["cabinet_id"]
        # 2) 用另外两种分片直接异或重建目标分片（保持补零后的等长语义）：
        #    first = second XOR check，second = first XOR check，check = first XOR second
        other_types = [t for t in shards.SHARD_TYPES if t != want_type]
        available = {}
        sources = {}
        for need in other_types:
            for row in rows:
                if row["shard_type"] != need or need in available:
                    continue
                try:
                    available[need] = self._fetch_shard(
                        row["base_url"], recording_id, need
                    )
                    sources[need] = row["cabinet_id"]
                except Exception:
                    continue
        if len(available) < 2:
            raise ConflictError(
                "无法取得足够的现存分片来重建 %s（缺 %s）"
                % (want_type, [t for t in other_types if t not in available])
            )
        rebuilt = shards.xor_bytes(available[other_types[0]], available[other_types[1]])
        return rebuilt, "rebuilt via XOR from %s" % sources

    def supplement(self, payload: dict) -> tuple:
        request_id = payload.get("request_id")
        if not request_id:
            raise ValueError("补存必须带稳定编号 request_id")
        recording_id = payload.get("recording_id")
        shard_type = payload.get("shard_type")
        target = payload.get("target_cabinet")
        simulate_lost = bool(payload.get("simulate_lost_reply"))
        logical = {
            "recording_id": recording_id,
            "shard_type": shard_type,
            "target_cabinet": target,
        }
        h = content_hash(logical)
        # 整个补存过程在一把全局锁内串行：补存只与柜通讯、柜不会回呼后端，
        # 因此持锁做 HTTP 不会自死锁；同时保证与退架之间不会竞争同一份冗余。
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rec = conn.execute(
                    "SELECT * FROM recordings WHERE recording_id=?", (recording_id,)
                ).fetchone()
                if not rec:
                    raise NotFoundError("未登记的录音: %s" % recording_id)
                if shard_type not in shards.SHARD_TYPES:
                    raise ValueError("未知分片种类: %r" % shard_type)
                base_url = self._cabinet_url(conn, target)
                # 已发有效许可的柜（含已执行退架的柜）永久退架：
                # 重发或迟到的补存结果都不能让它重新进入可用账。
                if conn.execute(
                    "SELECT 1 FROM permits WHERE cabinet_id=?", (target,)
                ).fetchone():
                    raise ConflictError(
                        "柜 %s 已持有有效退架许可（永久退架），拒绝向其补存" % target
                    )
                existing_req = conn.execute(
                    "SELECT * FROM requests WHERE request_id=?", (request_id,)
                ).fetchone()
                if existing_req:
                    if existing_req["content_hash"] != h:
                        raise ConflictError(
                            "请求编号 %s 已用于不同内容的补存，同号改内容拒绝" % request_id
                        )
                    if existing_req["status"] in ("completed", "rejected"):
                        return existing_req["http_status"] or 200, json.loads(
                            existing_req["response_json"]
                        )
                    # in_progress：可能是上次回复丢失，继续往下核查/重办。
                else:
                    conn.execute(
                        "INSERT INTO requests(request_id, kind, content_hash, content_json,"
                        " status, created_at, updated_at) VALUES (?, 'supplement', ?, ?, "
                        "'in_progress', ?, ?)",
                        (request_id, h, json.dumps(logical, ensure_ascii=False),
                         now_iso(), now_iso()),
                    )

                def finish(status: str, http_status: int, response: dict,
                           register_copy: bool = False) -> tuple:
                    if register_copy:
                        conn.execute(
                            "INSERT OR IGNORE INTO copies(recording_id, shard_type, "
                            "cabinet_id, checksum, length, request_id) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (recording_id, shard_type, target,
                             expect["checksum"], expect["length"], request_id),
                        )
                    conn.execute(
                        "UPDATE requests SET status=?, http_status=?, response_json=?, "
                        "updated_at=? WHERE request_id=?",
                        (status, http_status,
                         json.dumps(response, ensure_ascii=False), now_iso(), request_id),
                    )
                    self._log(conn, "supplement_" + status,
                              {"request_id": request_id, **logical})
                    conn.commit()
                    return http_status, response

                expect = conn.execute(
                    "SELECT checksum, length FROM shards WHERE recording_id=? AND shard_type=?",
                    (recording_id, shard_type),
                ).fetchone()

                # 幂等探测：目的柜实存且对得上该档案/分片的校验内容，则直接计为已办。
                if self._cabinet_health(base_url):
                    try:
                        probe = self._fetch_shard(base_url, recording_id, shard_type)
                        if (
                            shards.sha256_hex(probe) == expect["checksum"]
                            and len(probe) == expect["length"]
                        ):
                            return finish("completed", 200, {
                                "request_id": request_id,
                                "status": "completed",
                                "note": "目的柜已实存且校验通过（可能为回复丢失后的重发）",
                                **logical,
                            }, register_copy=True)
                    except Exception:
                        pass  # 柜上没有或读不出，继续办理

                # 取得分片字节（复制或重建）
                try:
                    data, source = self._obtain_shard_bytes(conn, recording_id, shard_type)
                except ConflictError as exc:
                    return finish("rejected", 409, {
                        "request_id": request_id, "status": "failed",
                        "reason": str(exc), **logical,
                    })
                if shards.sha256_hex(data) != expect["checksum"]:
                    return finish("rejected", 409, {
                        "request_id": request_id, "status": "failed",
                        "reason": "重建出的分片校验值不符", **logical,
                    })

                # 模拟“操作已执行但回复丢失”：先让柜执行后断开响应。
                if simulate_lost and self._cabinet_health(base_url):
                    try:
                        client.http_post_json(
                            base_url.rstrip("/") + "/admin/drop-next", {},
                            timeout=CABINET_TIMEOUT,
                        )
                    except Exception:
                        pass
                try:
                    status, _, _ = client.http_post(
                        base_url.rstrip("/") + "/shard",
                        {"recording": recording_id, "type": shard_type},
                        data=data, timeout=CABINET_TIMEOUT,
                    )
                except Exception as exc:
                    # 连接在柜执行后中断：保留 in_progress，凭同号重发收敛。
                    conn.commit()
                    return 202, {
                        "request_id": request_id,
                        "status": "in_progress",
                        "reason": "柜可能已执行但回复丢失: %s；请用同一 request_id 重发" % exc,
                        **logical,
                    }
                if status >= 400:
                    return finish("rejected", 502, {
                        "request_id": request_id, "status": "failed",
                        "reason": "目的柜返回 HTTP %s" % status, **logical,
                    })

                # 只有实存且对得上校验内容时，新副本才计入账面。
                try:
                    confirm = self._fetch_shard(base_url, recording_id, shard_type)
                except Exception as exc:
                    return finish("rejected", 502, {
                        "request_id": request_id, "status": "failed",
                        "reason": "写入后无法回读核实: %s" % exc, **logical,
                    })
                if shards.sha256_hex(confirm) != expect["checksum"]:
                    return finish("rejected", 502, {
                        "request_id": request_id, "status": "failed",
                        "reason": "写入后回读校验值不符", **logical,
                    })
                return finish("completed", 200, {
                    "request_id": request_id,
                    "status": "completed",
                    "source": source,
                    **logical,
                }, register_copy=True)
            finally:
                conn.close()

    # ---------------- 退架 ----------------
    def _retirement_excluded(self, conn):
        """所有已发有效许可涉及的柜（无论已执行与否，永久占用这次退架）。"""
        return {
            r["cabinet_id"]
            for r in conn.execute("SELECT DISTINCT cabinet_id FROM permits").fetchall()
        }

    def _evaluate_recording(self, conn, recording_id: str, target: str, excluded: set):
        """核对单份录音是否满足退架冗余条件。"""
        remove = excluded | {target}
        verified, problems = self._verified_copies(conn, recording_id, remove)
        available_types = set(verified)
        result = {
            "recording_id": recording_id,
            "available_shard_types": sorted(available_types),
            "verified_copies": {k: sorted(v) for k, v in verified.items()},
            "problems": problems,
            "ok": True,
            "reasons": [],
        }
        if len(available_types) < 2:
            result["ok"] = False
            result["reasons"].append(
                "扣除拟退柜与已许可柜后，只剩 %d 种经校验分片（%s），不足两种"
                % (len(available_types), sorted(available_types))
            )
        # 再去掉任一剩余柜：只有当某柜是某分片种类的“唯一”经校验持有者时，
        # 失去它才会让该种类彻底消失（同柜多片不算互相独立的柜）。
        for stype, cabs in verified.items():
            if len(cabs) == 1:
                sole = cabs[0]
                result["ok"] = False
                result["reasons"].append(
                    "柜 %s 是分片 %s 的唯一经校验持有者，再失去该柜将不足两种分片"
                    % (sole, stype)
                )
        return result

    def retirement(self, payload: dict) -> tuple:
        request_id = payload.get("request_id")
        if not request_id:
            raise ValueError("退架申请必须带稳定编号 request_id")
        target = payload.get("cabinet_id")
        logical = {"cabinet_id": target}
        h = content_hash(logical)
        # 整个退架核算在一把全局锁内串行：并发退架逐一处理，绝不会共用同一份
        # 冗余。这里的 HTTP 只访问柜做只读核验，柜不会回呼后端，因此不会自死锁；
        # 真正会触发柜回呼的删除动作在 execute_permit 里、且放在锁外。
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute(
                    "SELECT 1 FROM cabinets WHERE cabinet_id=?", (target,)
                ).fetchone():
                    raise NotFoundError("未登记的柜: %s" % target)
                existing = conn.execute(
                    "SELECT * FROM requests WHERE request_id=?", (request_id,)
                ).fetchone()
                if existing:
                    if existing["content_hash"] != h:
                        raise ConflictError(
                            "请求编号 %s 已用于不同内容的退架申请，同号改内容拒绝"
                            % request_id
                        )
                    if existing["status"] in ("completed", "rejected"):
                        return existing["http_status"] or 200, json.loads(
                            existing["response_json"]
                        )
                else:
                    conn.execute(
                        "INSERT INTO requests(request_id, kind, content_hash, content_json,"
                        " status, created_at, updated_at) VALUES (?, 'retirement', ?, ?, "
                        "'in_progress', ?, ?)",
                        (request_id, h, json.dumps(logical, ensure_ascii=False),
                         now_iso(), now_iso()),
                    )

                excluded = self._retirement_excluded(conn)
                if target in excluded:
                    response = {
                        "request_id": request_id,
                        "cabinet_id": target,
                        "status": "rejected",
                        "blocked_recordings": [],
                        "reason": "该柜已持有有效退架许可，许可永久占用，不能重复申请",
                    }
                    conn.execute(
                        "UPDATE requests SET status='rejected', http_status=409, "
                        "response_json=?, updated_at=? WHERE request_id=?",
                        (json.dumps(response, ensure_ascii=False), now_iso(), request_id),
                    )
                    self._log(conn, "retirement_rejected", response)
                    conn.commit()
                    return 409, response

                affected = [
                    r["recording_id"]
                    for r in conn.execute(
                        "SELECT DISTINCT recording_id FROM copies WHERE cabinet_id=? "
                        "ORDER BY recording_id",
                        (target,),
                    ).fetchall()
                ]
                evaluations = [
                    self._evaluate_recording(conn, rid, target, excluded)
                    for rid in affected
                ]
                blocked = [e for e in evaluations if not e["ok"]]

                if blocked:
                    response = {
                        "request_id": request_id,
                        "cabinet_id": target,
                        "status": "rejected",
                        "blocked_recordings": blocked,
                        "checked_recordings": [e["recording_id"] for e in evaluations],
                    }
                    conn.execute(
                        "UPDATE requests SET status='rejected', http_status=409, "
                        "response_json=?, updated_at=? WHERE request_id=?",
                        (json.dumps(response, ensure_ascii=False), now_iso(), request_id),
                    )
                    self._log(conn, "retirement_rejected",
                              {"request_id": request_id, "cabinet_id": target,
                               "blocked": [b["recording_id"] for b in blocked]})
                    conn.commit()
                    return 409, response

                permit_id = "permit-%s" % uuid.uuid4().hex
                items = conn.execute(
                    "SELECT DISTINCT recording_id, shard_type FROM copies "
                    "WHERE cabinet_id=? ORDER BY recording_id, shard_type",
                    (target,),
                ).fetchall()
                conn.execute(
                    "INSERT INTO permits(permit_id, cabinet_id, request_id, status, "
                    "detail_json, created_at) VALUES (?, ?, ?, 'issued', ?, ?)",
                    (permit_id, target, request_id,
                     json.dumps({"evaluations": evaluations}, ensure_ascii=False),
                     now_iso()),
                )
                for item in items:
                    conn.execute(
                        "INSERT INTO permit_items(permit_id, recording_id, shard_type) "
                        "VALUES (?, ?, ?)",
                        (permit_id, item["recording_id"], item["shard_type"]),
                    )
                response = {
                    "request_id": request_id,
                    "cabinet_id": target,
                    "status": "permit_issued",
                    "permit_id": permit_id,
                    "items": [dict(i) for i in items],
                    "checked_recordings": [e["recording_id"] for e in evaluations],
                }
                conn.execute(
                    "UPDATE requests SET status='completed', http_status=200, "
                    "response_json=?, updated_at=? WHERE request_id=?",
                    (json.dumps(response, ensure_ascii=False), now_iso(), request_id),
                )
                self._log(conn, "permit_issued",
                          {"permit_id": permit_id, "cabinet_id": target,
                           "request_id": request_id,
                           "items": len(items)})
                conn.commit()
                return 200, response
            finally:
                conn.close()

    def verify_permit(self, cabinet_id: str, recording_id: str,
                      shard_type: str, permit_id: str) -> dict:
        """供柜在删除前回呼核验（只读，使用独立连接，避免与执行线程互锁）。"""
        conn = self._connect()
        try:
            permit = conn.execute(
                "SELECT * FROM permits WHERE permit_id=?", (permit_id,)
            ).fetchone()
            if not permit or permit["cabinet_id"] != cabinet_id:
                return {"valid": False, "reason": "许可不存在或不属于该柜"}
            item = conn.execute(
                "SELECT 1 FROM permit_items WHERE permit_id=? AND recording_id=? "
                "AND shard_type=?",
                (permit_id, recording_id, shard_type),
            ).fetchone()
            if not item:
                return {"valid": False, "reason": "许可不含该档案分片"}
            return {"valid": True, "permit_id": permit_id, "status": permit["status"]}
        finally:
            conn.close()

    def execute_permit(self, permit_id: str, verify_base_url: str) -> dict:
        """通知持许可的柜清除分片，并回写执行结果。可重复调用。

        柜在删除前会同步回呼本服务核验许可：HTTP 通讯期间不能持有全局锁，
        否则回呼线程等锁、执行线程等柜响应，形成自死锁。因此分三段：
        锁内读清单 -> 锁外逐柜通讯 -> 锁内短事务回写结果。
        """
        with self.lock:
            conn = self._connect()
            try:
                permit = conn.execute(
                    "SELECT * FROM permits WHERE permit_id=?", (permit_id,)
                ).fetchone()
                if not permit:
                    raise NotFoundError("许可不存在: %s" % permit_id)
                base_url = self._cabinet_url(conn, permit["cabinet_id"])
                items = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM permit_items WHERE permit_id=? "
                        "ORDER BY recording_id, shard_type",
                        (permit_id,),
                    ).fetchall()
                ]
                cabinet_id = permit["cabinet_id"]
            finally:
                conn.close()

        # 锁外通讯：柜的核验回呼可以正常进入本服务。
        results = []
        all_ok = True
        for item in items:
            try:
                status, body, _ = client.http_post(
                    base_url.rstrip("/") + "/delete",
                    {
                        "recording": item["recording_id"],
                        "type": item["shard_type"],
                        "permit": permit_id,
                        "verify": verify_base_url.rstrip("/") + "/permits/verify",
                    },
                    timeout=CABINET_TIMEOUT,
                )
            except Exception as exc:
                all_ok = False
                results.append({**item, "ok": False, "error": str(exc)})
                continue
            if status >= 400:
                all_ok = False
                results.append({
                    **item, "ok": False,
                    "error": "HTTP %s %s" % (status, body[:200].decode("utf-8", "replace")),
                })
                continue
            results.append({**item, "ok": True})

        # 通讯全部结束后，锁内用短事务回写账面与许可状态。
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for r in results:
                    if not r["ok"]:
                        continue
                    # 柜已删除 -> 账面副本同步移除，该柜此后永远不会再计入可用依据。
                    conn.execute(
                        "DELETE FROM copies WHERE recording_id=? AND shard_type=? "
                        "AND cabinet_id=?",
                        (r["recording_id"], r["shard_type"], cabinet_id),
                    )
                if all_ok:
                    conn.execute(
                        "UPDATE permits SET status='executed', executed_at=? "
                        "WHERE permit_id=?",
                        (now_iso(), permit_id),
                    )
                    self._log(conn, "permit_executed",
                              {"permit_id": permit_id, "cabinet_id": cabinet_id})
                else:
                    self._log(conn, "permit_execution_partial",
                              {"permit_id": permit_id, "failures": [
                                  r for r in results if not r["ok"]]})
                conn.commit()
            finally:
                conn.close()
        return {
            "permit_id": permit_id,
            "cabinet_id": cabinet_id,
            "status": "executed" if all_ok else "partial",
            "results": results,
        }

    # ---------------- 恢复下载 ----------------
    def download(self, recording_id: str) -> tuple:
        conn = self._connect()
        try:
            rec = conn.execute(
                "SELECT * FROM recordings WHERE recording_id=?", (recording_id,)
            ).fetchone()
            if not rec:
                raise NotFoundError("未登记的录音: %s" % recording_id)
            verified, problems = self._verified_copies(conn, recording_id)
        finally:
            conn.close()
        if len(verified) < 2:
            raise ConflictError(
                "无法恢复：经校验可用的分片种类 %s 不足两种；问题明细: %s"
                % (sorted(verified), problems)
            )
        # 每种分片取一个完好副本即可。
        available = {}
        chosen = {}
        conn = self._connect()
        try:
            for stype, cabs in verified.items():
                base_url = self._cabinet_url(conn, cabs[0])
                available[stype] = self._fetch_shard(base_url, recording_id, stype)
                chosen[stype] = cabs[0]
        finally:
            conn.close()
        data = shards.reconstruct(available, rec["length"])
        if len(data) != rec["length"] or shards.sha256_hex(data) != rec["checksum"]:
            raise ConflictError("重建后的整体长度/校验值与登记不符，拒绝返回")
        return data, {
            "recording_id": recording_id,
            "length": len(data),
            "checksum": rec["checksum"],
            "used_copies": chosen,
            "skipped_problems": problems,
        }

    # ---------------- 查询 ----------------
    def placement(self, recording_id: str) -> dict:
        conn = self._connect()
        try:
            rec = conn.execute(
                "SELECT * FROM recordings WHERE recording_id=?", (recording_id,)
            ).fetchone()
            if not rec:
                raise NotFoundError("未登记的录音: %s" % recording_id)
            verified, problems = self._verified_copies(conn, recording_id)
            copies = [
                dict(r)
                for r in conn.execute(
                    "SELECT shard_type, cabinet_id, checksum, length, request_id "
                    "FROM copies WHERE recording_id=? ORDER BY shard_type, cabinet_id",
                    (recording_id,),
                ).fetchall()
            ]
            live_ok = set()
            for stype, cabs in verified.items():
                live_ok.update((stype, c) for c in cabs)
            for c in copies:
                c["live_verified"] = (c["shard_type"], c["cabinet_id"]) in live_ok
            return {
                "recording_id": recording_id,
                "length": rec["length"],
                "checksum": rec["checksum"],
                "copies": copies,
                "problems": problems,
            }
        finally:
            conn.close()

    def list_requests(self, kind: str, request_id: str = None):
        conn = self._connect()
        try:
            sql = "SELECT * FROM requests WHERE kind=?"
            params = [kind]
            if request_id:
                sql += " AND request_id=?"
                params.append(request_id)
            sql += " ORDER BY created_at"
            out = []
            for r in conn.execute(sql, params).fetchall():
                item = dict(r)
                if item.get("response_json"):
                    item["response"] = json.loads(item["response_json"])
                del item["response_json"]
                out.append(item)
            return out
        finally:
            conn.close()

    def list_permits(self):
        conn = self._connect()
        try:
            out = []
            for p in conn.execute(
                "SELECT * FROM permits ORDER BY created_at"
            ).fetchall():
                d = dict(p)
                d["items"] = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT recording_id, shard_type FROM permit_items WHERE permit_id=?",
                        (p["permit_id"],),
                    ).fetchall()
                ]
                out.append(d)
            return out
        finally:
            conn.close()

    def list_cabinets(self):
        conn = self._connect()
        try:
            out = []
            for r in conn.execute(
                "SELECT cabinet_id, base_url, registered_at FROM cabinets ORDER BY cabinet_id"
            ).fetchall():
                d = dict(r)
                d["reachable"] = self._cabinet_health(r["base_url"])
                out.append(d)
            return out
        finally:
            conn.close()

    def register_cabinet(self, cabinet_id: str, base_url: str) -> dict:
        if not cabinet_id or not base_url:
            raise ValueError("cabinet_id 与 base_url 均必填")
        if not self._cabinet_health(base_url):
            raise ConflictError("柜 %s 健康检查失败，无法登记" % base_url)
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                old = conn.execute(
                    "SELECT * FROM cabinets WHERE cabinet_id=?", (cabinet_id,)
                ).fetchone()
                if old:
                    if old["base_url"] != base_url:
                        raise ConflictError(
                            "柜编号 %s 已登记为 %s，同号改地址拒绝" % (cabinet_id, old["base_url"])
                        )
                    return {"status": "already_registered", "cabinet_id": cabinet_id,
                            "base_url": base_url}
                dup = conn.execute(
                    "SELECT cabinet_id FROM cabinets WHERE base_url=?", (base_url,)
                ).fetchone()
                if dup:
                    raise ConflictError("地址 %s 已登记为柜 %s" % (base_url, dup["cabinet_id"]))
                conn.execute(
                    "INSERT INTO cabinets(cabinet_id, base_url, registered_at) "
                    "VALUES (?, ?, ?)",
                    (cabinet_id, base_url, now_iso()),
                )
                self._log(conn, "cabinet_registered",
                          {"cabinet_id": cabinet_id, "base_url": base_url})
                conn.commit()
                return {"status": "registered", "cabinet_id": cabinet_id,
                        "base_url": base_url}
            finally:
                conn.close()

    def events(self):
        conn = self._connect()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT 200"
            ).fetchall()]
        finally:
            conn.close()

    def recording_meta(self, recording_id: str):
        conn = self._connect()
        try:
            rec = conn.execute(
                "SELECT recording_id, length, checksum, created_at FROM recordings "
                "WHERE recording_id=?",
                (recording_id,),
            ).fetchone()
            if not rec:
                raise NotFoundError("未登记的录音: %s" % recording_id)
            return dict(rec)
        finally:
            conn.close()


class ConflictError(Exception):
    pass


class NotFoundError(Exception):
    pass


def make_handler(backend: ArchiveBackend, public_base_url: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SoundArchive/1.0"

        def log_message(self, fmt, *args):
            pass

        def _json(self, code: int, payload) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length) if length else b""

        def _json_body(self) -> dict:
            raw = self._body()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def _handle(self, method: str, path: str, qs: dict):
            b = backend
            if method == "GET" and path == "/health":
                self._json(200, {"status": "ok"})
            elif method == "GET" and path == "/cabinets":
                self._json(200, {"cabinets": b.list_cabinets()})
            elif method == "POST" and path == "/cabinets":
                p = self._json_body()
                self._json(200, b.register_cabinet(p["cabinet_id"], p["base_url"]))
            elif method == "POST" and path == "/recordings":
                rid = self.headers["X-Recording-Id"]
                code, resp = 200, b.register_recording(rid, self._body())
                self._json(code, resp)
            elif method == "GET" and path.startswith("/recordings/"):
                parts = path.strip("/").split("/")
                rid = parts[1]
                if len(parts) == 2:
                    self._json(200, b.recording_meta(rid))
                elif len(parts) == 3 and parts[2] == "download":
                    data, meta = b.download(rid)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-Recording-Checksum", meta["checksum"])
                    self.send_header(
                        "X-Recovery-Source",
                        json.dumps(meta["used_copies"], ensure_ascii=False),
                    )
                    self.end_headers()
                    self.wfile.write(data)
                elif len(parts) == 3 and parts[2] == "placement":
                    self._json(200, b.placement(rid))
                else:
                    self._json(404, {"error": "未知路径"})
            elif method == "POST" and path == "/supplements":
                code, resp = b.supplement(self._json_body())
                self._json(code, resp)
            elif method == "GET" and path == "/supplements":
                self._json(200, {"requests": b.list_requests(
                    "supplement", qs.get("request_id", [None])[0])})
            elif method == "POST" and path == "/retirements":
                code, resp = b.retirement(self._json_body())
                self._json(code, resp)
            elif method == "GET" and path == "/retirements":
                self._json(200, {"requests": b.list_requests(
                    "retirement", qs.get("request_id", [None])[0])})
            elif method == "POST" and path == "/retirements/execute":
                p = self._json_body()
                # 优先用服务实例上绑定后的真实地址（端口 0 动态分配时尤为关键），
                # 其次才用启动时显式给出的 public_base_url。
                base = getattr(self.server, "public_base_url", None) or public_base_url
                self._json(200, b.execute_permit(p["permit_id"], base))
            elif method == "GET" and path == "/permits":
                self._json(200, {"permits": b.list_permits()})
            elif method == "GET" and path == "/permits/verify":
                self._json(200, b.verify_permit(
                    qs.get("cabinet", [""])[0],
                    qs.get("recording", [""])[0],
                    qs.get("type", [""])[0],
                    qs.get("permit", [""])[0],
                ))
            elif method == "GET" and path == "/events":
                self._json(200, {"events": b.events()})
            else:
                self._json(404, {"error": "未知路径: %s %s" % (method, path)})

        def do_GET(self):
            parsed = urlparse(self.path)
            self._dispatch("GET", parsed)

        def do_POST(self):
            parsed = urlparse(self.path)
            self._dispatch("POST", parsed)

        def _dispatch(self, method, parsed):
            try:
                self._handle(method, parsed.path, parse_qs(parsed.query))
            except ConflictError as exc:
                self._json(409, {"error": str(exc)})
            except NotFoundError as exc:
                self._json(404, {"error": str(exc)})
            except (ValueError, KeyError) as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:  # 兜底，避免连接挂死
                self._json(500, {"error": "内部错误: %r" % exc})

    return Handler


def serve(db_path: str, host: str, port: int, public_url: str = None) -> ThreadingHTTPServer:
    backend = ArchiveBackend(db_path)
    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((host, port), make_handler(backend, public_url or ""))
    httpd.timeout = 5
    httpd.backend = backend
    # 绑定后按真实监听地址生成回呼基址；显式 public_url 仍可覆盖（容器/代理场景）。
    bound_host, bound_port = httpd.server_address
    httpd.public_base_url = public_url or "http://%s:%d" % (bound_host, bound_port)
    return httpd


def main(argv=None):
    parser = argparse.ArgumentParser(description="声音档案馆管理后端")
    parser.add_argument("--db", default="data/archive.db")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--public-url", default=None,
                        help="柜回呼核验许可时使用的后端地址，默认按 host/port 拼接")
    args = parser.parse_args(argv)
    httpd = serve(args.db, args.host, args.port, args.public_url)
    print("管理后端监听 http://%s:%d ，数据库 %s" % (args.host, args.port, args.db))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
