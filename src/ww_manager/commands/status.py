"""ww status：只读的现状汇报，不发请求、不改文件；新版本信息由调用方传入。"""

from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from rich.console import Console
from rich.table import Table

from ww_manager.base.i18n import t
from ww_manager.base.versions import newer_version
from ww_manager.commands.incremental_reminder import (
    schedule_maintenance_text,
    schedule_predownload_text,
    schedule_target_text,
)
from ww_manager.config import APPID_TO_SERVER
from ww_manager.game.schedule import ScheduleHint
from ww_manager.game.tiers import TIER_NAMES, tier_name, tier_state_label
from ww_manager.ui.console import console as shared_console


def render_status(
    path: Path,
    *,
    launcher_data: Dict[str, Any],
    active_tier: Optional[str],
    tool_version: str,
    incomplete: Iterable[str] = (),
    latest: Optional[str] = None,
    schedule_hint: Optional[ScheduleHint] = None,
    console: Optional[Console] = None,
) -> None:
    """把「装在哪、哪个服、什么版本、默认哪个档位」打成一张表。"""
    app_id = str(launcher_data.get("appId", ""))
    version_note = tool_version
    # 只有字符串才算「记得住的最新版本」：配置可能被手改成数字，那种值不该被当真。
    if (available := newer_version(tool_version, latest)) is not None:
        version_note = t("{current} → {latest}（可更新：ww update）", current=tool_version, latest=available)

    tier_note = f"{active_tier.upper()} · {tier_name(active_tier)}" if active_tier in TIER_NAMES else t("未选择")
    # 登记与磁盘不一致时（切服后档位包没跟上、更新中断）必须显示出来，否则状态会谎报可用。
    if active_tier in TIER_NAMES and active_tier in set(incomplete):
        tier_note += t("（更新未完成，运行 ww sync 补齐）")

    table = Table.grid(padding=(0, 2))
    table.add_column(style="cyan", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row(t("目录"), str(path))
    table.add_row(t("服务器"), APPID_TO_SERVER.get(app_id, t("未知")))
    table.add_row(t("游戏版本"), str(launcher_data.get("version", t("未知"))))
    table.add_row(t("当前默认档位"), tier_note)
    table.add_row(t("工具版本"), version_note)
    if schedule_hint is None:
        table.add_row(t("更新日程"), t("暂无日程"))
    else:
        table.add_row(t("下一版本"), schedule_target_text(schedule_hint))
        table.add_row(t("预下载"), schedule_predownload_text(schedule_hint))
        table.add_row(t("维护时间"), schedule_maintenance_text(schedule_hint))
    (console or shared_console).print(table, markup=False)


def render_tier_table(tiers, *, console: Optional[Console] = None) -> None:
    """非交互终端里的档位概览：只看本地安装记录，不联网、不校验。"""
    table = Table(box=None, padding=(0, 2))
    for heading in (t("档位"), t("安装情况"), t("版本"), t("默认")):
        table.add_column(heading)
    for state in tiers:
        name = state["tier"]
        table.add_row(
            f"{name.upper()} · {tier_name(name)}",
            tier_state_label(state["state"]),
            state["version"] or "—",
            "●" if state["active"] else "",
        )
    out = console or shared_console
    out.print(table, markup=False)
    out.print(t("本地安装记录；校验并修复：ww resource <tier>"), style="dim", markup=False)
