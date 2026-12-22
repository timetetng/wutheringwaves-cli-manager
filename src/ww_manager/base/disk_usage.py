"""缓存目录与文件的规模统计。

逻辑大小是文件长度之和。真实占用分两个口径：

- 独占：只被这组路径引用的数据块，删掉即刻腾出；
- 共用：同时被别处引用的块（reflink 复制、硬链接），单独删除不腾空间，
  要和另一份引用一起删才释放。

btrfs 上两个数取自 btrfs filesystem du；其他文件系统没有共享块概念，
独占按分配块累加，共用恒为 0。
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple


def _btrfs_usage(path: Path) -> Optional[Tuple[int, int]]:
    """btrfs 下的 (独占字节数, 共用字节数)；命令不可用或输出异常时返回 None。"""
    if shutil.which("btrfs") is None:
        return None
    try:
        result = subprocess.run(
            ["btrfs", "filesystem", "du", "-s", "--raw", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    try:
        exclusive, shared = lines[-1].split()[1:3]
        return int(exclusive), int(shared)
    except (IndexError, ValueError):
        return None


def _allocated_bytes(stat: os.stat_result) -> int:
    """已分配字节数：Unix 用 st_blocks；Windows 的 os.stat_result 没有该字段，退回文件长度。"""
    blocks = getattr(stat, "st_blocks", None)
    if blocks is None:
        return stat.st_size
    return blocks * 512


def _walk_sizes(path: Path) -> Tuple[int, int, int]:
    """目录树的 (文件数, 逻辑字节数, 分配块字节数)；跳过软链接。"""
    files = 0
    logical = 0
    allocated = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            entry = Path(root) / name
            try:
                stat = entry.stat()
            except OSError:
                continue
            if entry.is_symlink():
                continue
            files += 1
            logical += stat.st_size
            allocated += _allocated_bytes(stat)
    return files, logical, allocated


def subtree_usage(path: Path) -> Tuple[int, int, int, int]:
    """返回 (文件数, 逻辑字节数, 独占字节数, 共用字节数)。

    接受文件与目录：btrfs 上两者都有独占/共用口径，其它文件系统退化成
    分配块，共用恒为 0。
    """
    if not path.exists():
        return 0, 0, 0, 0
    if not path.is_dir():
        try:
            stat = path.stat()
        except OSError:
            return 0, 0, 0, 0
        measured = _btrfs_usage(path)
        exclusive, shared = measured if measured else (_allocated_bytes(stat), 0)
        return 1, stat.st_size, exclusive, shared
    files, logical, allocated = _walk_sizes(path)
    measured = _btrfs_usage(path)
    exclusive, shared = measured if measured else (allocated, 0)
    return files, logical, exclusive, shared


def subtree_sizes(path: Path) -> Tuple[int, int]:
    """目录树的 (文件数, 逻辑字节数)，不查物理占用；软链接跳过。"""
    if path.is_symlink() or not path.exists():
        return 0, 0
    if not path.is_dir():
        try:
            stat = path.stat()
        except OSError:
            return 0, 0
        return 1, stat.st_size
    files, logical, _allocated = _walk_sizes(path)
    return files, logical


def directory_usage(directory: Path) -> Tuple[int, int, int]:
    """返回 (文件数, 逻辑字节数, 独占空间字节数)。"""
    files, logical, exclusive, _shared = subtree_usage(directory)
    return files, logical, exclusive


def human_size(size: int) -> str:
    """紧凑尺寸文案：按 GiB/MiB/KiB 自适应，低于 1 KiB 时用字节。"""
    for unit, scale in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if size >= scale:
            return f"{size / scale:.2f} {unit}"
    return f"{size} B"


def free_bytes(path: Path) -> Optional[int]:
    """文件系统可用字节数；路径不可读时返回 None。"""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def sync_filesystem(path: Path) -> None:
    """让 btrfs 立即提交事务：删除后的空间要等提交才回到可用量。

    其他文件系统与缺少 btrfs 命令时直接返回，可用空间本来就是即时更新的。
    """
    if shutil.which("btrfs") is None:
        return
    try:
        subprocess.run(["btrfs", "filesystem", "sync", str(path)], capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return
