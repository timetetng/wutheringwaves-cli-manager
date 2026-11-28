"""跨服切换的尾部差分：只传输与目标服不同的字节区间。

大 pak 的数据区在两个渠道之间通常完全相同，差异集中在加密索引、哈希表和
文件尾部的签名区。这里不复制整份文件，而是：

1. 从目标服按 Range 只取「候选尾部」（先取索引+footer，失败再倍增）；
2. 用本地文件前缀 + 目标尾部计算 md5，命中目标清单才认为可移植；
3. 把真正不同的字节区间存成可逆补丁；应用时用 reflink 复制本地文件、
   写入区间、整文件 md5 校验后原子替换。

任何一步不满足就退回整文件下载，绝不写未校验的游戏文件。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Tuple
from urllib.parse import quote, urljoin

from ww_manager.base.errors import ConfigError, NetworkError
from ww_manager.base.fs import reflink_or_copy, supports_reflink
from ww_manager.base.http import request_range
from ww_manager.base.paths import SERVER_DIFF_CACHE_VERSION, resource_rel_path
from ww_manager.base.verify import safe_file_md5
from ww_manager.commands.checkout.cache import server_cache_path
from ww_manager.commands.checkout.policy import CACHE_MODES
from ww_manager.game.manifests import compute_diff_sets

logger = logging.getLogger("WW_Manager")

PATCH_SCHEMA = 1
PAK_MAGIC = struct.pack("<I", 0x5A6F12E1)
FOOTER_SIZE = 204
MIN_TAIL = 64 * 1024
MAX_PAK_PROBE = 256 * 1024 * 1024
MAX_OTHER_PROBE = 8 * 1024 * 1024
CHUNK = 1024 * 1024
MAX_PATCH_BYTES = 64 * 1024 * 1024
PATCH_RATIO_MIN_SIZE = 1024 * 1024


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
    def update_local_config(self) -> None: ...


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
    return game_folder / resource_rel_path(dest)


def _md5_prefix(path: Path, length: int) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        left = length
        while left:
            block = f.read(min(8 << 20, left))
            if not block:
                raise ConfigError(f"读取本地文件失败: {path}")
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
                raise ConfigError(f"读取本地文件失败: {path}")
            h.update(block)
            left -= len(block)
    h.update(tail)
    return h.hexdigest()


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


def _diff_ranges(local: Path, offset: int, target_tail: bytes) -> List[Tuple[int, bytes, bytes]]:
    """比较本地 [offset:] 与目标尾部，返回 (绝对偏移, 源字节, 目标字节)。"""
    ranges: List[Tuple[int, bytes, bytes]] = []
    with open(local, "rb") as f:
        f.seek(offset)
        local_tail = f.read(len(target_tail))
    if len(local_tail) != len(target_tail):
        raise ConfigError("本地文件尾部长度与目标不一致")
    for base in range(0, len(target_tail), CHUNK):
        src_chunk = local_tail[base : base + CHUNK]
        dst_chunk = target_tail[base : base + CHUNK]
        if src_chunk == dst_chunk:
            continue
        # 块内再逐字节找连续差异；典型 pak 只有索引/哈希区不同，块命中率很高。
        start = None
        for i, (a, b) in enumerate(zip(src_chunk, dst_chunk, strict=False)):
            if a == b:
                if start is not None:
                    ranges.append((offset + base + start, src_chunk[start:i], dst_chunk[start:i]))
                    start = None
            elif start is None:
                start = i
        if start is not None:
            ranges.append((offset + base + start, src_chunk[start:], dst_chunk[start:]))
    return ranges


def _encode_ranges(ranges: List[Tuple[int, bytes, bytes]]) -> List[dict]:
    return [
        {"o": o, "s": base64.b64encode(s).decode("ascii"), "d": base64.b64encode(d).decode("ascii")}
        for o, s, d in ranges
    ]


def _decode_ranges(items: Any) -> List[Tuple[int, bytes, bytes]]:
    if not isinstance(items, list):
        raise ConfigError("补丁区间格式损坏")
    out = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("o"), int):
            raise ConfigError("补丁区间格式损坏")
        try:
            out.append((item["o"], base64.b64decode(item["s"]), base64.b64decode(item["d"])))
        except Exception as e:
            raise ConfigError(f"补丁区间编码损坏: {e}") from e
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
        current = current_md5 or safe_file_md5(path)
        if current == target_md5:
            return True
        if current != source_md5:
            return False
        if not path.is_file() or path.stat().st_size != size:
            return False
    except (KeyError, TypeError, ValueError, OSError, ConfigError) as e:
        logger.warning(f"补丁结构损坏，改整文件下载 {path}: {e}")
        return False

    tmp = path.with_name(path.name + ".wwdelta.tmp")
    try:
        reflink_or_copy(path, tmp)
        with open(tmp, "r+b") as f:
            for offset, source, target in ranges:
                old, new = (source, target) if forward else (target, source)
                f.seek(offset)
                if f.read(len(old)) != old:
                    raise ConfigError("补丁源字节与本地文件不符")
                f.seek(offset)
                f.write(new)
        if safe_file_md5(tmp) != target_md5:
            return False
        os.replace(tmp, path)
        return True
    except (OSError, ConfigError, ValueError) as e:
        logger.warning(f"补丁应用失败，改整文件下载 {path}: {e}")
        return False
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _probe_pak_tail(
    url: str, local: Path, size: int, want_md5: str
) -> Optional[Tuple[int, List[Tuple[int, bytes, bytes]]]]:
    """先试索引+footer，再倍增尾部；命中则返回 (尾部起点, 差异区间)。"""
    if size < FOOTER_SIZE:
        return None
    footer = request_range(url, size - FOOTER_SIZE, size - 1)
    parsed = _parse_pak_footer(footer)
    index_size = parsed[1] if parsed else 0
    start = max(0, size - max(MIN_TAIL, index_size + FOOTER_SIZE + MIN_TAIL))
    tail = request_range(url, start, size - 1)
    cap = min(size, MAX_PAK_PROBE)
    while True:
        if len(tail) == size - start and _md5_prefix_plus(local, start, tail) == want_md5:
            return start, _diff_ranges(local, start, tail)
        if start == 0 or size - start >= cap:
            return None
        new_start = max(0, size - min(size, (size - start) * 2))
        if new_start >= start:
            return None
        prefix = request_range(url, new_start, start - 1)
        tail = prefix + tail
        start = new_start


def _probe_plain_tail(
    url: str, local: Path, size: int, want_md5: str
) -> Optional[Tuple[int, List[Tuple[int, bytes, bytes]]]]:
    start = max(0, size - MIN_TAIL)
    tail = request_range(url, start, size - 1)
    while True:
        if _md5_prefix_plus(local, start, tail) == want_md5:
            return start, _diff_ranges(local, start, tail)
        if start == 0 or size - start >= MAX_OTHER_PROBE:
            return None
        new_start = max(0, size - min(size, (size - start) * 2))
        tail = request_range(url, new_start, start - 1) + tail
        start = new_start


def _discover(services: DeltaServices, local: Path, dest: str, item: dict, url: str) -> Optional[dict]:
    size = int(item["size"])
    if local.stat().st_size != size:
        return None
    if dest.lower().endswith(".pak"):
        found = _probe_pak_tail(url, local, size, item["md5"])
    else:
        found = _probe_plain_tail(url, local, size, item["md5"])
    if not found:
        return None
    _start, ranges = found
    if not ranges:
        return None
    changed = sum(len(t) for _o, _s, t in ranges)
    # 逐字节交替差异会生成几十万条区间，JSON/base64 反而放大几十倍；
    # 大段不同也不值得存补丁，直接整文件下载更省内存和空间。
    if changed > MAX_PATCH_BYTES or (size >= PATCH_RATIO_MIN_SIZE and changed * 5 > size):
        logger.info(f"差异过大，放弃补丁: {dest} 差异 {changed / 2**20:.1f} MiB / 文件 {size / 2**20:.1f} MiB")
        return None
    payload = {
        "schema": PATCH_SCHEMA,
        "size": size,
        "md5": item["md5"],
        "ranges": _encode_ranges(ranges),
    }
    logger.debug(f"分析差异: {dest} 仅 {sum(len(t) for _o, _s, t in ranges)} 字节不同")
    return payload


def _full_cache_path(services: DeltaServices, server: str, dest: str) -> Path:
    return server_cache_path(services.context.diff_cache_dir, server, dest)


def _restore_cached_file(services: DeltaServices, cached: Path, local: Path, expected_md5: str) -> bool:
    """把完整缓存原子恢复到游戏目录；失败返回 False，让调用方走下载。

    这里不重新哈希整个恢复文件：缓存命中前刚用 ``_safe_md5`` 按 mtime/ctime/size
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
        logger.warning(f"完整缓存恢复失败，改整文件下载 {local}: {e}")
        with suppress(OSError):
            tmp.unlink()
        return False


def _restore_full_if_cached(services: DeltaServices, server: str, dest: str, expected_md5: str, local: Path) -> bool:
    cached = _full_cache_path(services, server, dest)
    if not cached.is_file() or _safe_md5(services.context, cached) != expected_md5:
        return False
    return _restore_cached_file(services, cached, local, expected_md5)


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
        logger.warning(f"完整缓存写入失败，保留补丁模式 {dest}: {e}")
        with suppress(OSError):
            tmp.unlink()


def checkout_delta(
    services: DeltaServices,
    src: str,
    dst: str,
    src_ctx: Dict[str, Any],
    dst_ctx: Dict[str, Any],
    *,
    force_space: bool = False,
    cache_mode: str = "auto",
) -> bool:
    """尝试用尾部差分完成切换；返回 False 表示应退回原有全量流程。

    ``cache_mode`` 只影响本地缓存的形态：

    - ``patch``：只存尾部区间补丁和无法差分的整文件；
    - ``full``：保存两服的完整差异文件，下次切换直接 reflink 恢复，网络为 0；
    - ``auto``：reflink 可用时用 ``full``，否则用 ``patch``。
    """
    if cache_mode not in CACHE_MODES:
        raise ConfigError(f"无效的缓存策略: {cache_mode}")
    use_full = cache_mode == "full" or (cache_mode == "auto" and supports_reflink(services.context.game_folder))
    _same, diff_or_new, only_src = compute_diff_sets(src_ctx["resource"], dst_ctx["resource"])
    src_map = {item["dest"]: item for item in src_ctx["resource"]}
    dst_map = {item["dest"]: item for item in dst_ctx["resource"]}
    download: List[Tuple[str, int, str]] = []
    patches: Dict[str, dict] = {}
    restored = 0

    for dest in diff_or_new:
        item = dst_map[dest]
        local = _resource_path(services.context.game_folder, dest)
        source = src_map.get(dest)
        local_md5 = _safe_md5(services.context, local) if local.is_file() else None

        # 已经是目标版本：只补缓存，不必再探测或下载。
        if local_md5 == item["md5"]:
            if use_full:
                _store_full_cache(services, dst, dest, item["md5"], local)
            continue

        # 源服版本先留一份完整缓存，反向切换就不用再请求网络。
        if use_full and source and local_md5 == source["md5"]:
            _store_full_cache(services, src, dest, source["md5"], local)

        # 完整缓存命中：直接 reflink，网络为 0。
        if use_full and _restore_full_if_cached(services, dst, dest, item["md5"], local):
            restored += 1
            continue

        cached = _load_patch(services, src, dst, dest)
        if cached and cached.get("size") == item["size"]:
            target_md5 = cached["dst_md5"] if cached.get("_forward", True) else cached["src_md5"]
            if target_md5 == item["md5"]:
                patches[dest] = cached
                continue

        if not local.is_file() or not source or local_md5 != source["md5"]:
            if _restore_full_if_cached(services, dst, dest, item["md5"], local):
                restored += 1
                continue
            download.append((dest, int(item["size"]), item["md5"]))
            continue
        url = quote(urljoin(dst_ctx["cdn"], f"{dst_ctx['res_base']}/{dest}"), safe=":/")
        try:
            patch = _discover(services, local, dest, item, url)
        except (NetworkError, ConfigError) as e:
            logger.warning(f"缓存探测失败，改整文件下载 {dest}: {e}")
            patch = None
        if not patch:
            download.append((dest, int(item["size"]), item["md5"]))
            continue
        patch.update({"size": int(item["size"]), "src_md5": source["md5"], "dst_md5": item["md5"]})
        try:
            _save_patch(services, src, dst, dest, patch)
        except OSError as e:
            logger.warning(f"补丁缓存写入失败，直接应用 {dest}: {e}")
        patch["_current_md5"] = local_md5
        patches[dest] = patch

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
            logger.warning(f"补丁应用异常，改整文件下载 {dest}: {e}")
            return dest, False

    if patches:
        # 每个补丁先写一份同尺寸临时文件；最多同时写 8 个，峰值按最大的 8 个估算。
        workers = min(8, len(patches))
        peak = sum(sorted((int(p["size"]) for p in patches.values()), reverse=True)[:workers])
        services.transfer.check_download_space(
            [{"path": _resource_path(services.context.game_folder, next(iter(patches))), "size": peak}],
            force_space,
        )
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(apply_one, patches.items()))
    else:
        results = []
    for dest, ok in results:
        if not ok:
            logger.warning(f"缓存应用失败，改整文件下载 {dest}")
            item = dst_map[dest]
            download.append((dest, int(item["size"]), item["md5"]))

    pending = [{"path": _resource_path(services.context.game_folder, d), "size": s} for d, s, _m in download]
    services.transfer.check_download_space(pending, force_space)
    if download:
        services.transfer.download_diff(dst, download, dst_ctx, force_space=force_space)
    if use_full:
        for dest, _size, md5 in download:
            cache = _full_cache_path(services, dst, dest)
            if cache.is_file():
                # _download_diff_dst 刚复制并校验过，直接登记，避免再哈希 80 GiB。
                services.context.md5_cache.set(cache, md5)
            else:
                _store_full_cache(services, dst, dest, md5, _resource_path(services.context.game_folder, dest))
    # 仅源服存在的文件不会进入 diff_or_new；full 模式必须在删除前留一份源服
    # 缓存，否则反向切换只能重新下载这些文件（B 服 3.8.0 实测约 1.19 GiB）。
    for dest in only_src:
        source = src_map.get(dest)
        local = _resource_path(services.context.game_folder, dest)
        if use_full and source and local.is_file() and _safe_md5(services.context, local) == source["md5"]:
            _store_full_cache(services, src, dest, source["md5"], local)
        services.source.isolate_source_only(src, dest)

    cache_hits = restored + sum(1 for _dest, ok in results if ok)
    logger.info(f"切换完成: 缓存恢复 {cache_hits}，下载 {len(download)}，隔离 {len(only_src)}")
    # 先落 launcher 配置，再写纯书签型的 manifest；磁盘满时不能让 manifest
    # 把已经完成的切换变成 traceback，更不能让配置与游戏目录状态相反。
    services.config.update_local_config()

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
        logger.warning(f"缓存 manifest 写入失败，不影响已完成的切换: {e}")
    return True
