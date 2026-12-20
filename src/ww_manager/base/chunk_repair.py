"""按官方 chunkInfos 分块重取损坏的本地文件，只修复坏块。

chunkInfos 形如 [{"start": 0, "end": 104857599, "md5": ...}, ...]，闭区间、
首尾相连、覆盖整份文件。修复就地写入调用方指定的文件。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import verify
from .http import USER_AGENT
from .i18n import t

logger = logging.getLogger("WW_Manager")

RANGE_READ_SIZE = 1024 * 1024
RANGE_TIMEOUT = 30

Chunk = Tuple[int, int, str]


def normalize_chunks(chunks: object, total_size: Optional[int] = None) -> Optional[List[Chunk]]:
    """校验 chunkInfos；不连续、越界或缺字段时返回 None（宁可不修，也不按猜测拼接）。"""
    if not isinstance(chunks, list) or not chunks:
        return None
    result: List[Chunk] = []
    expect = 0
    for item in chunks:
        if not isinstance(item, dict):
            return None
        start, end, digest = item.get("start"), item.get("end"), item.get("md5")
        if not isinstance(start, int) or not isinstance(end, int) or not isinstance(digest, str):
            return None
        if isinstance(start, bool) or isinstance(end, bool):
            return None
        if start != expect or end < start or len(digest) != 32:
            return None
        result.append((start, end, digest.lower()))
        expect = end + 1
    if total_size is not None and expect != total_size:
        return None
    return result


def chunk_map(index: object) -> Dict[str, List[Chunk]]:
    """从索引收集 dest → 分块表；只收覆盖整份文件的分块表。"""
    if not isinstance(index, dict):
        return {}
    result: Dict[str, List[Chunk]] = {}

    def take(item: object) -> None:
        if not isinstance(item, dict):
            return
        dest = item.get("dest")
        raw_size = item.get("size")
        if not isinstance(raw_size, int) or isinstance(raw_size, bool):
            return
        size = raw_size
        if not isinstance(dest, str) or not dest or size <= 0:
            return
        chunks = normalize_chunks(item.get("chunkInfos"), size)
        if chunks:
            result[dest] = chunks

    for item in _as_list(index.get("resource")):
        take(item)
    for group in _as_list(index.get("groupInfos")):
        if not isinstance(group, dict):
            continue
        for item in _as_list(group.get("dstFiles")):
            take(item)
    return result


def _as_list(value: object) -> Iterable:
    return value if isinstance(value, list) else []


def file_md5(path: Path) -> str:
    """整文件 MD5；分块修复的所有摘要计算都走 ww_manager.base.verify。"""
    return verify.file_md5(path)


def bad_chunks(path: Path, chunks: object) -> List[Chunk]:
    """按 chunkInfos 找出本地 md5 不符的分块；分块表不合法时返回空。"""
    normalized = normalize_chunks(chunks)
    if not normalized:
        return []
    return _bad_of(path, normalized)


def _bad_of(path: Path, chunks: List[Chunk]) -> List[Chunk]:
    """返回本地 md5 不符的分块；文件比总分块短时，超出部分也算坏块。"""
    if not path.is_file():
        return []
    digests = verify.chunk_digests(path, chunks)
    return [chunk for chunk, digest in zip(chunks, digests, strict=True) if digest != chunk[2]]


def _fetch_range(
    url: str,
    start: int,
    end: int,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> Optional[bytes]:
    """取一段字节；服务端不支持 Range 或长度不符时返回 None，由调用方整文件重下。"""
    headers = {"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"}
    try:
        with urlopen(Request(url, headers=headers), timeout=RANGE_TIMEOUT) as rsp:
            if rsp.status != 206:
                logger.debug(t("服务端未按 Range 返回（HTTP {status}），放弃分块修复", status=rsp.status))
                return None
            content_range = rsp.headers.get("Content-Range", "")
            if not content_range.startswith(f"bytes {start}-{end}/"):
                logger.debug(t("Content-Range 不符: {range}，放弃分块修复", range=content_range))
                return None
            expected = end - start + 1
            buffer = bytearray()
            while len(buffer) < expected:
                block = rsp.read(min(RANGE_READ_SIZE, expected - len(buffer)))
                if not block:
                    break
                buffer.extend(block)
                if on_bytes is not None:
                    on_bytes(len(block))
            if len(buffer) != expected:
                logger.debug(
                    t(
                        "分块 {start}-{end} 长度不足: {got}/{expected}",
                        start=start,
                        end=end,
                        got=len(buffer),
                        expected=expected,
                    )
                )
                return None
            return bytes(buffer)
    except (HTTPError, URLError, OSError) as e:
        logger.debug(t("分块 {start}-{end} 下载失败: {e}", start=start, end=end, e=e))
        return None


def repair_file(
    url: str,
    path: Path,
    chunks: object,
    expected_md5: Optional[str] = None,
    *,
    label: Optional[str] = None,
    cancelled: Optional[Callable[[], bool]] = None,
    on_verified: Optional[Callable[[Path, str], None]] = None,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> bool:
    """就地重取坏块并复验；返回 True 表示文件现在与清单一致。

    调用前文件可以不存在、被截断或内容损坏；任一分块取不到或全部分块都需重取
    时返回 False，由调用方退回整文件下载。整文件名单 md5 优先，没有 md5 时以各
    分块 md5 为准。on_verified 会在修复好的摘要算完时回调 (path, md5)，
    on_bytes 在每收到一段分块数据时回调字节数。
    """
    name = label or path.name
    normalized = normalize_chunks(chunks)
    if not normalized or not path.is_file():
        return False
    total = normalized[-1][1] + 1
    if path.stat().st_size > total:
        logger.debug(t("{name}: 文件比分块总和更长，放弃分块修复", name=name))
        return False
    # 一次读取同时得到整文件与各分块摘要，省掉「先按块比对、再算整文件」的第二遍盘。
    whole_md5, digests = verify.scan(path, normalized)
    bad = [chunk for chunk, digest in zip(normalized, digests, strict=True) if digest != chunk[2]]
    if not bad:
        # 分块全对但整文件名单不同，说明分块表与清单不是同一版，不能认为修好了。
        return expected_md5 is None or whole_md5 == expected_md5.lower()
    if len(bad) == len(normalized):
        logger.debug(t("{name}: 全部分块都需重取，改为整文件下载", name=name))
        return False
    # 文件比清单短说明尾部整段缺失，补齐这些块才能让大小恢复。
    repaired_mib = sum(end - start + 1 for start, end, _ in bad) // 1048576
    logger.info(
        t(
            "{name}: 按分块修复 {bad}/{total} 个块（约 {mib} MiB）",
            name=name,
            bad=len(bad),
            total=len(normalized),
            mib=repaired_mib,
        )
    )
    try:
        with path.open("r+b" if path.stat().st_size else "w+b") as stream:
            for start, end, digest in bad:
                if cancelled and cancelled():
                    raise KeyboardInterrupt
                payload = _fetch_range(url, start, end, on_bytes)
                if payload is None or verify.digest_of(payload) != digest:
                    return False
                stream.seek(start)
                stream.write(payload)
            stream.truncate(total)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as e:
        logger.debug(t("{name}: 写入分块失败: {e}", name=name, e=e))
        return False
    whole_md5, digests = verify.scan(path, normalized)
    if expected_md5 is not None:
        if whole_md5 != expected_md5.lower():
            logger.warning(t("{name}: 分块已重取但整文件 MD5 仍不符，将整文件重下", name=name))
            return False
    elif any(digest != chunk[2] for chunk, digest in zip(normalized, digests, strict=True)):
        logger.warning(t("{name}: 分块 md5 复验失败，将整文件重下", name=name))
        return False
    logger.info(t("{name}: 分块修复完成", name=name))
    if on_verified is not None and expected_md5 is not None:
        on_verified(path, whole_md5)
    return True


__all__ = [
    "Chunk",
    "bad_chunks",
    "chunk_map",
    "file_md5",
    "normalize_chunks",
    "repair_file",
]
