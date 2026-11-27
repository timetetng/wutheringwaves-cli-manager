# incremental/appliers.py
"""增量补丁应用器的获取与环境检查。

两条路线：

* 原生 ``krpatch``（Linux x86_64，官方 Release 提供，自动下载 + sha256 校验）
* ``wine + hpatchz.exe``（跨平台兜底）

这里只管「能不能应用补丁」，不涉及补丁本身的应用流程——那条流水线在
``incremental/engine.py`` 的 ``IncrementalManager`` 里。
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

logger = logging.getLogger("WW_Manager")

HPATCHZ_REPO = "timetetng/wutheringwaves-cli-manager"
HPATCHZ_VERSION = "hpatchz-v4.8.0"
HPATCHZ_FILENAME = "hpatchz.exe"

# 原生补丁器（native/krpatch）：官方 Release 只提供 Linux x86_64 产物。
KRPATCH_VERSION = "krpatch-v0.2.1"
KRPATCH_FILENAME = "krpatch-linux-x86_64"
KRPATCH_BIN_NAME = "krpatch"
KRPATCH_RECORD = "krpatch.version"
_KR_MACHINES = ("x86_64", "amd64")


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
            return False, (
                "增量更新需要 wine 环境。\n"
                "请安装 wine: sudo apt install wine (Ubuntu/Debian) 或 sudo pacman -S wine (Arch)\n"
                "或者使用 'ww sync' 进行全量同步。"
            )
        logger.info(f"使用 wine: {wine_path}")
    return True, ""


def get_hpatchz_path(cache_dir: Path) -> Path:
    """获取或下载 hpatchz.exe"""
    hpatchz_path = cache_dir / "hpatchz.exe"

    if hpatchz_path.exists():
        logger.debug(f"使用缓存的 hpatchz.exe: {hpatchz_path}")
        return hpatchz_path

    logger.info("正在下载 hpatchz.exe...")

    download_url = f"https://github.com/{HPATCHZ_REPO}/releases/download/{HPATCHZ_VERSION}/{HPATCHZ_FILENAME}"

    try:
        stream_to_file(download_url, hpatchz_path)
        os.chmod(hpatchz_path, 0o755)
        logger.info(f"hpatchz.exe 已下载到: {hpatchz_path}")
        return hpatchz_path

    except Exception as e:
        if hpatchz_path.exists():
            hpatchz_path.unlink()
        raise IncrementalError(f"下载 hpatchz.exe 失败: {e}") from e


def _krpatch_supported() -> bool:
    """官方 Release 只发 Linux x86_64 一个产物。"""
    return platform.system() == "Linux" and platform.machine().lower() in _KR_MACHINES


def find_cached_krpatch(cache_dir: Path) -> Optional[Path]:
    """本地已有的原生补丁器；不联网。"""
    if os.environ.get("WW_KRPATCH"):
        override = Path(os.environ["WW_KRPATCH"]).expanduser()
        if override.is_file():
            return override
        logger.warning(f"WW_KRPATCH 指向的文件不存在: {override}")
    found = shutil.which(KRPATCH_BIN_NAME)
    if found:
        return Path(found)
    candidate = cache_dir / KRPATCH_BIN_NAME
    try:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    except OSError as e:
        logger.debug(f"检查缓存的 krpatch 失败: {e}")
    return None


def get_krpatch_path(cache_dir: Path) -> Optional[Path]:
    """取原生补丁器：已缓存 → 直接用；否则从 Release 下载并校验 sha256。

    拿不到就返回 None，让调用方回退 wine + hpatchz.exe。
    """
    cached = find_cached_krpatch(cache_dir)
    record = cache_dir / KRPATCH_RECORD
    if cached is not None:
        if cached.parent != cache_dir or not record.exists():
            return cached
        if record.read_text(encoding="utf-8").strip() == KRPATCH_VERSION:
            return cached
        logger.info(f"krpatch 版本不同（缓存 {record.read_text().strip()}），尝试更新")

    if not _krpatch_supported():
        return cached

    base = f"https://github.com/{HPATCHZ_REPO}/releases/download/{KRPATCH_VERSION}"
    target = cache_dir / KRPATCH_BIN_NAME
    temp = cache_dir / f"{KRPATCH_BIN_NAME}.download"
    logger.info(f"正在下载 {KRPATCH_VERSION} 原生补丁器...")
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        stream_to_file(f"{base}/{KRPATCH_FILENAME}", temp, hasher=digest)
        raw = request_bytes(f"{base}/{KRPATCH_FILENAME}.sha256").decode("utf-8", "replace")
        expected = raw.strip().split()[0].lower()
        if digest.hexdigest() != expected:
            raise IncrementalError(f"sha256 不符（{digest.hexdigest()[:16]}... != {expected[:16]}...）")
        os.chmod(temp, 0o755)
        os.replace(temp, target)
        record.write_text(KRPATCH_VERSION + "\n", encoding="utf-8")
        logger.info(f"krpatch 已就绪: {target}")
        return target
    except Exception as e:
        for path in (temp,):
            if path.exists():
                path.unlink()
        if cached is not None:
            logger.warning(f"krpatch 更新失败（{e}），继续使用已有版本: {cached}")
            return cached
        logger.warning(f"无法获取原生补丁器 krpatch（{e}），将回退 wine + hpatchz.exe")
        return None


def check_patch_applier(cache_dir: Path) -> Tuple[bool, str]:
    """检查有没有可用的补丁应用器（不联网）。"""
    if find_cached_krpatch(cache_dir) is not None:
        return True, ""
    if check_hpatchz_requirements()[0]:
        return True, ""
    return False, (
        "没有可用的增量补丁应用器。\n"
        "原生 krpatch 可自动下载（Linux x86_64，无需 wine）；\n"
        "或用 wine + hpatchz.exe: sudo pacman -S wine / sudo apt install wine。\n"
        "也可以使用 'ww sync' 进行全量同步。"
    )
