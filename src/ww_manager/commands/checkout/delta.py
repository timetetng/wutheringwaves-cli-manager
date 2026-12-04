"""跨服切换的尾部差分：只传输与目标服不同的字节区间。

1. 按 Range 从目标服取候选尾部（先取索引 + footer，失败后倍增窗口）；
2. 本地前缀 + 目标尾部算出 md5，命中目标清单才认为可移植；
3. 差异区间存成可逆补丁；应用时 reflink 复制本地文件、写入区间、整文件 md5 校验后
   原子替换。

任一步不满足则退回整文件下载。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Tuple
from urllib.parse import quote, urljoin, urlsplit

from ww_manager.base.errors import ConfigError, NetworkError
from ww_manager.base.fs import reflink_or_copy, supports_reflink
from ww_manager.base.http import request_range
from ww_manager.base.i18n import t
from ww_manager.base.paths import SERVER_DIFF_CACHE_VERSION, game_path, resource_rel_path
from ww_manager.base.verify import check_files, safe_file_md5
from ww_manager.commands.checkout.cache import server_cache_path
from ww_manager.commands.checkout.policy import CACHE_MODES, DEFAULT_CACHE_MODE
from ww_manager.config import SERVER_NAMES
from ww_manager.game.manifests import compute_diff_sets
from ww_manager.game.servers import index_sources
from ww_manager.ui.progress import create_apply_progress, create_download_progress

logger = logging.getLogger("WW_Manager")

PATCH_SCHEMA = 1
PAK_MAGIC = struct.pack("<I", 0x5A6F12E1)
FOOTER_SIZE = 204
MIN_TAIL = 64 * 1024
MAX_PAK_PROBE = 64 * 1024 * 1024
MAX_OTHER_PROBE = 8 * 1024 * 1024
CHUNK = 1024 * 1024
MAX_PATCH_BYTES = 64 * 1024 * 1024
MAX_PATCH_RANGES = 100_000
MAX_PATCH_ENCODED = 64 * 1024 * 1024
PATCH_RATIO_MIN_SIZE = 1024 * 1024
# 尾部探测是可选优化：预算别太长，但也不能短到让大 pak 必然超时——那样每次切服都整包重下。
PROBE_TIMEOUT = 25.0
PROBE_DEADLINE = 30.0
PROBE_BUDGET = 180.0
PROBE_RETRIES = 1
# 每个 worker 最多持有 MAX_PAK_PROBE 的尾部缓冲，并发数决定探测阶段的峰值内存。
PROBE_WORKERS = 6
PROBE_HEADER = 64 * 1024
# 下载后本地比对的块大小；只读差异块，相同的块直接跳过。
LOCAL_DIFF_BLOCK = 4 * 1024 * 1024
# 资源节点选路：拉一小段比吞吐，首个响应快不代表能跑满带宽。
CDN_SAMPLE_BYTES = 8 * 1024 * 1024
CDN_PROBE_TIMEOUT = 15.0


@dataclass(frozen=True)
class DeltaContext:
    game_folder: Path
    diff_cache_dir: Path
    md5_cache: Any


class DeltaTransfer(Protocol):
    def download_diff(self, dst: str, to_download: Any, dst_ctx: Dict[str, Any], *, force_space: bool) -> int: ...
    def check_download_space(self, tasks: List[dict], force_space: bool = False) -> None: ...


class DeltaSource(Protocol):
    def isolate_source_only(self, src: str, dest: str) -> None: ...


class DeltaConfig(Protocol):
    def update_local_config(self, *, tier_switched: bool = True) -> None: ...


@dataclass(frozen=True)
class DeltaServices:
    context: DeltaContext
    transfer: DeltaTransfer
    source: DeltaSource
    config: DeltaConfig


def _safe_md5(context: DeltaContext, path: Path) -> Optional[str]:
    if not path.exists() or not path.is_file():
        return None
    return context.md5_cache.get(path)


def _resource_path(game_folder: Path, dest: str) -> Path:
    return game_path(game_folder, dest)


def _md5_prefix(path: Path, length: int) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        left = length
        while left:
            block = f.read(min(8 << 20, left))
            if not block:
                raise ConfigError(t("读取本地文件失败: {path}", path=path))
            h.update(block)
            left -= len(block)
    return h.hexdigest()


def _md5_prefix_plus(path: Path, prefix: int, tail: bytes) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        left = prefix
        while left:
            block = f.read(min(8 << 20, left))
            if not block:
                raise ConfigError(t("读取本地文件失败: {path}", path=path))
            h.update(block)
            left -= len(block)
    h.update(tail)
    return h.hexdigest()


def _probe_range(url: str, start: int, end: int, deadline: Optional[float] = None) -> bytes:
    timeout = PROBE_TIMEOUT
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NetworkError(t("目标服探测超时"))
        timeout = min(timeout, remaining)
    return request_range(url, start, end, timeout=timeout, retries=PROBE_RETRIES)


def _parse_pak_footer(data: bytes) -> Optional[Tuple[int, int]]:
    """返回 (index_offset, index_size)；不是可识别的 pak footer 时返回 None。"""
    at = data.rfind(PAK_MAGIC)
    if at < 0 or at + 32 > len(data):
        return None
    try:
        index_offset, index_size = struct.unpack_from("<qq", data, at + 8)
    except struct.error:
        return None
    if index_offset < 0 or index_size < 0:
        return None
    return index_offset, index_size


class RangeBudget:
    """收集差异区间，同时守住字节数、区间条数与编码后大小。

    逐字节交替的数据会产出成千上万条单字节区间，等全部算完再判断已经晚了：
    区间对象和 base64 编码本身就是内存峰值。
    """

    def __init__(self) -> None:
        self.ranges: List[Tuple[int, bytes, bytes]] = []
        self.changed = 0
        self.encoded = 0

    def add(self, offset: int, source: bytes, target: bytes) -> bool:
        """收一条区间；任一项超限返回 False。"""
        self.changed += len(source)
        self.encoded += (len(source) + len(target)) * 4 // 3 + 40
        if self.changed > MAX_PATCH_BYTES or len(self.ranges) >= MAX_PATCH_RANGES:
            return False
        if self.encoded > MAX_PATCH_ENCODED:
            return False
        self.ranges.append((offset, source, target))
        return True


def _runs(offset: int, src: bytes, dst: bytes, budget: RangeBudget) -> bool:
    """把一段字节里的连续差异收进预算，返回 False 表示已超限。"""
    start = None
    for i, (a, b) in enumerate(zip(src, dst, strict=False)):
        if a == b:
            if start is not None:
                if not budget.add(offset + start, src[start:i], dst[start:i]):
                    return False
                start = None
        elif start is None:
            start = i
    if start is not None:
        return budget.add(offset + start, src[start:], dst[start:])
    return True


def _diff_ranges(local: Path, offset: int, target_tail: bytes) -> Optional[List[Tuple[int, bytes, bytes]]]:
    """比较本地 [offset:] 与目标尾部，返回 (绝对偏移, 源字节, 目标字节)。

    区间条数或编码后大小超过补丁上限时返回 None，调用方改走整文件下载。
    """
    budget = RangeBudget()
    with open(local, "rb") as f:
        f.seek(offset)
        local_tail = f.read(len(target_tail))
    if len(local_tail) != len(target_tail):
        raise ConfigError(t("本地文件尾部长度与目标不一致"))
    for base in range(0, len(target_tail), CHUNK):
        src_chunk = local_tail[base : base + CHUNK]
        dst_chunk = target_tail[base : base + CHUNK]
        if src_chunk == dst_chunk:
            continue
        # 块内再逐字节找连续差异；典型 pak 只有索引/哈希区不同，块命中率很高。
        if not _runs(offset + base, src_chunk, dst_chunk, budget):
            return None
    return budget.ranges


def _local_diff_ranges(source: Path, target: Path, size: int) -> Optional[List[Tuple[int, bytes, bytes]]]:
    """本地逐块比对两个整文件；差异超过补丁上限时返回 None。"""
    budget = RangeBudget()
    with open(source, "rb") as a, open(target, "rb") as b:
        offset = 0
        while offset < size:
            n = min(LOCAL_DIFF_BLOCK, size - offset)
            src_chunk = a.read(n)
            dst_chunk = b.read(n)
            if len(src_chunk) != n or len(dst_chunk) != n:
                return None
            if src_chunk != dst_chunk:
                for base in range(0, n, CHUNK):
                    s = src_chunk[base : base + CHUNK]
                    d = dst_chunk[base : base + CHUNK]
                    if s == d:
                        continue
                    if not _runs(offset + base, s, d, budget):
                        return None
            offset += n
    return budget.ranges


def _encoded_size(ranges: List[Tuple[int, bytes, bytes]]) -> int:
    """补丁里区间编码后的大致字节数：base64 放大三分之一，每条还有 o/s/d 字段。"""
    return sum((len(s) + len(d)) * 4 // 3 + 40 for _o, s, d in ranges)


def _patch_worth_it(ranges: List[Tuple[int, bytes, bytes]], changed: int, size: int) -> bool:
    """区间补丁值得存吗：字节、区间数、编码后大小超限都放弃。"""
    if changed > MAX_PATCH_BYTES or len(ranges) > MAX_PATCH_RANGES:
        return False
    if _encoded_size(ranges) > MAX_PATCH_ENCODED:
        return False
    return not (size >= PATCH_RATIO_MIN_SIZE and changed * 5 > size)


def _encode_ranges(ranges: List[Tuple[int, bytes, bytes]]) -> List[dict]:
    return [
        {"o": o, "s": base64.b64encode(s).decode("ascii"), "d": base64.b64encode(d).decode("ascii")}
        for o, s, d in ranges
    ]


def _decode_ranges(items: Any) -> List[Tuple[int, bytes, bytes]]:
    if not isinstance(items, list):
        raise ConfigError(t("补丁区间格式损坏"))
    out = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("o"), int):
            raise ConfigError(t("补丁区间格式损坏"))
        try:
            out.append((item["o"], base64.b64decode(item["s"]), base64.b64decode(item["d"])))
        except Exception as e:
            raise ConfigError(t("补丁区间编码损坏: {e}", e=e)) from e
    return out


def _patch_dir(services: DeltaServices, src: str, dst: str) -> Path:
    return services.context.diff_cache_dir / "delta" / f"{src}-{dst}"


def _patch_path(services: DeltaServices, src: str, dst: str, dest: str) -> Path:
    rel = resource_rel_path(dest)
    return _patch_dir(services, src, dst) / rel.parent / (rel.name + ".patch")


def _save_patch(services: DeltaServices, src: str, dst: str, dest: str, data: dict) -> None:
    path = _patch_path(services, src, dst, dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _drop_patches(services: DeltaServices, src: str, dst: str, dest: str) -> None:
    """删掉两个方向的补丁文件；两版文件不等长时它们无法还原。"""
    for a, b in ((src, dst), (dst, src)):
        path = _patch_path(services, a, b, dest)
        if path.is_file():
            with suppress(OSError):
                path.unlink()


def _load_patch(services: DeltaServices, src: str, dst: str, dest: str) -> Optional[dict]:
    for a, b in ((src, dst), (dst, src)):
        path = _patch_path(services, a, b, dest)
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("schema") != PATCH_SCHEMA:
            continue
        if not isinstance(data.get("size"), int) or not data.get("src_md5") or not data.get("dst_md5"):
            continue
        try:
            data["_ranges"] = _decode_ranges(data.get("ranges"))
        except ConfigError:
            continue
        data["_forward"] = a == src
        return data
    return None


def _apply_patch(path: Path, patch: dict, forward: bool, current_md5: Optional[str] = None) -> bool:
    """把补丁写到 path 的临时副本；整文件 md5 通过才替换。失败返回 False。"""
    try:
        size = int(patch["size"])
        src_md5 = str(patch["src_md5"])
        dst_md5 = str(patch["dst_md5"])
        ranges = patch.get("_ranges") or _decode_ranges(patch["ranges"])
        source_md5, target_md5 = (src_md5, dst_md5) if forward else (dst_md5, src_md5)
        if any(len(old) != len(new) for _offset, old, new in ranges):
            logger.debug(t("补丁改写了文件长度，放弃补丁 {path}", path=path))
            return False
        current = current_md5 or safe_file_md5(path)
        if current == target_md5:
            return True
        if current != source_md5:
            logger.debug(t("本地摘要与补丁源不符，放弃补丁 {path}", path=path))
            return False
        if not path.is_file() or path.stat().st_size != size:
            logger.debug(t("本地文件不是补丁写成时的版本，放弃补丁 {path}", path=path))
            return False
    except (KeyError, TypeError, ValueError, OSError, ConfigError) as e:
        logger.warning(t("补丁结构损坏，改整文件下载 {path}: {e}", path=path, e=e))
        return False

    tmp = path.with_name(path.name + ".wwdelta.tmp")
    try:
        reflink_or_copy(path, tmp)
        with open(tmp, "r+b") as f:
            for offset, source, target in ranges:
                old, new = (source, target) if forward else (target, source)
                f.seek(offset)
                if f.read(len(old)) != old:
                    raise ConfigError(t("补丁源字节与本地文件不符"))
                f.seek(offset)
                f.write(new)
        if safe_file_md5(tmp) != target_md5:
            logger.debug(t("补丁写入后摘要不符，放弃补丁 {path}", path=path))
            return False
        os.replace(tmp, path)
        return True
    except (OSError, ConfigError, ValueError) as e:
        logger.warning(t("补丁应用失败，改整文件下载 {path}: {e}", path=path, e=e))
        return False
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _prefix_matches(url: str, local: Path, length: int, deadline: Optional[float] = None) -> bool:
    """目标服尾部起点之前的字节必须与本地一致；否则尾部补丁不可能得到目标 md5。"""
    if length <= 0:
        return True
    remote = _probe_range(url, 0, length - 1, deadline)
    with open(local, "rb") as f:
        return f.read(length) == remote


def _probe_pak_tail(
    url: str, local: Path, size: int, want_md5: str, deadline: Optional[float] = None
) -> Optional[Tuple[int, List[Tuple[int, bytes, bytes]]]]:
    """先试索引+footer，再倍增尾部；命中则返回 (尾部起点, 差异区间)。"""
    if size < FOOTER_SIZE:
        return None
    footer = _probe_range(url, size - FOOTER_SIZE, size - 1, deadline)
    parsed = _parse_pak_footer(footer)
    index_size = parsed[1] if parsed else 0
    cap = min(size, MAX_PAK_PROBE)
    # index_size 来自清单，首个窗口也要受 cap 约束：该 Range 请求会把整段读进内存。
    window = min(max(MIN_TAIL, index_size + FOOTER_SIZE + MIN_TAIL), cap)
    start = max(0, size - window)
    if not _prefix_matches(url, local, min(PROBE_HEADER, start), deadline):
        return None
    tail = _probe_range(url, start, size - 1, deadline)
    while True:
        if len(tail) == size - start and _md5_prefix_plus(local, start, tail) == want_md5:
            ranges = _diff_ranges(local, start, tail)
            return None if ranges is None else (start, ranges)
        if start == 0 or size - start >= cap:
            return None
        new_start = max(0, size - min(size, (size - start) * 2))
        if new_start >= start:
            return None
        prefix = _probe_range(url, new_start, start - 1, deadline)
        tail = prefix + tail
        start = new_start


def _probe_plain_tail(
    url: str, local: Path, size: int, want_md5: str, deadline: Optional[float] = None
) -> Optional[Tuple[int, List[Tuple[int, bytes, bytes]]]]:
    start = max(0, size - MIN_TAIL)
    tail = _probe_range(url, start, size - 1, deadline)
    while True:
        if _md5_prefix_plus(local, start, tail) == want_md5:
            ranges = _diff_ranges(local, start, tail)
            return None if ranges is None else (start, ranges)
        if start == 0 or size - start >= MAX_OTHER_PROBE:
            return None
        new_start = max(0, size - min(size, (size - start) * 2))
        tail = _probe_range(url, new_start, start - 1, deadline) + tail
        start = new_start


def _discover(
    services: DeltaServices, local: Path, dest: str, item: dict, url: str, deadline: Optional[float] = None
) -> Optional[dict]:
    size = int(item["size"])
    if local.stat().st_size != size:
        return None
    if dest.lower().endswith(".pak"):
        found = _probe_pak_tail(url, local, size, item["md5"], deadline)
    else:
        found = _probe_plain_tail(url, local, size, item["md5"], deadline)
    if not found:
        return None
    _start, ranges = found
    if not ranges:
        return None
    changed = sum(len(new) for _o, _s, new in ranges)
    # 逐字节交替差异会生成几十万条区间，JSON/base64 反而放大几十倍；
    # 大段不同也不值得存补丁，直接整文件下载更省内存和空间。
    if not _patch_worth_it(ranges, changed, size):
        logger.debug(
            t(
                "差异过大，放弃补丁: {dest} 差异 {diff} MiB / 文件 {size} MiB",
                dest=dest,
                diff=f"{changed / 2**20:.1f}",
                size=f"{size / 2**20:.1f}",
            )
        )
        return None
    payload = {
        "schema": PATCH_SCHEMA,
        "size": size,
        "md5": item["md5"],
        "ranges": _encode_ranges(ranges),
    }
    logger.debug(t("分析差异: {dest} 仅 {bytes} 字节不同", dest=dest, bytes=changed))
    return payload


def _snapshot_dir(services: DeltaServices) -> Path:
    return services.context.diff_cache_dir / "staging"


def _snapshot_before_download(
    services: DeltaServices, src: str, download: List[Tuple[str, int, str]], src_map: dict
) -> Dict[str, Path]:
    """下载会覆盖本地文件，先留一份源版本的 reflink 快照，下完才能本地差分出补丁。"""
    snapshots: Dict[str, Path] = {}
    for dest, _size, _md5 in download:
        source = src_map.get(dest)
        local = _resource_path(services.context.game_folder, dest)
        if not source or not local.is_file():
            continue
        if _safe_md5(services.context, local) != source["md5"]:
            continue
        snap = _snapshot_dir(services) / dest
        try:
            snap.parent.mkdir(parents=True, exist_ok=True)
            if snap.exists():
                snap.unlink()
            reflink_or_copy(local, snap)
        except OSError as e:
            logger.debug(t("快照失败，无法本地差分 {dest}: {e}", dest=dest, e=e))
            with suppress(OSError):
                snap.unlink()
            _store_full_cache(services, src, dest, source["md5"], local)
            continue
        snapshots[dest] = snap
    return snapshots


def _drop_snapshots(services: DeltaServices, snapshots: Dict[str, Path]) -> None:
    """删掉本次创建的 staging 快照；下载失败时也不留占地文件。"""
    if not snapshots:
        return
    for snap in snapshots.values():
        with suppress(OSError):
            snap.unlink()
    # staging 只放本工具的临时快照，整目录删掉可以顺手清掉上一轮遗留。
    with suppress(OSError):
        shutil.rmtree(_snapshot_dir(services))


def _patch_after_download(
    services: DeltaServices,
    src: str,
    dst: str,
    snapshots: Dict[str, Path],
    src_map: dict,
    dst_map: dict,
) -> int:
    """下载完成后本地比对源/DEP 两份文件：差得少存补丁并删掉整份，差太多保留源服整份。"""
    stored = 0
    for dest, snap in snapshots.items():
        source = src_map.get(dest)
        item = dst_map.get(dest)
        local = _resource_path(services.context.game_folder, dest)
        try:
            if not source or not item or not local.is_file():
                continue
            size = int(item["size"])
            # 补丁按固定偏移改写等长字节，两版长度不同时逐块比对照样会截断尾部。
            ranges = _local_diff_ranges(snap, local, size) if snap.stat().st_size == size else None
            changed = sum(len(d) for _o, _s, d in ranges) if ranges else None
            if ranges and changed is not None and _patch_worth_it(ranges, changed, size):
                payload = {
                    "schema": PATCH_SCHEMA,
                    "size": size,
                    "md5": item["md5"],
                    "ranges": _encode_ranges(ranges),
                    "src_md5": source["md5"],
                    "dst_md5": item["md5"],
                }
                _save_patch(services, src, dst, dest, payload)
                # 补丁已能双向恢复，整份缓存多余（下载时回填的那一份）。
                full = _full_cache_path(services, dst, dest)
                if full.is_file():
                    full.unlink()
                stored += 1
                logger.debug(t("本地差分已缓存: {dest} 仅 {bytes} 字节不同", dest=dest, bytes=changed))
            else:
                # 差不出补丁：留下源服整份，反向切换才不用重新下载。
                _store_full_cache(services, src, dest, source["md5"], snap)
        except (OSError, KeyError, TypeError, ValueError) as e:
            logger.debug(t("下载后本地差分失败 {dest}: {e}", dest=dest, e=e))
        finally:
            if snap.exists():
                snap.unlink()
    return stored


def _twin_index(src_ctx: Dict[str, Any]) -> Dict[Tuple[str, int], dict]:
    """源服清单按 (文件名, 大小) 建索引：各服同一份包可能只是换了目录。"""
    index: Dict[Tuple[str, int], dict] = {}
    for item in src_ctx.get("resource") or []:
        dest = item.get("dest")
        if isinstance(dest, str) and dest:
            index.setdefault((Path(dest).name.lower(), int(item.get("size") or 0)), item)
    return index


def _full_cache_path(services: DeltaServices, server: str, dest: str) -> Path:
    return server_cache_path(services.context.diff_cache_dir, server, dest)


def _restore_cached_file(services: DeltaServices, cached: Path, local: Path, expected_md5: str) -> bool:
    """把完整缓存原子恢复到游戏目录；失败返回 False，让调用方走下载。

    这里不重新哈希整个恢复文件：缓存命中前刚用 _safe_md5 按 mtime/ctime/size
    校验过，恢复后再读几十 GiB 会让完整缓存失去“避免整文件重读”的意义。
    """
    local.parent.mkdir(parents=True, exist_ok=True)
    tmp = local.with_name(local.name + ".wwfull.tmp")
    try:
        reflink_or_copy(cached, tmp)
        os.replace(tmp, local)
        services.context.md5_cache.set(local, expected_md5)
        return True
    except OSError as e:
        logger.warning(t("完整缓存恢复失败，改整文件下载 {path}: {e}", path=local, e=e))
        with suppress(OSError):
            tmp.unlink()
        return False


def _keep_source(
    services: DeltaServices,
    src: str,
    dst: str,
    dest: str,
    source: Optional[dict],
    item: dict,
    local: Path,
    target: Optional[Path],
) -> Optional[str]:
    """覆盖本地文件前留下源服版本，返回 patch、full 或 None（没留成）。

    target 是现成的目标服文件时才能本地差分；差不出就留源服整份。本地不是
    源服版本（摘要对不上）时没有可留的内容。
    """
    if not source or not local.is_file():
        return None
    if _safe_md5(services.context, local) != source["md5"]:
        return None
    size = int(item["size"])
    if target is not None and local.stat().st_size == size and target.stat().st_size == size:
        ranges = _local_diff_ranges(local, target, size)
        changed = sum(len(d) for _o, _s, d in ranges) if ranges else None
        if ranges and changed is not None and _patch_worth_it(ranges, changed, size):
            payload = {
                "schema": PATCH_SCHEMA,
                "size": size,
                "md5": item["md5"],
                "ranges": _encode_ranges(ranges),
                "src_md5": source["md5"],
                "dst_md5": item["md5"],
            }
            _save_patch(services, src, dst, dest, payload)
            return "patch"
    _store_full_cache(services, src, dest, source["md5"], local)
    return "full" if _full_cache_path(services, src, dest).is_file() else None


def _restore_from_cache(
    services: DeltaServices,
    src: str,
    dst: str,
    dest: str,
    source: Optional[dict],
    item: dict,
    local: Path,
    *,
    keep_source: bool,
) -> Optional[str]:
    """目标服完整缓存命中时恢复本地文件，返回缓存、patch、full 或 None（未命中）。

    keep_source 为真时先给源服版本留一份可逆副本：patch 模式不保存目标服整份，
    直接覆盖会让切回源服时无物可恢复。
    """
    cached = _full_cache_path(services, dst, dest)
    if not cached.is_file() or _safe_md5(services.context, cached) != item["md5"]:
        return None
    kept = _keep_source(services, src, dst, dest, source, item, local, cached) if keep_source else None
    if not _restore_cached_file(services, cached, local, item["md5"]):
        return None
    if kept == "patch":
        # 补丁已经能双向恢复，目标服这份整份缓存多余。
        with suppress(OSError):
            cached.unlink()
        return "patch"
    return kept or "cache"


def _patch_covers(services: DeltaServices, dest: str, src: str, dst: str, src_map: dict, dst_map: dict) -> bool:
    """补丁文件存在且记录的两个摘要分别对应现版本才算可用。

    只校验结构、摘要与区间列表，不解码区间：补丁真的坏了，应用阶段会回退
    整文件下载，这里只避免把明显对不上的旧补丁算进「切回不用下载」。
    """
    wanted = {src: (src_map.get(dest) or {}).get("md5"), dst: (dst_map.get(dest) or {}).get("md5")}
    for a, b in ((src, dst), (dst, src)):
        path = _patch_path(services, a, b, dest)
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("schema") != PATCH_SCHEMA:
            continue
        if not isinstance(data.get("ranges"), list):
            continue
        if data.get("src_md5") != wanted[a] or data.get("dst_md5") != wanted[b]:
            continue
        return True
    return False


def _reverse_estimate(
    services: DeltaServices, src: str, dst: str, src_map: dict, dst_map: dict, diff: List[str]
) -> Tuple[int, int]:
    """切回源服要重新下载的文件数与字节数：既无本地副本也无有效补丁，且本地已不是源服版本。"""
    count = 0
    total = 0
    for dest in diff:
        if _full_cache_path(services, src, dest).is_file():
            continue
        if _patch_covers(services, dest, src, dst, src_map, dst_map):
            continue
        source = src_map.get(dest)
        if not source:
            continue
        local = _resource_path(services.context.game_folder, dest)
        if local.is_file() and local.stat().st_size == int(source["size"]):
            # 本地还是源服版本，切回来不用下载。
            continue
        count += 1
        total += int(source["size"])
    return count, total


def _store_full_cache(services: DeltaServices, server: str, dest: str, expected_md5: str, path: Path) -> None:
    """把一份完整文件放进某服的本地缓存；reflink 可用时几乎不占额外空间。

    失败只记警告：缓存是加速手段，不能因为缓存写不进去就让已经校验通过的切换失败。
    """
    cache = _full_cache_path(services, server, dest)
    if cache.is_file() and _safe_md5(services.context, cache) == expected_md5:
        return
    if not path.is_file():
        return
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(cache.name + ".tmp")
    try:
        reflink_or_copy(path, tmp)
        os.replace(tmp, cache)
        services.context.md5_cache.set(cache, expected_md5)
    except OSError as e:
        logger.warning(t("完整缓存写入失败，保留补丁模式 {dest}: {e}", dest=dest, e=e))
        with suppress(OSError):
            tmp.unlink()


def _copy_twin(services: DeltaServices, twin: Path, local: Path) -> bool:
    """把同名同大小的另一份本地文件 reflink 到目标位置；失败交给下载。"""
    local.parent.mkdir(parents=True, exist_ok=True)
    tmp = local.with_name(local.name + ".twin")
    try:
        reflink_or_copy(twin, tmp)
        os.replace(tmp, local)
        return True
    except OSError as e:
        logger.debug(t("本地复用失败，改为下载 {name}: {e}", name=local.name, e=e))
        with suppress(OSError):
            tmp.unlink()
        return False


def _select_resource_cdn(dst_ctx: Dict[str, Any]) -> None:
    """按真实吞吐选 CDN：首个响应快不代表能跑满带宽。"""
    info = dst_ctx.get("info") or {}
    resource = dst_ctx.get("resource") or []
    sample = next((item for item in resource if int(item.get("size") or 0) >= CDN_SAMPLE_BYTES), None)
    if sample is None:
        sample = next((item for item in resource if int(item.get("size") or 0) >= 64 * 1024), None)
    if not sample:
        return
    dest = sample.get("dest")
    if not isinstance(dest, str) or not dest:
        return
    size = int(sample["size"])
    candidates = [cdn for cdn, _url in index_sources(info)]
    if len(candidates) <= 1:
        return
    # 档位包在自己的 baseUrl 下，只能取清单给的路径；公共资源没有 url，按资源根拼。
    sample_url = sample.get("url")
    if isinstance(sample_url, str) and sample_url:
        target_path = urlsplit(sample_url).path
    else:
        target_path = f"{dst_ctx.get('res_base') or ''}/{dest}"
    urls = [(cdn, quote(urljoin(cdn, target_path), safe=":/")) for cdn in candidates]
    want = min(CDN_SAMPLE_BYTES, size) - 1

    def measure(url: str) -> float:
        started = time.monotonic()
        try:
            got = request_range(url, 0, want, timeout=CDN_PROBE_TIMEOUT, retries=0)
        except (NetworkError, OSError):
            return 0.0
        elapsed = max(time.monotonic() - started, 1e-3)
        return len(got) / elapsed

    best_cdn, best_speed = "", 0.0
    pool = ThreadPoolExecutor(max_workers=min(4, len(urls)))
    futures = {pool.submit(measure, url): cdn for cdn, url in urls}
    try:
        for future in as_completed(futures):
            try:
                speed = future.result()
            except (NetworkError, OSError):
                continue
            if speed > best_speed:
                best_cdn, best_speed = futures[future], speed
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if best_speed <= 0 or not best_cdn:
        return
    dst_ctx["cdn"] = best_cdn
    logger.info(
        t(
            "资源 CDN: {host}（{speed} MiB/s）",
            host=best_cdn.split("//")[-1].split("/")[0],
            speed=f"{best_speed / 2**20:.1f}",
        )
    )


def checkout_delta(
    services: DeltaServices,
    src: str,
    dst: str,
    src_ctx: Dict[str, Any],
    dst_ctx: Dict[str, Any],
    *,
    force_space: bool = False,
    cache_mode: str = DEFAULT_CACHE_MODE,
) -> None:
    """用尾部差分完成一次切换；无法差分的文件在内部退回整文件下载。

    失败抛 WWError / OSError，由调用方 use_case.checkout 决定是否退回全量同步。
    cache_mode 只影响本地缓存的形态：

    - patch：只存尾部区间补丁和无法差分的整文件；
    - full：保存两服的完整差异文件，下次切换直接 reflink 恢复，网络为 0；
    - auto：reflink 可用时用 full，否则用 patch。
    """
    if cache_mode not in CACHE_MODES:
        raise ConfigError(t("无效的缓存策略: {mode}", mode=cache_mode))
    use_full = cache_mode == "full" or (cache_mode == "auto" and supports_reflink(services.context.game_folder))
    _select_resource_cdn(dst_ctx)
    _same, diff_or_new, only_src = compute_diff_sets(src_ctx["resource"], dst_ctx["resource"])
    src_map = {item["dest"]: item for item in src_ctx["resource"]}
    dst_map = {item["dest"]: item for item in dst_ctx["resource"]}
    download: List[Tuple[str, int, str]] = []
    patches: Dict[str, dict] = {}
    twins = _twin_index(src_ctx)
    probe_jobs: List[Tuple[str, dict, Path, str, dict, Optional[str]]] = []
    restored = 0
    already = 0
    kept_patch = 0
    kept_full = 0

    # 先判断目标服是否已有缓存：首次切换和热切换的文案必须区分开。
    target_cached = 0
    for dest in diff_or_new:
        if use_full:
            if _full_cache_path(services, dst, dest).is_file():
                target_cached += 1
        elif _patch_covers(services, dest, src, dst, src_map, dst_map):
            target_cached += 1
    if target_cached:
        logger.info(
            t(
                "{src} -> {dst}: 应用缓存中...（{cached}/{count} 个差异文件已有缓存）",
                src=src,
                dst=dst,
                cached=target_cached,
                count=len(diff_or_new),
            )
        )
    else:
        logger.info(t("{src} -> {dst}: 首次切换，正在校验本地文件并建立缓存...", src=src, dst=dst))
    if not use_full:
        pending_reverse = [
            dest
            for dest in diff_or_new
            if not _full_cache_path(services, src, dest).is_file()
            and not _patch_covers(services, dest, src, dst, src_map, dst_map)
        ]
        if pending_reverse:
            logger.info(
                t(
                    "{count} 个文件还没有{server}的本地副本，本次会存一份，切回来时不用重新下载",
                    count=len(pending_reverse),
                    server=t(SERVER_NAMES.get(src, src)),
                )
            )

    progress = create_download_progress()
    progress.start()
    # 复用校验模块的并行 MD5：按文件并发，按字节推进总进度；缓存命中也会补齐字节。
    status = check_files(
        [
            (dest, _resource_path(services.context.game_folder, dest), int(dst_map[dest]["size"]), dst_map[dest]["md5"])
            for dest in diff_or_new
        ],
        cache=services.context.md5_cache,
        progress=progress,
        description=t("校验本地文件"),
    )

    progress.stop()
    # 校验可能花几十秒；先落盘，用户中断后下次不必把几十 GB 重新哈希。
    save_cache = getattr(services.context.md5_cache, "save", None)
    if callable(save_cache):
        save_cache()
    logger.info(t("校验完成: 本地摘要已就绪，开始处理 {count} 个差异文件...", count=len(diff_or_new)))
    phase = create_apply_progress()
    phase.disable = not sys.stderr.isatty()
    phase_task = phase.add_task(t("处理差异"), total=len(diff_or_new), kind="overall")
    phase.start()

    for index, dest in enumerate(diff_or_new, 1):
        phase.update(
            phase_task,
            advance=1,
            description=t("处理差异 {index}/{count}: {dest}", index=index, count=len(diff_or_new), dest=dest),
        )
        item = dst_map[dest]
        local = _resource_path(services.context.game_folder, dest)
        source = src_map.get(dest)
        # 补丁只重写等长字节；源服没这份文件或两版长度不同时，存过的补丁还原不了。
        if source is None or int(source["size"]) != int(item["size"]):
            _drop_patches(services, src, dst, dest)
        state = status.get(dest)
        # 大小不符或缺失的文件没必要再算整文件 MD5；check_files 已经算过的会命中缓存。
        local_md5 = None if state in ("missing", "size") else _safe_md5(services.context, local)
        # 大小与目标清单不同时主循环没有摘要；覆盖前补算一次，否则源服版本
        # 既没有完整缓存也没有补丁，切回来只能重新下载。
        if use_full and source is not None and local_md5 is None and local.is_file():
            local_md5 = _safe_md5(services.context, local)

        # 已经是目标版本：只补缓存，不必再探测或下载。
        if local_md5 == item["md5"]:
            already += 1
            if use_full:
                _store_full_cache(services, dst, dest, item["md5"], local)
            continue

        # 源服版本先留一份完整缓存，反向切换就不用再请求网络。
        if use_full and source and local_md5 == source["md5"]:
            _store_full_cache(services, src, dest, source["md5"], local)

        # 完整缓存命中：直接 reflink，网络为 0。
        outcome = _restore_from_cache(services, src, dst, dest, source, item, local, keep_source=not use_full)
        if outcome is not None:
            restored += 1
            if outcome == "patch":
                kept_patch += 1
            elif outcome == "full":
                kept_full += 1
            continue

        cached = _load_patch(services, src, dst, dest)
        if cached and cached.get("size") == item["size"]:
            target_md5 = cached["dst_md5"] if cached.get("_forward", True) else cached["src_md5"]
            if target_md5 == item["md5"]:
                # 带上本轮已算好的摘要：否则 _apply_patch 命中缓存时仍会整份重算大文件。
                cached["_current_md5"] = local_md5
                patches[dest] = cached
                continue

        if not local.is_file() or not source or local_md5 != source["md5"]:
            outcome = _restore_from_cache(services, src, dst, dest, source, item, local, keep_source=not use_full)
            if outcome is not None:
                restored += 1
                if outcome == "patch":
                    kept_patch += 1
                elif outcome == "full":
                    kept_full += 1
                continue
            # 各服对同一份包可能只是换了目录；同名同大小的本机文件先拷过来，
            # 命中目标摘要就算完成，否则先当探测/差分基底。
            twin = twins.get((Path(dest).name.lower(), int(item["size"])))
            if twin is not None:
                twin_local = _resource_path(services.context.game_folder, twin["dest"])
                if twin_local.is_file() and _copy_twin(services, twin_local, local):
                    local_md5 = _safe_md5(services.context, local)
                    if local_md5 == item["md5"]:
                        already += 1
                        continue
            download.append((dest, int(item["size"]), item["md5"]))
            continue
        # 档位包清单项自带 baseUrl，优先用它，避免把 pak 拼到公共资源路径下。
        url = item.get("url") or quote(urljoin(dst_ctx["cdn"], f"{dst_ctx['res_base']}/{dest}"), safe=":/")
        probe_jobs.append((dest, item, local, url, source, local_md5))

    phase.stop()

    # 目标服尾部探测是网络请求，逐个做会把首次切换拖成几分钟；并发探测，
    # 主线程只负责收集结果和写补丁文件。
    if probe_jobs:
        logger.info(t("开始探测目标服差异: {count} 个文件...", count=len(probe_jobs)))
        probe_budget_deadline = time.monotonic() + PROBE_BUDGET
        probe_progress = create_apply_progress()
        probe_progress.disable = not sys.stderr.isatty()
        probe_task = probe_progress.add_task(t("探测目标服差异"), total=len(probe_jobs), kind="overall")
        probe_progress.start()

        def probe_one(entry: Tuple[str, dict, Path, str, dict, Optional[str]]):
            dest, item, local, url, _source, _local_md5 = entry
            try:
                deadline = min(time.monotonic() + PROBE_DEADLINE, probe_budget_deadline)
                return dest, item, _source, _local_md5, _discover(services, local, dest, item, url, deadline), None
            except (NetworkError, ConfigError, OSError) as e:
                # 进度条显示期间不要从工作线程直接写日志，否则会把进度条撕开；
                # 失败在探测结束后统一汇总。
                return dest, item, _source, _local_md5, None, e

        failures = []
        with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(probe_jobs))) as pool:
            futures = [pool.submit(probe_one, entry) for entry in probe_jobs]
            for future in as_completed(futures):
                dest, item, source, local_md5, patch, error = future.result()
                probe_progress.update(probe_task, advance=1, description=t("探测目标服差异: {dest}", dest=dest))
                if error is not None:
                    failures.append((dest, error))
                if not patch:
                    # 差不出补丁的文件同样要下载；下载前先快照源版本，
                    # 下完再本地差分：差得少就存补丁删整份，差太多才留源服整份。
                    download.append((dest, int(item["size"]), item["md5"]))
                    continue
                patch.update({"size": int(item["size"]), "src_md5": source["md5"], "dst_md5": item["md5"]})
                try:
                    _save_patch(services, src, dst, dest, patch)
                except OSError as e:
                    logger.warning(t("补丁缓存写入失败，直接应用 {dest}: {e}", dest=dest, e=e))
                patch["_current_md5"] = local_md5
                patches[dest] = patch
        probe_progress.stop()
        if failures:
            logger.warning(
                t(
                    "目标服探测失败 {count} 个，已转整文件下载（首个: {dest}: {error}）",
                    count=len(failures),
                    dest=failures[0][0],
                    error=failures[0][1],
                )
            )
            for failed_dest, failed_error in failures[1:]:
                logger.debug(t("目标服探测失败 {dest}: {error}", dest=failed_dest, error=failed_error))

    logger.info(
        t(
            "处理完成: 已就绪 {ready}，缓存可用 {cached}（完整 {full}，补丁 {patch}），待下载 {pending}",
            ready=already,
            cached=restored + len(patches),
            full=restored,
            patch=len(patches),
            pending=len(download),
        )
    )

    # 先应用差分，再下载无法差分的文件；每个文件都是原子替换。
    # 文件间互不依赖，按小批线程并行。
    def apply_one(entry: Tuple[str, dict]) -> Tuple[str, bool]:
        dest, patch = entry
        local = _resource_path(services.context.game_folder, dest)
        current_md5 = patch.pop("_current_md5", None)
        forward = patch.get("_forward", True)
        try:
            ok = _apply_patch(local, patch, forward, current_md5=current_md5)
            target_md5 = patch["dst_md5"] if forward else patch["src_md5"]
            if ok:
                services.context.md5_cache.set(local, target_md5)
                if use_full:
                    _store_full_cache(services, dst, dest, target_md5, local)
            return dest, ok
        except (OSError, KeyError, TypeError, ValueError) as e:
            logger.warning(t("补丁应用异常，改整文件下载 {dest}: {e}", dest=dest, e=e))
            return dest, False

    if patches:
        # 每个补丁先写一份同尺寸临时文件；最多同时写 8 个，峰值按最大的 8 个估算。
        workers = min(8, len(patches))
        peak = sum(sorted((int(p["size"]) for p in patches.values()), reverse=True)[:workers])
        services.transfer.check_download_space(
            [{"path": _resource_path(services.context.game_folder, next(iter(patches))), "size": peak}],
            force_space,
        )
        # 每个补丁都要整份重算目标文件的摘要，几十 GiB 的包会让这一段安静几十秒。
        apply_progress = create_apply_progress()
        apply_progress.disable = not sys.stderr.isatty()
        apply_task = apply_progress.add_task(t("应用差分"), total=len(patches), kind="overall")
        apply_progress.start()
        results = []
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(apply_one, entry) for entry in patches.items()]
                for future in as_completed(futures):
                    dest, ok = future.result()
                    results.append((dest, ok))
                    apply_progress.update(apply_task, advance=1, description=t("应用差分: {dest}", dest=dest))
        finally:
            apply_progress.stop()
    else:
        results = []
    failed = [dest for dest, ok in results if not ok]
    if failed:
        logger.warning(t("补丁应用失败 {count} 个，改整文件下载（首个: {dest}）", count=len(failed), dest=failed[0]))
    for dest in failed:
        item = dst_map[dest]
        source = src_map.get(dest)
        local = _resource_path(services.context.game_folder, dest)
        # 补丁没打成时本地还是源服版本，先存一份再用整文件覆盖。
        if source and local.is_file() and _safe_md5(services.context, local) == source["md5"]:
            _store_full_cache(services, src, dest, source["md5"], local)
        download.append((dest, int(item["size"]), item["md5"]))

    pending = [{"path": _resource_path(services.context.game_folder, d), "size": s} for d, s, _m in download]
    services.transfer.check_download_space(pending, force_space)
    snapshots: Dict[str, Path] = {}
    if download:
        if not use_full:
            # 快照与下载文件同时存在，空间检查要按两者相加估算峰值；
            # 摘要对不上的文件不会真的建快照，这里取的是上限。
            staged = sum(int(src_map[d]["size"]) for d, _s, _m in download if d in src_map)
            if staged:
                services.transfer.check_download_space(
                    [*pending, {"path": _snapshot_dir(services), "size": staged}], force_space
                )
            snapshots = _snapshot_before_download(services, src, download, src_map)
        try:
            services.transfer.download_diff(dst, download, dst_ctx, force_space=force_space)
            if snapshots:
                stored = _patch_after_download(services, src, dst, snapshots, src_map, dst_map)
                if stored:
                    logger.info(t("下载后本地差分: {count} 个文件改存补丁", count=stored))
        finally:
            _drop_snapshots(services, snapshots)
    if use_full:
        for dest, _size, md5 in download:
            cache = _full_cache_path(services, dst, dest)
            if cache.is_file():
                # _download_diff_dst 刚复制并校验过，直接登记，避免再哈希 80 GiB。
                services.context.md5_cache.set(cache, md5)
            else:
                _store_full_cache(services, dst, dest, md5, _resource_path(services.context.game_folder, dest))
    # 仅源服存在的文件不会进入 diff_or_new；full 模式必须在删除前留一份源服
    # 缓存，否则反向切换只能重新下载这些文件。
    for dest in only_src:
        source = src_map.get(dest)
        local = _resource_path(services.context.game_folder, dest)
        if use_full and source and local.is_file() and _safe_md5(services.context, local) == source["md5"]:
            _store_full_cache(services, src, dest, source["md5"], local)
        services.source.isolate_source_only(src, dest)

    cache_hits = restored + sum(1 for _dest, ok in results if ok)
    logger.info(
        t(
            "切换完成: 缓存恢复 {restored}，下载 {downloaded}，隔离 {isolated}",
            restored=cache_hits,
            downloaded=len(download),
            isolated=len(only_src),
        )
    )
    if not use_full:
        if kept_patch or kept_full:
            logger.info(
                t(
                    "已为{server}保存 {patch} 个差异补丁、{full} 个完整文件",
                    server=t(SERVER_NAMES.get(src, src)),
                    patch=kept_patch,
                    full=kept_full,
                )
            )
        count, total = _reverse_estimate(services, src, dst, src_map, dst_map, diff_or_new)
        if count:
            logger.info(
                t(
                    "切回{server}时仍需重新下载 {count} 个文件（约 {size} GiB）",
                    server=t(SERVER_NAMES.get(src, src)),
                    count=count,
                    size=f"{total / 2**30:.1f}",
                )
            )
    # 先落 launcher 配置，再写纯书签型的 manifest；磁盘满时不能让 manifest
    # 把已经完成的切换变成 traceback，更不能让配置与游戏目录状态相反。
    services.config.update_local_config(tier_switched=dst_ctx.get("tier_ok", True))

    manifest_path = services.context.diff_cache_dir / "delta" / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        manifest = {}
    if not isinstance(manifest, dict):
        manifest = {}
    manifest.setdefault("version", SERVER_DIFF_CACHE_VERSION)
    manifest[f"{src}->{dst}"] = {
        "files": len(patches),
        "downloads": len(download),
    }
    try:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        logger.warning(t("缓存 manifest 写入失败，不影响已完成的切换: {e}", e=e))
