"""游戏目录内托管文件的路径解析、原子写入与 reflink 复制。

1. 相对路径必须落在游戏目录内（绝对路径、..、Windows 盘符由
   ww_manager.base.paths.resource_rel_path 拒绝）；
2. 路径上任何一级是软链接都拒绝；
3. 写 JSON 走同目录临时文件 + 原子替换，失败时保留旧文件。

JSON 只做解析，字段约束在 ww_manager.core.WGameManager。
"""

import json
import logging
import os
import shutil
import stat
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.base.i18n import t
from ww_manager.base.paths import LEGACY_DIRS, LEGACY_PATHS, TOOL_DIR, resource_rel_path

logger = logging.getLogger("WW_Manager")

FICLONE = 0x40049409


def reflink_or_copy(src: Path, dst: Path) -> None:
    """优先用 btrfs/XFS reflink 复制，失败时退回普通复制。

    缓存与游戏目录通常在同一文件系统；reflink 让大体积完整缓存只占元数据，
    切换时也不用真的搬字节。跨文件系统或 ext4 会自动退回 copy2。
    """
    if src.resolve() == dst.resolve():
        raise ValueError(t("源和目标不能是同一路径: {src}", src=src))
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl

        with open(src, "rb") as source, open(dst, "wb") as target:
            fcntl.ioctl(target.fileno(), FICLONE, source.fileno())
        shutil.copystat(src, dst)
        return
    except (OSError, ImportError):
        shutil.copy2(src, dst)


def replace_with_file(src: Path, dst: Path) -> None:
    """用 src 的内容原子替换 dst：同目录临时文件 + reflink/复制 + os.replace。

    直接 copy2 到目标路径，中断时会留下半截文件；对游戏 pak 而言那就是一个
    能通过存在性检查、却过不了 md5 校验的坏档。os.replace 保证目标要么是旧内容、
    要么是完整新内容。临时文件与目标同目录，跨文件系统也不会退化成非原子拷贝。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.wwtmp.{os.getpid()}")
    try:
        reflink_or_copy(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def supports_reflink(directory: Path) -> bool:
    """探测目录所在文件系统是否支持 reflink（不依赖文件系统类型猜测）。"""
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / f".reflink-probe-{os.getpid()}-src"
    target = directory / f".reflink-probe-{os.getpid()}-dst"
    try:
        source.write_bytes(b"x")
        import fcntl

        with open(source, "rb") as s, open(target, "wb") as d:
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
        return True
    except (OSError, ImportError):
        return False
    finally:
        for path in (source, target):
            with suppress(OSError):
                path.unlink()


class Workspace:
    """游戏目录的受限视图：只允许访问解析后仍在根目录内的相对路径。"""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self._migrated = False

    def path(self, relative: str) -> Path:
        """解析相对路径；越界或经过软链接时抛 ConfigError。"""
        try:
            rel = resource_rel_path(relative)
        except IncrementalError as e:
            raise ConfigError(str(e)) from e
        path = self.root
        check_parent = True
        for part in rel.parts:
            path = path / part
            if not check_parent:
                continue
            try:
                mode = path.lstat().st_mode
            except OSError:
                # 该级不存在或不可访问时，更深层也不可能是现存软链接。
                check_parent = False
                continue
            if stat.S_ISLNK(mode):
                raise ConfigError(t("这个路径是软链接，跳过: {path}", path=path))
            if not stat.S_ISDIR(mode):
                check_parent = False
        return path

    def read_json(self, relative: str) -> Optional[Any]:
        """读 JSON；文件不存在返回 None，内容损坏或不可读抛 ConfigError。"""
        path = self.path(relative)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise ConfigError(t("无法读取 {relative}: {e}", relative=relative, e=e)) from e

    def write_json(self, relative: str, data: Dict[str, Any]) -> None:
        """原子替换单个配置文件，失败时保留旧文件。"""
        path = self.path(relative)
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, indent=4, ensure_ascii=False)
            temporary.replace(path)
        except OSError as e:
            raise ConfigError(t("写入配置失败 {path}: {e}", path=path, e=e)) from e
        finally:
            if temporary and temporary.exists():
                temporary.unlink()

    def migrate(self, legacy: Iterable[Tuple[str, str]] = LEGACY_PATHS) -> None:
        """把旧版散在游戏根目录的托管文件搬进 TOOL_DIR。

        只移动本工具自己写过的文件，不碰游戏原生的 launcherDownloadConfig.json。
        幂等：目标已存在时保留目标、跳过源，不覆盖也不删除（旧文件可能是用户手改的）。
        单个文件移动失败只记警告，不中断整次运行——游戏文件本身由清单校验，
        丢一份缓存最多多算一次哈希，不应因此卡死。
        """
        if self._migrated:
            return
        self._migrated = True

        for old_rel, new_rel in legacy:
            try:
                source = self.path(old_rel)
                target = self.path(new_rel)
            except ConfigError as e:
                logger.warning(t("跳过托管文件迁移 {old_rel}: {e}", old_rel=old_rel, e=e))
                continue
            if not source.exists() or target.exists():
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(target))
                logger.info(t("托管文件已迁移: {old_rel} → {new_rel}", old_rel=old_rel, new_rel=new_rel))
            except OSError as e:
                logger.warning(t("迁移 {old_rel} 失败，保留在原位置: {e}", old_rel=old_rel, e=e))

        for old_dir in LEGACY_DIRS:
            # 非空、不存在，或指向管理范围外的软链接：保留（迁移是 best-effort）。
            with suppress(OSError, ConfigError):
                self.path(old_dir).rmdir()
        logger.debug(t("托管文件迁移检查完成（目录 {dir}）", dir=TOOL_DIR))
