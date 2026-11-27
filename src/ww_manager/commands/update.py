"""`ww update`：按安装方式挑一条升级路线。

三条路互斥，判断顺序不能乱：源码仓库 → AUR → uv tool。
顺序的理由：源码目录里 `uv tool install` 装的可能就是它自己，直接 `git pull` 最准；
AUR 包的 `pacman -Qq` 能确定归属，避免被 `uv tool upgrade` 装出第二份。
"""

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger("WW_Manager")

REPO_SLUG = "wutheringwaves-cli-manager"


def is_ww_manager_repo(path: Path) -> bool:
    """检查目录是否为 ww-manager 源码仓库，避免在其它 git 仓库误拉代码。

    认 remote URL 里的仓库名，而不是「长得像不像本仓库」——用户同时开着别的
    git 项目时，按目录名猜会拉错仓。
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return REPO_SLUG in result.stdout
    except Exception:
        return False


def find_source_repo() -> Optional[Path]:
    """先看当前目录，再看安装目录的上一级。"""
    for candidate in (Path.cwd(), Path(__file__).resolve().parent.parent):
        if (candidate / ".git").exists() and is_ww_manager_repo(candidate):
            return candidate
    return None


def update_source(repo: Path) -> bool:
    """git pull + uv tool install --force。"""
    try:
        subprocess.run(["git", "-C", str(repo), "pull"], check=True)
        subprocess.run(["uv", "tool", "install", str(repo), "--force"], check=True)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"源码更新失败: {e}")
        return False


def update_aur() -> Optional[bool]:
    """AUR 包：有 yay 就交给 yay，否则返回 None 让调用方提示手动更新。

    返回 None 表示「装的是 AUR 包，但没有能自动升级的工具」。
    """
    if not shutil.which("yay"):
        return None
    try:
        subprocess.run(["yay", "-Sy", "ww-manager", "--noconfirm", "--needed"], check=True)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"yay 更新失败: {e}")
        return False


def update_uv_tool() -> Optional[bool]:
    """uv tool 安装：`uv tool upgrade`；没有 uv 则返回 None。"""
    if not shutil.which("uv"):
        return None
    try:
        subprocess.run(["uv", "tool", "upgrade", "ww-manager"], check=True)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"uv 更新失败: {e}")
        return False


def installed_by_aur() -> bool:
    """`pacman -Qq ww-manager` 有输出就说明系统里有这个包。"""
    if not shutil.which("pacman"):
        return False
    return subprocess.run(["pacman", "-Qq", "ww-manager"], capture_output=True, text=True).returncode == 0
