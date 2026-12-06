"""分片切分、校验值与重建逻辑。

每份录音切成三种可分别存放的分片：

* ``first``  —— 前半；长度为奇数时多出的字节归前半；
* ``second`` —— 后半；奇数长度时在尾部补一个 0 字节，使其与前半等长；
* ``check``  —— 前半与（补零后的）后半逐字节异或得到的校验片。

三种分片长度相同，任取两种即可重建第三种，进而拼回原始字节；
恢复时按登记的原始长度返回，补的 0 字节会被裁掉。
"""

from __future__ import annotations

import hashlib
from typing import Dict, Iterable, Tuple

FIRST = "first"
SECOND = "second"
CHECK = "check"
SHARD_TYPES = (FIRST, SECOND, CHECK)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def split(data: bytes) -> Dict[str, bytes]:
    """把原始录音字节切成三种分片。"""
    original_length = len(data)
    half = (original_length + 1) // 2  # 奇数时多出的字节归前半
    first = data[:half]
    second_raw = data[half:]
    if len(second_raw) < half:
        second = second_raw + b"\x00" * (half - len(second_raw))  # 尾部补零
    else:
        second = second_raw
    check = bytes(a ^ b for a, b in zip(first, second))
    return {FIRST: first, SECOND: second, CHECK: check}


def xor_bytes(a: bytes, b: bytes) -> bytes:
    if len(a) != len(b):
        raise ValueError("两个分片长度不一致，无法异或重建")
    return bytes(x ^ y for x, y in zip(a, b))


def reconstruct(available: Dict[str, bytes], original_length: int) -> bytes:
    """从至少两种分片重建原始字节并按原长度裁回。

    ``available`` 的键为分片种类，值为对应字节。

    完整性契约：仅给两种分片时，异或关系在数学上必然自洽，无法只凭分片本身
    发现字节损坏。因此调用方必须先对照登记的分片 SHA-256 逐一核对（见
    ``server.ArchiveBackend._verified_copies``），并在重建后再核对整体长度与
    整体校验值。本函数只负责：校验三类分片等长、XOR 关系成立（提供三类时）、
    长度与登记原长相容，以及裁掉奇数长度时补的 0 字节。
    """
    if len(available) < 2:
        raise ValueError("至少需要两种不同的分片才能恢复录音")

    pieces = dict(available)
    # 任取两种即可推出第三种：
    #   check = first XOR second
    #   first = second XOR check
    #   second = first XOR check
    if CHECK not in pieces:
        pieces[CHECK] = xor_bytes(pieces[FIRST], pieces[SECOND])
    elif FIRST not in pieces:
        pieces[FIRST] = xor_bytes(pieces[SECOND], pieces[CHECK])
    elif SECOND not in pieces:
        pieces[SECOND] = xor_bytes(pieces[FIRST], pieces[CHECK])

    first, second, check = pieces[FIRST], pieces[SECOND], pieces[CHECK]
    if not (len(first) == len(second) == len(check)):
        raise ValueError("分片长度不一致，校验失败")
    if xor_bytes(first, second) != check:
        raise ValueError("分片之间互相对不上，校验失败")

    half = (original_length + 1) // 2
    if len(first) != half:
        raise ValueError("分片长度与登记的原始长度不符")
    return (first + second)[:original_length]


def expected_shard_checksums(data: bytes) -> Dict[str, str]:
    """登记录音时一次性算出三种分片的期望校验值。"""
    return {kind: sha256_hex(chunk) for kind, chunk in split(data).items()}


def types_covering(types: Iterable[str]) -> Tuple[str, ...]:
    """去重并按固定顺序返回分片种类。"""
    return tuple(t for t in SHARD_TYPES if t in set(types))
