# incremental/appliers.py
"""补丁器的获取与环境检查：原生 krpatch 与旧流程（hpatchz.exe / wine + hpatchz.exe）。

只负责「能不能打补丁」，应用流程在 ww_manager.incremental.engine.IncrementalManager。
"""

import hashlib
import logging
import os
import platform
import shutil
from pathlib import Path
from typing import Optional, Tuple

from ww_manager.base.errors import IncrementalError
from ww_manager.base.http import request_bytes, stream_to_file
from ww_manager.base.i18n import t

logger = logging.getLogger("WW_Manager")

HPATCHZ_REPO = "timetetng/wutheringwaves-cli-manager"
HPATCHZ_VERSION = "hpatchz-v4.8.0"
HPATCHZ_FILENAME = "hpatchz.exe"

# 原生补丁器（native/krpatch）：官方 Release 提供 Linux 与 Windows x86_64 产物。
KRPATCH_VERSION = "krpatch-v0.2.2"
KRPATCH_RECORD = "krpatch.version"
_KR_MACHINES = ("x86_64", "amd64")
# 平台 → (Release 资产名, 缓存里的可执行文件名)
_KRPATCH_ASSETS = {
    "Linux": ("krpatch-linux-x86_64", "krpatch"),
    "Windows": ("krpatch-windows-x86_64.exe", "krpatch.exe"),
}
KRPATCH_FILENAME = _KRPATCH_ASSETS["Linux"][0]
KRPATCH_BIN_NAME = _KRPATCH_ASSETS["Linux"][1]


def _krpatch_asset() -> Tuple[str, str]:
    """当前平台的 (下载资产名, 本地可执行名)。"""
    return _KRPATCH_ASSETS.get(platform.system(), _KRPATCH_ASSETS["Linux"])


def _legacy_applier_label() -> str:
    """旧路径的称呼：Windows 直接跑 exe，其他平台走 wine。"""
    return "hpatchz.exe" if platform.system() == "Windows" else "wine + hpatchz.exe"


def check_wine_available() -> bool:
    """检查 wine 是否可用"""
    if platform.system() == "Windows":
        return True
    return shutil.which("wine") is not None


def check_hpatchz_requirements() -> Tuple[bool, str]:
    """检查增量更新所需的环境是否满足"""
    if platform.system() != "Windows":
        wine_path = shutil.which("wine")
        if not wine_path:
            return False, t(
                "增量更新需要 wine 环境。\n"
                "请安装 wine: sudo apt install wine (Ubuntu/Debian) 或 sudo pacman -S wine (Arch)\n"
                "或者使用 'ww sync' 进行全量同步。"
            )
        logger.info(t("使用 wine: {wine}", wine=wine_path))
    return True, ""


def get_hpatchz_path(cache_dir: Path) -> Path:
    """获取或下载 hpatchz.exe"""
    hpatchz_path = cache_dir / "hpatchz.exe"

    if hpatchz_path.exists():
        logger.debug(t("使用缓存的 hpatchz.exe: {path}", path=hpatchz_path))
        return hpatchz_path

    logger.info(t("正在下载 hpatchz.exe..."))

    download_url = f"https://github.com/{HPATCHZ_REPO}/releases/download/{HPATCHZ_VERSION}/{HPATCHZ_FILENAME}"

    try:
        stream_to_file(download_url, hpatchz_path)
        os.chmod(hpatchz_path, 0o755)
        logger.info(t("hpatchz.exe 已下载到: {path}", path=hpatchz_path))
        return hpatchz_path

    except Exception as e:
        if hpatchz_path.exists():
            hpatchz_path.unlink()
        raise IncrementalError(t("下载 hpatchz.exe 失败: {e}", e=e)) from e


def _krpatch_supported() -> bool:
    """官方 Release 发 Linux / Windows x86_64 产物。"""
    return platform.system() in _KRPATCH_ASSETS and platform.machine().lower() in _KR_MACHINES


def find_cached_krpatch(cache_dir: Path) -> Optional[Path]:
    """本地已有的原生补丁器；不联网。"""
    if os.environ.get("WW_KRPATCH"):
        override = Path(os.environ["WW_KRPATCH"]).expanduser()
        if override.is_file():
            return override
        logger.warning(t("WW_KRPATCH 指向的文件不存在: {path}", path=override))
    _asset, bin_name = _krpatch_asset()
    found = shutil.which(bin_name)
    if found:
        return Path(found)
    candidate = cache_dir / bin_name
    try:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    except OSError as e:
        logger.debug(t("检查缓存的 krpatch 失败: {e}", e=e))
    return None


def get_krpatch_path(cache_dir: Path) -> Optional[Path]:
    """取原生补丁器：已缓存 → 直接用；否则从 Release 下载并校验 sha256。

    拿不到就返回 None，让调用方回退旧流程（hpatchz.exe / wine + hpatchz.exe）。
    """
    cached = find_cached_krpatch(cache_dir)
    record = cache_dir / KRPATCH_RECORD
    if cached is not None:
        if cached.parent != cache_dir or not record.exists():
            return cached
        version = record.read_text(encoding="utf-8").strip()
        if version == KRPATCH_VERSION:
            return cached
        logger.info(t("krpatch 版本不同（缓存 {version}），尝试更新", version=version))

    if not _krpatch_supported():
        return cached

    asset_name, bin_name = _krpatch_asset()
    base = f"https://github.com/{HPATCHZ_REPO}/releases/download/{KRPATCH_VERSION}"
    target = cache_dir / bin_name
    temp = cache_dir / f"{bin_name}.download"
    logger.info(t("正在下载 {version} 原生补丁器...", version=KRPATCH_VERSION))
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        stream_to_file(f"{base}/{asset_name}", temp, hasher=digest)
        raw = request_bytes(f"{base}/{asset_name}.sha256").decode("utf-8", "replace")
        expected = raw.strip().split()[0].lower()
        if digest.hexdigest() != expected:
            raise IncrementalError(
                t(
                    "sha256 不符（{got}... != {expected}...）",
                    got=digest.hexdigest()[:16],
                    expected=expected[:16],
                )
            )
        os.chmod(temp, 0o755)
        os.replace(temp, target)
        record.write_text(KRPATCH_VERSION + "\n", encoding="utf-8")
        logger.info(t("krpatch 已就绪: {path}", path=target))
        return target
    except Exception as e:
        for path in (temp,):
            if path.exists():
                path.unlink()
        if cached is not None:
            logger.warning(t("krpatch 更新失败（{e}），继续使用已有版本: {path}", e=e, path=cached))
            return cached
        logger.warning(t("无法获取原生补丁器 krpatch（{e}），将回退 {legacy}", e=e, legacy=_legacy_applier_label()))
        return None


def check_patch_applier(cache_dir: Path) -> Tuple[bool, str]:
    """检查有没有可用的补丁应用器（不联网）。"""
    if find_cached_krpatch(cache_dir) is not None:
        return True, ""
    if check_hpatchz_requirements()[0]:
        return True, ""
    return False, t(
        "没有可用的增量补丁应用器。\n"
        "原生 krpatch 可自动下载（Linux / Windows x86_64）；\n"
        "或用 wine + hpatchz.exe: sudo pacman -S wine / sudo apt install wine。\n"
        "也可以使用 'ww sync' 进行全量同步。"
    )
