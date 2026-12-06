"""声音档案馆管理后端（本机 HTTP + SQLite）。

职责：
* 登记录音（不可变档案编号、原始长度、整体校验值）与三种分片的期望校验值；
* 初次把三个分片分别存入不同柜，处理补存（稳定编号、幂等、可由现存分片重建）；
* 整柜退架许可：按“再坏任一剩余柜仍有至少两种经校验分片”的冗余规则核算；
* 下载恢复：跳过损坏/不可读分片，用至少两种分片重建并核对原始字节；
* 展陈服务：权利人/有编号许可管理、节目发布（档案校验 + WAV 格式检查）、
  按当前授权视图混音的公众播放（单一字节范围、强 ETag、If-Range）、溯源查询；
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

from . import client, collab, exhibition, shards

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
-- 展陈服务：权利人名单（首次成功发布后固定）
CREATE TABLE IF NOT EXISTS rights_holders (
    recording_id TEXT NOT NULL,
    holder       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (recording_id, holder)
);
CREATE TABLE IF NOT EXISTS rights_frozen (
    recording_id TEXT PRIMARY KEY,
    frozen_at    TEXT NOT NULL
);
-- 有编号许可：覆盖某录音的一个样本区间；撤回永久生效（revoked_at 非空）
CREATE TABLE IF NOT EXISTS licenses (
    license_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    recording_id TEXT NOT NULL,
    holder       TEXT NOT NULL,
    start_sample INTEGER NOT NULL,
    end_sample   INTEGER NOT NULL,
    created_at   TEXT NOT NULL,
    revoked_at   TEXT
);
-- 节目版次与片段；片段 PCM 落盘于 programs/ 目录，柜离线/重启后仍可播
CREATE TABLE IF NOT EXISTS program_versions (
    version_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    published_at    TEXT NOT NULL,
    program_samples INTEGER NOT NULL,
    segment_count   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS program_segments (
    version_id    INTEGER NOT NULL,
    seg_index     INTEGER NOT NULL,
    recording_id  TEXT NOT NULL,
    source_start  INTEGER NOT NULL,
    source_end    INTEGER NOT NULL,
    program_start INTEGER NOT NULL,
    pcm_file      TEXT NOT NULL,
    PRIMARY KEY (version_id, seg_index)
);
-- 发布生效时已有且有效的许可快照：每版只采用这些许可
CREATE TABLE IF NOT EXISTS version_licenses (
    version_id INTEGER NOT NULL,
    license_id INTEGER NOT NULL,
    PRIMARY KEY (version_id, license_id)
);
CREATE TABLE IF NOT EXISTS program_meta (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    current_version INTEGER
);
-- 永久除藏办理单：一份档案全馆只此一单；受理后永久停止下载/入藏/补存/新节目采用
CREATE TABLE IF NOT EXISTS deaccessions (
    request_id    TEXT PRIMARY KEY,
    recording_id  TEXT NOT NULL UNIQUE,    -- 同一档案不能重复立单
    status        TEXT NOT NULL,           -- accepted | completed
    accepted_at   TEXT NOT NULL,
    completed_at  TEXT,
    cabinets_json TEXT NOT NULL,           -- 受理时已登记柜清单快照
    detail_json   TEXT                     -- 最近一轮结案核实明细
);
-- 除藏删除授权：每办理单每柜一张；柜删除前回呼 /deaccessions/verify 核验身份与授权
CREATE TABLE IF NOT EXISTS deaccession_permits (
    permit_id   TEXT PRIMARY KEY,
    request_id  TEXT NOT NULL,
    cabinet_id  TEXT NOT NULL,
    status      TEXT NOT NULL,             -- issued | executed
    created_at  TEXT NOT NULL,
    executed_at TEXT,
    UNIQUE (request_id, cabinet_id)
);
-- ================= 协作审听：稿件版本 DAG =================
-- 稿件版本：不可变；单父（另存）或双父（合稿），整体构成 DAG。
CREATE TABLE IF NOT EXISTS script_versions (
    version_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL,
    parent_a     INTEGER,                  -- 另存时的唯一父版；合稿时为两版之一
    parent_b     INTEGER,                  -- 仅合稿非空
    merge_base   INTEGER,                  -- 仅合稿非空：指定的最近共同底稿
    origin       TEXT NOT NULL,            -- save | merge
    note         TEXT,
    merge_request_id TEXT                  -- 合稿办理单号（幂等重放）
);
-- 稿件片段：seg_id 全局自增，整份稿修订历史中不重复分配、永不复用；
-- 同一编号在引用它的每个版本各有一行，删除只意味着新版本不再引用该编号。
CREATE TABLE IF NOT EXISTS script_segments (
    row_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    seg_id        INTEGER NOT NULL,
    version_id    INTEGER NOT NULL,
    seg_index     INTEGER NOT NULL,
    recording_id  TEXT NOT NULL,
    source_start  INTEGER NOT NULL,
    source_end    INTEGER NOT NULL,
    program_start INTEGER NOT NULL,
    UNIQUE (version_id, seg_index)
);
CREATE INDEX IF NOT EXISTS idx_script_segments_version
    ON script_segments(version_id);
CREATE INDEX IF NOT EXISTS idx_script_segments_seg
    ON script_segments(seg_id);
-- 全局片段编号分配序列（编号在整份稿修订历史中不重复、不复用）。
CREATE TABLE IF NOT EXISTS script_segment_seq (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_seg_id INTEGER NOT NULL
);
-- 审听意见：对某版节目长度内的样本区间签署，可按编号撤回；只针对剪辑编排。
CREATE TABLE IF NOT EXISTS script_reviews (
    review_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id     INTEGER NOT NULL,
    start_sample   INTEGER NOT NULL,
    end_sample     INTEGER NOT NULL,
    signed_at      TEXT NOT NULL,
    revoked_at     TEXT
);
-- 转正单：办理单号全档唯一；同号同稿重送得原结果，同号换稿拒绝。
CREATE TABLE IF NOT EXISTS promotions (
    request_id     TEXT PRIMARY KEY,
    draft_version  INTEGER NOT NULL,
    status         TEXT NOT NULL,          -- completed | rejected
    public_version INTEGER,
    created_at     TEXT NOT NULL,
    response_json  TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def content_hash(content: dict) -> str:
    return shards.sha256_hex(
        json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )


def _require_int(name: str, value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("%s 必须是整数" % name)
    return value


def _read_slice(path: str, offset: int, length: int) -> bytes:
    """按需读取片段文件中的一块（播放时只读响应涉及的音频块）。"""
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(length)
    if len(data) != length:
        raise RuntimeError("节目片段文件缺失或损坏: %s" % path)
    return data


def _parse_single_range(header: str, total: int):
    """解析单一 HTTP 字节范围。

    返回 (start, end_exclusive)；None 表示忽略该头（按无 Range 处理）；
    "unsatisfiable" 表示语法有效但无法满足（-> 416）。
    """
    if not header or not header.startswith("bytes="):
        return None
    spec = header[len("bytes="):].strip()
    if "," in spec or "-" not in spec:
        return None  # 只支持单一范围；多范围/无法解析时按无 Range 处理
    a, _, b = spec.partition("-")
    a, b = a.strip(), b.strip()
    try:
        if not a:
            n = int(b)
            if n <= 0:
                return "unsatisfiable"
            return (max(total - n, 0), total)
        start = int(a)
        if start < 0:
            return None
        if start >= total:
            return "unsatisfiable"
        end = total if not b else min(int(b) + 1, total)
        if end <= start:
            return "unsatisfiable"
        return (start, end)
    except ValueError:
        return None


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
            conn.execute(
                "INSERT OR IGNORE INTO program_meta(id, current_version) VALUES (1, NULL)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO script_segment_seq(id, next_seg_id) "
                "VALUES (1, 1)"
            )
            # 旧库迁移：公开版片段补登其在稿件修订历史中的片段编号
            # （直接发布的旧版没有对应稿件，值为 NULL）。
            cols = [r["name"] for r in conn.execute(
                "PRAGMA table_info(program_segments)").fetchall()]
            if "seg_id" not in cols:
                conn.execute(
                    "ALTER TABLE program_segments ADD COLUMN seg_id INTEGER"
                )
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
                if conn.execute(
                    "SELECT 1 FROM deaccessions WHERE recording_id=?",
                    (recording_id,),
                ).fetchone():
                    raise ConflictError(
                        "档案 %s 已受理永久除藏，停止新的入藏" % recording_id
                    )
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
                # 已受理永久除藏的档案：停止一切补存办理。检查放在幂等重放之前，
                # 保证受理前正在办理的补存（含回复丢失的 in_progress 单）重发时
                # 也不会把已除藏内容写回柜上或重新计入账面。
                if conn.execute(
                    "SELECT 1 FROM deaccessions WHERE recording_id=?",
                    (recording_id,),
                ).fetchone():
                    raise ConflictError(
                        "档案 %s 已受理永久除藏，停止一切补存办理" % recording_id
                    )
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

    # ---------------- 永久除藏 ----------------
    def deaccession(self, payload: dict, verify_base_url: str) -> tuple:
        """受理/继续办理一份录音的永久除藏（办理单制，幂等）。

        * 同号同档重送：继续同一办理单（未结案则再跑一轮结案核实）；
        * 同号改档：409 拒绝；同一档案已有办理单：409 拒绝重复立单；
        * 受理即跑一轮结案核实：全部柜在线且无残留时一单到底直接结案。
        """
        request_id = payload.get("request_id")
        recording_id = payload.get("recording_id")
        if not request_id or not isinstance(request_id, str):
            raise ValueError("永久除藏必须带稳定办理单号 request_id")
        if not recording_id or not isinstance(recording_id, str):
            raise ValueError("永久除藏必须带档案编号 recording_id")
        # 第一段（锁内）：立单或取原单。
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute(
                    "SELECT 1 FROM recordings WHERE recording_id=?", (recording_id,)
                ).fetchone():
                    raise NotFoundError("未登记的录音: %s" % recording_id)
                row = conn.execute(
                    "SELECT * FROM deaccessions WHERE request_id=?", (request_id,)
                ).fetchone()
                if row:
                    if row["recording_id"] != recording_id:
                        raise ConflictError(
                            "办理单号 %s 已用于档案 %s，同号改档拒绝"
                            % (request_id, row["recording_id"])
                        )
                else:
                    dup = conn.execute(
                        "SELECT request_id FROM deaccessions WHERE recording_id=?",
                        (recording_id,),
                    ).fetchone()
                    if dup:
                        raise ConflictError(
                            "档案 %s 已有除藏办理单 %s，同一档案不能重复立单"
                            % (recording_id, dup["request_id"])
                        )
                    snapshot = [
                        r["cabinet_id"]
                        for r in conn.execute(
                            "SELECT cabinet_id FROM cabinets ORDER BY cabinet_id"
                        ).fetchall()
                    ]
                    conn.execute(
                        "INSERT INTO deaccessions(request_id, recording_id, status, "
                        "accepted_at, cabinets_json) VALUES (?, ?, 'accepted', ?, ?)",
                        (request_id, recording_id, now_iso(),
                         json.dumps(snapshot, ensure_ascii=False)),
                    )
                    self._log(conn, "deaccession_accepted", {
                        "request_id": request_id,
                        "recording_id": recording_id,
                        "cabinets": snapshot,
                    })
                    row = conn.execute(
                        "SELECT * FROM deaccessions WHERE request_id=?", (request_id,)
                    ).fetchone()
                status = row["status"]
                conn.commit()
            finally:
                conn.close()
        if status == "completed":
            # 同号同档重送：已结案的直接返回结案结果，不再触动柜。
            return 200, self.get_deaccession(request_id)
        # 第二段：跑一轮结案核实（柜通讯在锁外，可重入）。
        return 200, self._deaccession_round(request_id, verify_base_url)

    def _deaccession_round(self, request_id: str, verify_base_url: str) -> dict:
        """结案核实的一轮：逐柜确认该档案分片已清除 + 清除馆内素材。

        可重入：柜失联、删除执行后未回包、服务重启后，凭同一办理单重跑本过程
        即可继续。只有柜明确回报「该档案已无分片」才计为已确认——账面有无副本、
        柜是否超时都不作为已清除的依据。
        """
        # 第一段（锁内）：读单、为每个待核实柜备好删除授权、取出素材清单。
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM deaccessions WHERE request_id=?", (request_id,)
                ).fetchone()
                if not row:
                    raise NotFoundError("除藏办理单不存在: %s" % request_id)
                if row["status"] == "completed":
                    result = self._deaccession_response(dict(row))
                    conn.commit()
                    return result
                recording_id = row["recording_id"]
                snapshot = set(json.loads(row["cabinets_json"]))
                cabinets = {
                    r["cabinet_id"]: r["base_url"]
                    for r in conn.execute(
                        "SELECT cabinet_id, base_url FROM cabinets"
                    ).fetchall()
                }
                # 受理时已登记的每个柜都要核实；受理后新登记的柜一并核实（更保守，
                # 绝不因柜清单变化而漏掉可能藏有分片的柜）。
                targets = sorted(snapshot | set(cabinets))
                permits = {}
                for cid in targets:
                    prow = conn.execute(
                        "SELECT permit_id FROM deaccession_permits "
                        "WHERE request_id=? AND cabinet_id=?",
                        (request_id, cid),
                    ).fetchone()
                    if prow:
                        permits[cid] = prow["permit_id"]
                        continue
                    pid = "dpermit-%s" % uuid.uuid4().hex
                    conn.execute(
                        "INSERT INTO deaccession_permits(permit_id, request_id, "
                        "cabinet_id, status, created_at) "
                        "VALUES (?, ?, ?, 'issued', ?)",
                        (pid, request_id, cid, now_iso()),
                    )
                    permits[cid] = pid
                asset_files = [
                    r["pcm_file"]
                    for r in conn.execute(
                        "SELECT DISTINCT pcm_file FROM program_segments "
                        "WHERE recording_id=? ORDER BY pcm_file",
                        (recording_id,),
                    ).fetchall()
                ]
                conn.commit()
            finally:
                conn.close()

        # 第二段（锁外）：逐柜通讯。柜删除前会回呼 /deaccessions/verify 核验
        # 柜身份与删除授权，回呼只读且不进本锁，不会自死锁。
        verify_url = verify_base_url.rstrip("/") + "/deaccessions/verify"
        reports = []
        for cid in targets:
            report = {
                "cabinet_id": cid,
                "permit_id": permits[cid],
                "confirmed": False,
            }
            base = cabinets.get(cid)
            if not base:
                report["note"] = "柜登记已不存在，无法核实"
                reports.append(report)
                continue
            base = base.rstrip("/")
            try:
                listing = client.http_get_json(
                    base + "/shards", {"recording": recording_id},
                    timeout=CABINET_TIMEOUT,
                )
            except Exception as exc:
                report["note"] = "柜不可达，无法核实: %s" % exc
                reports.append(report)
                continue
            # 以柜的实际列表为准：实际写入却因回复丢失未入账的分片也在清除范围。
            found = list(listing.get("shards", []))
            report["found"] = found
            deleted, errors = [], []
            for stype in found:
                try:
                    status, body, _ = client.http_post(
                        base + "/delete",
                        {
                            "recording": recording_id,
                            "type": stype,
                            "permit": permits[cid],
                            "verify": verify_url,
                        },
                        timeout=CABINET_TIMEOUT,
                    )
                    if status >= 400:
                        errors.append("%s: HTTP %s %s" % (
                            stype, status, body[:120].decode("utf-8", "replace")))
                    else:
                        deleted.append(stype)
                except Exception as exc:
                    # 执行后未回包：不作为失败定论，下面的复核列表给出结论。
                    errors.append("%s: %s" % (stype, exc))
            if deleted:
                report["deleted"] = deleted
            if errors:
                report["delete_errors"] = errors
            # 复核：只有柜明确回报「该档案已无分片」才确认。
            try:
                relist = client.http_get_json(
                    base + "/shards", {"recording": recording_id},
                    timeout=CABINET_TIMEOUT,
                )
                remaining = list(relist.get("shards", []))
            except Exception as exc:
                remaining = None
                report["note"] = "删除后复核失败: %s" % exc
            if remaining is not None:
                report["remaining"] = remaining
                report["confirmed"] = not remaining
            reports.append(report)

        # 馆内素材：清除这份录音的节目片段及办理中产生的副本（.tmp 残留）。
        # 只动这一份录音的文件，其他录音的素材与可播放版次不受影响。
        pdir = self._programs_dir()
        removed, asset_errors = [], []
        for fname in asset_files:
            for path in (os.path.join(pdir, fname),
                         os.path.join(pdir, fname + ".tmp")):
                try:
                    os.remove(path)
                    removed.append(os.path.basename(path))
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    asset_errors.append("%s: %s" % (fname, exc))
        assets = {
            "cleared": not asset_errors,
            "files": asset_files,
            "removed": removed,
            "errors": asset_errors,
        }

        # 第三段（锁内）：回写核实结果；全部柜确认且素材清除才实际结案。
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for report in reports:
                    if not report["confirmed"]:
                        continue
                    cid = report["cabinet_id"]
                    # 柜已确认无分片 -> 账面副本同步移除（含退架许可未清空的柜）。
                    conn.execute(
                        "DELETE FROM copies WHERE recording_id=? AND cabinet_id=?",
                        (recording_id, cid),
                    )
                    conn.execute(
                        "UPDATE deaccession_permits SET status='executed', "
                        "executed_at=? WHERE permit_id=?",
                        (now_iso(), report["permit_id"]),
                    )
                all_confirmed = all(r["confirmed"] for r in reports)
                done = all_confirmed and assets["cleared"]
                detail = {
                    "round_at": now_iso(),
                    "cabinets": reports,
                    "assets": assets,
                }
                if done:
                    conn.execute(
                        "UPDATE deaccessions SET status='completed', completed_at=?, "
                        "detail_json=? WHERE request_id=?",
                        (now_iso(), json.dumps(detail, ensure_ascii=False),
                         request_id),
                    )
                    self._log(conn, "deaccession_completed", {
                        "request_id": request_id, "recording_id": recording_id,
                    })
                else:
                    conn.execute(
                        "UPDATE deaccessions SET detail_json=? WHERE request_id=?",
                        (json.dumps(detail, ensure_ascii=False), request_id),
                    )
                    self._log(conn, "deaccession_pending", {
                        "request_id": request_id,
                        "recording_id": recording_id,
                        "pending_cabinets": [
                            r["cabinet_id"] for r in reports if not r["confirmed"]
                        ],
                        "assets_cleared": assets["cleared"],
                    })
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM deaccessions WHERE request_id=?", (request_id,)
                ).fetchone()
                return self._deaccession_response(dict(row))
            finally:
                conn.close()

    def _deaccession_response(self, row: dict) -> dict:
        """办理单对外视图：可区分已受理 / 仍待确认的柜或素材 / 实际结案。"""
        detail = json.loads(row["detail_json"]) if row.get("detail_json") else None
        if detail:
            cabinets = detail["cabinets"]
            pending_cabs = [
                c["cabinet_id"] for c in cabinets if not c.get("confirmed")
            ]
            assets = detail["assets"]
            pending_assets = not assets.get("cleared")
        else:
            # 尚未跑过任何一轮（理论上受理即跑，这里兜底）：全部快照柜待确认。
            cabinets = []
            pending_cabs = sorted(json.loads(row["cabinets_json"]))
            assets = {"cleared": False, "files": [], "removed": [], "errors": []}
            pending_assets = True
        return {
            "request_id": row["request_id"],
            "recording_id": row["recording_id"],
            "status": row["status"],
            "accepted_at": row["accepted_at"],
            "completed_at": row["completed_at"],
            "cabinets_at_acceptance": sorted(json.loads(row["cabinets_json"])),
            "pending": {
                "cabinets": pending_cabs,
                "program_assets": pending_assets,
            },
            "cabinets": cabinets,
            "assets": assets,
        }

    def get_deaccession(self, request_id: str) -> dict:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM deaccessions WHERE request_id=?", (request_id,)
            ).fetchone()
            if not row:
                raise NotFoundError("除藏办理单不存在: %s" % request_id)
            return self._deaccession_response(dict(row))
        finally:
            conn.close()

    def list_deaccessions(self, request_id=None, recording_id=None):
        conn = self._connect()
        try:
            sql = "SELECT * FROM deaccessions"
            clauses, params = [], []
            if request_id:
                clauses.append("request_id=?")
                params.append(request_id)
            if recording_id:
                clauses.append("recording_id=?")
                params.append(recording_id)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY accepted_at"
            return [
                self._deaccession_response(dict(r))
                for r in conn.execute(sql, params).fetchall()
            ]
        finally:
            conn.close()

    def verify_deaccession_permit(self, cabinet_id: str, recording_id: str,
                                  shard_type: str, permit_id: str) -> dict:
        """供柜在除藏删除前回呼核验（只读，使用独立连接，避免与结案线程互锁）。

        核验三点：授权真实存在且属于该柜（柜的身份）、授权对应办理单的档案
        正是本次删除对象（删除范围只到这份档案）、分片种类合法。
        """
        conn = self._connect()
        try:
            permit = conn.execute(
                "SELECT * FROM deaccession_permits WHERE permit_id=?", (permit_id,)
            ).fetchone()
            if not permit or permit["cabinet_id"] != cabinet_id:
                return {"valid": False, "reason": "除藏删除授权不存在或不属于该柜"}
            row = conn.execute(
                "SELECT recording_id FROM deaccessions WHERE request_id=?",
                (permit["request_id"],),
            ).fetchone()
            if not row or row["recording_id"] != recording_id:
                return {
                    "valid": False,
                    "reason": "授权不含该档案（删除范围只到办理单指定的档案）",
                }
            if shard_type not in shards.SHARD_TYPES:
                return {"valid": False, "reason": "未知分片种类"}
            return {
                "valid": True,
                "permit_id": permit_id,
                "request_id": permit["request_id"],
                "permit_status": permit["status"],
            }
        finally:
            conn.close()

    # ---------------- 恢复下载 ----------------
    def download(self, recording_id: str) -> tuple:
        conn = self._connect()
        try:
            rec = conn.execute(
                "SELECT * FROM recordings WHERE recording_id=?", (recording_id,)
            ).fetchone()
            if not rec:
                raise NotFoundError("未登记的录音: %s" % recording_id)
            deacc = conn.execute(
                "SELECT request_id FROM deaccessions WHERE recording_id=?",
                (recording_id,),
            ).fetchone()
            if deacc:
                raise ConflictError(
                    "档案 %s 已按办理单 %s 永久除藏，原件下载永久停止"
                    % (recording_id, deacc["request_id"])
                )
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
            deacc = conn.execute(
                "SELECT request_id, status FROM deaccessions WHERE recording_id=?",
                (recording_id,),
            ).fetchone()
            return {
                "recording_id": recording_id,
                "length": rec["length"],
                "checksum": rec["checksum"],
                "copies": copies,
                "problems": problems,
                "deaccessioned": deacc is not None,
                "deaccession_request_id": deacc["request_id"] if deacc else None,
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

    # ================= 展陈服务 =================
    def _programs_dir(self) -> str:
        """已发布版次的片段 PCM 落盘目录（与数据库同级，柜离线后仍可播）。"""
        d = os.path.join(
            os.path.dirname(os.path.abspath(self.db_path)), "programs"
        )
        os.makedirs(d, exist_ok=True)
        return d

    # ---------------- 权利人与许可 ----------------
    def register_holder(self, recording_id, holder) -> dict:
        if not recording_id or not isinstance(recording_id, str):
            raise ValueError("recording_id 必填")
        if not holder or not isinstance(holder, str):
            raise ValueError("holder 必填")
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute(
                    "SELECT 1 FROM recordings WHERE recording_id=?", (recording_id,)
                ).fetchone():
                    raise NotFoundError("未登记的录音: %s" % recording_id)
                if conn.execute(
                    "SELECT 1 FROM rights_frozen WHERE recording_id=?", (recording_id,)
                ).fetchone():
                    raise ConflictError(
                        "录音 %s 的权利人名单已在首次成功发布后固定，不能再登记新权利人"
                        % recording_id
                    )
                cur = conn.execute(
                    "INSERT OR IGNORE INTO rights_holders(recording_id, holder, "
                    "created_at) VALUES (?, ?, ?)",
                    (recording_id, holder, now_iso()),
                )
                status = "registered" if cur.rowcount else "already_registered"
                self._log(conn, "rights_holder_" + status,
                          {"recording_id": recording_id, "holder": holder})
                conn.commit()
                return {"status": status, "recording_id": recording_id,
                        "holder": holder}
            finally:
                conn.close()

    def rights_info(self, recording_id: str) -> dict:
        if not recording_id:
            raise ValueError("缺少 recording_id")
        conn = self._connect()
        try:
            if not conn.execute(
                "SELECT 1 FROM recordings WHERE recording_id=?", (recording_id,)
            ).fetchone():
                raise NotFoundError("未登记的录音: %s" % recording_id)
            holders = [
                r["holder"]
                for r in conn.execute(
                    "SELECT holder FROM rights_holders WHERE recording_id=? "
                    "ORDER BY holder",
                    (recording_id,),
                ).fetchall()
            ]
            frozen = conn.execute(
                "SELECT frozen_at FROM rights_frozen WHERE recording_id=?",
                (recording_id,),
            ).fetchone()
            licenses = [
                dict(r)
                for r in conn.execute(
                    "SELECT license_id, holder, start_sample, end_sample, created_at, "
                    "revoked_at FROM licenses WHERE recording_id=? ORDER BY license_id",
                    (recording_id,),
                ).fetchall()
            ]
            for lic in licenses:
                lic["active"] = lic["revoked_at"] is None
            return {
                "recording_id": recording_id,
                "frozen": frozen is not None,
                "frozen_at": frozen["frozen_at"] if frozen else None,
                "holders": holders,
                "licenses": licenses,
            }
        finally:
            conn.close()

    def create_license(self, recording_id, holder, start, end) -> dict:
        if not recording_id or not isinstance(recording_id, str):
            raise ValueError("recording_id 必填")
        if not holder or not isinstance(holder, str):
            raise ValueError("holder 必填")
        s0 = _require_int("start", start)
        s1 = _require_int("end", end)
        if s0 < 0 or s1 <= s0:
            raise ValueError("无效区间：许可区间须满足 0 <= start < end（左闭右开）")
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute(
                    "SELECT 1 FROM recordings WHERE recording_id=?", (recording_id,)
                ).fetchone():
                    raise NotFoundError("未登记的录音: %s" % recording_id)
                if not conn.execute(
                    "SELECT 1 FROM rights_holders WHERE recording_id=? AND holder=?",
                    (recording_id, holder),
                ).fetchone():
                    raise ConflictError(
                        "权利人 %s 未登记为录音 %s 的权利人，不能录入许可"
                        % (holder, recording_id)
                    )
                cur = conn.execute(
                    "INSERT INTO licenses(recording_id, holder, start_sample, "
                    "end_sample, created_at) VALUES (?, ?, ?, ?, ?)",
                    (recording_id, holder, s0, s1, now_iso()),
                )
                license_id = cur.lastrowid
                self._log(conn, "license_recorded", {
                    "license_id": license_id, "recording_id": recording_id,
                    "holder": holder, "start": s0, "end": s1,
                })
                conn.commit()
                return {
                    "status": "recorded",
                    "license_id": license_id,
                    "recording_id": recording_id,
                    "holder": holder,
                    "start": s0,
                    "end": s1,
                }
            finally:
                conn.close()

    def revoke_license(self, license_id) -> dict:
        lid = _require_int("license_id", license_id)
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM licenses WHERE license_id=?", (lid,)
                ).fetchone()
                if not row:
                    raise NotFoundError("许可不存在: %s" % lid)
                if row["revoked_at"] is not None:
                    # 撤回是永久的；重复撤回按原结果返回，不产生新的授权视图。
                    return {
                        "status": "already_revoked",
                        "license_id": lid,
                        "revoked_at": row["revoked_at"],
                    }
                ts = now_iso()
                conn.execute(
                    "UPDATE licenses SET revoked_at=? WHERE license_id=?", (ts, lid)
                )
                self._log(conn, "license_revoked", {
                    "license_id": lid,
                    "recording_id": row["recording_id"],
                    "holder": row["holder"],
                })
                conn.commit()
                return {
                    "status": "revoked",
                    "license_id": lid,
                    "revoked_at": ts,
                    "recording_id": row["recording_id"],
                    "holder": row["holder"],
                }
            finally:
                conn.close()

    # ---------------- 发布 ----------------
    def _parse_publish_segments(self, segments):
        """解析并结构校验发布/转正用片段（既有发布路径的片段不带 seg_id）。"""
        if not isinstance(segments, list) or not segments:
            raise ValueError("segments 必须是非空列表")
        parsed = []
        for i, seg in enumerate(segments):
            if not isinstance(seg, dict):
                raise ValueError("第 %d 段不是对象" % i)
            rid = seg.get("recording_id")
            if not rid or not isinstance(rid, str):
                raise ValueError("第 %d 段缺少馆藏编号 recording_id" % i)
            s0 = _require_int("source_start", seg.get("source_start"))
            s1 = _require_int("source_end", seg.get("source_end"))
            ps = _require_int("program_start", seg.get("program_start"))
            if s0 < 0 or s1 <= s0:
                raise ValueError(
                    "第 %d 段源区间无效：须满足 0 <= source_start < source_end"
                    "（左闭右开）" % i
                )
            if ps < 0:
                raise ValueError("第 %d 段节目起点无效：program_start 须 >= 0" % i)
            item = {
                "recording_id": rid,
                "source_start": s0,
                "source_end": s1,
                "program_start": ps,
            }
            if seg.get("seg_id") is not None:
                item["seg_id"] = _require_int("seg_id", seg.get("seg_id"))
            parsed.append(item)
        program_samples = max(
            p["program_start"] + (p["source_end"] - p["source_start"]) for p in parsed
        )
        if program_samples > exhibition.MAX_PROGRAM_SAMPLES:
            raise ValueError(
                "节目长度超出上限 %d 样本" % exhibition.MAX_PROGRAM_SAMPLES
            )
        return parsed, program_samples

    def _publish_preflight(self, parsed):
        """发布前检查（锁外）：名单/除藏预检、档案校验 + WAV 格式检查。

        返回 {recording_id: (pcm_bytes, n_samples)}；download() 无法通过档案
        校验时抛 ConflictError，parse_wav 格式不符时抛 ValueError。
        """
        involved = sorted({p["recording_id"] for p in parsed})
        conn = self._connect()
        try:
            for rid in involved:
                if not conn.execute(
                    "SELECT 1 FROM recordings WHERE recording_id=?", (rid,)
                ).fetchone():
                    raise NotFoundError("未登记的录音: %s" % rid)
                if conn.execute(
                    "SELECT 1 FROM deaccessions WHERE recording_id=?", (rid,)
                ).fetchone():
                    raise ConflictError(
                        "档案 %s 已受理永久除藏，不能再被新节目采用" % rid
                    )
                if not conn.execute(
                    "SELECT 1 FROM rights_holders WHERE recording_id=? LIMIT 1", (rid,)
                ).fetchone():
                    raise ConflictError(
                        "参与发布的录音须至少登记一位权利人: %s" % rid
                    )
        finally:
            conn.close()
        pcm_by_rid = {}
        for rid in involved:
            data, _meta = self.download(rid)
            pcm_by_rid[rid] = exhibition.parse_wav(data)
        for i, p in enumerate(parsed):
            n_samples = pcm_by_rid[p["recording_id"]][1]
            if p["source_end"] > n_samples:
                raise ValueError(
                    "第 %d 段源区间超出录音样本数（%d）：[%d, %d)"
                    % (i, n_samples, p["source_start"], p["source_end"])
                )
        return pcm_by_rid

    def _commit_program_version(self, conn, parsed, program_samples, pcm_by_rid,
                                event_detail):
        """锁内事务体：冻结名单、建版、快照许可、写片段文件与行、切换节目地址。

        调用方须已持有 self.lock 并开启 BEGIN IMMEDIATE；异常时本方法清理
        已写文件并继续抛出，由调用方回滚事务。
        """
        involved = sorted({p["recording_id"] for p in parsed})
        for rid in involved:
            # 锁内复查除藏状态：锁外下载校验之后、本事务之前受理的除藏
            # 也必须拦住，保证正在办理的发布不会把已除藏内容写进新版，
            # 也不会在 programs/ 留下未计入素材（异常时整体回滚并清理文件）。
            if conn.execute(
                "SELECT 1 FROM deaccessions WHERE recording_id=?", (rid,)
            ).fetchone():
                raise ConflictError(
                    "档案 %s 已受理永久除藏，不能再被新节目采用" % rid
                )
        for rid in involved:
            conn.execute(
                "INSERT OR IGNORE INTO rights_frozen(recording_id, frozen_at) "
                "VALUES (?, ?)",
                (rid, now_iso()),
            )
        cur = conn.execute(
            "INSERT INTO program_versions(published_at, program_samples, "
            "segment_count) VALUES (?, ?, ?)",
            (now_iso(), program_samples, len(parsed)),
        )
        version_id = cur.lastrowid
        for rid in involved:
            for row in conn.execute(
                "SELECT license_id FROM licenses WHERE recording_id=? "
                "AND revoked_at IS NULL",
                (rid,),
            ).fetchall():
                conn.execute(
                    "INSERT OR IGNORE INTO version_licenses(version_id, "
                    "license_id) VALUES (?, ?)",
                    (version_id, row["license_id"]),
                )
        pdir = self._programs_dir()
        written = []
        try:
            for idx, p in enumerate(parsed):
                pcm, _n = pcm_by_rid[p["recording_id"]]
                chunk = pcm[2 * p["source_start"]: 2 * p["source_end"]]
                fname = "v%d_seg%d.pcm" % (version_id, idx)
                fpath = os.path.join(pdir, fname)
                tmp = fpath + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(chunk)
                os.replace(tmp, fpath)
                written.append(fpath)
                conn.execute(
                    "INSERT INTO program_segments(version_id, seg_index, "
                    "recording_id, source_start, source_end, program_start, "
                    "pcm_file, seg_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (version_id, idx, p["recording_id"], p["source_start"],
                     p["source_end"], p["program_start"], fname, p.get("seg_id")),
                )
            conn.execute(
                "UPDATE program_meta SET current_version=? WHERE id=1",
                (version_id,),
            )
            detail = {
                "version": version_id,
                "program_samples": program_samples,
                "segments": [dict(p) for p in parsed],
            }
            detail.update(event_detail)
            self._log(conn, "program_published", detail)
        except Exception:
            for fpath in written:
                try:
                    os.remove(fpath)
                except OSError:
                    pass
            raise
        return version_id

    def _publish_response(self, version_id, parsed, program_samples):
        return {
            "status": "published",
            "version": version_id,
            "program_samples": program_samples,
            "program_seconds": program_samples / exhibition.SAMPLE_RATE,
            "segments": parsed,
            "program_url": "/program",
            "version_url": "/program/versions/%d" % version_id,
        }

    def publish_program(self, payload: dict) -> dict:
        """既有直接发布入口：不经过稿件版本，行为保持不变。"""
        segments = payload.get("segments") if isinstance(payload, dict) else None
        parsed, program_samples = self._parse_publish_segments(segments)
        pcm_by_rid = self._publish_preflight(parsed)
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                version_id = self._commit_program_version(
                    conn, parsed, program_samples, pcm_by_rid,
                    {"via": "direct_publish"},
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self._publish_response(version_id, parsed, program_samples)

    def _publish_from_segments(self, parsed, program_samples, event_detail):
        """走完整既有发布条件（预检 + 锁内事务），供转正复用。

        转正外层持有全局重入锁，本方法再入锁不会自死锁；不持锁调用时
        与直接发布的并发语义一致。
        """
        pcm_by_rid = self._publish_preflight(parsed)
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                version_id = self._commit_program_version(
                    conn, parsed, program_samples, pcm_by_rid, event_detail,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self._publish_response(version_id, parsed, program_samples)

    # ---------------- 播放视图 ----------------
    def program_view(self, version_id=None):
        """一次读请求的一致性视图：一个版次 + 一份授权状态。

        所有读取在同一个 SQLite 事务快照内完成；撤回在视图选定后提交，
        不影响已选定的视图，但之后的新请求会看到新的授权状态。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            if version_id is None:
                row = conn.execute(
                    "SELECT current_version FROM program_meta WHERE id=1"
                ).fetchone()
                version_id = row["current_version"] if row else None
                if version_id is None:
                    conn.commit()
                    return None
            vrow = conn.execute(
                "SELECT * FROM program_versions WHERE version_id=?", (version_id,)
            ).fetchone()
            if not vrow:
                conn.commit()
                return None
            segs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM program_segments WHERE version_id=? "
                    "ORDER BY seg_index",
                    (version_id,),
                ).fetchall()
            ]
            holders = {}
            for rid in sorted({s["recording_id"] for s in segs}):
                holders[rid] = [
                    r["holder"]
                    for r in conn.execute(
                        "SELECT holder FROM rights_holders WHERE recording_id=? "
                        "ORDER BY holder",
                        (rid,),
                    ).fetchall()
                ]
            pool = [
                dict(r)
                for r in conn.execute(
                    "SELECT l.license_id, l.recording_id, l.holder, l.start_sample, "
                    "l.end_sample, l.revoked_at FROM version_licenses vl "
                    "JOIN licenses l ON l.license_id=vl.license_id "
                    "WHERE vl.version_id=? ORDER BY l.license_id",
                    (version_id,),
                ).fetchall()
            ]
            # 授权视图代数：撤回次数与除藏单数都单调递增，
            # 音频字节变化后旧 ETag 必失效。
            generation = conn.execute(
                "SELECT (SELECT COUNT(*) FROM licenses WHERE revoked_at IS NOT NULL) "
                "+ (SELECT COUNT(*) FROM deaccessions) AS c"
            ).fetchone()["c"]
            # 已受理永久除藏的录音：自受理时刻起，所有版次去掉其声音贡献。
            deaccessioned = {
                r["recording_id"]
                for r in conn.execute(
                    "SELECT recording_id FROM deaccessions"
                ).fetchall()
            }
            conn.commit()
        finally:
            conn.close()
        return {
            "version_id": version_id,
            "published_at": vrow["published_at"],
            "program_samples": vrow["program_samples"],
            "generation": generation,
            "etag": '"v%dg%d"' % (version_id, generation),
            "segments": segs,
            "holders": holders,
            "pool_licenses": pool,
            "deaccessioned": deaccessioned,
        }

    def render_window(self, view: dict, win_start: int, win_end: int) -> bytes:
        """只读取并混合节目窗口 [win_start, win_end) 涉及的音频块。"""
        pool_by_rec = {}
        for lic in view["pool_licenses"]:
            if lic["revoked_at"] is not None:
                continue  # 撤回后该许可不再可用于任何版
            pool_by_rec.setdefault(lic["recording_id"], []).append(
                (lic["holder"], lic["start_sample"], lic["end_sample"])
            )
        pdir = self._programs_dir()
        contributions = []
        deaccessioned = view.get("deaccessioned") or set()
        for seg in view["segments"]:
            if seg["recording_id"] in deaccessioned:
                continue  # 已除藏：所有版次自受理时刻起去掉其贡献
            playable = exhibition.playable_source_intervals(
                seg["source_start"],
                seg["source_end"],
                view["holders"].get(seg["recording_id"], []),
                pool_by_rec.get(seg["recording_id"], []),
            )
            for s0, s1 in playable:
                t0 = seg["program_start"] + (s0 - seg["source_start"])
                contributions.append((
                    os.path.join(pdir, seg["pcm_file"]),
                    s0 - seg["source_start"],
                    t0,
                    s1 - s0,
                ))
        return exhibition.mix_window(win_start, win_end, contributions, _read_slice)

    # ---------------- 版次与溯源查询 ----------------
    def list_versions(self) -> dict:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT current_version FROM program_meta WHERE id=1"
            ).fetchone()
            current = row["current_version"] if row else None
            versions = []
            for v in conn.execute(
                "SELECT * FROM program_versions ORDER BY version_id"
            ).fetchall():
                segs = [
                    {
                        "recording_id": r["recording_id"],
                        "source_start": r["source_start"],
                        "source_end": r["source_end"],
                        "program_start": r["program_start"],
                    }
                    for r in conn.execute(
                        "SELECT * FROM program_segments WHERE version_id=? "
                        "ORDER BY seg_index",
                        (v["version_id"],),
                    ).fetchall()
                ]
                versions.append({
                    "version": v["version_id"],
                    "published_at": v["published_at"],
                    "program_samples": v["program_samples"],
                    "segments": segs,
                })
            return {"current_version": current, "versions": versions}
        finally:
            conn.close()

    def program_sources(self, version_id, start, end) -> dict:
        """按版次和节目样本区间查询来源，按状态发生变化的位置分段。"""
        view = self.program_view(version_id)
        if view is None:
            raise NotFoundError("版次不存在: %s" % version_id)
        total = view["program_samples"]
        if start is None:
            start = 0
        if end is None:
            end = total
        start = _require_int("start", start)
        end = _require_int("end", end)
        if start < 0 or end > total or start >= end:
            raise ValueError("无效区间：须满足 0 <= start < end <= %d" % total)

        pool_by_rec = {}
        for lic in view["pool_licenses"]:
            pool_by_rec.setdefault(lic["recording_id"], []).append(lic)

        # 分段点：查询边界、各段节目边界、各许可边界映射到节目坐标。
        # 撤回不改变边界（许可区间不变），只改变可播性。
        points = {start, end}
        segs = []
        for seg in view["segments"]:
            p0 = seg["program_start"]
            p1 = p0 + (seg["source_end"] - seg["source_start"])
            if p1 <= start or p0 >= end:
                continue
            segs.append((seg, p0, p1))
            points.add(min(max(p0, start), end))
            points.add(min(max(p1, start), end))
            for lic in pool_by_rec.get(seg["recording_id"], []):
                ls = max(lic["start_sample"], seg["source_start"])
                le = min(lic["end_sample"], seg["source_end"])
                if ls >= le:
                    continue
                t0 = p0 + (ls - seg["source_start"])
                t1 = p0 + (le - seg["source_start"])
                points.add(min(max(t0, start), end))
                points.add(min(max(t1, start), end))
        pts = sorted(points)

        spans = []
        for x, y in zip(pts, pts[1:]):
            if x >= y:
                continue
            sources = []
            for seg, p0, p1 in segs:
                if p0 >= y or p1 <= x:
                    continue
                s0 = seg["source_start"] + (x - p0)
                s1 = seg["source_start"] + (y - p0)
                licenses_by_holder = {}
                playable = True
                for holder in view["holders"].get(seg["recording_id"], []):
                    covering_here = [
                        lic
                        for lic in pool_by_rec.get(seg["recording_id"], [])
                        if lic["holder"] == holder
                        and lic["start_sample"] <= s0
                        and s1 <= lic["end_sample"]
                    ]
                    # 发布时覆盖该段的许可编号（含之后被撤回的）
                    licenses_by_holder[holder] = sorted(
                        lic["license_id"] for lic in covering_here
                    )
                    # 当前是否可播：至少一张发布时覆盖且至今未撤回的许可
                    if not any(lic["revoked_at"] is None for lic in covering_here):
                        playable = False
                # 除藏与普通许可撤回可区分：deaccessioned 单独标记，
                # 档案编号与坐标保留，可播性同样去掉。
                is_deaccessioned = (
                    seg["recording_id"] in view.get("deaccessioned", ())
                )
                if is_deaccessioned:
                    playable = False
                sources.append({
                    "recording_id": seg["recording_id"],
                    "source_start": s0,
                    "source_end": s1,
                    "program_start": p0,
                    "licenses": licenses_by_holder,
                    "playable": playable,
                    "deaccessioned": is_deaccessioned,
                })
            spans.append({"start": x, "end": y, "sources": sources})
        return {
            "version": view["version_id"],
            "start": start,
            "end": end,
            "program_samples": total,
            "etag": view["etag"],
            "spans": spans,
        }


    # ================= 协作审听：稿件版本 / 合稿 / 审听 / 转正 =================
    # ---------- 版本图与片段装载（只读连接） ----------
    def _load_version_parents(self, conn):
        """装载整个稿件版本 DAG：{version_id: [parent_a, parent_b(如有)]}。"""
        parents = {}
        for r in conn.execute(
            "SELECT version_id, parent_a, parent_b FROM script_versions"
        ).fetchall():
            ps = []
            if r["parent_a"] is not None:
                ps.append(r["parent_a"])
            if r["parent_b"] is not None:
                ps.append(r["parent_b"])
            parents[r["version_id"]] = ps
        return parents

    def _load_segments(self, conn, version_id):
        return [
            dict(r)
            for r in conn.execute(
                "SELECT seg_id, recording_id, source_start, source_end, "
                "program_start FROM script_segments WHERE version_id=? "
                "ORDER BY seg_index",
                (version_id,),
            ).fetchall()
        ]

    def _load_all_scripts(self, conn):
        """一次性装载版本图、各版片段与节目长度（审听状态查询只用这些坐标）。"""
        parents = self._load_version_parents(conn)
        segments_by_version = {}
        lengths = {}
        for vid in parents:
            segs = self._load_segments(conn, vid)
            segments_by_version[vid] = segs
            lengths[vid] = collab.program_length(segs)
        return parents, segments_by_version, lengths

    def _require_version(self, conn, version_id):
        row = conn.execute(
            "SELECT * FROM script_versions WHERE version_id=?", (version_id,)
        ).fetchone()
        if not row:
            raise NotFoundError("稿件版本不存在: %s" % version_id)
        return row

    def _version_detail(self, conn, row):
        vid = row["version_id"]
        segs = self._load_segments(conn, vid)
        parents = ([row["parent_a"]] if row["parent_a"] is not None else [])
        if row["parent_b"] is not None:
            parents.append(row["parent_b"])
        return {
            "version_id": vid,
            "created_at": row["created_at"],
            "parents": parents,
            "merge_base": row["merge_base"],
            "origin": row["origin"],
            "note": row["note"],
            "program_samples": collab.program_length(segs),
            "segments": segs,
        }

    # ---------- 另存：从任一存稿增删改片段，原稿不变 ----------
    def save_script(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是对象")
        if "based_on" not in payload:
            raise ValueError("based_on 必填：从哪个存稿另存（首版传 null）")
        based_on = payload["based_on"]
        if based_on is not None:
            based_on = _require_int("based_on", based_on)
        raw_segments = payload.get("segments")
        if not isinstance(raw_segments, list):
            raise ValueError("segments 必须是列表（可以为空）")
        # 结构校验（坐标、区间、长度上限），不合法不产生新版。
        collab.validate_segments(raw_segments)
        note = payload.get("note")
        if note is not None and not isinstance(note, str):
            raise ValueError("note 必须是字符串")
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if based_on is not None:
                    base_row = conn.execute(
                        "SELECT 1 FROM script_versions WHERE version_id=?",
                        (based_on,),
                    ).fetchone()
                    if not base_row:
                        raise NotFoundError("底稿版本不存在: %s" % based_on)
                existing_ids = {
                    r["seg_id"]
                    for r in conn.execute("SELECT seg_id FROM script_segments").fetchall()
                }
                referenced = set()
                prepared = []
                for i, seg in enumerate(raw_segments):
                    rid = seg["recording_id"]
                    if not conn.execute(
                        "SELECT 1 FROM recordings WHERE recording_id=?", (rid,)
                    ).fetchone():
                        raise NotFoundError(
                            "第 %d 段引用了未登记的录音: %s" % (i, rid)
                        )
                    seg_id = seg.get("seg_id")
                    if seg_id is not None:
                        if seg_id not in existing_ids:
                            raise ValueError(
                                "片段编号 %d 在修订历史中不存在" % seg_id
                            )
                        if seg_id in referenced:
                            raise collab.CollabError(
                                "片段编号 %d 在同一版内重复出现" % seg_id
                            )
                        referenced.add(seg_id)
                    prepared.append({
                        "seg_id": seg_id,
                        "recording_id": rid,
                        "source_start": seg["source_start"],
                        "source_end": seg["source_end"],
                        "program_start": seg["program_start"],
                    })
                cur = conn.execute(
                    "INSERT INTO script_versions(created_at, parent_a, parent_b, "
                    "merge_base, origin, note) VALUES (?, ?, NULL, NULL, 'save', ?)",
                    (now_iso(), based_on, note),
                )
                version_id = cur.lastrowid
                for idx, p in enumerate(prepared):
                    if p["seg_id"] is None:
                        # 新增片段：取全局序列编号，历史中不重复分配、永不复用。
                        cur = conn.execute(
                            "UPDATE script_segment_seq SET next_seg_id = next_seg_id + 1 "
                            "WHERE id = 1 RETURNING next_seg_id - 1"
                        )
                        p["seg_id"] = cur.fetchone()[0]
                    # 旧片段改字段或原样保留：沿用原编号，在本版写一行。
                    conn.execute(
                        "INSERT INTO script_segments(seg_id, version_id, seg_index, "
                        "recording_id, source_start, source_end, program_start) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (p["seg_id"], version_id, idx, p["recording_id"],
                         p["source_start"], p["source_end"], p["program_start"]),
                    )
                self._log(conn, "script_saved", {
                    "version_id": version_id, "based_on": based_on,
                    "segment_count": len(prepared),
                })
                conn.commit()
            finally:
                conn.close()
        return {
            "status": "saved",
            "version_id": version_id,
            "based_on": based_on,
            "program_samples": collab.program_length(prepared),
            "segments": prepared,
        }

    def get_script(self, version_id):
        version_id = _require_int("version_id", version_id)
        conn = self._connect()
        try:
            row = self._require_version(conn, version_id)
            return self._version_detail(conn, row)
        finally:
            conn.close()

    def list_scripts(self):
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM script_versions ORDER BY version_id"
            ).fetchall()
            return {"versions": [self._version_detail(conn, r) for r in rows]}
        finally:
            conn.close()

    # ---------- 合稿：三方合并，冲突必须先选边 ----------
    def merge_scripts(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是对象")
        left_id = _require_int("left_version", payload.get("left_version"))
        right_id = _require_int("right_version", payload.get("right_version"))
        base_id = _require_int("merge_base", payload.get("merge_base"))
        request_id = payload.get("request_id")
        if request_id is not None and not isinstance(request_id, str):
            raise ValueError("request_id 必须是字符串")
        choices = payload.get("choices") or {}
        if not isinstance(choices, dict):
            raise ValueError("choices 必须是 seg_id -> left/right 的对象")
        norm_choices = {}
        for k, v in choices.items():
            try:
                sid = int(k)
            except (TypeError, ValueError):
                raise ValueError("choices 的键必须是片段编号: %r" % k)
            if v not in ("left", "right"):
                raise ValueError("片段 %s 的选边只能是 left 或 right" % sid)
            norm_choices[sid] = v
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                # 合稿办理单幂等：同号重放返回原合稿结果。
                if request_id is not None:
                    dup = conn.execute(
                        "SELECT * FROM script_versions WHERE merge_request_id=?",
                        (request_id,),
                    ).fetchone()
                    if dup:
                        conn.commit()
                        return {
                            "status": "already_merged",
                            **self._version_detail(conn, dup),
                        }
                for vid in (left_id, right_id, base_id):
                    self._require_version(conn, vid)
                if left_id == right_id:
                    raise collab.CollabError("合稿的两版不能相同")
                parents = self._load_version_parents(conn)
                try:
                    collab.assert_base_is_lca(
                        parents, base_id, left_id, right_id
                    )
                except collab.BaseNotLcaError as exc:
                    raise ConflictError(str(exc))
                base_segs = self._load_segments(conn, base_id)
                left_segs = self._load_segments(conn, left_id)
                right_segs = self._load_segments(conn, right_id)
                try:
                    merged = collab.three_way_merge(
                        base_segs, left_segs, right_segs, norm_choices
                    )
                except collab.MergeConflict as exc:
                    # 冲突未解决：不产生合稿版，完整指出冲突位置供编辑选边。
                    conn.rollback()
                    return {
                        "status": "conflict",
                        "conflicts": exc.conflicts,
                        "left_version": left_id,
                        "right_version": right_id,
                        "merge_base": base_id,
                    }
                # 结果再做坐标与长度上限校验（不合法不产生合稿版）。
                collab.validate_segments(merged)
                all_ids = {
                    r["seg_id"]
                    for r in conn.execute(
                        "SELECT seg_id FROM script_segments"
                    ).fetchall()
                }
                cur = conn.execute(
                    "INSERT INTO script_versions(created_at, parent_a, parent_b, "
                    "merge_base, origin, note, merge_request_id) "
                    "VALUES (?, ?, ?, ?, 'merge', ?, ?)",
                    (now_iso(), left_id, right_id, base_id,
                     payload.get("note"), request_id),
                )
                version_id = cur.lastrowid
                for idx, seg in enumerate(merged):
                    if seg["seg_id"] not in all_ids:
                        raise RuntimeError("合稿片段编号缺失: %s" % seg["seg_id"])
                    conn.execute(
                        "INSERT INTO script_segments(seg_id, version_id, seg_index, "
                        "recording_id, source_start, source_end, program_start) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (seg["seg_id"], version_id, idx, seg["recording_id"],
                         seg["source_start"], seg["source_end"],
                         seg["program_start"]),
                    )
                self._log(conn, "script_merged", {
                    "version_id": version_id, "left": left_id, "right": right_id,
                    "merge_base": base_id, "request_id": request_id,
                })
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM script_versions WHERE version_id=?", (version_id,)
                ).fetchone()
                return {"status": "merged", **self._version_detail(conn, row)}
            finally:
                conn.close()

    # ---------- 审听意见：签署 / 撤回 ----------
    def sign_review(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是对象")
        version_id = _require_int("version_id", payload.get("version_id"))
        start = _require_int("start", payload.get("start"))
        end = _require_int("end", payload.get("end"))
        if start < 0 or end <= start:
            raise ValueError("无效区间：须满足 0 <= start < end（左闭右开）")
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._require_version(conn, version_id)
                segs = self._load_segments(conn, version_id)
                length = collab.program_length(segs)
                if end > length:
                    raise ValueError(
                        "审听区间超出该版节目长度 %d：[%d, %d)"
                        % (length, start, end)
                    )
                cur = conn.execute(
                    "INSERT INTO script_reviews(version_id, start_sample, "
                    "end_sample, signed_at) VALUES (?, ?, ?, ?)",
                    (version_id, start, end, now_iso()),
                )
                review_id = cur.lastrowid
                self._log(conn, "review_signed", {
                    "review_id": review_id, "version_id": version_id,
                    "start": start, "end": end,
                })
                conn.commit()
                return {
                    "status": "signed",
                    "review_id": review_id,
                    "version_id": version_id,
                    "start": start,
                    "end": end,
                }
            finally:
                conn.close()

    def revoke_review(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是对象")
        review_id = _require_int("review_id", payload.get("review_id"))
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM script_reviews WHERE review_id=?", (review_id,)
                ).fetchone()
                if not row:
                    raise NotFoundError("审听意见不存在: %s" % review_id)
                if row["revoked_at"] is not None:
                    # 撤回永久；重复撤回按原结果返回，不改变任何历史回执。
                    return {
                        "status": "already_revoked",
                        "review_id": review_id,
                        "revoked_at": row["revoked_at"],
                    }
                ts = now_iso()
                conn.execute(
                    "UPDATE script_reviews SET revoked_at=? WHERE review_id=?",
                    (ts, review_id),
                )
                self._log(conn, "review_revoked", {"review_id": review_id})
                conn.commit()
                return {
                    "status": "revoked",
                    "review_id": review_id,
                    "revoked_at": ts,
                }
            finally:
                conn.close()

    def list_reviews(self, version_id=None, include_revoked=False):
        conn = self._connect()
        try:
            sql = "SELECT * FROM script_reviews"
            clauses, params = [], []
            if version_id is not None:
                clauses.append("version_id=?")
                params.append(version_id)
            if not include_revoked:
                clauses.append("revoked_at IS NULL")
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY review_id"
            return [
                {
                    "review_id": r["review_id"],
                    "version_id": r["version_id"],
                    "start": r["start_sample"],
                    "end": r["end_sample"],
                    "signed_at": r["signed_at"],
                    "revoked_at": r["revoked_at"],
                    "active": r["revoked_at"] is None,
                }
                for r in conn.execute(sql, params).fetchall()
            ]
        finally:
            conn.close()

    # ---------- 审听状态：有效意见 + 待审空档（不读柜、不混音） ----------
    def review_status(self, version_id):
        version_id = _require_int("version_id", version_id)
        conn = self._connect()
        try:
            self._require_version(conn, version_id)
            parents, segments_by_version, lengths = self._load_all_scripts(conn)
            active = [
                (r["review_id"], r["version_id"],
                 r["start_sample"], r["end_sample"])
                for r in conn.execute(
                    "SELECT review_id, version_id, start_sample, end_sample "
                    "FROM script_reviews WHERE revoked_at IS NULL ORDER BY review_id"
                ).fetchall()
            ]
            status = collab.review_status(
                parents, segments_by_version, lengths, active, version_id
            )
            signed_rows = conn.execute(
                "SELECT review_id, start_sample, end_sample, signed_at, revoked_at "
                "FROM script_reviews WHERE version_id=? ORDER BY review_id",
                (version_id,),
            ).fetchall()
            status["signed_here"] = [
                {
                    "review_id": r["review_id"],
                    "start": r["start_sample"],
                    "end": r["end_sample"],
                    "signed_at": r["signed_at"],
                    "active": r["revoked_at"] is None,
                }
                for r in signed_rows
            ]
            return status
        finally:
            conn.close()

    # ---------- 转正：审完的稿件切换为公开节目 ----------
    def promote_program(self, payload: dict) -> tuple:
        """把整份审完的稿件转为公开版（办理单制，幂等）。

        返回 (http_status, response)。转正与意见撤回共用一把全局锁，
        并发时以一个完整的办理先后为准；失败不改变公开节目。
        """
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是对象")
        request_id = payload.get("request_id")
        if not request_id or not isinstance(request_id, str):
            raise ValueError("转正必须带稳定办理单号 request_id")
        draft_id = _require_int("draft_version", payload.get("draft_version"))
        # 整个办理过程串行：审阅覆盖判定、发布、回执落库在同一把锁内完成，
        # 期间的意见撤回只能排在本次办理之前或之后，不会穿插。
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM promotions WHERE request_id=?", (request_id,)
                ).fetchone()
                if existing:
                    # 同号重送同一稿 -> 原结果；同号换稿 -> 拒绝。
                    if existing["draft_version"] != draft_id:
                        raise ConflictError(
                            "转正单号 %s 已用于稿件版本 %s，同号换稿拒绝"
                            % (request_id, existing["draft_version"])
                        )
                    return 200, json.loads(existing["response_json"])
                self._require_version(conn, draft_id)
                parents, segments_by_version, lengths = self._load_all_scripts(conn)
                active = [
                    (r["review_id"], r["version_id"],
                     r["start_sample"], r["end_sample"])
                    for r in conn.execute(
                        "SELECT review_id, version_id, start_sample, end_sample "
                        "FROM script_reviews WHERE revoked_at IS NULL"
                    ).fetchall()
                ]
                status = collab.review_status(
                    parents, segments_by_version, lengths, active, draft_id
                )
                if not status["fully_covered"]:
                    reason = {
                        "status": "rejected",
                        "reason": "稿件从开头到结尾（含静音处）未被有效审听意见完全覆盖",
                        "request_id": request_id,
                        "draft_version": draft_id,
                        "gaps": status["gaps"],
                    }
                    conn.execute(
                        "INSERT INTO promotions(request_id, draft_version, status, "
                        "public_version, created_at, response_json) "
                        "VALUES (?, ?, 'rejected', NULL, ?, ?)",
                        (request_id, draft_id, now_iso(),
                         json.dumps(reason, ensure_ascii=False)),
                    )
                    self._log(conn, "promotion_rejected", {
                        "request_id": request_id, "draft_version": draft_id,
                        "gaps": status["gaps"],
                    })
                    conn.commit()
                    return 409, reason
                review_basis = {
                    "draft_version": draft_id,
                    "basis_at": now_iso(),
                    "valid_reviews": status["valid_reviews"],
                }
                draft_segments = segments_by_version[draft_id]
                conn.commit()
            finally:
                conn.close()

            # 既有发布条件（名单/除藏预检、档案校验、WAV 检查、长度上限）。
            # 任一步抛错 -> 不写转正单、不产生公开版，公开节目保持原样。
            parsed, program_samples = self._parse_publish_segments(draft_segments)
            publish_result = self._publish_from_segments(
                parsed, program_samples,
                {"via": "promotion", "request_id": request_id,
                 "draft_version": draft_id},
            )

            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                again = conn.execute(
                    "SELECT * FROM promotions WHERE request_id=?", (request_id,)
                ).fetchone()
                if again:  # 理论上不会发生（单号在锁内已判重），保守处理。
                    return 200, json.loads(again["response_json"])
                receipt = {
                    "status": "promoted",
                    "request_id": request_id,
                    "draft_version": draft_id,
                    "public_version": publish_result["version"],
                    "published_at": now_iso(),
                    "review_basis": review_basis,
                    "publish": publish_result,
                }
                conn.execute(
                    "INSERT INTO promotions(request_id, draft_version, status, "
                    "public_version, created_at, response_json) "
                    "VALUES (?, ?, 'completed', ?, ?, ?)",
                    (request_id, draft_id, publish_result["version"],
                     receipt["published_at"],
                     json.dumps(receipt, ensure_ascii=False)),
                )
                self._log(conn, "promotion_completed", {
                    "request_id": request_id, "draft_version": draft_id,
                    "public_version": publish_result["version"],
                })
                conn.commit()
                return 200, receipt
            finally:
                conn.close()

    def list_promotions(self, request_id=None):
        conn = self._connect()
        try:
            sql = "SELECT * FROM promotions"
            params = []
            if request_id:
                sql += " WHERE request_id=?"
                params.append(request_id)
            sql += " ORDER BY created_at"
            return [json.loads(r["response_json"])
                    for r in conn.execute(sql, params).fetchall()]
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
            # ---------------- 永久除藏 ----------------
            elif method == "POST" and path == "/deaccessions":
                # 受理或继续办理：同号同档重送即按原单再跑一轮结案核实。
                base = getattr(self.server, "public_base_url", None) or public_base_url
                code, resp = b.deaccession(self._json_body(), base)
                self._json(code, resp)
            elif method == "GET" and path == "/deaccessions":
                self._json(200, {"deaccessions": b.list_deaccessions(
                    qs.get("request_id", [None])[0],
                    qs.get("recording_id", [None])[0])})
            elif method == "GET" and path == "/deaccessions/verify":
                self._json(200, b.verify_deaccession_permit(
                    qs.get("cabinet", [""])[0],
                    qs.get("recording", [""])[0],
                    qs.get("type", [""])[0],
                    qs.get("permit", [""])[0],
                ))
            elif method == "GET" and path.startswith("/deaccessions/"):
                parts = path.strip("/").split("/")
                if len(parts) == 2:
                    self._json(200, b.get_deaccession(parts[1]))
                else:
                    self._json(404, {"error": "未知路径"})
            # ---------------- 展陈服务 ----------------
            elif method == "POST" and path == "/rights/holders":
                p = self._json_body()
                self._json(200, b.register_holder(p.get("recording_id"), p.get("holder")))
            elif method == "GET" and path == "/rights":
                self._json(200, b.rights_info(qs.get("recording_id", [""])[0]))
            elif method == "POST" and path == "/rights/licenses":
                p = self._json_body()
                self._json(200, b.create_license(
                    p.get("recording_id"), p.get("holder"),
                    p.get("start"), p.get("end")))
            elif method == "POST" and path == "/rights/licenses/revoke":
                self._json(200, b.revoke_license(self._json_body().get("license_id")))
            elif method == "POST" and path == "/program/publish":
                self._json(200, b.publish_program(self._json_body()))
            elif method == "GET" and path == "/program":
                self._serve_program_audio(None)
            elif method == "GET" and path == "/program/versions":
                self._json(200, b.list_versions())
            elif method == "GET" and path.startswith("/program/versions/"):
                parts = path.strip("/").split("/")
                try:
                    vid = int(parts[2])
                except (IndexError, ValueError):
                    self._json(400, {"error": "版次编号无效: %s" % path})
                    return
                if len(parts) == 3:
                    self._serve_program_audio(vid)
                elif len(parts) == 4 and parts[3] == "sources":
                    start = qs.get("start", [None])[0]
                    end = qs.get("end", [None])[0]
                    self._json(200, b.program_sources(
                        vid,
                        int(start) if start is not None else None,
                        int(end) if end is not None else None,
                    ))
                else:
                    self._json(404, {"error": "未知路径"})
            # ---------------- 协作审听：稿件 / 合稿 / 审听 / 转正 ----------------
            elif method == "POST" and path == "/scripts":
                self._json(200, b.save_script(self._json_body()))
            elif method == "GET" and path == "/scripts":
                self._json(200, b.list_scripts())
            elif method == "GET" and path.startswith("/scripts/"):
                parts = path.strip("/").split("/")
                if len(parts) == 2:
                    self._json(200, b.get_script(int(parts[1])))
                elif len(parts) == 3 and parts[2] == "reviews":
                    include = qs.get("include_revoked", ["0"])[0] in ("1", "true")
                    self._json(200, {"reviews": b.list_reviews(
                        int(parts[1]), include_revoked=include)})
                elif len(parts) == 3 and parts[2] == "review-status":
                    self._json(200, b.review_status(int(parts[1])))
                else:
                    self._json(404, {"error": "未知路径"})
            elif method == "POST" and path == "/scripts/merge":
                resp = b.merge_scripts(self._json_body())
                # 未解决冲突返回 409 并完整列出冲突位置；成功/幂等重放返回 200。
                self._json(409 if resp.get("status") == "conflict" else 200, resp)
            elif method == "POST" and path == "/reviews":
                self._json(200, b.sign_review(self._json_body()))
            elif method == "POST" and path == "/reviews/revoke":
                self._json(200, b.revoke_review(self._json_body()))
            elif method == "GET" and path == "/reviews":
                include = qs.get("include_revoked", ["0"])[0] in ("1", "true")
                vid = qs.get("version_id", [None])[0]
                self._json(200, {"reviews": b.list_reviews(
                    int(vid) if vid is not None else None,
                    include_revoked=include)})
            elif method == "POST" and path == "/promotions":
                code, resp = b.promote_program(self._json_body())
                self._json(code, resp)
            elif method == "GET" and path == "/promotions":
                self._json(200, {"promotions": b.list_promotions(
                    qs.get("request_id", [None])[0])})
            else:
                self._json(404, {"error": "未知路径: %s %s" % (method, path)})

        def _serve_program_audio(self, version_id):
            """公众播放入口：只提供节目音频（普通 GET / 单一字节范围）。

            一次请求只使用一个版次和一份授权视图；带旧 ETag 的 If-Range
            返回当前视图的完整响应，避免续传前后两段来自不同授权状态。
            """
            view = backend.program_view(version_id)
            if view is None:
                self._json(404, {"error": "节目尚未发布或版次不存在"})
                return
            total = (
                exhibition.WAV_HEADER_SIZE
                + view["program_samples"] * exhibition.BYTES_PER_SAMPLE
            )
            etag = view["etag"]
            span = None
            range_header = self.headers.get("Range")
            if range_header:
                if_range = self.headers.get("If-Range")
                if if_range is None or if_range.strip() == etag:
                    parsed = _parse_single_range(range_header, total)
                    if parsed == "unsatisfiable":
                        body = json.dumps(
                            {"error": "范围无法满足"}, ensure_ascii=False
                        ).encode("utf-8")
                        self.send_response(416)
                        self.send_header(
                            "Content-Type", "application/json; charset=utf-8")
                        self.send_header("Content-Range", "bytes */%d" % total)
                        self.send_header("ETag", etag)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if parsed:
                        span = parsed
                # If-Range 与当前 ETag 不符 -> 忽略 Range，返回当前视图完整响应
            if span:
                bs, be = span
                status = 206
            else:
                bs, be = 0, total
                status = 200
            parts = []
            if bs < exhibition.WAV_HEADER_SIZE:
                header = exhibition.wav_header(view["program_samples"])
                parts.append(header[bs:min(be, exhibition.WAV_HEADER_SIZE)])
            if be > exhibition.WAV_HEADER_SIZE:
                d0 = max(bs - exhibition.WAV_HEADER_SIZE, 0)
                d1 = be - exhibition.WAV_HEADER_SIZE
                s0 = d0 // 2
                s1 = (d1 + 1) // 2
                pcm = backend.render_window(view, s0, s1)
                parts.append(pcm[d0 - 2 * s0: d0 - 2 * s0 + (d1 - d0)])
            body = b"".join(parts)
            self.send_response(status)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("ETag", etag)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            if status == 206:
                self.send_header(
                    "Content-Range", "bytes %d-%d/%d" % (bs, be - 1, total))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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
