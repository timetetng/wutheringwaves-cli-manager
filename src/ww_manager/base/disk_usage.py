"""缓存目录的规模统计。

逻辑大小是文件长度之和；独占空间在 btrfs 上取 ``btrfs filesystem du`` 的独占
字节数（reflink 共享块不计入），其他文件系统累加分配块。独占空间不等于
“相对单份游戏新增的数据量”，显示时必须和逻辑大小分开。
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple


def _btrfs_exclusive_size(directory: Path) -> Optional[int]:
    """btrfs 下取独占字节数；命令不可用或输出异常时返回 None。"""
    if shutil.which("btrfs") is None:
        return None
    try:
        result = subprocess.run(
            ["btrfs", "filesystem", "du", "-s", "--raw", str(directory)],
            capture_output=True,
            text=True,
            timeout=10,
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
        return int(lines[-1].split()[1])
    except (IndexError, ValueError):
        return None


def directory_usage(directory: Path) -> Tuple[int, int, int]:
    """返回 (文件数, 逻辑字节数, 独占空间字节数)。

    btrfs 的独占空间不含与其他文件共享的 extent；其他文件系统用
    ``st_blocks * 512``。reflink 下逻辑大小会明显大于独占空间，显示时必须
    把两个值分开。
    """
    if not directory.exists():
        return 0, 0, 0
    files = 0
    logical = 0
    allocated = 0
    for root, _dirs, names in os.walk(directory):
        for name in names:
            path = Path(root) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            if not path.is_symlink():
                files += 1
                logical += stat.st_size
                allocated += stat.st_blocks * 512
    exclusive = _btrfs_exclusive_size(directory)
    return files, logical, exclusive if exclusive is not None else allocated
