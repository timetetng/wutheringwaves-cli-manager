"""ww update：按安装方式选择升级路线，顺序为源码仓库 → AUR → uv tool。"""

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlsplit

from ww_manager.base.i18n import t

logger = logging.getLogger("WW_Manager")

REPO_SLUG = "wutheringwaves-cli-manager"
AUR_MANUAL_UPDATE_COMMAND = "yay -Syu ww-manager"
UV_UPDATE_ARGS = ("uv", "tool", "upgrade", "ww-manager")
UV_MANUAL_UPDATE_COMMAND = " ".join(UV_UPDATE_ARGS)
GIT_STATUS_TIMEOUT = 10
GIT_PULL_TIMEOUT = 120
UV_INSTALL_TIMEOUT = 600


def remote_repo(url: str) -> Optional[Tuple[str, str]]:
    """把 remote URL 归一化成 (host, 仓库名)；认不出时返回 None。

    支持 ssh 的 host:owner/repo、ssh://git@host/owner/repo、https://host/owner/repo
    与本地路径。仓库名去掉 .git 后缀，只取最后一段。
    """
    text = url.strip()
    if not text:
        return None
    host = ""
    if "://" in text:
        parsed = urlsplit(text)
        host = parsed.hostname or ""
        path = parsed.path
    elif "@" in text.split("/")[0] and ":" in text.split("/")[0]:
        # git@github.com:owner/repo.git
        head, _, path = text.partition(":")
        host = head.partition("@")[2]
    else:
        path = text
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    return (host.lower(), name) if name else None


def is_ww_manager_repo(path: Path) -> bool:
    """检查目录是否为 ww-manager 源码仓库，避免在其它 git 仓库误拉代码。

    只认 remote URL 里的仓库名完全相同；fork 或自建镜像换个 host 又换了仓库名时
    不再升级源码，改走其它安装方式的判断。
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except Exception:
        return False
    if result.returncode != 0:
        return False
    repo = remote_repo(result.stdout)
    return repo is not None and repo[1] == REPO_SLUG


def find_source_repo() -> Optional[Path]:
    """先看当前目录，再看安装目录的上一级。"""
    for candidate in (Path.cwd(), Path(__file__).resolve().parent.parent):
        if (candidate / ".git").exists() and is_ww_manager_repo(candidate):
            return candidate
    return None


def _command_detail(result: subprocess.CompletedProcess[str]) -> str:
    """失败命令的最后一行输出；没有输出时给退出码。"""
    for text in (result.stderr, result.stdout):
        lines = (text or "").strip().splitlines()
        if lines:
            return lines[-1]
    return f"exit {result.returncode}"


def update_source(repo: Path) -> bool:
    """检查工作区、git pull --ff-only 后 uv tool install --force。"""
    try:
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_STATUS_TIMEOUT,
            check=False,
        )
        if status.returncode != 0:
            logger.error(t("源码更新失败: {err}", err=_command_detail(status)))
            return False
        if status.stdout.strip():
            logger.error(t("源码仓库有未提交改动，已取消更新: {repo}", repo=repo))
            return False
        for command, timeout in (
            (["git", "-C", str(repo), "pull", "--ff-only"], GIT_PULL_TIMEOUT),
            (["uv", "tool", "install", str(repo), "--force"], UV_INSTALL_TIMEOUT),
        ):
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            if result.returncode != 0:
                logger.error(t("源码更新失败: {err}", err=_command_detail(result)))
                return False
        return True
    except subprocess.TimeoutExpired as e:
        logger.error(t("源码更新超时: {command}", command=str(e.cmd)))
        return False
    except OSError as e:
        logger.error(t("源码更新失败: {err}", err=e))
        return False


def _log_stream_lines(stream: object) -> None:
    if not isinstance(stream, str):
        return
    for line in stream.splitlines():
        if line.strip():
            logger.info(line)


def log_command_output(result: subprocess.CompletedProcess[str]) -> None:
    """把更新子进程的输出逐行写进日志，供终端与协议事件流查看。"""
    _log_stream_lines(result.stdout)
    _log_stream_lines(result.stderr)


def _run_update_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    """运行更新子进程：捕获输出并关闭标准输入，避免占用调用方的终端或协议流。"""
    return subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
    )


def _log_failed_output(error: subprocess.CalledProcessError) -> None:
    """把失败子进程已捕获的输出转成日志，供终端与协议事件流查看。"""
    _log_stream_lines(error.stdout)
    _log_stream_lines(error.stderr)


def update_aur() -> Optional[bool]:
    """AUR 包：有 yay 就交给 yay，否则返回 None 让调用方提示手动更新。

    返回 None 表示「装的是 AUR 包，但没有能自动升级的工具」。
    """
    if not shutil.which("yay"):
        return None
    try:
        result = _run_update_command(["yay", "-Sy", "ww-manager", "--noconfirm", "--needed"])
        log_command_output(result)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(t("yay 更新失败: {err}", err=e))
        _log_failed_output(e)
        return False


def update_uv_tool() -> Optional[bool]:
    """uv tool 安装：uv tool upgrade；没有 uv 则返回 None。"""
    if not shutil.which("uv"):
        return None
    try:
        result = _run_update_command(list(UV_UPDATE_ARGS))
        log_command_output(result)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(t("uv 更新失败: {err}", err=e))
        _log_failed_output(e)
        return False


def installed_by_aur() -> bool:
    """pacman -Qq ww-manager 有输出就说明系统里有这个包。"""
    if not shutil.which("pacman"):
        return False
    return (
        subprocess.run(
            ["pacman", "-Qq", "ww-manager"], capture_output=True, text=True, encoding="utf-8", errors="replace"
        ).returncode
        == 0
    )
