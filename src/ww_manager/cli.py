"""ww 命令入口：typer 装配、参数转换、构造 WGameManager、结果转输出与退出码。"""

import logging
import os
import sys
import threading
import time
import webbrowser
from enum import Enum
from importlib import metadata
from pathlib import Path
from typing import Optional

import typer
from typing_extensions import Annotated

from ww_manager.base import settings
from ww_manager.base.appconfig import load_app_config, update_app_config
from ww_manager.base.http import request_json
from ww_manager.base.i18n import set_language, t
from ww_manager.base.versions import newer_version, parse_version
from ww_manager.commands import clean as clean_commands
from ww_manager.commands import incremental_reminder, interactive, update_reminder
from ww_manager.commands import log as log_commands
from ww_manager.commands import status as status_commands
from ww_manager.commands import update as update_commands
from ww_manager.commands.checkout import resolve_checkout_cache_mode
from ww_manager.commands.checkout.policy import CACHE_MODES
from ww_manager.config import APPID_TO_SERVER
from ww_manager.core import WGameManager, WWError
from ww_manager.game.launcher import detect_server, parse_launcher_config
from ww_manager.game.local_state import app_id_for_server, detect_local_state
from ww_manager.ui import config as config_ui
from ww_manager.ui.logging import setup_logging

__version__ = metadata.version("ww-manager")

set_language(settings.get("lang"))


def check_pypi_version_silent():
    """后台线程执行：检测 PyPI 版本并保存到配置"""
    try:
        data = request_json("https://pypi.org/pypi/ww-manager/json", timeout=3, retries=1, log_errors=False)
        if not data:
            return
        latest_version = data["info"]["version"]

        config = load_app_config()
        if newer_version(__version__, latest_version) is not None:
            previous_latest = config.get("latest_available_version")
            update_app_config(latest_available_version=latest_version)
            update_reminder.notify_desktop_update(latest_version, previous_latest)
        elif "latest_available_version" in config:
            update_app_config(latest_available_version=None)
    except Exception:
        pass


def get_help_text_with_version():
    """命令组说明：名称、版本号与可用的更新提示。"""
    help_text = t("鸣潮命令行管理器 v{version}", version=__version__)
    config = load_app_config()
    latest = newer_version(__version__, config.get("latest_available_version"))
    if latest is not None:
        help_text += t(" [bold yellow](最新版本 {version} 可用！)[/bold yellow]", version=latest)
    return help_text


# --- 初始化 Typer ---

app = typer.Typer(
    help=get_help_text_with_version(),
    no_args_is_help=True,
    add_completion=True,
    rich_markup_mode="rich",
)
logger = logging.getLogger("WW_Manager")


class ServerType(str, Enum):
    cn = "cn"
    global_server = "global"
    bilibili = "bilibili"


def version_callback(value: bool):
    """处理 --version 参数"""
    if value:
        typer.echo(f"ww-manager version: {__version__}")
        raise typer.Exit()


def get_game_path(ctx: typer.Context) -> Path:
    p = ctx.obj.get("game_path")
    if not p:
        typer.secho(t("错误: 未设置游戏路径。请使用 --path 指定。"), fg="red")
        raise typer.Exit(1)
    if not p.exists() and ctx.info_name != "download":
        typer.secho(t("错误: 路径不存在 {path}", path=p), fg="red")
        raise typer.Exit(1)
    return p


def _auto_install_completion() -> None:
    """首次运行自动安装当前 shell 的补全脚本, 幂等; 设 _WW_NO_AUTO_COMPLETION=1 禁用"""
    if os.environ.get("_WW_NO_AUTO_COMPLETION"):
        return
    shell = Path(os.environ.get("SHELL", "")).name
    if shell not in {"bash", "zsh", "fish"}:
        return
    dest = {
        "bash": Path.home() / ".bash_completions" / "ww.sh",
        "zsh": Path.home() / ".zfunc" / "_ww",
        "fish": Path.home() / ".config" / "fish" / "completions" / "ww.fish",
    }[shell]
    if dest.exists():
        return
    try:
        from typer._completion_shared import install

        os.environ["_TYPER_COMPLETE_TEST_DISABLE_SHELL_DETECTION"] = "1"
        install(shell=shell, prog_name="ww", complete_var="_WW_COMPLETE")
        if sys.stdin.isatty():
            typer.echo(t("[ww] 已自动安装 {shell} 补全脚本, 重启终端生效", shell=shell))
    except Exception:
        pass


@app.callback(help=get_help_text_with_version())
def main(
    ctx: typer.Context,
    path: Annotated[Optional[Path], typer.Option("--path", "-p", help=t("游戏安装目录"))] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help=t("显示详细调试日志"))] = False,
    version: Annotated[
        Optional[bool],
        typer.Option("--version", callback=version_callback, is_eager=True, help=t("显示工具版本号")),
    ] = None,
):
    setup_logging(verbose)
    ctx.ensure_object(dict)
    if ctx.invoked_subcommand == "serve":
        ctx.obj["game_path"] = path
        return
    _auto_install_completion()
    config = load_app_config()
    _ = version
    last_check_version = config.get("latest_available_version")

    try:
        should_check = not last_check_version or parse_version(last_check_version) <= parse_version(__version__)
    except Exception:
        should_check = True

    if should_check:
        threading.Thread(target=check_pypi_version_silent, daemon=True).start()

    default_path = settings.get("default_path")
    final_path = path if path else (Path(default_path) if default_path else None)

    if path and str(path.resolve()) != default_path:
        try:
            settings.set_value("default_path", str(path.resolve()))
        except WWError as e:
            logger.warning(t("默认路径未保存: {err}", err=e))
        logger.info(t("默认路径已更新为: {path}", path=path.resolve()))

    ctx.obj["game_path"] = final_path
    ctx.call_on_close(
        lambda: incremental_reminder.remind_after_command(ctx.obj.get("game_path"), ctx.invoked_subcommand)
    )
    ctx.call_on_close(lambda: update_reminder.remind_after_command(__version__, ctx.invoked_subcommand))


# --- Commands ---


@app.command(
    help=t(
        """查看和修改用户级设置

不带参数列出全部配置项、生效取值与来源；只给键名时显示单项；
给出取值即写入配置文件，--unset 删除该项。
取值按环境变量、配置文件、默认值的顺序确定，环境变量以 WWM_ 开头。
输出为表格；标准输出不是终端时退为制表符分隔的纯文本，--json 输出结构化数据。
示例：ww config lang en、ww config download.workers 12、ww config --unset lang。"""
    )
)
def config(
    key: Annotated[Optional[str], typer.Argument(help=t("配置项名；省略时列出全部"))] = None,
    value: Annotated[Optional[str], typer.Argument(help=t("要写入的取值；省略时只显示取值"))] = None,
    unset: Annotated[bool, typer.Option("--unset", "-u", help=t("删除该项，回到默认值或环境变量"))] = False,
    as_json: Annotated[bool, typer.Option("--json", help=t("用 JSON 输出列表或单项，便于脚本解析"))] = False,
):
    output = "json" if as_json else ("table" if sys.stdout.isatty() else "plain")
    try:
        if key is None:
            if value is not None or unset:
                raise typer.BadParameter(t("写入或删除时要带上配置项名"))
            config_ui.render_rows(settings.rows(), output=output)
            return
        option = settings.option(key)
        if unset:
            settings.unset_value(key)
            typer.secho(
                t(
                    "已删除 {key}，当前取值 {value}",
                    key=option.key,
                    value=config_ui.format_value(option, settings.get(key)),
                ),
                fg="green",
            )
            return
        if value is None:
            config_ui.render_rows([(option, settings.get(key), settings.source(key))], output=output)
            return
        resolved = settings.set_value(key, value)
        typer.secho(t("{key} = {value}", key=option.key, value=config_ui.format_value(option, resolved)), fg="green")
        if settings.source(key) == "env":
            typer.secho(t("环境变量 {env} 会覆盖该值", env=option.env), fg="yellow")
    except WWError as e:
        typer.secho(t("操作失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


@app.command(help=t("更新工具"))
def update():
    typer.echo(t("开始检测更新环境..."))
    repo = update_commands.find_source_repo()
    if repo is not None:
        typer.secho(t("检测到源码仓库: {repo}", repo=repo), fg="cyan")
        typer.echo(t("正在拉取最新代码并重新安装..."))
        ok = update_commands.update_source(repo)
        typer.secho(t("源码更新成功！") if ok else t("源码更新失败，详见日志"), fg="green" if ok else "red")
        return

    if update_commands.installed_by_aur():
        typer.secho(t("检测到通过 AUR 安装，尝试刷新索引并更新..."), fg="cyan")
        aur_result: Optional[bool] = update_commands.update_aur()
        if aur_result is None:
            typer.secho(
                t("未找到 yay，请手动执行 {cmd} 更新。", cmd=update_commands.AUR_MANUAL_UPDATE_COMMAND), fg="yellow"
            )
        else:
            message = t("AUR 更新指令执行完成。") if aur_result else t("yay 更新失败，详见日志")
            typer.secho(message, fg="green" if aur_result else "red")
        return

    typer.echo(t("正在通过 uv 检查更新..."))
    uv_result: Optional[bool] = update_commands.update_uv_tool()
    if uv_result is None:
        typer.secho(t("无法识别安装环境，请手动执行更新。"), fg="yellow")
    elif uv_result:
        typer.secho(t("uv 更新指令已执行。"), fg="green")
    else:
        typer.secho(t("uv 更新失败。\n请手动执行 {cmd}", cmd="uv tool upgrade ww-manager"), fg="red")


@app.command(help=t("查看状态"))
def status(ctx: typer.Context):
    path = get_game_path(ctx)
    try:
        data = parse_launcher_config(path)
        detected = detect_local_state(path)
        server = detected.server or APPID_TO_SERVER.get(str(data.get("appId", "")), "cn")
        manager = WGameManager(path, server)
        state = manager._read_resource_state()
        active_tier = state["active_tier"]
        incomplete = state.get("incomplete", [])
        display = dict(data)
        if detected.version:
            display["version"] = detected.version
        if app_id := app_id_for_server(server):
            display["appId"] = app_id
        status_commands.render_status(
            path,
            launcher_data=display,
            active_tier=active_tier,
            incomplete=incomplete,
            tool_version=__version__,
            latest=load_app_config().get("latest_available_version"),
            schedule_hint=incremental_reminder.load_schedule_hint(path, server),
        )
    except (WWError, OSError, ValueError) as e:
        typer.secho(t("读取状态失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


@app.command(
    help=t(
        """校验并修复文件

按当前默认档位校验公共资源与画质包，修复缺失或损坏的文件。
清单与文件大小自上次校验后未变化时跳过哈希复核，--recheck 强制全量。"""
    )
)
def sync(
    ctx: typer.Context,
    force: Annotated[bool, typer.Option("--force", help=t("仅绕过下载空间检查"))] = False,
    check_new: Annotated[bool, typer.Option("--new", help=t("校验并修复新版本文件状态（用于增量更新应用后）"))] = False,
    recheck: Annotated[bool, typer.Option("--recheck", help=t("忽略清单指纹，重新哈希校验全部文件"))] = False,
):
    path = get_game_path(ctx)
    server = detect_server(path)
    try:
        mgr = WGameManager(path, server)
        if check_new:
            success = mgr.verify_new_version(force_space=force)
            if not success:
                typer.secho(t("校验发现问题，请根据提示处理"), fg="yellow")
                raise typer.Exit(1)
        else:
            mgr.sync_files(force_check_md5=recheck, force_space=force)
        mgr.remind_resource_tiers()
    except WWError as e:
        typer.secho(t("执行失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


@app.command(
    help=t(
        """下载客户端

不带参数时，依次选择服务器与画质档位；也可直接指定，如 ww download bilibili HD。
成功后记住默认档位。"""
    )
)
def download(
    ctx: typer.Context,
    server: Annotated[Optional[ServerType], typer.Argument(help=t("目标服务器；省略进入服务器与档位菜单"))] = None,
    tier: Annotated[str, typer.Argument(help=t("画质档位: hd / sd / uhd，默认 HD"))] = "hd",
    force: Annotated[bool, typer.Option("--force", help=t("仅绕过磁盘空间不足检查，不跳过文件校验"))] = False,
):
    path = get_game_path(ctx)
    try:
        if server is None:
            interactive.require_interactive(t("非交互环境请指定服务器和档位，例如 ww download bilibili HD"))
            selected = interactive.select_server(path, title=t("下载客户端 · 1/2 选择服务器"))
            if selected is None:
                return
            chosen_tier = interactive.select_tier(t("下载客户端 · 2/2 选择资源档位 · {server}", server=selected))
            if chosen_tier is None:
                return
            server_key, tier = selected, chosen_tier
        else:
            server_key = server.value
        mgr = WGameManager(path, server_key)
        mgr.download_full(tier=tier, force_space=force)
        mgr.remind_resource_tiers()
    except (WWError, OSError) as e:
        typer.secho(t("下载失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


@app.command(
    help=t(
        """下载画质资源包

不带档位时进入菜单；非交互终端只显示本地安装记录。
已安装且版本匹配的档位无需校验；按 d 删除高亮档位。
启动游戏时用 -krqlv=<tier>。
--remove 可删掉档位目录、Client/Saved/Resources 下该档位的可选包，以及各服缓存里的同档位副本。"""
    )
)
def resource(
    ctx: typer.Context,
    tier: Annotated[
        Optional[str], typer.Argument(help=t("资源档位: sd 流畅 / hd 高清 / uhd 极致；省略打开选择菜单"))
    ] = None,
    config_url: Annotated[
        Optional[str],
        typer.Option("--config-url", help=t("覆盖自动获取的官方画质配置地址")),
    ] = None,
    force_md5: Annotated[bool, typer.Option("--force-md5", help=t("忽略 MD5 缓存，重新计算所有文件哈希"))] = False,
    remove: Annotated[
        bool, typer.Option("--remove", help=t("确认后删除该档位的本体、版本化可选包、各服缓存副本和安装登记"))
    ] = False,
    force: Annotated[bool, typer.Option("--force", help=t("仅绕过磁盘空间不足检查，不跳过文件校验"))] = False,
):
    path = get_game_path(ctx)
    server = detect_server(path)
    try:
        mgr = WGameManager(path, server)
        if tier is None:
            if remove or force_md5 or config_url is not None:
                raise WWError(t("使用操作选项时须指定档位，例如 ww resource hd --force-md5"))
            if interactive.interactive_terminal():
                interactive.run_resource_menu(mgr, force_space=force)
            else:
                status_commands.render_tier_table(mgr.resource_tier_status())
        elif remove:
            tier = mgr._validate_tier(tier)
            if not interactive.confirm_resource_removal(mgr, tier):
                raise typer.Abort()
            mgr.remove_resource_tier(tier)
        else:
            mgr.download_resource_tier(
                tier,
                config_url=config_url,
                force_check_md5=force_md5,
                force_space=force,
            )
    except (WWError, OSError) as e:
        typer.secho(t("执行失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


@app.command(
    help=t(
        """切换服务器

不带参数时选择目标服务器；也可直接指定，如 ww checkout bilibili。
官服与 B 服优先复用差异缓存；国际服的缓存策略取自 ww config checkout.cache_mode，
--cache-mode 只覆盖本次。"""
    )
)
def checkout(
    ctx: typer.Context,
    server: Annotated[Optional[ServerType], typer.Argument(help=t("目标服务器；省略进入选择菜单"))] = None,
    force_sync: Annotated[bool, typer.Option("--force-sync", help=t("切换后强制同步"))] = False,
    force: Annotated[bool, typer.Option("--force", help=t("仅绕过下载空间检查，不跳过文件校验"))] = False,
    cache_mode: Annotated[
        Optional[str],
        typer.Option(
            "--cache-mode",
            help=t(
                "国际服缓存策略：{modes}；省略时用 ww config 的值，指定时只对本次生效",
                modes=" / ".join(CACHE_MODES),
            ),
        ),
    ] = None,
):
    path = get_game_path(ctx)
    try:
        if server is None:
            interactive.require_interactive(t("非交互环境请指定服务器，例如 ww checkout bilibili"))
            selected = interactive.select_server(path, title=t("切换服务器"))
            if selected is None:
                return
            server_key = selected
        else:
            server_key = server.value
        if cache_mode is not None and cache_mode not in CACHE_MODES:
            raise typer.BadParameter(t("仅支持 {modes}", modes="/".join(CACHE_MODES)))
        mgr = WGameManager(path, server_key)
        resolved_mode = resolve_checkout_cache_mode(
            mgr,
            server_key,
            cache_mode,
            ask=interactive.select_cache_mode,
            interactive=interactive.interactive_terminal(),
        )
        if resolved_mode is None:
            typer.echo(t("已取消"))
            return
        mgr.checkout(server_key, force_sync=force_sync, force_space=force, cache_mode=resolved_mode)
        mgr.report_checkout_cache_usage()
        mgr.remind_resource_tiers()
    except WWError as e:
        typer.secho(t("切换失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


def _run_incremental(
    ctx: typer.Context,
    action: Optional[str],
    apply_flag: bool,
    config_url: Optional[str] = None,
    force_space: bool = False,
):
    """增量更新核心逻辑（下载增量包 / 应用增量更新）。

    predownload 与 incremental 两个命令共用此实现：
    通过预设通道/新版本通道下载增量包，并在维护后应用合并补丁。
    """
    path = get_game_path(ctx)
    server = detect_server(path)

    if action is not None and action != "apply":
        typer.secho(t("未知的参数: {action}。直接运行进行下载，应用更新请使用 'apply'。", action=action), fg="red")
        raise typer.Exit(1)

    applying = action == "apply" or apply_flag
    hint = incremental_reminder.load_schedule_hint(path, server)
    if hint is not None:
        for line in incremental_reminder.schedule_hint_lines(hint):
            typer.secho(line, fg="cyan")
        if applying and hint.maintenance_start > time.time():
            typer.secho(
                t(
                    "维护尚未开始，预计 {time} 开始；请确认后再应用。",
                    time=incremental_reminder.schedule_time_text(hint.maintenance_start),
                ),
                fg="yellow",
            )
        elif not applying and hint.predownload_at is not None and time.time() < hint.predownload_at:
            typer.secho(
                t(
                    "预下载尚未开启，预计 {time} 开放。",
                    time=incremental_reminder.schedule_time_text(hint.predownload_at),
                ),
                fg="yellow",
            )

    try:
        mgr = WGameManager(path, server)
        if applying:
            typer.confirm(
                t("确定要应用增量更新吗？\n这将会修改现有的游戏文件，请确保游戏目前已维护或更新完毕。"),
                abort=True,
            )
            success = mgr.apply_incremental(force_space=force_space)
            typer.secho(t("增量更新应用成功！") if success else t("增量更新应用失败"), fg="green" if success else "red")
        else:
            success = mgr.download_incremental(config_url=config_url, force_space=force_space)
            message = (
                t("增量更新资源下载完成！之后可使用 ww predownload --apply 应用更新。")
                if success
                else t("增量更新资源下载失败")
            )
            typer.secho(message, fg="green" if success else "red")
        if not success:
            raise typer.Exit(1)
    except WWError as e:
        typer.secho(t("增量更新操作失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


@app.command(
    help=t(
        """下载或应用增量更新

直接运行下载增量包，维护后用 ww predownload --apply 应用更新。
新版本开启后也可下载可用的增量更新。incremental 为兼容别名。"""
    )
)
def predownload(
    ctx: typer.Context,
    force: Annotated[bool, typer.Option("--force", help=t("仅绕过下载空间检查，不跳过文件校验"))] = False,
    action: Annotated[Optional[str], typer.Argument(help=t("输入 'apply' 以应用已下载的增量包"))] = None,
    apply_flag: Annotated[bool, typer.Option("--apply", help=t("应用已下载的增量包"))] = False,
    config_url: Annotated[Optional[str], typer.Option("--config-url", help=t("覆盖自动获取的分包配置地址"))] = None,
):
    _run_incremental(ctx, action, apply_flag, config_url, force_space=force)


@app.command(
    hidden=True,
    help=t("""增量更新（predownload 的别名）

用法与 ww predownload 一致：下载增量包，应用时使用 'apply'。"""),
)
def incremental(
    ctx: typer.Context,
    force: Annotated[bool, typer.Option("--force", help=t("仅绕过下载空间检查，不跳过文件校验"))] = False,
    action: Annotated[Optional[str], typer.Argument(help=t("输入 'apply' 以应用已下载的增量包"))] = None,
    apply_flag: Annotated[bool, typer.Option("--apply", help=t("应用已下载的增量包"))] = False,
    config_url: Annotated[Optional[str], typer.Option("--config-url", help=t("覆盖自动获取的分包配置地址"))] = None,
):
    _run_incremental(ctx, action, apply_flag, config_url, force_space=force)


@app.command(
    help=t(
        """清理磁盘资源

不带参数进入菜单。
正在用的服务器不能删：先 ww checkout 到其他服后才可删除。
本机只有一个服时，选它等于卸载游戏本体：删掉游戏目录里除 .ww_manager 以外的全部内容，要键入服务器名确认。"""
    )
)
def clean(
    ctx: typer.Context,
    yes: Annotated[bool, typer.Option("--yes", "-y", help=t("--yes 直接删，卸载游戏本体仍要键入服务器名"))] = False,
):
    path = get_game_path(ctx)
    try:
        mgr = WGameManager(path, detect_server(path))
        if interactive.interactive_terminal():
            interactive.run_clean_menu(mgr, assume_yes=yes)
            return
        active = detect_server(path, None)
        for line in clean_commands.render_summary(mgr.game_folder, interactive.installed_tiers(mgr), active):
            typer.echo(line)
    except (WWError, OSError) as e:
        typer.secho(t("清理失败: {err}", err=e), fg="red")
        raise typer.Exit(1) from None


@app.command(
    help=t(
        """以 NDJSON 协议在标准输入输出上提供常驻服务

读取一行一个 JSON 请求，向标准输出写响应与日志、进度事件。
写操作串行执行，只读请求并行执行；适合图形客户端作为后端子进程启动。"""
    )
)
def serve(
    ctx: typer.Context,
    stdio: Annotated[bool, typer.Option("--stdio", help=t("通过标准输入输出收发 NDJSON 消息"))] = True,
):
    if not stdio:
        raise typer.BadParameter(t("仅支持标准输入输出模式"))
    from ww_manager.serve import run_serve

    code = run_serve(ctx.obj.get("game_path"))
    if code:
        raise typer.Exit(code)


@app.command(
    help=t("""获取抽卡记录链接

先在游戏中打开抽卡记录，再运行本命令。""")
)
def log(
    ctx: typer.Context,
    open_browser: Annotated[bool, typer.Option("--open", "-o", help=t("使用默认浏览器打开链接"))] = False,
):
    path = get_game_path(ctx)
    log_file = log_commands.client_log_path(path)
    if not log_file.exists():
        typer.secho(t("未找到日志文件"), fg="red")
        return

    found = log_commands.gacha_url(log_file)
    if not found:
        typer.echo(t("未找到链接，请先在游戏中打开抽卡记录以更新日志文件。"))
        return
    typer.secho(found, fg="green")
    if open_browser:
        webbrowser.open(found)


if __name__ == "__main__":
    app()
