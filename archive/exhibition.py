"""展陈节目：WAV 解析/生成、样本区间运算与按授权视图的窗口化混音。

纯函数模块（无 IO、无数据库），供 server.ArchiveBackend 的展陈服务调用。
约定：源文件与节目均为 8 kHz、单声道、有符号 16 位 PCM WAV；
样本区间左闭右开、从零编号。
"""

from __future__ import annotations

import struct

SAMPLE_RATE = 8000
CHANNELS = 1
BITS_PER_SAMPLE = 16
BYTES_PER_SAMPLE = 2
WAV_HEADER_SIZE = 44
# 演示系统对单个节目的长度上限（1 小时），防止异常起点撑出超大节目。
MAX_PROGRAM_SAMPLES = SAMPLE_RATE * 60 * 60

INT16_MIN = -32768
INT16_MAX = 32767


def clamp16(value: int) -> int:
    """把累加结果限制到 16 位有符号取值范围。"""
    if value < INT16_MIN:
        return INT16_MIN
    if value > INT16_MAX:
        return INT16_MAX
    return value


def wav_header(n_samples: int) -> bytes:
    """生成 44 字节标准 WAV 头（8 kHz / 单声道 / 有符号 16 位 PCM）。"""
    data_size = n_samples * BYTES_PER_SAMPLE
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data_size, b"WAVE",
        b"fmt ", 16, 1, CHANNELS, SAMPLE_RATE,
        SAMPLE_RATE * BYTES_PER_SAMPLE, BYTES_PER_SAMPLE, BITS_PER_SAMPLE,
        b"data", data_size,
    )


def parse_wav(data: bytes):
    """解析并校验源 WAV，返回 (pcm 字节, 样本数)；格式不符抛 ValueError。"""
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("格式不符：不是 RIFF/WAVE 文件")
    fmt = None
    pcm = None
    pos = 12
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        (size,) = struct.unpack_from("<I", data, pos + 4)
        body_start = pos + 8
        body_end = body_start + size
        if body_end > len(data):
            raise ValueError("格式不符：块声明长度越界")
        if chunk_id == b"fmt ":
            if size < 16:
                raise ValueError("格式不符：fmt 块过短")
            fmt = struct.unpack_from("<HHIIHH", data, body_start)
        elif chunk_id == b"data" and pcm is None:
            pcm = data[body_start:body_end]
        pos = body_end + (size & 1)  # 块按偶数字节对齐
    if fmt is None:
        raise ValueError("格式不符：缺少 fmt 块")
    if pcm is None:
        raise ValueError("格式不符：缺少 data 块")
    audio_format, channels, rate, _byte_rate, _align, bits = fmt
    if audio_format != 1:
        raise ValueError("格式不符：仅支持未压缩 PCM（audio_format=1）")
    if channels != CHANNELS:
        raise ValueError("格式不符：仅支持单声道")
    if rate != SAMPLE_RATE:
        raise ValueError("格式不符：采样率须为 8000 Hz")
    if bits != BITS_PER_SAMPLE:
        raise ValueError("格式不符：仅支持有符号 16 位 PCM")
    if len(pcm) % BYTES_PER_SAMPLE:
        raise ValueError("格式不符：PCM 数据长度为奇数字节")
    return pcm, len(pcm) // BYTES_PER_SAMPLE


def union_intervals(intervals):
    """区间并集，返回排序后的不相交区间列表。"""
    ivals = sorted((s, e) for s, e in intervals if s < e)
    out = []
    for s, e in ivals:
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return out


def intersect_interval_lists(a, b):
    """两个已排序不相交区间列表的交集。"""
    out = []
    i = j = 0
    while i < len(a) and j < len(b):
        s = max(a[i][0], b[j][0])
        e = min(a[i][1], b[j][1])
        if s < e:
            out.append((s, e))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def playable_source_intervals(source_start, source_end, holders, licenses):
    """源区间 [source_start, source_end) 中当前可公开（参与混音）的部分。

    holders:  该录音已固定的权利人名单；
    licenses: 当前视图下可用于该版的许可 [(holder, start, end), ...]
              （发布生效时已存在且有效、且至今未被撤回）。

    某源样本只有在「每一位权利人都各有一张许可覆盖」时才可公开；
    同一人多张重叠许可先取并集，再跨权利人取交集。
    """
    current = [(source_start, source_end)]
    for holder in holders:
        covering = union_intervals(
            (max(s, source_start), min(e, source_end))
            for h, s, e in licenses
            if h == holder
        )
        current = intersect_interval_lists(current, covering)
        if not current:
            break
    return current


def mix_window(win_start, win_end, contributions, read_slice):
    """只混节目窗口 [win_start, win_end) 的样本，返回 16 位 PCM 字节。

    contributions: [(pcm_path, file_sample_offset, program_start, n_samples), ...]
        文件 pcm_path 中从第 file_sample_offset 个样本起的 n_samples 个样本，
        应叠加到节目位置 [program_start, program_start + n_samples)。
    read_slice: (path, offset_bytes, length_bytes) -> bytes，按需取文件块。

    空隙填零；同一位置各贡献相加；最后限制到 16 位取值范围。
    不读取、不计算窗口之外的任何样本。
    """
    n = win_end - win_start
    acc = [0] * n
    for path, file_offset, program_start, length in contributions:
        c0 = max(program_start, win_start)
        c1 = min(program_start + length, win_end)
        if c0 >= c1:
            continue
        skip = c0 - program_start
        raw = read_slice(
            path,
            (file_offset + skip) * BYTES_PER_SAMPLE,
            (c1 - c0) * BYTES_PER_SAMPLE,
        )
        values = struct.unpack("<%dh" % (c1 - c0), raw)
        base = c0 - win_start
        for i, v in enumerate(values):
            acc[base + i] += v
    return struct.pack("<%dh" % n, *[clamp16(v) for v in acc])
