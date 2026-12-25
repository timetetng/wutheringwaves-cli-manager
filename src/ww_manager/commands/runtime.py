"""启动游戏与 Linux 运行环境安装用例：探测 run_ww、拉起游戏、运行 setup-linux.sh。"""

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ww_manager.base.errors import CodedError
from ww_manager.base.i18n import t
from ww_manager.commands import update as update_commands


def strip_ansi(text: str) -> str:
    """去掉终端控制序列与回车，保留可显示的日志文本。"""
    return re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text).replace("\r", "")


def last_output_line(text: Optional[str]) -> str:
    """取输出中最后一条非空文本行。"""
    for line in reversed((text or "").splitlines()):
        cleaned = strip_ansi(line).strip()
        if cleaned:
            return cleaned
    return ""


def run_ww_path() -> Optional[Path]:
    """定位可执行的 run_ww：环境变量、默认安装位置、PATH。"""
    candidates = [
        os.environ.get("WW_RUN_WW"),
        str(Path.home() / ".local" / "bin" / "run_ww"),
        shutil.which("run_ww"),
    ]
    for raw in candidates:
        if not raw:
            continue
        path = Path(raw).expanduser()
        try:
            usable = path.is_file() and os.access(path, os.X_OK)
        except OSError:
            usable = False
        if usable:
            return path
    return None


def setup_script_path() -> Optional[Path]:
    """定位 scripts/setup-linux.sh：环境变量、包内位置、源码仓库。"""
    candidates: list[Path] = []
    env = os.environ.get("WW_SETUP_LINUX_SCRIPT")
    if env:
        candidates.append(Path(env).expanduser())
    candidates.append(Path(__file__).resolve().parents[2] / "scripts" / "setup-linux.sh")
    repo = update_commands.find_source_repo()
    if repo is not None:
        candidates.append(repo / "scripts" / "setup-linux.sh")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def ww_linux_home() -> Path:
    """Linux 运行环境的数据目录，默认 ~/.local/share/ww-linux。"""
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(os.environ.get("WW_LINUX_HOME") or Path(data_home) / "ww-linux")


def setup_linux_status(game_path: Optional[Path]) -> Dict[str, Any]:
    """只读探测运行环境安装脚本、run_ww 与目标目录是否存在。"""
    script = setup_script_path()
    runner = run_ww_path()
    return {
        "script": str(script) if script is not None else None,
        "script_exists": script is not None,
        "run_ww": str(runner) if runner is not None else None,
        "run_ww_exists": runner is not None,
        "game_dir": str(game_path) if game_path is not None else None,
        "game_exists": bool(game_path is not None and game_path.exists()),
    }


def launch_game(game_path: Path) -> Dict[str, Any]:
    """先用 run_ww --check 校验环境，再在独立会话里启动游戏并把输出写入日志。"""
    launcher = run_ww_path()
    if launcher is None:
        raise CodedError("runtime_not_found", t("未找到 run_ww，请先在安装引导中安装 Linux 运行环境"))
    env = os.environ.copy()
    env["WW_GAME_DIR"] = str(game_path)
    try:
        check = subprocess.run(
            [str(launcher), "--check"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CodedError("runtime_check_failed", t("无法执行 run_ww --check: {e}", e=e)) from e
    if check.returncode != 0:
        detail = last_output_line(check.stdout) or t("run_ww --check 退出码 {code}", code=check.returncode)
        raise CodedError("runtime_check_failed", detail)
    log_path = ww_linux_home() / "logs" / "game.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log:
            child = subprocess.Popen(
                [str(launcher)],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
    except OSError as e:
        raise CodedError("launch_failed", t("无法启动游戏: {e}", e=e)) from e
    threading.Thread(target=child.wait, name="ww-launch-wait", daemon=True).start()
    return {
        "started": True,
        "pid": child.pid,
        "launcher": str(launcher),
        "game_dir": str(game_path),
        "log_path": str(log_path),
    }


def run_setup_linux(
    game_path: Path,
    *,
    yes: bool = False,
    no_install: bool = False,
    check_only: bool = False,
    rebuild: bool = False,
    proton: Optional[str] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """运行 setup-linux.sh，逐行转发日志；非零退出时抛出带最后一行输出的错误。"""
    script = setup_script_path()
    if script is None:
        raise CodedError(
            "setup_script_missing",
            t("未找到 ww-manager 的 scripts/setup-linux.sh；请确认源码仓库存在或设置 WW_SETUP_LINUX_SCRIPT"),
        )
    command = ["bash", str(script), "--game-dir", str(game_path)]
    if yes:
        command.append("-y")
    if no_install:
        command.append("--no-install")
    if check_only:
        command.append("--check")
    if rebuild:
        command.append("--rebuild")
    if proton:
        command.extend(["--proton", proton])
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
    except OSError as e:
        raise CodedError("setup_failed", t("无法启动安装脚本: {e}", e=e)) from e
    last_line = ""
    if process.stdout is not None:
        with process.stdout:
            for raw_line in process.stdout:
                line = strip_ansi(raw_line).strip()
                if not line:
                    continue
                last_line = line
                if on_log is not None:
                    on_log(line)
    code = process.wait()
    if code != 0:
        raise CodedError("setup_failed", last_line or t("安装脚本退出码 {code}", code=code))
    return {"success": True, "exit_code": code, "script": str(script)}
